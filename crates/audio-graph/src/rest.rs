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

fn handle(state: &EngineState, method: &str, raw_target: &str, body: &[u8]) -> (u16, String) {
    // Split path into resource segments (query stripped for routing,
    // kept in raw_target for query_param lookups).
    let path_only = raw_target.split('?').next().unwrap_or(raw_target);
    let segs: Vec<&str> = path_only.trim_matches('/').split('/').filter(|s| !s.is_empty()).collect();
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
            ch.effects.push(EffectState {
                id: id.clone(),
                uri,
                inputs,
                params,
                destination,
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
                    let (inputs, outputs) = crate::jack_io::list_ports(jack_client_of(&jack));
                    (
                        200,
                        format!(
                            "{{\"inputs\":{:?},\"outputs\":{:?}}}",
                            inputs, outputs
                        ),
                    )
                }
                None => (200, "{\"inputs\":[],\"outputs\":[]}".to_string()),
            }
        }
        ("POST", ["channels", name, "effects", id, "action"]) => {
            // Body: {"action": "record-start"|"record-stop", "path": "..."(opt)}
            let value: serde_json::Value = match serde_json::from_slice(body) {
                Ok(v) => v,
                Err(e) => return err(400, &e.to_string()),
            };
            let action = value["action"].as_str().unwrap_or("").to_string();
            let path = value["path"].as_str().map(|s| s.to_string());
            let mut eng = state.engine.lock().unwrap();
            match eng.effect_action(name, id, &action, path.as_deref()) {
                Ok(json) => (200, json),
                Err(e) => err(400, &e),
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
        std::thread::spawn(move || loop {
            std::thread::sleep(Duration::from_millis(25));
            // Best-effort lock; skip tick if busy.
            if let Ok(mut eng) = ticker_state.engine.try_lock() {
                if eng.is_shutdown() {
                    break;
                }
                eng.emit_levels(&ticker_state.telemetry);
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
