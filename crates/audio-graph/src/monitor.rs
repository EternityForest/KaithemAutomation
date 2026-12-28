//! Monitor tap: passthrough graph node that copies audio into a
//! ring when armed; an encoder thread (monitor.rs) drains the ring,
//! Opus-encodes 20 ms frames, and ships them as TLV telemetry.
//!
//! Taps exist for every addressable source: channel inputs, every
//! effect's (post-mix) output, and channel outputs. Arming is via
//! the /monitor REST lease (10 s, renewed by the host app).

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

pub const TAP_RING_FRAMES: usize = 8192;

/// Shared tap handle: survives graph rebuilds (like recorder).
pub struct MonitorTap {
    pub ring: Arc<crate::recorder::SpscRing>,
    pub armed: AtomicBool,
    pub channels: usize,
}

impl MonitorTap {
    pub fn new(channels: usize) -> Self {
        Self {
            ring: Arc::new(crate::recorder::SpscRing::with_capacity(TAP_RING_FRAMES, channels)),
            armed: AtomicBool::new(false),
            channels,
        }
    }

    /// Audio-thread side: push interleaved block if armed.
    pub fn push(&self, interleaved: &[f32], n_frames: usize) {
        if self.armed.load(Ordering::Relaxed) {
            self.ring.push_block(interleaved, n_frames);
        }
    }

    pub fn set_armed(&self, on: bool) {
        self.armed.store(on, Ordering::Relaxed);
    }

    pub fn is_armed(&self) -> bool {
        self.armed.load(Ordering::Relaxed)
    }
}

pub type TapMap = std::collections::HashMap<String, Arc<MonitorTap>>;

/// Opus encoder thread: drains armed monitor taps, encodes 20 ms
/// frames, and sends them as TLV (type = lease messageType,
/// payload = seq:u32 LE ++ opus packet). Runs until shutdown.
/// Locking discipline: briefly locks engine to snapshot tap Arcs +
/// leases, encodes/sends outside the lock. Never blocks audio.
pub fn run_encoder_thread(
    state: std::sync::Arc<crate::rest::EngineState>,
    shutdown: std::sync::Arc<std::sync::atomic::AtomicBool>,
) {
    use std::sync::atomic::Ordering;
    let mut encoders: std::collections::HashMap<String, opus::Encoder> =
        std::collections::HashMap::new();
    let mut seqs: std::collections::HashMap<u8, u32> = std::collections::HashMap::new();
    let mut pcm: Vec<f32> = Vec::with_capacity(4096);
    let mut encoded: Vec<u8> = vec![0u8; 4096];

    while !shutdown.load(Ordering::Relaxed) {
        std::thread::sleep(std::time::Duration::from_millis(10));
        // Snapshot leases + taps.
        let leases: Vec<(u8, String)> = {
            let guard = state.monitors.lock().unwrap();
            guard.iter().map(|(ty, (addr, _))| (*ty, addr.clone())).collect()
        };
        if leases.is_empty() {
            continue;
        }
        let (taps_snapshot, sample_rate) = {
            let eng = state.engine.lock().unwrap();
            let sr = eng.sample_rate().unwrap_or(48_000);
            (eng.layout.monitor_taps.clone(), sr)
        };
        let frame = (sample_rate / 50).max(1) as usize; // 20 ms

        for (msg_type, addr) in &leases {
            let Some(tap) = taps_snapshot.get(addr) else { continue };
            tap.set_armed(true);
            let channels = tap.channels;
            // Drain available frames.
            let avail = tap.ring.available();
            if avail < frame {
                continue;
            }
            // Ensure encoder for this address+channels at this rate.
            let key = format!("{addr}|{channels}");
            if !encoders.contains_key(&key) {
                let enc = opus::Encoder::new(
                    sample_rate,
                    if channels >= 2 { opus::Channels::Stereo } else { opus::Channels::Mono },
                    opus::Application::Audio,
                );
                match enc {
                    Ok(e) => {
                        encoders.insert(key.clone(), e);
                    }
                    Err(_) => continue,
                }
            }
            let enc = encoders.get_mut(&key).unwrap();
            let _ = enc.set_bitrate(opus::Bitrate::Bits(64_000));
            if pcm.len() < frame * channels {
                pcm.resize(frame * channels, 0.0);
            }
            let n = tap.ring.pop_block(&mut pcm[..frame * channels], frame);
            if n < frame {
                continue;
            }
            let written = match enc.encode_float(&pcm[..frame * channels], &mut encoded) {
                Ok(w) => w,
                Err(_) => continue,
            };
            let seq = seqs.entry(*msg_type).or_insert(0);
            let mut payload = Vec::with_capacity(4 + written);
            payload.extend_from_slice(&seq.to_le_bytes());
            *seq = seq.wrapping_add(1);
            payload.extend_from_slice(&encoded[..written]);
            if let Ok(mut sender) = state.telemetry.lock() {
                sender.send(*msg_type, &payload);
            }
        }
        // Disarm taps whose leases vanished (sweeper removed them).
        {
            let live: std::collections::HashSet<&str> =
                leases.iter().map(|(_, a)| a.as_str()).collect();
            for (addr, tap) in &taps_snapshot {
                if tap.is_armed() && !live.contains(addr.as_str()) {
                    tap.set_armed(false);
                }
            }
        }
    }
}
