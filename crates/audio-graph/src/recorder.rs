//! Recorder effect runtime: lock-free SPSC ring from the audio
//! thread to a writer thread that streams 16-bit PCM WAV.
//!
//! Drop policy: if the ring fills (writer starved), newest audio is
//! dropped and counted — recording glitches rather than stalling
//! audio. Start/stop are control-thread actions on shared atomics.

use std::fs::File;
use std::io::{Seek, SeekFrom, Write};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

pub const RING_FRAMES: usize = 1 << 18; // 262144 frames per channel plane

/// Interleaved SPSC ring: audio thread pushes, writer thread pops.
pub struct SpscRing {
    buf: Vec<f32>,
    capacity: usize, // frames
    channels: usize,
    head: AtomicU64, // next write frame index (monotonic)
    tail: AtomicU64, // next read frame index (monotonic)
    dropped: AtomicU64,
}

impl SpscRing {
    pub fn new(channels: usize) -> Self {
        Self::with_capacity(RING_FRAMES, channels)
    }

    pub fn with_capacity(frames: usize, channels: usize) -> Self {
        Self {
            buf: vec![0.0; frames * channels],
            capacity: frames,
            channels,
            head: AtomicU64::new(0),
            tail: AtomicU64::new(0),
            dropped: AtomicU64::new(0),
        }
    }

    /// Push one block of interleaved frames. Returns frames accepted.
    /// Called from the audio thread: no locks, bounded work.
    pub fn push_block(&self, frames: &[f32], n_frames: usize) -> usize {
        let head = self.head.load(Ordering::Relaxed);
        let tail = self.tail.load(Ordering::Acquire);
        let used = head.wrapping_sub(tail);
        if used as usize + n_frames > self.capacity {
            self.dropped.fetch_add(1, Ordering::Relaxed);
            return 0;
        }
        let ch = self.channels;
        for i in 0..n_frames {
            let idx = ((head as usize + i) % self.capacity) * ch;
            for c in 0..ch {
                // SAFETY: slot not concurrently read (tail <= head,
                // slots < tail are free; we checked capacity).
                unsafe {
                    let ptr = self.buf.as_ptr() as *mut f32;
                    *ptr.add(idx + c) = frames[i * ch + c];
                }
            }
        }
        self.head.store(head + n_frames as u64, Ordering::Release);
        n_frames
    }

    /// Pop up to `max_frames` interleaved frames into `out`.
    /// Returns frames popped. Writer thread only.
    pub fn pop_block(&self, out: &mut [f32], max_frames: usize) -> usize {
        let tail = self.tail.load(Ordering::Relaxed);
        let head = self.head.load(Ordering::Acquire);
        let avail = head.wrapping_sub(tail) as usize;
        let n = avail.min(max_frames);
        let ch = self.channels;
        for i in 0..n {
            let idx = ((tail as usize + i) % self.capacity) * ch;
            for c in 0..ch {
                out[i * ch + c] = self.buf[idx + c];
            }
        }
        self.tail.store(tail + n as u64, Ordering::Release);
        n
    }

    pub fn dropped_blocks(&self) -> u64 {
        self.dropped.load(Ordering::Relaxed)
    }

    pub fn available(&self) -> usize {
        let head = self.head.load(Ordering::Relaxed);
        let tail = self.tail.load(Ordering::Relaxed);
        head.wrapping_sub(tail) as usize
    }
}

#[derive(Default)]
pub struct RecorderShared {
    pub ring: Mutex<Option<Arc<SpscRing>>>,
    pub recording: AtomicBool,
    pub frames_written: AtomicU64,
    pub stop_requested: AtomicBool,
    pub error: Mutex<Option<String>>,
    pub writer: Mutex<Option<std::thread::JoinHandle<RecorderStats>>>,
    pub current_path: Mutex<Option<String>>,
}

#[derive(Debug, Clone)]
pub struct RecorderStats {
    pub path: String,
    pub frames: u64,
    pub dropped_blocks: u64,
}

pub struct RecorderControl {
    pub shared: Arc<RecorderShared>,
}

impl RecorderControl {
    pub fn new() -> Self {
        Self { shared: Arc::new(RecorderShared::default()) }
    }

    /// Start recording to `path` (16-bit PCM WAV). Control thread.
    pub fn start(&self, path: &str, sample_rate: u32, channels: usize) -> Result<String, String> {
        if self.shared.recording.load(Ordering::Relaxed) {
            return Err("already recording".into());
        }
        let ring = Arc::new(SpscRing::new(channels));
        *self.shared.ring.lock().unwrap() = Some(Arc::clone(&ring));
        self.shared.frames_written.store(0, Ordering::Relaxed);
        self.shared.stop_requested.store(false, Ordering::Relaxed);
        *self.shared.error.lock().unwrap() = None;
        *self.shared.current_path.lock().unwrap() = Some(path.to_string());

        let path_owned = path.to_string();
        let shared = Arc::clone(&self.shared);
        let handle = std::thread::spawn(move || run_writer(path_owned, sample_rate, channels, ring, shared));
        *self.shared.writer.lock().unwrap() = Some(handle);
        self.shared.recording.store(true, Ordering::Relaxed);
        Ok(path.to_string())
    }

    /// Audio-thread side: push one block if recording.
    pub fn push(&self, interleaved: &[f32], n_frames: usize) {
        if !self.shared.recording.load(Ordering::Relaxed) {
            return;
        }
        // Audio thread: try_lock only; if contended (start/stop in
        // progress), drop this block rather than block.
        if let Ok(guard) = self.shared.ring.try_lock() {
            if let Some(ring) = guard.as_ref() {
                ring.push_block(interleaved, n_frames);
            }
        }
    }

    pub fn is_recording(&self) -> bool {
        self.shared.recording.load(Ordering::Relaxed)
    }

    pub fn frames_written(&self) -> u64 {
        self.shared.frames_written.load(Ordering::Relaxed)
    }

    /// Stop recording; returns (path, frames, dropped_blocks).
    pub fn stop(&self) -> Result<RecorderStats, String> {
        if !self.shared.recording.swap(false, Ordering::Relaxed) {
            return Err("not recording".into());
        }
        self.shared.stop_requested.store(true, Ordering::Relaxed);
        let handle = self.shared.writer.lock().unwrap().take();
        match handle {
            Some(h) => h.join().map_err(|_| "writer thread panicked".to_string()),
            None => Err("no writer thread".into()),
        }
    }
}

fn run_writer(
    path: String,
    sample_rate: u32,
    channels: usize,
    ring: Arc<SpscRing>,
    shared: Arc<RecorderShared>,
) -> RecorderStats {
    let mut file = match File::create(&path) {
        Ok(f) => f,
        Err(e) => {
            *shared.error.lock().unwrap() = Some(format!("create {path}: {e}"));
            return RecorderStats { path, frames: 0, dropped_blocks: 0 };
        }
    };
    // Placeholder header (44 bytes), patched at close.
    let _ = file.write_all(&[0u8; 44]);
    let mut buf = vec![0.0f32; 8192 * channels];
    let mut pcm: Vec<u8> = Vec::with_capacity(8192 * channels * 2);
    let mut frames: u64 = 0;
    loop {
        let n = ring.pop_block(&mut buf, 8192);
        if n > 0 {
            pcm.clear();
            for &s in &buf[..n * channels] {
                let v = (s.clamp(-1.0, 1.0) * 32767.0).round() as i16;
                pcm.extend_from_slice(&v.to_le_bytes());
            }
            if let Err(e) = file.write_all(&pcm) {
                *shared.error.lock().unwrap() = Some(format!("write: {e}"));
                break;
            }
            frames += n as u64;
            shared.frames_written.store(frames, Ordering::Relaxed);
        } else if shared.stop_requested.load(Ordering::Relaxed) {
            break;
        } else {
            std::thread::sleep(std::time::Duration::from_millis(2));
        }
    }
    // Drain remainder after stop request.
    loop {
        let n = ring.pop_block(&mut buf, 8192);
        if n == 0 {
            break;
        }
        pcm.clear();
        for &s in &buf[..n * channels] {
            let v = (s.clamp(-1.0, 1.0) * 32767.0).round() as i16;
            pcm.extend_from_slice(&v.to_le_bytes());
        }
        let _ = file.write_all(&pcm);
        frames += n as u64;
    }
    shared.frames_written.store(frames, Ordering::Relaxed);
    patch_wav_header(&mut file, sample_rate, channels, frames);
    RecorderStats { path, frames, dropped_blocks: ring.dropped_blocks() }
}

fn patch_wav_header(file: &mut File, sample_rate: u32, channels: usize, frames: u64) {
    let data_len = (frames * channels as u64 * 2) as u32;
    let byte_rate = sample_rate * channels as u32 * 2;
    let block_align = (channels * 2) as u16;
    let mut h = Vec::with_capacity(44);
    h.extend_from_slice(b"RIFF");
    h.extend_from_slice(&(36 + data_len).to_le_bytes());
    h.extend_from_slice(b"WAVEfmt ");
    h.extend_from_slice(&16u32.to_le_bytes());
    h.extend_from_slice(&1u16.to_le_bytes()); // PCM
    h.extend_from_slice(&(channels as u16).to_le_bytes());
    h.extend_from_slice(&sample_rate.to_le_bytes());
    h.extend_from_slice(&byte_rate.to_le_bytes());
    h.extend_from_slice(&block_align.to_le_bytes());
    h.extend_from_slice(&16u16.to_le_bytes());
    h.extend_from_slice(b"data");
    h.extend_from_slice(&data_len.to_le_bytes());
    let _ = file.seek(SeekFrom::Start(0));
    let _ = file.write_all(&h);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ring_roundtrip() {
        let ring = SpscRing::new(2);
        let block: Vec<f32> = (0..100).map(|i| i as f32).collect();
        let n = ring.push_block(&block, 50);
        assert_eq!(n, 50);
        let mut out = vec![0.0f32; 200];
        let m = ring.pop_block(&mut out, 50);
        assert_eq!(m, 50);
        assert_eq!(&out[..100], &block[..100]);
    }

    #[test]
    fn recorder_writes_wav() {
        let ctl = RecorderControl::new();
        let path = std::env::temp_dir().join("ag-rec-test.wav");
        let path_s = path.to_str().unwrap().to_string();
        ctl.start(&path_s, 48_000, 1).unwrap();
        let block = vec![0.25f32; 4800];
        for _ in 0..10 {
            ctl.push(&block, 4800);
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
        let stats = ctl.stop().expect("stop");
        assert!(stats.frames >= 40_000, "frames={}", stats.frames);
        let meta = std::fs::metadata(&path).unwrap();
        assert!(meta.len() > 44 + 40_000 * 2, "wav size {}", meta.len());
        let _ = std::fs::remove_file(&path);
    }
}
