//! MIDI event plumbing: the Leyline event type, persistent
//! cross-thread queues between JACK/inject producers and graph
//! consumers, and running-status normalization for JACK input.
//!
//! Queues are created per address and persist across graph
//! rebuilds (like recorder controls / monitor taps): JACK port
//! handlers and the piano inject endpoint hold Arcs to them and
//! keep working when the graph is republished.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

/// One MIDI message travelling through the graph. Sized for
/// SysEx-ish payloads up to 16 bytes; piano/instrument messages
/// are 3 bytes. Copied by value through Leyline (Copy required).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MidiEvent {
    pub len: u8,
    pub data: [u8; 16],
}

impl MidiEvent {
    pub fn new(bytes: &[u8]) -> Option<Self> {
        if bytes.is_empty() || bytes.len() > 16 {
            return None;
        }
        let mut data = [0u8; 16];
        data[..bytes.len()].copy_from_slice(bytes);
        Some(Self { len: bytes.len() as u8, data })
    }

    pub fn bytes(&self) -> &[u8] {
        let n = (self.len as usize).min(16);
        &self.data[..n]
    }

    pub fn note_on(note: u8, velocity: u8) -> Self {
        Self { len: 3, data: [0x90, note, velocity.min(127).max(1), 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0] }
    }

    pub fn note_off(note: u8) -> Self {
        Self { len: 3, data: [0x80, note, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0] }
    }

    pub fn all_notes_off() -> Self {
        Self { len: 3, data: [0xB0, 123, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0] }
    }

    pub fn is_note_on(&self) -> bool {
        self.len == 3 && (self.data[0] & 0xF0) == 0x90 && self.data[2] > 0
    }

    pub fn is_note_off(&self) -> bool {
        self.len == 3
            && ((self.data[0] & 0xF0) == 0x80 || ((self.data[0] & 0xF0) == 0x90 && self.data[2] == 0))
    }
}

/// Normalize a block of raw JACK MIDI messages (already expanded
/// by the JACK layer, running status possible) into full-status
/// messages with per-message frame offsets. Real-time bytes
/// (0xF8..0xFF) pass through untouched and do not disturb the
/// running status. Data bytes (0x80..0xF7 with high bit clear)
/// reuse the running status.
pub fn normalize_jack_midi(raw: &[(u32, &[u8])]) -> Vec<(u32, MidiEvent)> {
    let mut out: Vec<(u32, MidiEvent)> = Vec::new();
    let mut running: Option<u8> = None;
    for &(frame, bytes) in raw {
        let mut i = 0usize;
        while i < bytes.len() {
            let b = bytes[i];
            if b >= 0x80 {
                if b >= 0xF8 {
                    // Realtime: standalone one-byte message.
                    if let Some(ev) = MidiEvent::new(&[b]) {
                        out.push((frame, ev));
                    }
                    i += 1;
                    continue;
                }
                if b == 0xF0 {
                    // SysEx: consume through 0xF7 (or end of this
                    // JACK event) as one message.
                    let mut end = i + 1;
                    while end < bytes.len() {
                        let done = bytes[end] == 0xF7;
                        end += 1;
                        if done {
                            break;
                        }
                    }
                    let take = (end - i).min(16);
                    if let Some(ev) = MidiEvent::new(&bytes[i..i + take]) {
                        out.push((frame, ev));
                    }
                    running = None;
                    i = end;
                    continue;
                }
                running = Some(b);
                let need = data_len_for_status(b);
                let avail = bytes.len() - i - 1;
                let take = need.min(avail);
                let mut msg = vec![b];
                msg.extend_from_slice(&bytes[i + 1..i + 1 + take]);
                if let Some(ev) = MidiEvent::new(&msg) {
                    out.push((frame, ev));
                }
                i += 1 + take;
            } else {
                // Running-status data.
                let Some(status) = running else {
                    // Orphan data bytes: skip to next status byte.
                    i += 1;
                    continue;
                };
                let need = data_len_for_status(status);
                let avail = bytes.len() - i;
                let take = need.min(avail);
                let mut msg = vec![status];
                msg.extend_from_slice(&bytes[i..i + take]);
                if let Some(ev) = MidiEvent::new(&msg) {
                    out.push((frame, ev));
                }
                i += take;
            }
        }
    }
    out
}

fn data_len_for_status(status: u8) -> usize {
    match status & 0xF0 {
        0x80 | 0x90 | 0xA0 | 0xB0 | 0xE0 => 2,
        0xC0 | 0xD0 => 1,
        0xF0 => match status {
            0xF1 | 0xF3 => 1,
            0xF2 => 2,
            _ => 0,
        },
        _ => 0,
    }
}

/// Ring of MIDI events produced off the audio thread (JACK
/// capture, piano inject) and drained by a graph node each
/// block. Bounded; overflow drops newest and counts.
pub struct MidiQueue {
    queue: Mutex<VecDeque<(u64, MidiEvent)>>,
    capacity: usize,
    dropped: std::sync::atomic::AtomicU64,
    paused: AtomicBool,
}

pub type MidiQueueMap = std::collections::HashMap<String, Arc<MidiQueue>>;

impl MidiQueue {
    pub fn new(capacity: usize) -> Self {
        Self {
            queue: Mutex::new(VecDeque::new()),
            capacity: capacity.max(64),
            dropped: std::sync::atomic::AtomicU64::new(0),
            paused: AtomicBool::new(false),
        }
    }

    /// Push one event with an absolute engine frame. Returns
    /// false when dropped (paused or full).
    pub fn push(&self, frame: u64, event: MidiEvent) -> bool {
        if self.paused.load(Ordering::Relaxed) {
            self.dropped.fetch_add(1, Ordering::Relaxed);
            return false;
        }
        let Ok(mut q) = self.queue.try_lock() else {
            self.dropped.fetch_add(1, Ordering::Relaxed);
            return false;
        };
        if q.len() >= self.capacity {
            // Drop oldest: a stuck note-on is worse than a lost
            // recent event, and note-offs (which drain first after
            // a stall) still land.
            q.pop_front();
            self.dropped.fetch_add(1, Ordering::Relaxed);
        }
        q.push_back((frame, event));
        true
    }

    pub fn set_paused(&self, paused: bool) {
        self.paused.store(paused, Ordering::Relaxed);
    }

    pub fn dropped(&self) -> u64 {
        self.dropped.load(Ordering::Relaxed)
    }

    /// Drain events with frame <= `until_frame` (inclusive),
    /// dropping stale ones older than `from_frame - slack` into
    /// frame `from_frame` so late events fire immediately rather
    /// than being lost. Returns (offset_in_block, event) pairs.
    pub fn drain_block(
        &self,
        from_frame: u64,
        frames: usize,
        out: &mut Vec<(u32, MidiEvent)>,
    ) {
        out.clear();
        let Ok(mut q) = self.queue.lock() else { return };
        let end = from_frame + frames as u64;
        while let Some(&(frame, _)) = q.front() {
            if frame >= end {
                break;
            }
            let (_, ev) = q.pop_front().unwrap();
            let offset = if frame <= from_frame {
                0
            } else {
                (frame - from_frame) as u32
            };
            out.push((offset.min(frames.saturating_sub(1) as u32), ev));
        }
    }

    /// Drain everything (used for JACK out writes with block
    /// offsets already relative). See drain_block.
    pub fn len(&self) -> usize {
        self.queue.lock().map(|q| q.len()).unwrap_or(0)
    }

    pub fn clear(&self) {
        if let Ok(mut q) = self.queue.lock() {
            q.clear();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalize_expands_running_status() {
        let raw: [(u32, &[u8]); 2] = [
            (10, &[0x90, 60, 100, 62, 100, 64, 100]),
            (20, &[0x80, 60, 0]),
        ];
        let out = normalize_jack_midi(&raw);
        let bytes: Vec<Vec<u8>> = out.iter().map(|(_, e)| e.bytes().to_vec()).collect();
        assert_eq!(
            bytes,
            vec![
                vec![0x90, 60, 100],
                vec![0x90, 62, 100],
                vec![0x90, 64, 100],
                vec![0x80, 60, 0],
            ]
        );
        assert_eq!(out[0].0, 10);
    }

    #[test]
    fn normalize_realtime_passthrough() {
        let raw: [(u32, &[u8]); 1] = [(5, &[0x90, 60, 100, 0xF8, 62, 90])];
        let out = normalize_jack_midi(&raw);
        let bytes: Vec<Vec<u8>> = out.iter().map(|(_, e)| e.bytes().to_vec()).collect();
        assert_eq!(
            bytes,
            vec![vec![0x90, 60, 100], vec![0xF8], vec![0x90, 62, 90]]
        );
    }

    #[test]
    fn queue_drains_in_block_windows() {
        let q = MidiQueue::new(1024);
        q.push(100, MidiEvent::note_on(60, 100));
        q.push(150, MidiEvent::note_on(62, 100));
        q.push(5000, MidiEvent::note_on(64, 100));
        let mut out = Vec::new();
        q.drain_block(0, 256, &mut out);
        assert_eq!(out.len(), 2);
        assert_eq!(out[0].0, 100);
        assert_eq!(out[1].0, 150);
        q.drain_block(256, 256, &mut out);
        assert!(out.is_empty());
        // Late event fires at block start instead of vanishing.
        q.drain_block(4096, 1024, &mut out);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0].0, 904);
    }

    #[test]
    fn queue_pause_drops() {
        let q = MidiQueue::new(1024);
        q.set_paused(true);
        assert!(!q.push(0, MidiEvent::note_on(60, 100)));
        assert_eq!(q.len(), 0);
        assert!(q.dropped() >= 1);
    }
}
