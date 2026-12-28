//! Realtime telemetry over a Unix domain socket.
//!
//! Wire format (all multi-byte integers little-endian):
//!   [type: u8][len: u16][payload: len bytes]
//!
//! Reserved types:
//!   1  level   { channel_id: u32, peak_db: f32, rms_db: f32 }
//!   2  meter   { effect_id: u32, port_index: u16, value: f32 }
//!   3  event   { kind: u8, id: u32, message: utf8 }
//!   128.. monitor streams (allocated per monitor subscription; payload
//!        is `seq: u32` followed by one Opus frame)
//!
//! Sending is strictly non-blocking: if the socket buffer is full the
//! message is dropped. Telemetry must never stall the audio thread or
//! accumulate stale data.

use std::io;
use std::os::unix::net::UnixStream;

pub const TYPE_LEVEL: u8 = 1;
pub const TYPE_METER: u8 = 2;
pub const TYPE_EVENT: u8 = 3;
pub const TYPE_MONITOR_BASE: u8 = 128;

pub struct TelemetrySender {
    stream: Option<UnixStream>,
}

impl TelemetrySender {
    pub fn new() -> Self {
        Self { stream: None }
    }

    /// Connect (or reconnect) to the host-owned telemetry socket.
    /// Called from the control thread; never from the audio thread.
    pub fn connect(&mut self, path: &str) -> io::Result<()> {
        let stream = UnixStream::connect(path)?;
        stream.set_nonblocking(true)?;
        self.stream = Some(stream);
        Ok(())
    }

    pub fn connected(&self) -> bool {
        self.stream.is_some()
    }

    /// Send one TLV frame. Drops silently on WouldBlock.
    /// Safe to call from the audio thread: no allocation beyond the
    /// fixed stack header + caller-provided payload slice.
    pub fn send(&mut self, ty: u8, payload: &[u8]) {
        let Some(stream) = self.stream.as_mut() else {
            return;
        };
        let mut header = [0u8; 3];
        header[0] = ty;
        header[1..3].copy_from_slice(&(payload.len() as u16).to_le_bytes());
        use std::io::Write;
        // Single write of header+payload would need a buffer copy; two
        // writes are fine for a stream socket and avoid allocation.
        if stream.write_all(&header).is_err() || stream.write_all(payload).is_err() {
            // Broken pipe etc.: drop the connection; control thread
            // reconnects. Never block or retry here.
            self.stream = None;
        }
    }

    pub fn send_level(&mut self, channel_id: u32, peak_db: f32, rms_db: f32) {
        let mut payload = [0u8; 12];
        payload[0..4].copy_from_slice(&channel_id.to_le_bytes());
        payload[4..8].copy_from_slice(&peak_db.to_le_bytes());
        payload[8..12].copy_from_slice(&rms_db.to_le_bytes());
        self.send(TYPE_LEVEL, &payload);
    }
}

impl Default for TelemetrySender {
    fn default() -> Self {
        Self::new()
    }
}

/// Parse one TLV frame from a byte slice. Returns (type, payload,
/// consumed) or None if the slice does not hold a full frame.
pub fn parse_frame(buf: &[u8]) -> Option<(u8, &[u8], usize)> {
    if buf.len() < 3 {
        return None;
    }
    let ty = buf[0];
    let len = u16::from_le_bytes([buf[1], buf[2]]) as usize;
    if buf.len() < 3 + len {
        return None;
    }
    Some((ty, &buf[3..3 + len], 3 + len))
}
