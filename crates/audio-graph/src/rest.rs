//! Minimal HTTP/1.1-over-UDS REST server (std only).
//!
//! The Kaithem Python app is the only client: it proxies browser REST
//! calls to the engine here. One thread per connection; engine state
//! is shared behind a Mutex. REST handlers run on the control thread
//! and only touch Leyline through its Control half.

use crate::engine::Engine;
use crate::state::{ChannelState, EffectState, Preset};
use crate::telemetry::TelemetrySender;
use serde::Serialize;
use std::collections::HashMap;
use std::io::{Read, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::sync::{Arc, Mutex};
use std::time::Duration;

pub struct EngineState {
    pub engine: Mutex<Engine>,
    pub telemetry: Arc<Mutex<TelemetrySender>>,
    pub telemetry_path: String,
    /// Monitor leases: message_type -> (port address, expiry millis).
    pub monitors: Mutex<HashMap<u8, (String, u64)>>,
}

impl EngineState {
    pub fn new(board_name: String, telemetry_path: String) -> Arc<Self> {
        Arc::new(Self {
            engine: Mutex::new(Engine::new(board_name)),
            telemetry: Arc::new(Mutex::new(TelemetrySender::new())),
            telemetry_path,
            monitors: Mutex::new(HashMap::new()),
        })
    }
}

#[derive(Serialize)]
struct Health<'a> {
    ok: bool,
    board: &'a str,
    version: &'a str,
    jack: bool,
    scan: crate::lv2host::ScanStatus,
}

fn now_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn err(code: u16, msg: &str) -> (u16, String) {
    (code, format!("{{\"error\":{:?}}}", msg))
}

/// Percent-decode one path segment (%XX -> byte; a literal '+' stays
/// '+', unlike form/query decoding). Invalid sequences pass through.
/// Recorder/channel names may contain spaces, which clients must
/// percent-encode in the request line.
fn percent_decode_path(seg: &str) -> String {
    let bytes = seg.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            let hex = |b: u8| -> Option<u8> {
                match b {
                    b'0'..=b'9' => Some(b - b'0'),
                    b'a'..=b'f' => Some(b - b'a' + 10),
                    b'A'..=b'F' => Some(b - b'A' + 10),
                    _ => None,
                }
            };
            if let (Some(hi), Some(lo)) = (hex(bytes[i + 1]), hex(bytes[i + 2])) {
                out.push(hi * 16 + lo);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn handle(state: &EngineState, method: &str, raw_target: &str, body: &[u8]) -> (u16, String) {
    // Split path into resource segments (query stripped for routing,
    // kept in raw_target for query_param lookups).
    let path_only = raw_target.split('?').next().unwrap_or(raw_target);
    let segs: Vec<String> = path_only
        .trim_matches('/')
        .split('/')
        .filter(|s| !s.is_empty())
        .map(percent_decode_path)
        .collect();
    let segs: Vec<&str> = segs.iter().map(|s| s.as_str()).collect();
    let path = raw_target;
    match (method, segs.as_slice()) {
        ("GET", ["health"]) => {
            let eng = state.engine.lock().unwrap();
            (
                200,
                serde_json::to_string(&Health {
                    ok: true,
                    board: eng.board_name(),
                    version: env!("CARGO_PKG_VERSION"),
                    jack: eng.jack.is_some(),
                    scan: crate::lv2host::scan_status(),
                })
                .unwrap(),
            )
        }
        ("GET", ["preset"]) => {
            let eng = state.engine.lock().unwrap();
            match serde_json::to_string(&eng.preset) {
                Ok(s) => (200, s),
                Err(e) => err(500, &e.to_string()),
            }
        }
        ("POST", ["preset"]) => {
            let preset: Preset = match serde_json::from_slice(body) {
                Ok(p) => p,
                Err(e) => return err(400, &e.to_string()),
            };
            let mut eng = state.engine.lock().unwrap();
            eng.preset = preset;
            match eng.rebuild_graph() {
                Ok(()) => (200, "{\"ok\":true}".to_string()),
                Err(e) if e.starts_with("DAG:") => err(400, &e),
                Err(e) => err(500, &e),
            }
        }
        ("POST", ["params"]) => {
            // Body: {"<address>": <number>, ...}
            let params: HashMap<String, f64> = match serde_json::from_slice(body) {
                Ok(p) => p,
                Err(e) => return err(400, &e.to_string()),
            };
            let mut eng = state.engine.lock().unwrap();
            match eng.set_params(&params) {
                Ok(n) => (200, format!("{{\"ok\":true,\"applied\":{}}}", n)),
                Err(e) => err(400, &e),
            }
        }
        ("POST", ["channels"]) => {
            // Body: {"name": "...", "channels": 1|2, "input": ..., "outputs": [...]}
            let value: serde_json::Value = match serde_json::from_slice(body) {
                Ok(v) => v,
                Err(e) => return err(400, &e.to_string()),
            };
            let name = value["name"].as_str().unwrap_or("").to_string();
            if name.is_empty() {
                return err(400, "missing name");
            }
            let channels = value["channels"].as_u64().unwrap_or(2) as u8;
            let input = value["input"].as_str().map(|s| s.to_string());
            let outputs: Vec<String> = value["outputs"]
                .as_array()
                .map(|a| a.iter().filter_map(|v| v.as_str().map(|s| s.to_string())).collect())
                .unwrap_or_default();
            let mut eng = state.engine.lock().unwrap();
            eng.preset.channels.insert(
                name,
                ChannelState {
                    channels,
                    input,
                    outputs,
                    effects: Vec::new(),
                    midi_input: None,
                    midi_output: None,
                    fader_db: 0.0,
                },
            );
            match eng.rebuild_graph() {
                Ok(()) => (200, "{\"ok\":true}".to_string()),
                Err(e) => err(500, &e),
            }
        }
        ("DELETE", ["channels", name]) => {
            let mut eng = state.engine.lock().unwrap();
            if eng.preset.channels.remove(*name).is_none() {
                return err(404, "unknown channel");
            }
            match eng.rebuild_graph() {
                Ok(()) => (200, "{\"ok\":true}".to_string()),
                Err(e) => err(500, &e),
            }
        }
        ("POST", ["channels", name, "effects"]) => {
            // Body: {"uri": "...", "id": "..."(opt), "inputs": [addr...](opt),
            //        "params": {...}(opt), "position": n(opt)}
            let value: serde_json::Value = match serde_json::from_slice(body) {
                Ok(v) => v,
                Err(e) => return err(400, &e.to_string()),
            };
            let uri = value["uri"].as_str().unwrap_or("").to_string();
            if uri.is_empty() {
                return err(400, "missing uri");
            }
            // Validate URI: native builtin, Faust builtin (Phase 4), or
            // a supported catalog LV2 plugin.
            if !crate::state::is_native_uri(&uri)
                && !crate::faustfx::is_faust_uri(&uri)
                && uri != crate::bungee::URI_PITCH
            {
                match crate::lv2host::catalog() {
                    Some(cat) => match cat.info(&uri) {
                        Some(info) if info.supported => {}
                        Some(info) => {
                            return err(400, &format!("unsupported LV2 plugin: {}", info.unsupported_reason.unwrap_or_default()));
                        }
                        None => return err(400, "unknown effect uri"),
                    },
                    None => return err(400, "unknown effect uri"),
                }
            }
            let mut eng = state.engine.lock().unwrap();
            let Some(ch) = eng.preset.get_channel_mut(name) else {
                return err(404, "unknown channel");
            };
            let id = value["id"]
                .as_str()
                .map(|s| s.to_string())
                .unwrap_or_else(|| format!("e{}", ch.effects.len() + 1));
            let inputs: Vec<String> = value["inputs"]
                .as_array()
                .map(|a| a.iter().filter_map(|v| v.as_str().map(|s| s.to_string())).collect())
                .unwrap_or_default();
            let mut params = std::collections::BTreeMap::new();
            if let Some(obj) = value["params"].as_object() {
                for (k, v) in obj {
                    if let Some(f) = v.as_f64() {
                        params.insert(k.clone(), f);
                    }
                }
            }
            // Normalize param storage: destination is EffectState.destination.
            let destination = value["destination"].as_str().map(|s| s.to_string());
            let input_routes: std::collections::BTreeMap<String, Vec<String>> =
                serde_json::from_value(value["input_routes"].clone()).unwrap_or_default();
            let output = value["output"].as_u64().map(|v| v as usize);
            let midi_inputs: Vec<String> = value["midi_inputs"]
                .as_array()
                .map(|a| a.iter().filter_map(|v| v.as_str().map(|s| s.to_string())).collect())
                .unwrap_or_default();
            let midi_routes: std::collections::BTreeMap<String, Vec<String>> =
                serde_json::from_value(value["midi_routes"].clone()).unwrap_or_default();
            let midi_output = value["midi_output"].as_u64().map(|v| v as usize);
            ch.effects.push(EffectState {
                id: id.clone(),
                uri,
                inputs,
                params,
                destination,
                input_routes,
                output,
                midi_inputs,
                midi_routes,
                midi_output,
            });
            if let Some(pos) = value["position"].as_u64().map(|v| v as usize) {
                let fx = ch.effects.pop().unwrap();
                let pos = pos.min(ch.effects.len());
                ch.effects.insert(pos, fx);
            }
            match eng.rebuild_graph() {
                Ok(()) => (200, format!("{{\"ok\":true,\"id\":{:?}}}", id)),
                Err(e) => err(500, &e),
            }
        }
        ("DELETE", ["channels", name, "effects", id]) => {
            let mut eng = state.engine.lock().unwrap();
            let Some(ch) = eng.preset.get_channel_mut(name) else {
                return err(404, "unknown channel");
            };
            let before = ch.effects.len();
            ch.effects.retain(|e| e.id != *id);
            if ch.effects.len() == before {
                return err(404, "unknown effect");
            }
            match eng.rebuild_graph() {
                Ok(()) => (200, "{\"ok\":true}".to_string()),
                Err(e) => err(500, &e),
            }
        }
        ("POST", ["channels", name, "effects", id, "move"]) => {
            let value: serde_json::Value = match serde_json::from_slice(body) {
                Ok(v) => v,
                Err(e) => return err(400, &e.to_string()),
            };
            let pos = value["position"].as_u64().unwrap_or(0) as usize;
            let mut eng = state.engine.lock().unwrap();
            let Some(ch) = eng.preset.get_channel_mut(name) else {
                return err(404, "unknown channel");
            };
            let Some(idx) = ch.effects.iter().position(|e| e.id == *id) else {
                return err(404, "unknown effect");
            };
            let fx = ch.effects.remove(idx);
            let pos = pos.min(ch.effects.len());
            ch.effects.insert(pos, fx);
            match eng.rebuild_graph() {
                Ok(()) => (200, "{\"ok\":true}".to_string()),
                Err(e) => err(500, &e),
            }
        }
        ("GET", ["effects"]) => {
            (200, crate::manifest::list_effects_json())
        }
        ("GET", ["effects", "scan-status"]) => {
            let status = crate::lv2host::scan_status();
            (
                200,
                serde_json::to_string(&status).unwrap_or_else(|_| "{}".into()),
            )
        }
        ("POST", ["effects", "rescan"]) => {
            // Manual rescan only; coalesced while one is running.
            let started = crate::lv2host::start_scan_async();
            let status = crate::lv2host::scan_status();
            (
                200,
                format!(
                    "{{\"started\":{},\"scan\":{}}}",
                    started,
                    serde_json::to_string(&status).unwrap_or_else(|_| "{}".into())
                ),
            )
        }
        ("GET", ["effects", "manifest"]) => {
            // LV2 URIs contain '/' and ':'; pass ?uri=<urlencoded>.
            let uri = query_param(path, "uri").unwrap_or_default();
            match crate::manifest::manifest_for(&uri) {
                Some(_) => (200, crate::manifest::manifest_json(&uri)),
                None => err(404, "unknown effect uri"),
            }
        }
        ("GET", ["effects", uri, "manifest"]) => {
            match crate::manifest::manifest_for(uri) {
                Some(_) => (200, crate::manifest::manifest_json(uri)),
                None => err(404, "unknown effect uri"),
            }
        }
        ("GET", ["ports"]) => {
            let eng = state.engine.lock().unwrap();
            match eng.jack.clone() {
                Some(jack) => {
                    let by_kind = crate::jack_io::list_ports_typed(jack_client_of(&jack));
                    let own = jack.own_port_names();
                    let json_str = |v: &[String]| {
                        serde_json::to_string(v).unwrap_or_else(|_| "[]".into())
                    };
                    (
                        200,
                        format!(
                            "{{\"inputs\":{},\"outputs\":{},\"audioInputs\":{},\"audioOutputs\":{},\"midiInputs\":{},\"midiOutputs\":{},\"ownPorts\":{}}}",
                            json_str(&by_kind.audio_inputs),
                            json_str(&by_kind.audio_outputs),
                            json_str(&by_kind.audio_inputs),
                            json_str(&by_kind.audio_outputs),
                            json_str(&by_kind.midi_inputs),
                            json_str(&by_kind.midi_outputs),
                            json_str(&own),
                        ),
                    )
                }
                None => (
                    200,
                    "{\"inputs\":[],\"outputs\":[],\"audioInputs\":[],\"audioOutputs\":[],\"midiInputs\":[],\"midiOutputs\":[],\"ownPorts\":[]}".to_string(),
                ),
            }
        }
        ("POST", ["midi", "inject"]) => {
            // Virtual piano / debug inject. Body:
            // {"target": "channel/<n>/midi" | ".../effect/<id>/midi-in<N>",
            //  "events": [{"note": 60, "velocity": 100, "off": false}...]
            //  | "bytes": [0x90, 60, 100]}
            // Ephemeral: never stored in the preset.
            let value: serde_json::Value = match serde_json::from_slice(body) {
                Ok(v) => v,
                Err(e) => return err(400, &e.to_string()),
            };
            let target = value["target"].as_str().unwrap_or("").to_string();
            if target.is_empty() {
                return err(400, "missing target");
            }
            let mut events: Vec<crate::midi::MidiEvent> = Vec::new();
            if let Some(arr) = value["events"].as_array() {
                for e in arr {
                    let note = e["note"].as_u64().unwrap_or(60) as u8;
                    if e["off"].as_bool().unwrap_or(false) {
                        events.push(crate::midi::MidiEvent::note_off(note));
                    } else if e["all_off"].as_bool().unwrap_or(false) {
                        events.push(crate::midi::MidiEvent::all_notes_off());
                    } else {
                        let vel = e["velocity"].as_u64().unwrap_or(100) as u8;
                        events.push(crate::midi::MidiEvent::note_on(note, vel));
                    }
                }
            } else if let Some(bytes) = value["bytes"].as_array() {
                let raw: Vec<u8> = bytes
                    .iter()
                    .filter_map(|v| v.as_u64().map(|n| n as u8))
                    .collect();
                match crate::midi::MidiEvent::new(&raw) {
                    Some(ev) => events.push(ev),
                    None => return err(400, "bad midi bytes"),
                }
            } else {
                return err(400, "missing events/bytes");
            }
            let eng = state.engine.lock().unwrap();
            match eng.inject_midi(&target, &events) {
                Ok(n) => (200, format!("{{\"ok\":true,\"injected\":{}}}", n)),
                Err(e) => err(400, &e),
            }
        }
        ("POST", ["jack", "connect"]) => {
            let value: serde_json::Value = match serde_json::from_slice(body) {
                Ok(v) => v,
                Err(e) => return err(400, &e.to_string()),
            };
            let src = value["src"].as_str().unwrap_or("").to_string();
            let dst = value["dst"].as_str().unwrap_or("").to_string();
            let eng = state.engine.lock().unwrap();
            match eng.jack.clone() {
                Some(jack) => {
                    let ok = jack.connect_by_name(&src, &dst);
                    (200, format!("{{\"ok\":{}}}", ok))
                }
                None => err(503, "jack not started"),
            }
        }
        ("POST", ["jack", "disconnect"]) => {
            let value: serde_json::Value = match serde_json::from_slice(body) {
                Ok(v) => v,
                Err(e) => return err(400, &e.to_string()),
            };
            let src = value["src"].as_str().unwrap_or("").to_string();
            let dst = value["dst"].as_str().unwrap_or("").to_string();
            let eng = state.engine.lock().unwrap();
            match eng.jack.clone() {
                Some(jack) => {
                    let ok = jack.disconnect_by_name(&src, &dst);
                    (200, format!("{{\"ok\":{}}}", ok))
                }
                None => err(503, "jack not started"),
            }
        }
        ("POST", ["recorders", name, "action"]) => {
            // Body: {"action": "start"|"stop", "path": "..."(start)}
            let value: serde_json::Value = match serde_json::from_slice(body) {
                Ok(v) => v,
                Err(e) => return err(400, &e.to_string()),
            };
            let action = value["action"].as_str().unwrap_or("").to_string();
            let path = value["path"].as_str().map(|s| s.to_string());
            let mut eng = state.engine.lock().unwrap();
            match eng.recorder_action(name, &action, path.as_deref()) {
                Ok(json) => (200, json),
                Err(e) => err(400, &e),
            }
        }
        ("GET", ["recorders", name, "status"]) => {
            let mut eng = state.engine.lock().unwrap();
            match eng.recorder_status(name) {
                Ok(json) => (200, json),
                Err(e) => err(404, &e),
            }
        }
        ("POST", ["realtime-uds"]) => {
            let value: serde_json::Value = match serde_json::from_slice(body) {
                Ok(v) => v,
                Err(e) => return err(400, &e.to_string()),
            };
            let path = value["path"].as_str().unwrap_or("").to_string();
            if path.is_empty() {
                return err(400, "missing path");
            }
            let mut sender = state.telemetry.lock().unwrap();
            match sender.connect(&path) {
                Ok(()) => (200, "{\"ok\":true}".to_string()),
                Err(e) => err(502, &format!("connect failed: {e}")),
            }
        }
        ("POST", ["monitor"]) => {
            let value: serde_json::Value = match serde_json::from_slice(body) {
                Ok(v) => v,
                Err(e) => return err(400, &e.to_string()),
            };
            let port = value["port"].as_str().unwrap_or("").to_string();
            let enabled = value["enabled"].as_bool().unwrap_or(true);
            let mut leases = state.monitors.lock().unwrap();
            if !enabled {
                leases.retain(|_, (p, _)| p != &port);
                return (200, "{\"ok\":true}".to_string());
            }
            for (ty, (p, expiry)) in leases.iter_mut() {
                if *p == port {
                    *expiry = now_ms() + 10_000;
                    return (200, format!("{{\"messageType\":{}}}", ty));
                }
            }
            for ty in crate::telemetry::TYPE_MONITOR_BASE..=254 {
                if !leases.contains_key(&ty) {
                    leases.insert(ty, (port, now_ms() + 10_000));
                    return (200, format!("{{\"messageType\":{}}}", ty));
                }
            }
            err(429, "no monitor slots")
        }
        _ => err(404, "not found"),
    }
}

fn jack_client_of(jack: &std::sync::Arc<crate::jack_io::JackEngine>) -> &jack::Client {
    jack.client()
}

/// Extract a query parameter from a raw request-target like
/// "/effects/manifest?uri=http%3A%2F%2F..." (percent-decoded).
fn query_param(raw_path: &str, key: &str) -> Option<String> {
    let (_, query) = raw_path.split_once('?')?;
    for pair in query.split('&') {
        if let Some((k, v)) = pair.split_once('=') {
            if k == key {
                return Some(percent_decode(v));
            }
        }
    }
    None
}

fn percent_decode(s: &str) -> String {
    let mut out = Vec::with_capacity(s.len());
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            let hex = std::str::from_utf8(&bytes[i + 1..i + 3]).unwrap_or("");
            if let Ok(v) = u8::from_str_radix(hex, 16) {
                out.push(v);
                i += 3;
                continue;
            }
        }
        if bytes[i] == b'+' {
            out.push(b' ');
        } else {
            out.push(bytes[i]);
        }
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}


fn serve_conn(mut stream: UnixStream, state: Arc<EngineState>) {
    let mut buf = Vec::with_capacity(16 * 1024);
    let mut chunk = [0u8; 8192];
    let header_end;
    loop {
        match stream.read(&mut chunk) {
            Ok(0) | Err(_) => return,
            Ok(n) => {
                buf.extend_from_slice(&chunk[..n]);
                if let Some(pos) = find_subslice(&buf, b"\r\n\r\n") {
                    header_end = pos + 4;
                    break;
                }
                if buf.len() > 1_048_576 {
                    return;
                }
            }
        }
    }
    let head = String::from_utf8_lossy(&buf[..header_end]).to_string();
    let mut lines = head.lines();
    let first = lines.next().unwrap_or("");
    let mut parts = first.split_whitespace();
    let method = parts.next().unwrap_or("").to_string();
    let raw_target = parts.next().unwrap_or("").to_string();
    let path = raw_target.clone();
    let mut content_len: usize = 0;
    for line in lines {
        let lower = line.to_ascii_lowercase();
        if let Some(rest) = lower.strip_prefix("content-length:") {
            content_len = rest.trim().parse().unwrap_or(0);
        }
    }
    while buf.len() < header_end + content_len {
        match stream.read(&mut chunk) {
            Ok(0) | Err(_) => return,
            Ok(n) => buf.extend_from_slice(&chunk[..n]),
        }
    }
    let body = &buf[header_end..header_end + content_len];
    let (code, payload) = handle(&state, &method, &path, body);
    let reason = match code {
        200 => "OK",
        400 => "Bad Request",
        404 => "Not Found",
        429 => "Too Many Requests",
        500 => "Internal Server Error",
        502 => "Bad Gateway",
        _ => "Error",
    };
    let resp = format!(
        "HTTP/1.1 {} {}\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{}",
        code,
        reason,
        payload.len(),
        payload
    );
    let _ = stream.write_all(resp.as_bytes());
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

pub fn serve_uds(path: &str, state: Arc<EngineState>) -> Result<(), String> {
    // Telemetry ticker: emits channel levels at the policy rate.
    {
        let ticker_state = Arc::clone(&state);
        std::thread::spawn(move || {
            let mut last_ensure = std::time::Instant::now();
            loop {
                std::thread::sleep(Duration::from_millis(25));
                // Best-effort lock; skip tick if busy.
                if let Ok(mut eng) = ticker_state.engine.try_lock() {
                    if eng.is_shutdown() {
                        break;
                    }
                    eng.emit_levels(&ticker_state.telemetry);
                    if last_ensure.elapsed() >= Duration::from_secs(1) {
                        last_ensure = std::time::Instant::now();
                        if let Some(jack) = eng.jack.clone() {
                            jack.ensure_connections(&eng.preset);
                        }
                    }
                }
            }
        });
    }
    // Opus monitor encoder thread.
    {
        let enc_state = Arc::clone(&state);
        let shutdown = state.engine.lock().unwrap().shutdown_flag();
        std::thread::spawn(move || crate::monitor::run_encoder_thread(enc_state, shutdown));
    }
    // Expiry sweeper for monitor leases (10 s leases).
    {
        let sweep_state = Arc::clone(&state);
        std::thread::spawn(move || loop {
            std::thread::sleep(Duration::from_secs(2));
            let now = now_ms();
            if let Ok(mut leases) = sweep_state.monitors.lock() {
                leases.retain(|_, (_, expiry)| *expiry > now);
            }
        });
    }
    // LV2 scan watcher: emits telemetry events on scan transitions
    // and rebuilds the graph when a scan completes after startup so
    // LV2 effects that fell back to passthrough get instantiated.
    {
        let watch_state = Arc::clone(&state);
        std::thread::spawn(move || {
            use crate::lv2host::ScanState;
            let mut last = crate::lv2host::scan_status();
            loop {
                std::thread::sleep(Duration::from_millis(200));
                let current = crate::lv2host::scan_status();
                if current.state == last.state && current.generation == last.generation {
                    continue;
                }
                let entered_running = current.state == ScanState::Running
                    && last.state != ScanState::Running;
                let entered_ready = current.state == ScanState::Ready
                    && last.state != ScanState::Ready;
                let entered_failed = current.state == ScanState::Failed
                    && last.state != ScanState::Failed;
                if entered_running || entered_ready || entered_failed {
                    let payload = serde_json::to_string(&current).unwrap_or_default();
                    if let Ok(mut sender) = watch_state.telemetry.lock() {
                        let kind = match current.state {
                            ScanState::Running => 10u8,
                            ScanState::Ready => 11u8,
                            ScanState::Failed => 12u8,
                            ScanState::Idle => 10u8,
                        };
                        let mut body = vec![kind];
                        body.extend_from_slice(&current.generation.to_le_bytes());
                        body.extend_from_slice(payload.as_bytes());
                        sender.send(crate::telemetry::TYPE_EVENT, &body);
                    }
                }
                if entered_ready {
                    // Rebuild so effects added before the scan
                    // finished (stored as passthrough) instantiate
                    // against the fresh catalog.
                    if let Ok(mut eng) = watch_state.engine.try_lock() {
                        if eng.has_preset_content() {
                            if let Err(e) = eng.rebuild_graph() {
                                eprintln!("post-scan rebuild failed: {e}");
                            }
                        }
                    }
                }
                last = current;
            }
        });
    }
    let listener = UnixListener::bind(path).map_err(|e| format!("bind {path}: {e}"))?;
    for conn in listener.incoming() {
        match conn {
            Ok(stream) => {
                let st = Arc::clone(&state);
                std::thread::spawn(move || serve_conn(stream, st));
            }
            Err(e) => return Err(format!("accept: {e}")),
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::percent_decode_path;

    #[test]
    fn percent_decodes_spaces_and_keeps_plus() {
        assert_eq!(percent_decode_path("Main%20Mix"), "Main Mix");
        assert_eq!(percent_decode_path("a+b"), "a+b");
        assert_eq!(percent_decode_path("plain"), "plain");
        assert_eq!(percent_decode_path("bad%zz"), "bad%zz");
        assert_eq!(percent_decode_path("caf%C3%A9"), "café");
    }
}
