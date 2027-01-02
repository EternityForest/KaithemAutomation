// SPDX-License-Identifier: GPL-3.0-or-later
//! moonshine-stt: Moonshine streaming speech recognition behind a JACK
//! client.
//!
//! The engine subscribes one JACK input port (optionally auto-connected to
//! a named source port), feeds native-rate mono samples to Moonshine, and
//! writes recognized lines as JSON objects, one per line, to stdout.
//! Control commands arrive as JSON lines on stdin.
//!
//! stdout protocol (engine -> supervisor), one JSON object per line:
//! - `{"type":"ready","jack_client":"...","jack_port":"...","sample_rate":48000}`
//! - `{"type":"partial","id":7,"text":"..."}`
//! - `{"type":"final","id":7,"text":"..."}`
//! - `{"type":"error","message":"..."}`
//! - `{"type":"fatal","message":"..."}` (the engine is exiting)
//!
//! stdin protocol (supervisor -> engine), one JSON object per line:
//! - `{"type":"set_muted","muted":true}`
//! - `{"type":"set_keyterms","keyterms":["...","..."]}`
//! - `{"type":"set_jack_connect","port":"system:capture_1"}` ("" disconnects)
//! - `{"type":"shutdown"}`
//!
//! Diagnostics go to stderr only; stdout is protocol-pure.

mod lines;

use lines::LineTracker;
use moonshine_rs::ModelArch;
use std::io::{BufRead, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// How often the JACK reconnect thread re-tries a missing source port.
const RECONNECT_INTERVAL: Duration = Duration::from_secs(2);
/// JACK ringbuffer capacity in f32 samples (~16 s at 48 kHz).
const RING_SAMPLES: usize = 1 << 20;
/// Bytes read per worker drain from the JACK ringbuffer.
const CHUNK_SAMPLES: usize = 4800;
/// Silence longer than this forces a streaming line to finish.
const SILENCE_FINALIZE: Duration = Duration::from_millis(700);

/// Streaming Moonshine architectures offered to the user.
pub const ARCHES: [(ModelArch, &str, &str); 3] = [
    (ModelArch::TinyStreaming, "tiny-streaming", "Tiny Streaming (fastest)"),
    (ModelArch::SmallStreaming, "small-streaming", "Small Streaming (balanced)"),
    (ModelArch::MediumStreaming, "medium-streaming", "Medium Streaming (most accurate)"),
];

/// Maps a config name ("tiny-streaming") to its architecture.
pub fn arch_from_name(name: &str) -> Result<ModelArch, String> {
    ARCHES
        .iter()
        .find(|(_, slug, _)| *slug == name)
        .map(|(arch, _, _)| *arch)
        .ok_or_else(|| {
            let slugs: Vec<&str> = ARCHES.iter().map(|(_, slug, _)| *slug).collect();
            format!("unknown Moonshine arch {name:?}; expected one of {slugs:?}")
        })
}

/// Returns the native dependency manifest (JSON string) for one streaming
/// architecture. Python fetches every listed file via web_resources.
#[must_use]
pub fn manifest_for_arch(name: &str) -> Result<String, String> {
    let arch = arch_from_name(name)?;
    moonshine_rs::get_stt_dependencies_with_options(
        "en",
        &moonshine_rs::SttDependenciesOptions::new().with_arch(arch),
    )
    .map_err(|err| format!("Moonshine dependency manifest for {name}: {err}"))
}

/// Returns the native STT catalog (JSON string) describing every model.
#[must_use]
pub fn catalog() -> Result<String, String> {
    moonshine_rs::get_stt_catalog().map_err(|err| format!("Moonshine catalog: {err}"))
}

/// Engine configuration supplied on the command line / pyo3 `serve`.
#[derive(Debug, Clone)]
pub struct EngineConfig {
    /// Directory containing the downloaded ONNX model files.
    pub model_dir: String,
    /// Streaming architecture name ("tiny-streaming" etc.).
    pub arch: String,
    /// JACK client name; made unique by JACK if taken.
    pub jack_client_name: String,
    /// Optional JACK source port (full name) to stay connected to.
    pub jack_connect: String,
    /// Comma-separated keyterm biasing terms.
    pub keyterms_csv: String,
    /// Keyterm bias strength (upstream default 2.0; keep <= 4.0).
    pub keyterm_boost: f32,
}

/// Shared control state touched by the RT callback and the stdin reader.
struct Control {
    muted: AtomicBool,
    /// Desired JACK source port ("" = none). Read by the reconnect thread.
    jack_connect: Mutex<String>,
    /// Set when a stdin command disconnects the port explicitly.
    jack_connect_changed: AtomicBool,
}

impl Control {
    fn new(jack_connect: &str) -> Self {
        Self {
            muted: AtomicBool::new(false),
            jack_connect: Mutex::new(jack_connect.to_string()),
            jack_connect_changed: AtomicBool::new(false),
        }
    }
}

/// JACK process handler: copies input samples into the ringbuffer.
struct Handler {
    in_port: jack::Port<jack::AudioIn>,
    writer: jack::RingBufferWriter,
}

impl jack::ProcessHandler for Handler {
    fn process(&mut self, _client: &jack::Client, ps: &jack::ProcessScope) -> jack::Control {
        let samples = self.in_port.as_slice(ps);
        let bytes = unsafe {
            std::slice::from_raw_parts(samples.as_ptr().cast::<u8>(), samples.len() * 4)
        };
        // RT thread: never block. A full ring drops audio rather than
        // stalling the graph; transcription is latency-tolerant.
        let _ = self.writer.write_buffer(bytes);
        jack::Control::Continue
    }
}

/// Notices when the JACK server goes away. Nothing else would: the process
/// callback just stops being called, which looks the same as silence.
struct Notifications {
    jack_lost: Arc<AtomicBool>,
}

impl jack::NotificationHandler for Notifications {
    unsafe fn shutdown(&mut self, _status: jack::ClientStatus, _reason: &str) {
        self.jack_lost.store(true, Ordering::Relaxed);
    }
}

fn sanitize_jack_name(name: &str) -> String {
    let cleaned: String = name
        .chars()
        .map(|ch| if ch.is_alphanumeric() || ch == '_' || ch == '-' { ch } else { '_' })
        .collect();
    if cleaned.is_empty() { "kaithem-voice".to_string() } else { cleaned }
}

fn emit(stdout: &Mutex<std::io::Stdout>, value: &serde_json::Value) {
    let mut lock = stdout.lock().unwrap();
    let _ = writeln!(lock, "{value}");
    let _ = lock.flush();
}

/// Keeps `target` connected to this client's input port, retrying until
/// the source exists. Runs until `stop` is set.
fn reconnect_loop(
    client: &jack::Client,
    own_port: &str,
    control: Arc<Control>,
    stop: Arc<AtomicBool>,
) {
    let mut connected_to = String::new();
    while !stop.load(Ordering::Relaxed) {
        let target = control.jack_connect.lock().unwrap().clone();
        if target != connected_to {
            if !connected_to.is_empty() {
                let _ = client.disconnect_ports_by_name(&connected_to, own_port);
            }
            connected_to = target.clone();
        }
        if !target.is_empty() && client.port_by_name(&target).is_some() {
            // connect is retried every cycle; PortAlreadyConnected is
            // the steady state once connected.
            match client.connect_ports_by_name(&target, own_port) {
                Ok(()) => eprintln!("[moonshine-stt] connected {target} -> {own_port}"),
                Err(jack::Error::PortAlreadyConnected(_, _)) => {}
                Err(err) => eprintln!("[moonshine-stt] connect {target}: {err}"),
            }
        }
        let deadline = Instant::now() + RECONNECT_INTERVAL;
        while Instant::now() < deadline && !stop.load(Ordering::Relaxed) {
            std::thread::sleep(Duration::from_millis(100));
        }
    }
    if !connected_to.is_empty() {
        let _ = client.disconnect_ports_by_name(&connected_to, own_port);
    }
}

/// Reads stdin control lines and applies them to shared state.
fn stdin_loop(control: Arc<Control>, shutdown: Arc<AtomicBool>) {
    let stdin = std::io::stdin();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        let Ok(value) = serde_json::from_str::<serde_json::Value>(&line) else {
            continue;
        };
        match value.get("type").and_then(serde_json::Value::as_str) {
            Some("set_muted") => {
                let muted = value.get("muted").and_then(serde_json::Value::as_bool).unwrap_or(false);
                control.muted.store(muted, Ordering::Relaxed);
            }
            Some("set_keyterms") => {
                let terms: Vec<String> = value
                    .get("keyterms")
                    .and_then(serde_json::Value::as_array)
                    .map(|items| {
                        items
                            .iter()
                            .filter_map(serde_json::Value::as_str)
                            .map(str::to_string)
                            .collect()
                    })
                    .unwrap_or_default();
                keyterms_store_set(terms);
            }
            Some("set_jack_connect") => {
                let port = value
                    .get("port")
                    .and_then(serde_json::Value::as_str)
                    .unwrap_or("")
                    .to_string();
                *control.jack_connect.lock().unwrap() = port;
                control.jack_connect_changed.store(true, Ordering::Relaxed);
            }
            Some("shutdown") => {
                shutdown.store(true, Ordering::Relaxed);
                break;
            }
            _ => {}
        }
    }
    shutdown.store(true, Ordering::Relaxed);
}

// Keyterms are applied by the transcription loop, which polls this cell.
// A plain Mutex<String> static keeps the stdin thread decoupled.
static KEYTERMS_CSV: Mutex<String> = Mutex::new(String::new());

fn keyterms_store_set(terms: Vec<String>) {
    *KEYTERMS_CSV.lock().unwrap() = terms.join(",");
}

fn keyterms_store_get() -> String {
    KEYTERMS_CSV.lock().unwrap().clone()
}

/// Runs the full engine: JACK capture, Moonshine streaming, JSON-lines I/O.
/// Blocks until stdin closes / shutdown is requested / parent exits, or
/// returns an error if it can no longer listen. Threads may still be running
/// after an error, so the process is expected to exit.
pub fn serve(config: &EngineConfig) -> Result<(), String> {
    let stdout = Arc::new(Mutex::new(std::io::stdout()));
    let result = run(config, &stdout);
    if let Err(err) = &result {
        emit(&stdout, &serde_json::json!({"type": "fatal", "message": err}));
    }
    result
}

fn run(config: &EngineConfig, stdout: &Mutex<std::io::Stdout>) -> Result<(), String> {
    let arch = arch_from_name(&config.arch)?;
    let mut options = moonshine_rs::TranscriberOptions::new();
    if !config.keyterms_csv.is_empty() {
        options = options.with_keyterms(config.keyterms_csv.as_str());
    }
    options = options.with_keyterm_boost(config.keyterm_boost);
    let transcriber =
        moonshine_rs::Transcriber::from_files(&config.model_dir, arch, Some(&options))
            .map_err(|err| format!("loading Moonshine model {}: {err}", config.model_dir))?;
    let mut stream = transcriber
        .create_stream()
        .map_err(|err| format!("creating Moonshine stream: {err}"))?;

    let (client, _status) =
        jack::Client::new(&sanitize_jack_name(&config.jack_client_name), jack::ClientOptions::NO_START_SERVER)
            .map_err(|err| format!("JACK client: {err}"))?;
    let sample_rate = client.sample_rate();
    let in_port_name = format!("{}:input", client.name());
    let in_port = client
        .register_port("input", jack::AudioIn::default())
        .map_err(|err| format!("registering JACK input port: {err}"))?;

    let ring = jack::RingBuffer::new(RING_SAMPLES * 4).map_err(|err| format!("ringbuffer: {err}"))?;
    let (mut reader, writer) = ring.into_reader_writer();
    let handler = Handler { in_port, writer };
    // activate_async consumes the client; keep a second lightweight
    // client for the reconnect thread's connect/port queries.
    let link_client = jack::Client::new(
        &format!("{}-link", sanitize_jack_name(client.name())),
        jack::ClientOptions::NO_START_SERVER,
    )
    .ok()
    .map(|(link, _status)| link);
    let client_name = client.name().to_string();
    let jack_lost = Arc::new(AtomicBool::new(false));
    let notifications = Notifications { jack_lost: Arc::clone(&jack_lost) };
    let _async_client = client
        .activate_async(notifications, handler)
        .map_err(|err| format!("activating JACK client: {err}"))?;

    let control = Arc::new(Control::new(&config.jack_connect));
    let shutdown = Arc::new(AtomicBool::new(false));
    let stop_reconnect = Arc::new(AtomicBool::new(false));

    let reconnect_thread = {
        let control = Arc::clone(&control);
        let stop = Arc::clone(&stop_reconnect);
        let own_port = in_port_name.clone();
        std::thread::spawn(move || {
            if let Some(rc) = link_client {
                reconnect_loop(&rc, &own_port, control, stop);
            }
        })
    };

    let stdin_thread = {
        let control = Arc::clone(&control);
        let shutdown = Arc::clone(&shutdown);
        std::thread::spawn(move || stdin_loop(control, shutdown))
    };

    emit(
        stdout,
        &serde_json::json!({
            "type": "ready",
            "jack_client": client_name,
            "jack_port": in_port_name,
            "sample_rate": sample_rate,
        }),
    );
    eprintln!(
        "[moonshine-stt] ready jack_client={} port={} rate={} arch={}",
        client_name,
        in_port_name,
        sample_rate,
        config.arch
    );

    keyterms_store_set(
        config
            .keyterms_csv
            .split(',')
            .map(str::trim)
            .filter(|term| !term.is_empty())
            .map(str::to_string)
            .collect(),
    );

    let mut buffer = vec![0u8; CHUNK_SAMPLES * 4];
    let mut lines = LineTracker::default();
    let mut last_audio_at = Instant::now();
    let mut last_keyterms = keyterms_store_get();

    let mut failure: Option<String> = None;

    while !shutdown.load(Ordering::Relaxed) {
        if jack_lost.load(Ordering::Relaxed) {
            failure = Some("JACK server stopped".to_string());
            break;
        }
        let now = Instant::now();
        let current_keyterms = keyterms_store_get();
        if current_keyterms != last_keyterms {
            last_keyterms = current_keyterms.clone();
            if let Err(err) = stream.set_keyterms(current_keyterms.as_str()) {
                emit(
                    stdout,
                    &serde_json::json!({"type": "error", "message": format!("set_keyterms: {err}")}),
                );
            }
        }
        let read = reader.read_buffer(&mut buffer);
        if read > 0 {
            last_audio_at = now;
            let samples: &[f32] = unsafe {
                std::slice::from_raw_parts(
                    buffer.as_ptr().cast::<f32>(),
                    read / 4,
                )
            };
            let samples: Vec<f32> = if control.muted.load(Ordering::Relaxed) {
                vec![0.0; samples.len()]
            } else {
                samples.to_vec()
            };
            if let Err(err) = stream.add_audio(&samples, sample_rate) {
                failure = Some(format!("add_audio: {err}"));
                break;
            }
            match stream.poll(false) {
                Ok(transcript) => {
                    for line in &transcript.lines {
                        let Some(kind) = lines.event(line.id, &line.text, line.is_complete) else {
                            continue;
                        };
                        emit(
                            stdout,
                            &serde_json::json!({"type": kind, "id": line.id, "text": line.text.trim()}),
                        );
                    }
                }
                Err(err) => {
                    emit(
                        stdout,
                        &serde_json::json!({"type": "error", "message": format!("poll: {err}")}),
                    );
                }
            }
        } else if now.duration_since(last_audio_at) > SILENCE_FINALIZE {
            // Long silence: drain and finish any open line so the router
            // sees a complete utterance promptly.
            match stream.poll(true) {
                Ok(transcript) => {
                    for line in &transcript.lines {
                        let Some(kind) = lines.event(line.id, &line.text, line.is_complete) else {
                            continue;
                        };
                        emit(
                            stdout,
                            &serde_json::json!({"type": kind, "id": line.id, "text": line.text.trim()}),
                        );
                    }
                }
                Err(err) => {
                    emit(
                        stdout,
                        &serde_json::json!({"type": "error", "message": format!("poll(force): {err}")}),
                    );
                }
            }
            last_audio_at = now;
        } else {
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    stop_reconnect.store(true, Ordering::Relaxed);
    if let Some(failure) = failure {
        // The stdin thread is still blocked in a read, so don't wait for it.
        return Err(failure);
    }
    let _ = stdin_thread.join();
    let _ = reconnect_thread.join();
    Ok(())
}

#[cfg(feature = "python")]
mod python;
