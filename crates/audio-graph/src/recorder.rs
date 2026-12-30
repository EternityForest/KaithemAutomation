//! Recorder runtime: lock-free SPSC ring from the audio thread to a
//! writer thread that streams audio to disk.
//!
//! Formats:
//! - `wav_bwf`: native 16-bit PCM writer with a Broadcast WAV (BEXT)
//!   chunk carrying origination date/time and a samples-since-midnight
//!   TimeReference, always written from the recording start instant.
//! - `opus_mp4` / `ogg_opus` / `mp3`: the writer pipes s16le PCM into
//!   an `ffmpeg` subprocess (libopus / libmp3lame) which encodes and
//!   muxes; start/descriptor metadata carries the segment start time.
//!   MP4 gets `creation_time` + comment metadata and, after the ffmpeg
//!   sink finalizes the segment, a literal `tmcd` timecode track added
//!   by box post-processing (see the injection section below — movenc
//!   cannot create one for audio-only Opus, and rejects externally
//!   added tmcd streams in MP4 mode); Ogg gets DATE/comment Vorbis
//!   comments; MP3 gets a timecode tag.
//!
//! Split files: the writer counts frames per segment and rotates the
//! sink at the exact frame boundary (the remainder of the boundary
//! block is held writer-side and fed to the next segment). While the
//! encoder restarts, the audio thread keeps filling the ring, so no
//! audio is lost unless the ring stays full for seconds (counted as
//! dropped blocks and reported in status).
//!
//! Drop policy: if the ring fills (writer starved), newest audio is
//! dropped and counted — recording glitches rather than stalling
//! audio. Start/stop are control-thread actions on shared atomics.
//!
//! All wall-clock metadata is UTC (deterministic without a timezone
//! database in the engine); segment start instants are derived as
//! recording start + frames written / sample rate.

use std::fs::File;
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::process::{Child, ChildStdin, Command, Stdio};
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

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RecorderFormat {
    OpusMp4,
    OggOpus,
    Mp3,
    WavBwf,
}

impl RecorderFormat {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s {
            "opus_mp4" => Ok(Self::OpusMp4),
            "ogg_opus" => Ok(Self::OggOpus),
            "mp3" => Ok(Self::Mp3),
            "wav_bwf" => Ok(Self::WavBwf),
            other => Err(format!("unknown recorder format {other:?}")),
        }
    }

    pub fn extension(&self) -> &'static str {
        match self {
            Self::OpusMp4 => "mp4",
            Self::OggOpus => "opus",
            Self::Mp3 => "mp3",
            Self::WavBwf => "wav",
        }
    }
}

#[derive(Debug, Clone)]
pub struct RecorderConfig {
    pub name: String,
    pub sample_rate: u32,
    pub channels: usize,
    pub format: RecorderFormat,
    pub bitrate_kbps: u32,
    pub vbr: bool,
    /// Rotate after this many frames per segment (None = never).
    pub split_frames: Option<u64>,
    /// Recording start instant, epoch milliseconds UTC.
    pub start_epoch_ms: i64,
}

#[derive(Debug, Clone)]
pub struct SegmentInfo {
    pub path: String,
    pub frames: u64,
    pub start_epoch_ms: i64,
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
    pub segments: Mutex<Vec<SegmentInfo>>,
    pub config: Mutex<Option<RecorderConfig>>,
    /// Start instant of the current/last recording (epoch ms, 0 = none).
    pub started_epoch_ms: AtomicU64,
}

#[derive(Debug, Clone)]
pub struct RecorderStats {
    pub path: String,
    pub frames: u64,
    pub dropped_blocks: u64,
    pub segments: Vec<SegmentInfo>,
}

#[derive(Debug, Clone)]
pub struct RecorderStatus {
    pub recording: bool,
    pub frames_written: u64,
    pub dropped_blocks: u64,
    pub current_path: Option<String>,
    pub segments: Vec<SegmentInfo>,
    pub error: Option<String>,
    pub started_epoch_ms: i64,
    pub sample_rate: u32,
    pub channels: usize,
}

pub struct RecorderControl {
    pub shared: Arc<RecorderShared>,
}

impl RecorderControl {
    pub fn new() -> Self {
        Self { shared: Arc::new(RecorderShared::default()) }
    }

    /// Start recording a segment series whose first file is `path`.
    /// Segment rotations insert `-NNN` before the extension.
    pub fn start(
        &self,
        path: &str,
        config: &RecorderConfig,
    ) -> Result<String, String> {
        if self.shared.recording.load(Ordering::Relaxed) {
            return Err("already recording".into());
        }
        let ring = Arc::new(SpscRing::new(config.channels));
        *self.shared.ring.lock().unwrap() = Some(Arc::clone(&ring));
        self.shared.frames_written.store(0, Ordering::Relaxed);
        self.shared.stop_requested.store(false, Ordering::Relaxed);
        *self.shared.error.lock().unwrap() = None;
        *self.shared.current_path.lock().unwrap() = Some(path.to_string());
        *self.shared.segments.lock().unwrap() = Vec::new();
        *self.shared.config.lock().unwrap() = Some(config.clone());
        self.shared
            .started_epoch_ms
            .store(config.start_epoch_ms.max(0) as u64, Ordering::Relaxed);

        let path_owned = path.to_string();
        let config_owned = config.clone();
        let shared = Arc::clone(&self.shared);
        let handle = std::thread::spawn(move || {
            run_writer(path_owned, config_owned, ring, shared)
        });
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

    pub fn status(&self) -> RecorderStatus {
        let (sample_rate, channels) = self
            .shared
            .config
            .lock()
            .unwrap()
            .as_ref()
            .map(|c| (c.sample_rate, c.channels))
            .unwrap_or((48_000, 2));
        RecorderStatus {
            recording: self.is_recording(),
            frames_written: self.frames_written(),
            dropped_blocks: self
                .shared
                .ring
                .lock()
                .unwrap()
                .as_ref()
                .map(|r| r.dropped_blocks())
                .unwrap_or(0),
            current_path: self.shared.current_path.lock().unwrap().clone(),
            segments: self.shared.segments.lock().unwrap().clone(),
            error: self.shared.error.lock().unwrap().clone(),
            started_epoch_ms: self.shared.started_epoch_ms.load(Ordering::Relaxed) as i64,
            sample_rate,
            channels,
        }
    }

    /// Stop recording; returns final stats (joins the writer thread).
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

fn segment_path(base: &str, index: usize) -> String {
    if index == 0 {
        return base.to_string();
    }
    match base.rsplit_once('.') {
        Some((stem, ext)) if !ext.is_empty() && !ext.contains('/') => {
            format!("{stem}-{index:03}.{ext}")
        }
        _ => format!("{base}-{index:03}"),
    }
}

enum Sink {
    Wav(WavSink),
    Ffmpeg(FfmpegSink),
}

impl Sink {
    fn write_pcm(&mut self, bytes: &[u8]) -> Result<(), String> {
        match self {
            Sink::Wav(s) => s.write_pcm(bytes),
            Sink::Ffmpeg(s) => s.write_pcm(bytes),
        }
    }

    fn finish(self, shared: &RecorderShared) -> Result<(), String> {
        match self {
            Sink::Wav(s) => s.finish(),
            Sink::Ffmpeg(s) => s.finish(shared),
        }
    }
}

struct WavSink {
    file: File,
    config: RecorderConfig,
    start_epoch_ms: i64,
    frames: u64,
}

const BEXT_FIXED_LEN: usize = 570;

fn bext_chunk(config: &RecorderConfig, start_epoch_ms: i64) -> Vec<u8> {
    let (date, time) = fmt_date_time(start_epoch_ms);
    let coding_history = "A=Kaithem audio-graph recorder\n";
    let mut buf = Vec::with_capacity(BEXT_FIXED_LEN + coding_history.len());
    let put_padded = |bytes: &[u8], width: usize, buf: &mut Vec<u8>| {
        let take = bytes.len().min(width);
        buf.extend_from_slice(&bytes[..take]);
        buf.extend(std::iter::repeat(0u8).take(width - take));
    };
    put_padded(
        format!("Kaithem recorder {}", config.name).as_bytes(),
        256,
        &mut buf,
    );
    put_padded(b"KaithemAutomation", 32, &mut buf);
    put_padded(date.as_bytes(), 10, &mut buf);
    put_padded(time.as_bytes(), 8, &mut buf);
    let tref = samples_since_midnight(start_epoch_ms, config.sample_rate);
    buf.extend_from_slice(&tref.to_le_bytes());
    buf.extend_from_slice(&1u16.to_le_bytes()); // BEXT version 1
    buf.extend(std::iter::repeat(0u8).take(64)); // UMID (unused)
    buf.extend(std::iter::repeat(0u8).take(2 * 5)); // loudness fields (unused)
    buf.extend(std::iter::repeat(0u8).take(180)); // reserved
    buf.extend_from_slice(coding_history.as_bytes());
    buf
}

fn wav_header(config: &RecorderConfig, start_epoch_ms: i64, data_bytes: u64) -> Vec<u8> {
    let bext = bext_chunk(config, start_epoch_ms);
    let channels = config.channels as u16;
    let sample_rate = config.sample_rate;
    let byte_rate = sample_rate * channels as u32 * 2;
    let block_align = channels * 2;
    let mut h = Vec::new();
    // RIFF size patched once frames are known; placeholder filled by
    // the final build (the riff size depends only on total length).
    h.extend_from_slice(b"RIFF");
    h.extend_from_slice(&0u32.to_le_bytes());
    h.extend_from_slice(b"WAVE");
    h.extend_from_slice(b"fmt ");
    h.extend_from_slice(&16u32.to_le_bytes());
    h.extend_from_slice(&1u16.to_le_bytes()); // PCM
    h.extend_from_slice(&channels.to_le_bytes());
    h.extend_from_slice(&sample_rate.to_le_bytes());
    h.extend_from_slice(&byte_rate.to_le_bytes());
    h.extend_from_slice(&block_align.to_le_bytes());
    h.extend_from_slice(&16u16.to_le_bytes()); // bits per sample
    h.extend_from_slice(b"bext");
    h.extend_from_slice(&(bext.len() as u32).to_le_bytes());
    h.extend_from_slice(&bext);
    // RIFF chunks are even-aligned: an odd-sized chunk is followed by
    // one pad byte (not counted in the chunk size). Without it,
    // strict parsers (ffprobe) read the `data` header misaligned.
    if bext.len() % 2 == 1 {
        h.push(0);
    }
    h.extend_from_slice(b"data");
    h.extend_from_slice(&(data_bytes as u32).to_le_bytes());
    // Final RIFF size = file size - 8.
    let riff_size = (h.len() as u64 + data_bytes - 8) as u32;
    h[4..8].copy_from_slice(&riff_size.to_le_bytes());
    h
}

impl WavSink {
    fn create(path: &str, config: &RecorderConfig, start_epoch_ms: i64) -> Result<Self, String> {
        let mut file = File::create(path).map_err(|e| format!("create {path}: {e}"))?;
        let placeholder = wav_header(config, start_epoch_ms, 0);
        file.write_all(&placeholder)
            .map_err(|e| format!("write {path}: {e}"))?;
        Ok(Self { file, config: config.clone(), start_epoch_ms, frames: 0 })
    }

    fn write_pcm(&mut self, bytes: &[u8]) -> Result<(), String> {
        self.file.write_all(bytes).map_err(|e| format!("write: {e}"))?;
        self.frames += (bytes.len() / 2 / self.config.channels.max(1)) as u64;
        Ok(())
    }

    fn finish(mut self) -> Result<(), String> {
        let data_bytes = self.frames * self.config.channels as u64 * 2;
        let header = wav_header(&self.config, self.start_epoch_ms, data_bytes);
        self.file
            .seek(SeekFrom::Start(0))
            .map_err(|e| format!("seek: {e}"))?;
        self.file.write_all(&header).map_err(|e| format!("write header: {e}"))?;
        self.file.flush().map_err(|e| format!("flush: {e}"))
    }
}

struct FfmpegSink {
    child: Child,
    stdin: Option<ChildStdin>,
    stderr_tail: Arc<Mutex<String>>,
    stderr_thread: Option<std::thread::JoinHandle<()>>,
    path: String,
}

fn mp3_vbr_quality(bitrate_kbps: u32) -> u32 {
    match bitrate_kbps {
        0..=64 => 6,
        65..=96 => 5,
        97..=128 => 4,
        129..=160 => 3,
        161..=192 => 2,
        193..=256 => 1,
        _ => 0,
    }
}

impl FfmpegSink {
    fn spawn(path: &str, config: &RecorderConfig, seg_start_epoch_ms: i64) -> Result<Self, String> {
        let iso = fmt_iso8601_ms(seg_start_epoch_ms);
        let (date, time) = fmt_date_time(seg_start_epoch_ms);
        let title = format!("Kaithem recorder {}", config.name);
        let mut cmd = Command::new("ffmpeg");
        cmd.args([
            "-y",
            "-v",
            "error",
            "-hide_banner",
            "-f",
            "s16le",
            "-ar",
            &config.sample_rate.to_string(),
            "-ac",
            &config.channels.to_string(),
            "-i",
            "pipe:0",
        ]);
        match config.format {
            RecorderFormat::OpusMp4 => {
                cmd.args([
                    "-metadata",
                    &format!("creation_time={iso}"),
                    "-metadata",
                    &format!("title={title}"),
                    "-metadata",
                    &format!("comment=recorded {iso}"),
                    "-c:a",
                    "libopus",
                    "-b:a",
                    &format!("{}k", config.bitrate_kbps),
                    "-vbr",
                    if config.vbr { "on" } else { "off" },
                    "-application",
                    "audio",
                    "-f",
                    "mp4",
                ]);
            }
            RecorderFormat::OggOpus => {
                cmd.args([
                    "-metadata",
                    &format!("DATE={date} {time}"),
                    "-metadata",
                    &format!("title={title}"),
                    "-metadata",
                    &format!("comment=recorded {iso}"),
                    "-c:a",
                    "libopus",
                    "-b:a",
                    &format!("{}k", config.bitrate_kbps),
                    "-vbr",
                    if config.vbr { "on" } else { "off" },
                    "-application",
                    "audio",
                    "-f",
                    "ogg",
                ]);
            }
            RecorderFormat::Mp3 => {
                cmd.arg("-metadata").arg(format!("title={title}"));
                cmd.arg("-metadata").arg(format!("comment=recorded {iso}"));
                cmd.arg("-metadata")
                    .arg(format!("timecode={}", fmt_timecode(seg_start_epoch_ms)));
                cmd.args(["-c:a", "libmp3lame"]);
                if config.vbr {
                    cmd.args(["-q:a", &mp3_vbr_quality(config.bitrate_kbps).to_string()]);
                } else {
                    cmd.args(["-b:a", &format!("{}k", config.bitrate_kbps)]);
                }
                cmd.args(["-f", "mp3"]);
            }
            RecorderFormat::WavBwf => {
                return Err("wav_bwf uses the native writer, not ffmpeg".into())
            }
        }
        cmd.arg(path);
        cmd.stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::piped());
        let mut child = cmd.spawn().map_err(|e| {
            format!(
                "failed to start ffmpeg (required for compressed recording formats): {e}"
            )
        })?;
        let stderr_tail = Arc::new(Mutex::new(String::new()));
        let stderr_thread = child.stderr.take().map(|stderr| {
            let tail = Arc::clone(&stderr_tail);
            std::thread::spawn(move || {
                let reader = BufReader::new(stderr);
                let mut kept = String::new();
                for line in reader.lines().map_while(Result::ok) {
                    kept.push_str(&line);
                    kept.push('\n');
                    if kept.len() > 4000 {
                        kept.drain(..kept.len() - 4000);
                    }
                    *tail.lock().unwrap() = kept.clone();
                }
            })
        });
        let stdin = child.stdin.take();
        Ok(Self { child, stdin, stderr_tail, stderr_thread, path: path.to_string() })
    }

    fn write_pcm(&mut self, bytes: &[u8]) -> Result<(), String> {
        match self.stdin.as_mut() {
            Some(stdin) => stdin
                .write_all(bytes)
                .map_err(|e| format!("ffmpeg stdin write ({}): {e}", self.path)),
            None => Err("ffmpeg stdin already closed".into()),
        }
    }

    fn finish(mut self, shared: &RecorderShared) -> Result<(), String> {
        drop(self.stdin.take());
        let status = self.child.wait().map_err(|e| format!("ffmpeg wait: {e}"))?;
        if let Some(thread) = self.stderr_thread.take() {
            let _ = thread.join();
        }
        if status.success() {
            Ok(())
        } else {
            let tail = self.stderr_tail.lock().unwrap().trim().to_string();
            let msg = if tail.is_empty() {
                format!("ffmpeg exited with {status} writing {}", self.path)
            } else {
                format!("ffmpeg exited with {status} writing {}: {tail}", self.path)
            };
            {
                let mut slot = shared.error.lock().unwrap();
                if slot.is_none() {
                    *slot = Some(msg.clone());
                }
            }
            Err(msg)
        }
    }
}

fn open_segment(
    path: &str,
    config: &RecorderConfig,
    seg_start_epoch_ms: i64,
) -> Result<Sink, String> {
    match config.format {
        RecorderFormat::WavBwf => Ok(Sink::Wav(WavSink::create(path, config, seg_start_epoch_ms)?)),
        _ => Ok(Sink::Ffmpeg(FfmpegSink::spawn(path, config, seg_start_epoch_ms)?)),
    }
}

// -- MP4 `tmcd` timecode track injection (post-process) -------------------
//
// libavformat's movenc only creates a tmcd timecode track from a video
// stream's timecode metadata, and (verified against FFmpeg 6.1, 8.0 and
// master sources) rejects an externally added tmcd data stream in MP4
// mode: mov_find_codec_tag -> validate_codec_tag finds no (tmcd,
// codec_id) pair in MP4's tag table, and there is no AV_CODEC_ID_TIMECODE.
// rsmpeg wraps the same libavformat, so it hits the same wall; the
// recipe works only for .mov with non-Opus codecs. The viable route is
// box surgery after ffmpeg finalizes a segment: append the single
// 4-byte tmcd sample at the end of `mdat` and insert a constructed
// `tmcd` trak into `moov`, mirroring the exact box layout movenc itself
// produces for video-derived tmcd tracks. ffprobe then demuxes it as a
// data stream carrying a timecode tag. Injection is fail-safe: on any
// error the segment file is kept as-is (with creation_time metadata)
// and the error is reported via recorder status.

/// Fixed timecode rate for MP4 segments (non-drop): 30 fps, the same
/// convention as the MP3 timecode tag above.
pub const TMCD_FPS: u32 = 30;
/// Track timescale: 30 doubled 9x to >= 10000, matching movenc's
/// video-track timescale derivation, so frame_duration divides evenly.
pub const TMCD_TIMESCALE: u32 = 15_360;
const TMCD_FRAME_DURATION: u32 = TMCD_TIMESCALE / TMCD_FPS; // 512

/// Absolute timecode frame number (frames since 00:00:00:00), UTC.
fn timecode_frame_number(epoch_ms: i64) -> u32 {
    let (_days, ms) = days_and_ms(epoch_ms);
    let secs = ms / 1000;
    let ff = (ms % 1000) as u32 * TMCD_FPS / 1000;
    let total = (secs as u32) * TMCD_FPS + ff;
    total % (24 * 3600 * TMCD_FPS)
}

fn clamp_u32(x: u64) -> u32 {
    u32::try_from(x).unwrap_or(u32::MAX)
}

fn mp4_box(typ: &[u8; 4], payload: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(payload.len() + 8);
    out.extend_from_slice(&((payload.len() + 8) as u32).to_be_bytes());
    out.extend_from_slice(typ);
    out.extend_from_slice(payload);
    out
}

/// Full-box payload: version byte + 24-bit flags + body.
fn full_payload(version: u8, flags: u32, body: &[u8]) -> Vec<u8> {
    let mut p = Vec::with_capacity(body.len() + 4);
    p.push(version);
    p.extend_from_slice(&flags.to_be_bytes()[1..]);
    p.extend_from_slice(body);
    p
}

/// Build a complete `trak` for a tmcd track with one sample spanning
/// the whole segment, mirroring movenc's own tmcd track layout.
fn build_tmcd_trak(
    track_id: u32,
    movie_duration: u64,
    start_epoch_ms: i64,
    tmcd_duration: u64,
    sample_offset: u64,
) -> Vec<u8> {
    let since1904 = clamp_u32(
        (start_epoch_ms.max(0) / 1000) as u64 + 2_082_844_800,
    );
    // tkhd (v0; flags=2 "in movie" only, as movenc writes for tmcd)
    let mut tk = Vec::new();
    tk.extend_from_slice(&since1904.to_be_bytes());
    tk.extend_from_slice(&since1904.to_be_bytes());
    tk.extend_from_slice(&track_id.to_be_bytes());
    tk.extend_from_slice(&0u32.to_be_bytes());
    tk.extend_from_slice(&clamp_u32(movie_duration).to_be_bytes());
    tk.extend_from_slice(&[0u8; 8]);
    for _ in 0..4 {
        tk.extend_from_slice(&0i16.to_be_bytes());
    }
    for v in [0x0001_0000u32, 0, 0, 0, 0x0001_0000, 0, 0, 0, 0x4000_0000] {
        tk.extend_from_slice(&v.to_be_bytes());
    }
    tk.extend_from_slice(&0u32.to_be_bytes());
    tk.extend_from_slice(&0u32.to_be_bytes());
    let tkhd = mp4_box(b"tkhd", &full_payload(0, 2, &tk));
    // edts/elst (v0)
    let mut el = Vec::new();
    el.extend_from_slice(&1u32.to_be_bytes());
    el.extend_from_slice(&clamp_u32(movie_duration).to_be_bytes());
    el.extend_from_slice(&0i32.to_be_bytes());
    el.extend_from_slice(&1i16.to_be_bytes());
    el.extend_from_slice(&0i16.to_be_bytes());
    let edts = mp4_box(b"edts", &mp4_box(b"elst", &full_payload(0, 0, &el)));
    // mdhd (v0; language 0 as movenc writes for tmcd tracks)
    let mut md = Vec::new();
    md.extend_from_slice(&since1904.to_be_bytes());
    md.extend_from_slice(&since1904.to_be_bytes());
    md.extend_from_slice(&TMCD_TIMESCALE.to_be_bytes());
    md.extend_from_slice(&clamp_u32(tmcd_duration).to_be_bytes());
    md.extend_from_slice(&0u16.to_be_bytes());
    md.extend_from_slice(&0u16.to_be_bytes());
    let mdhd = mp4_box(b"mdhd", &full_payload(0, 0, &md));
    // hdlr
    let mut hd = Vec::new();
    hd.extend_from_slice(&0u32.to_be_bytes());
    hd.extend_from_slice(b"tmcd");
    hd.extend_from_slice(&[0u8; 12]);
    hd.extend_from_slice(b"TimeCodeHandler\0");
    let hdlr = mp4_box(b"hdlr", &full_payload(0, 0, &hd));
    // stsd: single tmcd sample entry
    let mut entry = Vec::new();
    entry.extend_from_slice(&[0u8; 6]);
    entry.extend_from_slice(&1u16.to_be_bytes());
    entry.extend_from_slice(&0u32.to_be_bytes()); // reserved flags
    entry.extend_from_slice(&0u32.to_be_bytes()); // timecode flags (non-drop)
    entry.extend_from_slice(&TMCD_TIMESCALE.to_be_bytes());
    entry.extend_from_slice(&TMCD_FRAME_DURATION.to_be_bytes());
    entry.push(30); // number of frames (fps)
    entry.push(0); // reserved
    entry.extend_from_slice(&0u16.to_be_bytes()); // zero-size source reference (MP4)
    let mut stsd_body = Vec::new();
    stsd_body.extend_from_slice(&1u32.to_be_bytes());
    stsd_body.extend_from_slice(&mp4_box(b"tmcd", &entry));
    let stsd = mp4_box(b"stsd", &full_payload(0, 0, &stsd_body));
    // stts: one sample spanning the whole segment
    let mut tt = Vec::new();
    tt.extend_from_slice(&1u32.to_be_bytes());
    tt.extend_from_slice(&1u32.to_be_bytes());
    tt.extend_from_slice(&clamp_u32(tmcd_duration).to_be_bytes());
    let stts = mp4_box(b"stts", &full_payload(0, 0, &tt));
    // stsc
    let mut sc = Vec::new();
    sc.extend_from_slice(&1u32.to_be_bytes()); // entry_count
    for _ in 0..3 {
        sc.extend_from_slice(&1u32.to_be_bytes());
    }
    let stsc = mp4_box(b"stsc", &full_payload(0, 0, &sc));
    // stsz: constant sample size 4, count 1, no table
    let mut sz = Vec::new();
    sz.extend_from_slice(&4u32.to_be_bytes());
    sz.extend_from_slice(&1u32.to_be_bytes());
    let stsz = mp4_box(b"stsz", &full_payload(0, 0, &sz));
    // stco / co64
    let chunk = if sample_offset <= u32::MAX as u64 {
        let mut c = Vec::new();
        c.extend_from_slice(&1u32.to_be_bytes());
        c.extend_from_slice(&(sample_offset as u32).to_be_bytes());
        mp4_box(b"stco", &full_payload(0, 0, &c))
    } else {
        let mut c = Vec::new();
        c.extend_from_slice(&1u32.to_be_bytes());
        c.extend_from_slice(&sample_offset.to_be_bytes());
        mp4_box(b"co64", &full_payload(0, 0, &c))
    };
    let mut stbl_body = stsd;
    stbl_body.extend(stts);
    stbl_body.extend(stsc);
    stbl_body.extend(stsz);
    stbl_body.extend(chunk);
    let stbl = mp4_box(b"stbl", &stbl_body);
    // dinf/dref with a self-contained url
    let url = mp4_box(b"url ", &full_payload(0, 1, &[]));
    let mut dref_body = Vec::new();
    dref_body.extend_from_slice(&1u32.to_be_bytes());
    dref_body.extend_from_slice(&url);
    let dinf = mp4_box(b"dinf", &mp4_box(b"dref", &full_payload(0, 0, &dref_body)));
    let mut minf_body = mp4_box(b"nmhd", &full_payload(0, 0, &[]));
    minf_body.extend(dinf);
    minf_body.extend(stbl);
    let minf = mp4_box(b"minf", &minf_body);
    let mut mdia_body = mdhd;
    mdia_body.extend(hdlr);
    mdia_body.extend(minf);
    let mdia = mp4_box(b"mdia", &mdia_body);
    let mut trak_body = tkhd;
    trak_body.extend(edts);
    trak_body.extend(mdia);
    mp4_box(b"trak", &trak_body)
}

#[derive(Debug, Clone, Copy)]
struct Mp4Box {
    typ: [u8; 4],
    off: u64,
    size: u64,
    hdr: u64,
}

fn read_boxes(f: &mut File, start: u64, end: u64) -> Result<Vec<Mp4Box>, String> {
    let mut boxes = Vec::new();
    let mut off = start;
    while off + 8 <= end {
        f.seek(SeekFrom::Start(off))
            .map_err(|e| format!("seek to {off}: {e}"))?;
        let mut head = [0u8; 8];
        f.read_exact(&mut head)
            .map_err(|e| format!("read box header at {off}: {e}"))?;
        let size32 = u32::from_be_bytes(head[0..4].try_into().unwrap()) as u64;
        let typ: [u8; 4] = head[4..8].try_into().unwrap();
        let (size, hdr) = match size32 {
            1 => {
                let mut ext = [0u8; 8];
                f.read_exact(&mut ext)
                    .map_err(|e| format!("read box header at {off}: {e}"))?;
                (u64::from_be_bytes(ext), 16u64)
            }
            0 => (end - off, 8u64),
            s => (s, 8u64),
        };
        if size < hdr || off + size > end {
            return Err(format!(
                "invalid box {} at {off} size {size}",
                String::from_utf8_lossy(&typ)
            ));
        }
        boxes.push(Mp4Box { typ, off, size, hdr });
        off += size;
    }
    Ok(boxes)
}

fn find_box<'a>(boxes: &'a [Mp4Box], typ: &[u8; 4]) -> Option<&'a Mp4Box> {
    boxes.iter().find(|b| &b.typ == typ)
}

fn read_at(f: &mut File, off: u64, buf: &mut [u8]) -> Result<(), String> {
    f.seek(SeekFrom::Start(off))
        .map_err(|e| format!("seek to {off}: {e}"))?;
    f.read_exact(buf)
        .map_err(|e| format!("read at {off}: {e}"))
}

fn moov_movie_timescale(f: &mut File, moov: &Mp4Box) -> Result<u32, String> {
    let children = read_boxes(f, moov.off + moov.hdr, moov.off + moov.size)?;
    let mvhd = find_box(&children, b"mvhd")
        .ok_or_else(|| "no mvhd box in moov".to_string())?;
    let mut ver = [0u8; 1];
    read_at(f, mvhd.off + mvhd.hdr, &mut ver)?;
    let ts_off = mvhd.off + mvhd.hdr + if ver[0] == 1 { 20 } else { 12 };
    let mut b = [0u8; 4];
    read_at(f, ts_off, &mut b)?;
    Ok(u32::from_be_bytes(b))
}

/// Returns (max existing track id, whether a tmcd track already exists).
fn scan_traks(f: &mut File, moov: &Mp4Box) -> Result<(u32, bool), String> {
    let children = read_boxes(f, moov.off + moov.hdr, moov.off + moov.size)?;
    let mut max_id: u32 = 0;
    let mut has_tmcd = false;
    for trak in children.iter().filter(|b| &b.typ == b"trak") {
        let tc = read_boxes(f, trak.off + trak.hdr, trak.off + trak.size)?;
        if let Some(tkhd) = find_box(&tc, b"tkhd") {
            let mut ver = [0u8; 1];
            read_at(f, tkhd.off + tkhd.hdr, &mut ver)?;
            let id_off = tkhd.off + tkhd.hdr + if ver[0] == 1 { 20 } else { 12 };
            let mut b = [0u8; 4];
            read_at(f, id_off, &mut b)?;
            max_id = max_id.max(u32::from_be_bytes(b));
        }
        if let Some(mdia) = find_box(&tc, b"mdia") {
            let mc = read_boxes(f, mdia.off + mdia.hdr, mdia.off + mdia.size)?;
            if let Some(hdlr) = find_box(&mc, b"hdlr") {
                let mut hb = [0u8; 4];
                read_at(f, hdlr.off + hdlr.hdr + 8, &mut hb)?;
                if &hb == b"tmcd" {
                    has_tmcd = true;
                }
            }
        }
    }
    Ok((max_id, has_tmcd))
}

fn box_size_field(hdr: u64, new_size: u64) -> Result<Vec<u8>, String> {
    if hdr == 16 {
        let mut v = Vec::with_capacity(12);
        v.extend_from_slice(&1u32.to_be_bytes());
        v.extend_from_slice(&new_size.to_be_bytes());
        Ok(v)
    } else if new_size <= u32::MAX as u64 {
        Ok((new_size as u32).to_be_bytes().to_vec())
    } else {
        Err(format!("box size {new_size} exceeds 32-bit MP4 box size"))
    }
}

/// Copy [start, end) from src to dst, splicing `patch` bytes over the
/// original bytes at patch.0 if that offset falls inside the span.
fn copy_span(
    src: &mut File,
    dst: &mut File,
    start: u64,
    end: u64,
    patch: Option<(u64, Vec<u8>)>,
) -> Result<(), String> {
    src.seek(SeekFrom::Start(start))
        .map_err(|e| format!("seek to {start}: {e}"))?;
    let mut pos = start;
    let mut buf = [0u8; 65_536];
    while pos < end {
        let want = (end - pos).min(buf.len() as u64) as usize;
        src.read_exact(&mut buf[..want])
            .map_err(|e| format!("read at {pos}: {e}"))?;
        let mut patched = false;
        if let Some((poff, pbytes)) = &patch {
            if pos <= *poff && *poff + pbytes.len() as u64 <= pos + want as u64 {
                let rel = (*poff - pos) as usize;
                dst.write_all(&buf[..rel])
                    .map_err(|e| format!("write: {e}"))?;
                dst.write_all(pbytes)
                    .map_err(|e| format!("write: {e}"))?;
                dst.write_all(&buf[rel + pbytes.len()..want])
                    .map_err(|e| format!("write: {e}"))?;
                patched = true;
            }
        }
        if !patched {
            dst.write_all(&buf[..want])
                .map_err(|e| format!("write: {e}"))?;
        }
        pos += want as u64;
    }
    Ok(())
}

/// Add a tmcd timecode track to a finalized Opus MP4 segment. The
/// source file is rewritten via a same-directory temp file + rename;
/// on error the original file is left untouched.
fn inject_tmcd(
    path: &str,
    start_epoch_ms: i64,
    segment_frames: u64,
    sample_rate: u32,
) -> Result<(), String> {
    if segment_frames == 0 || sample_rate == 0 {
        return Ok(());
    }
    let total_frames =
        ((segment_frames as u128 * TMCD_FPS as u128) / sample_rate as u128) as u64;
    if total_frames == 0 {
        return Ok(());
    }
    let tmcd_duration = total_frames * TMCD_FRAME_DURATION as u64;
    let sample = timecode_frame_number(start_epoch_ms).to_be_bytes();

    let mut src = File::open(path).map_err(|e| format!("open {path}: {e}"))?;
    let file_len = src
        .metadata()
        .map_err(|e| format!("stat {path}: {e}"))?
        .len();
    let top = read_boxes(&mut src, 0, file_len)?;
    let mdat = *find_box(&top, b"mdat").ok_or_else(|| "no mdat box".to_string())?;
    let moov = *find_box(&top, b"moov").ok_or_else(|| "no moov box".to_string())?;
    let mdat_end = mdat.off + mdat.size;
    if moov.off < mdat_end {
        return Err("unsupported layout: moov before mdat".to_string());
    }
    let (max_track_id, has_tmcd) = scan_traks(&mut src, &moov)?;
    if has_tmcd {
        return Ok(());
    }
    let movie_ts = moov_movie_timescale(&mut src, &moov)?;
    if movie_ts == 0 {
        return Err("movie timescale is 0".to_string());
    }
    let movie_duration =
        ((segment_frames as u128 * movie_ts as u128) / sample_rate as u128) as u64;
    let trak = build_tmcd_trak(
        max_track_id + 1,
        movie_duration,
        start_epoch_ms,
        tmcd_duration,
        mdat_end,
    );

    let tmp_path = format!("{path}.tmcd-partial");
    let build = (|| -> Result<(), String> {
        let mut dst =
            File::create(&tmp_path).map_err(|e| format!("create {tmp_path}: {e}"))?;
        copy_span(
            &mut src,
            &mut dst,
            0,
            mdat_end,
            Some((mdat.off, box_size_field(mdat.hdr, mdat.size + 4)?)),
        )?;
        dst.write_all(&sample)
            .map_err(|e| format!("write tmcd sample: {e}"))?;
        copy_span(&mut src, &mut dst, mdat_end, moov.off, None)?;
        copy_span(
            &mut src,
            &mut dst,
            moov.off,
            moov.off + moov.size,
            Some((
                moov.off,
                box_size_field(moov.hdr, moov.size + trak.len() as u64)?,
            )),
        )?;
        dst.write_all(&trak)
            .map_err(|e| format!("write tmcd trak: {e}"))?;
        copy_span(&mut src, &mut dst, moov.off + moov.size, file_len, None)?;
        dst.sync_all().map_err(|e| format!("sync {tmp_path}: {e}"))?;
        Ok(())
    })();
    if let Err(e) = build {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(e);
    }
    drop(src);
    std::fs::rename(&tmp_path, path).map_err(|e| {
        let _ = std::fs::remove_file(&tmp_path);
        format!("rename {tmp_path} -> {path}: {e}")
    })?;
    Ok(())
}

fn maybe_inject_tmcd(
    config: &RecorderConfig,
    path: &str,
    start_epoch_ms: i64,
    segment_frames: u64,
) -> Result<(), String> {
    if config.format != RecorderFormat::OpusMp4 {
        return Ok(());
    }
    inject_tmcd(path, start_epoch_ms, segment_frames, config.sample_rate)
}

fn run_writer(
    base_path: String,
    config: RecorderConfig,
    ring: Arc<SpscRing>,
    shared: Arc<RecorderShared>,
) -> RecorderStats {
    let channels = config.channels.max(1);
    let mut segments: Vec<SegmentInfo> = Vec::new();
    let mirror = |segments: &Vec<SegmentInfo>| {
        *shared.segments.lock().unwrap() = segments.clone();
    };
    let set_error = |msg: String| {
        let mut slot = shared.error.lock().unwrap();
        if slot.is_none() {
            *slot = Some(msg);
        }
    };

    let mut sink: Option<Sink> = None;
    let mut segment_idx: usize = 0;
    let mut segment_start_epoch = config.start_epoch_ms;
    let mut segment_frames: u64 = 0;
    let mut total_frames: u64 = 0;
    segments.push(SegmentInfo {
        path: base_path.clone(),
        frames: 0,
        start_epoch_ms: segment_start_epoch,
    });
    mirror(&segments);

    let mut buf = vec![0.0f32; 8192 * channels];
    let mut pcm: Vec<u8> = Vec::with_capacity(8192 * channels * 2);
    let mut pending: Vec<f32> = Vec::new();

    'blocks: loop {
        // Take the next block: writer-held remainder first (it is
        // earlier audio than anything still in the ring).
        let block: Vec<f32> = if !pending.is_empty() {
            std::mem::take(&mut pending)
        } else {
            let n = ring.pop_block(&mut buf, 8192);
            if n == 0 {
                if shared.stop_requested.load(Ordering::Relaxed) {
                    break 'blocks;
                }
                std::thread::sleep(std::time::Duration::from_millis(2));
                continue 'blocks;
            }
            buf[..n * channels].to_vec()
        };
        let block_frames = block.len() / channels;
        let mut offset: usize = 0;
        while offset < block_frames {
            // Segment boundary reached: rotate before writing more.
            // The ring keeps buffering during the encoder restart.
            if let Some(target) = config.split_frames {
                if segment_frames >= target {
                    if let Some(old) = sink.take() {
                        let finishing_path = segments.last().unwrap().path.clone();
                        match old.finish(&shared) {
                            Ok(()) => {
                                if let Err(e) = maybe_inject_tmcd(
                                    &config,
                                    &finishing_path,
                                    segment_start_epoch,
                                    segment_frames,
                                ) {
                                    set_error(format!(
                                        "tmcd injection into {finishing_path} failed: {e}; \
                                         keeping file with creation_time metadata"
                                    ));
                                }
                            }
                            Err(e) => set_error(e),
                        }
                    }
                    segment_idx += 1;
                    segment_start_epoch = config.start_epoch_ms
                        + (total_frames * 1000 / config.sample_rate.max(1) as u64) as i64;
                    let next_path = segment_path(&base_path, segment_idx);
                    *shared.current_path.lock().unwrap() = Some(next_path.clone());
                    segments.push(SegmentInfo {
                        path: next_path,
                        frames: 0,
                        start_epoch_ms: segment_start_epoch,
                    });
                    segment_frames = 0;
                    mirror(&segments);
                }
            }
            let remain = block_frames - offset;
            let allowance = match config.split_frames {
                Some(target) => (target - segment_frames).min(remain as u64) as usize,
                None => remain,
            };
            if allowance == 0 {
                continue;
            }
            // Lazy-open: a rotation followed immediately by stop must
            // not leave an empty trailing file.
            if sink.is_none() {
                let path = segments.last().unwrap().path.clone();
                match open_segment(&path, &config, segment_start_epoch) {
                    Ok(opened) => sink = Some(opened),
                    Err(e) => {
                        set_error(e);
                        break 'blocks;
                    }
                }
            }
            pcm.clear();
            for &s in &block[offset * channels..(offset + allowance) * channels] {
                let v = (s.clamp(-1.0, 1.0) * 32767.0).round() as i16;
                pcm.extend_from_slice(&v.to_le_bytes());
            }
            if let Err(e) = sink.as_mut().unwrap().write_pcm(&pcm) {
                set_error(e);
                break 'blocks;
            }
            // Elastic remainder: frames past a split boundary in this
            // same block are held for the next segment.
            if allowance < remain {
                pending.extend_from_slice(&block[(offset + allowance) * channels..]);
            }
            segment_frames += allowance as u64;
            total_frames += allowance as u64;
            offset += allowance;
            shared.frames_written.store(total_frames, Ordering::Relaxed);
            if let Some(last) = segments.last_mut() {
                last.frames = segment_frames;
            }
            mirror(&segments);
            if allowance < remain {
                break;
            }
        }
    }

    // Discard a never-opened trailing segment (rotation at the exact
    // end of the recording) so stats only list real files.
    if sink.is_none() && segments.last().map(|s| s.frames) == Some(0) && total_frames > 0 {
        segments.pop();
        mirror(&segments);
        if let Some(last) = segments.last() {
            *shared.current_path.lock().unwrap() = Some(last.path.clone());
        }
    }
    if let Some(finishing) = sink.take() {
        let finishing_path = segments.last().unwrap().path.clone();
        match finishing.finish(&shared) {
            Ok(()) => {
                if let Err(e) = maybe_inject_tmcd(
                    &config,
                    &finishing_path,
                    segment_start_epoch,
                    segment_frames,
                ) {
                    set_error(format!(
                        "tmcd injection into {finishing_path} failed: {e}; \
                         keeping file with creation_time metadata"
                    ));
                }
            }
            Err(e) => set_error(e),
        }
    }
    shared.recording.store(false, Ordering::Relaxed);
    RecorderStats {
        path: base_path,
        frames: total_frames,
        dropped_blocks: ring.dropped_blocks(),
        segments,
    }
}

// -- UTC civil time helpers (Hinnant's algorithms, no external crates) --

fn civil_from_days(z_in: i64) -> (i64, u32, u32) {
    let z = z_in + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64; // [0, 146096]
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100); // [0, 365]
    let mp = (5 * doy + 2) / 153; // [0, 11]
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32; // [1, 31]
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32; // [1, 12]
    (if m <= 2 { y + 1 } else { y }, m, d)
}

fn days_and_ms(epoch_ms: i64) -> (i64, i64) {
    (epoch_ms.div_euclid(86_400_000), epoch_ms.rem_euclid(86_400_000))
}

pub fn fmt_iso8601_ms(epoch_ms: i64) -> String {
    let (days, ms) = days_and_ms(epoch_ms);
    let (year, month, day) = civil_from_days(days);
    let (time, frac) = ms_to_hms(ms);
    format!("{year:04}-{month:02}-{day:02}T{time}.{frac:03}Z")
}

pub fn fmt_date_time(epoch_ms: i64) -> (String, String) {
    let (days, ms) = days_and_ms(epoch_ms);
    let (year, month, day) = civil_from_days(days);
    let (time, _) = ms_to_hms(ms);
    (format!("{year:04}-{month:02}-{day:02}"), time)
}

pub fn fmt_timecode(epoch_ms: i64) -> String {
    let (_days, ms) = days_and_ms(epoch_ms);
    let (time, frac) = ms_to_hms(ms);
    format!("{}:{:02}", time, frac * 30 / 1000)
}

fn ms_to_hms(ms: i64) -> (String, i64) {
    let secs = ms / 1000;
    (format!("{:02}:{:02}:{:02}", secs / 3600, (secs / 60) % 60, secs % 60), ms % 1000)
}

fn samples_since_midnight(epoch_ms: i64, sample_rate: u32) -> u64 {
    let (_days, ms) = days_and_ms(epoch_ms);
    (ms as u64 * sample_rate as u64) / 1000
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

    fn test_config(format: RecorderFormat, split_frames: Option<u64>) -> RecorderConfig {
        RecorderConfig {
            name: "testrec".to_string(),
            sample_rate: 48_000,
            channels: 1,
            format,
            bitrate_kbps: 128,
            vbr: true,
            split_frames,
            // 2026-12-29T14:03:22.000Z
            start_epoch_ms: 1_798_553_002_000,
        }
    }

    fn push_seconds(ctl: &RecorderControl, seconds_start: usize, count: usize) {
        let frames_per_block = 4800;
        let mut pushed = 0usize;
        while pushed < count {
            let n = frames_per_block.min(count - pushed);
            let block = vec![0.25f32; n];
            ctl.push(&block, n);
            pushed += n;
            let _ = seconds_start;
            std::thread::sleep(std::time::Duration::from_millis(2));
        }
    }

    fn ffmpeg_available() -> bool {
        Command::new("ffmpeg")
            .arg("-version")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map(|s| s.success())
            .unwrap_or(false)
    }

    #[test]
    fn time_helpers() {
        assert_eq!(fmt_iso8601_ms(0), "1970-01-01T00:00:00.000Z");
        assert_eq!(fmt_iso8601_ms(1_798_553_002_123), "2026-12-29T14:03:22.123Z");
        let (date, time) = fmt_date_time(1_798_553_002_000);
        assert_eq!((date.as_str(), time.as_str()), ("2026-12-29", "14:03:22"));
        assert_eq!(fmt_timecode(1_798_553_002_500), "14:03:22:15");
        assert_eq!(timecode_frame_number(1_798_553_002_500), 1_518_075);
        // 14:03:22 UTC inside a day = 505... seconds of samples at 48k.
        let expect = (14 * 3600 + 3 * 60 + 22) * 48_000;
        assert_eq!(samples_since_midnight(1_798_553_002_000, 48_000), expect);
        assert_eq!(segment_path("/rec/a.mp4", 0), "/rec/a.mp4");
        assert_eq!(segment_path("/rec/a.mp4", 2), "/rec/a-002.mp4");
        assert_eq!(segment_path("/rec/a", 1), "/rec/a-001");
    }

    #[test]
    fn recorder_writes_bwf_with_bext() {
        let ctl = RecorderControl::new();
        let path = std::env::temp_dir().join("ag-rec-test.wav");
        let _ = std::fs::remove_file(&path);
        let path_s = path.to_str().unwrap().to_string();
        ctl.start(&path_s, &test_config(RecorderFormat::WavBwf, None))
            .unwrap();
        push_seconds(&ctl, 0, 48_000);
        let stats = ctl.stop().expect("stop");
        assert_eq!(stats.frames, 48_000, "frames={}", stats.frames);
        let data = std::fs::read(&path).unwrap();
        assert_eq!(&data[0..4], b"RIFF");
        let riff_size = u32::from_le_bytes(data[4..8].try_into().unwrap()) as usize;
        assert_eq!(riff_size + 8, data.len());
        assert!(data.windows(4).any(|w| w == b"bext"));
        assert!(data.windows(10).any(|w| w == b"2026-12-29"));
        // TimeReference at bext offset+256+32+10+8.
        let bext_at = data.windows(4).position(|w| w == b"bext").unwrap();
        let tref_at = bext_at + 8 + 256 + 32 + 10 + 8;
        let tref = u64::from_le_bytes(data[tref_at..tref_at + 8].try_into().unwrap());
        assert_eq!(tref, (14 * 3600 + 3 * 60 + 22) * 48_000);
        // Chunk walk (even-aligned) must land on `data` right after
        // bext; ffprobe rejects the file otherwise.
        let bext_len =
            u32::from_le_bytes(data[bext_at + 4..bext_at + 8].try_into().unwrap()) as usize;
        let data_at = bext_at + 8 + bext_len + (bext_len % 2);
        assert_eq!(&data[data_at..data_at + 4], b"data");
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn recorder_splits_wav_at_frame_boundary() {
        let ctl = RecorderControl::new();
        let path = std::env::temp_dir().join("ag-rec-split.wav");
        let stem = path.to_str().unwrap().trim_end_matches(".wav");
        for suffix in ["", "-001", "-002", "-003", "-004"] {
            let _ = std::fs::remove_file(format!("{stem}{suffix}.wav"));
        }
        let _ = std::fs::remove_file(&path);
        let path_s = path.to_str().unwrap().to_string();
        ctl.start(
            &path_s,
            &test_config(RecorderFormat::WavBwf, Some(10_000)),
        )
        .unwrap();
        push_seconds(&ctl, 0, 48_000);
        let stats = ctl.stop().expect("stop");
        assert_eq!(stats.frames, 48_000, "frames={}", stats.frames);
        assert_eq!(stats.segments.len(), 5, "segments: {:?}", stats.segments);
        let lengths: Vec<u64> = stats.segments.iter().map(|s| s.frames).collect();
        assert_eq!(lengths, vec![10_000, 10_000, 10_000, 10_000, 8_000]);
        for seg in &stats.segments {
            assert!(std::fs::metadata(&seg.path).unwrap().len() > 44);
            let _ = std::fs::remove_file(&seg.path);
        }
    }

    #[test]
    fn recorder_writes_ogg_opus_and_mp4_and_mp3() {
        if !ffmpeg_available() {
            eprintln!("ffmpeg not available; skipping compressed format tests");
            return;
        }
        for (format, ext, magic) in [
            (RecorderFormat::OggOpus, "opus", &b"OggS"[..]),
            (RecorderFormat::OpusMp4, "mp4", &b"ftyp"[..]),
            (RecorderFormat::Mp3, "mp3", &b"ID3"[..]),
        ] {
            let ctl = RecorderControl::new();
            let path = std::env::temp_dir().join(format!("ag-rec-test.{ext}"));
            let _ = std::fs::remove_file(&path);
            let path_s = path.to_str().unwrap().to_string();
            ctl.start(&path_s, &test_config(format, None))
                .unwrap_or_else(|e| panic!("start {ext}: {e}"));
            push_seconds(&ctl, 0, 24_000);
            let stats = ctl.stop().unwrap_or_else(|e| panic!("stop {ext}: {e}"));
            assert_eq!(stats.frames, 24_000, "{ext} frames={}", stats.frames);
            let data = std::fs::read(&path).unwrap();
            assert!(data.len() > 500, "{ext} size {}", data.len());
            if ext == "mp4" {
                assert_eq!(&data[4..8], magic, "{ext} header");
                assert!(data.windows(4).any(|w| w == b"Opus"), "mp4 opus entry");
                assert!(
                    data.windows(4).any(|w| w == b"udta"),
                    "mp4 metadata atom"
                );
            } else {
                assert!(
                    data.starts_with(magic) || (ext == "mp3" && data[0] == 0xFF),
                    "{ext} magic {:?}",
                    &data[..4.min(data.len())]
                );
            }
            if ext == "opus" {
                assert!(
                    data.windows(8).any(|w| w == b"OpusHead"),
                    "ogg opus head"
                );
            }
            let _ = std::fs::remove_file(&path);
        }
    }

    // -- tmcd injection test helpers (minimal MP4 box walk) ---------------

    fn t_boxes(data: &[u8], start: usize, end: usize) -> Vec<(String, usize, usize)> {
        let mut out = Vec::new();
        let mut off = start;
        while off + 8 <= end {
            let size32 = u32::from_be_bytes(data[off..off + 4].try_into().unwrap()) as usize;
            let typ = String::from_utf8_lossy(&data[off + 4..off + 8]).into_owned();
            let size = match size32 {
                1 => u64::from_be_bytes(data[off + 8..off + 16].try_into().unwrap()) as usize,
                0 => end - off,
                s => s,
            };
            assert!(size >= 8 && off + size <= end, "box {typ} at {off} size {size}");
            out.push((typ, off, size));
            off += size;
        }
        out
    }

    fn t_box_in(data: &[u8], start: usize, end: usize, want: &str) -> Option<(usize, usize)> {
        t_boxes(data, start, end)
            .into_iter()
            .find(|(t, _, _)| t == want)
            .map(|(_, off, size)| (off, size))
    }

    fn t_u32be(data: &[u8], off: usize) -> u32 {
        u32::from_be_bytes(data[off..off + 4].try_into().unwrap())
    }

    fn find_tmcd_trak(data: &[u8]) -> (usize, usize) {
        let (moff, msize) = t_box_in(data, 0, data.len(), "moov").expect("moov");
        for (typ, off, size) in t_boxes(data, moff + 8, moff + msize) {
            if typ != "trak" {
                continue;
            }
            let Some((mdia_off, mdia_size)) =
                t_box_in(data, off + 8, off + size, "mdia")
            else {
                continue;
            };
            if let Some((hoff, _)) =
                t_box_in(data, mdia_off + 8, mdia_off + mdia_size, "hdlr")
            {
                if &data[hoff + 16..hoff + 20] == b"tmcd" {
                    return (off, size);
                }
            }
        }
        panic!("no tmcd trak found");
    }

    #[test]
    fn opus_mp4_segment_gets_tmcd_track() {
        if !ffmpeg_available() {
            eprintln!("ffmpeg not available; skipping tmcd test");
            return;
        }
        // test_config starts at 2026-12-29T14:03:22.000Z:
        // (14*3600 + 3*60 + 22) * 30 = 1_518_060 frames at 30 fps.
        let expected_start: u32 = 1_518_060;
        let ctl = RecorderControl::new();
        let path = std::env::temp_dir().join("ag-rec-tmcd.mp4");
        let _ = std::fs::remove_file(&path);
        let path_s = path.to_str().unwrap().to_string();
        ctl.start(&path_s, &test_config(RecorderFormat::OpusMp4, Some(24_000)))
            .unwrap();
        push_seconds(&ctl, 0, 48_000);
        let stats = ctl.stop().expect("stop");
        assert_eq!(stats.segments.len(), 2, "segments: {:?}", stats.segments);
        for (i, seg) in stats.segments.iter().enumerate() {
            assert!(
                !std::path::Path::new(&format!("{}.tmcd-partial", seg.path)).exists(),
                "temp file leaked for segment {i}"
            );
            let data = std::fs::read(&seg.path).unwrap();
            // Top-level boxes tile the file exactly.
            let top = t_boxes(&data, 0, data.len());
            let last = top.last().unwrap();
            assert_eq!(last.1 + last.2, data.len(), "segment {i} top boxes");
            let (toff, tsize) = find_tmcd_trak(&data);
            let (mdia_off, mdia_size) =
                t_box_in(&data, toff + 8, toff + tsize, "mdia").unwrap();
            let (mdhd_off, _) =
                t_box_in(&data, mdia_off + 8, mdia_off + mdia_size, "mdhd").unwrap();
            // 24000 frames at 48k = 0.5 s = 15 frames at 30 fps.
            assert_eq!(t_u32be(&data, mdhd_off + 8 + 12), 15_360, "seg{i} timescale");
            assert_eq!(t_u32be(&data, mdhd_off + 8 + 16), 15 * 512, "seg{i} mdhd duration");
            let (minf_off, minf_size) =
                t_box_in(&data, mdia_off + 8, mdia_off + mdia_size, "minf").unwrap();
            let (stbl_off, stbl_size) =
                t_box_in(&data, minf_off + 8, minf_off + minf_size, "stbl").unwrap();
            let (stts_off, _) =
                t_box_in(&data, stbl_off + 8, stbl_off + stbl_size, "stts").unwrap();
            assert_eq!(t_u32be(&data, stts_off + 8 + 12), 15 * 512, "seg{i} stts delta");
            let (stsc_off, stsc_size) =
                t_box_in(&data, stbl_off + 8, stbl_off + stbl_size, "stsc").unwrap();
            assert_eq!(stsc_size, 28, "seg{i} stsc size");
            assert_eq!(t_u32be(&data, stsc_off + 8 + 4), 1, "seg{i} stsc entry count");
            assert_eq!(t_u32be(&data, stsc_off + 8 + 8), 1, "seg{i} stsc first chunk");
            let (stsz_off, _) =
                t_box_in(&data, stbl_off + 8, stbl_off + stbl_size, "stsz").unwrap();
            assert_eq!(t_u32be(&data, stsz_off + 8 + 4), 4, "seg{i} stsz sample size");
            let (stco_off, _) =
                t_box_in(&data, stbl_off + 8, stbl_off + stbl_size, "stco").unwrap();
            let sample_at = t_u32be(&data, stco_off + 8 + 8) as usize;
            // Segment 1 starts half a second later: +15 frames.
            let expected = expected_start + (i as u32) * 15;
            assert_eq!(
                &data[sample_at..sample_at + 4],
                &expected.to_be_bytes(),
                "seg{i} tmcd sample (start frame number)"
            );
            let _ = std::fs::remove_file(&seg.path);
        }
    }
}
