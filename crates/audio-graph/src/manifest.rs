//! Effect manifests: the frontend's single source of truth for how
//! to render controls. Native builtins, Faust builtins (Phase 4),
//! and external LV2 plugins all share this shape.
//!
//! Shape:
//! {
//!   "uri": "...", "name": "...",
//!   "controls": [
//!     {"index": n, "symbol": "...", "label": "...", "widget": "slider"|"select"|"toggle"|"button",
//!      "min": f, "max": f, "default": f, "unit": "...", "curve": "logarithmic"?,
//!      "options": [{"label": "...", "value": f}]?}
//!   ],
//!   "meters": [{"index": n, "symbol": "...", "label": "...", "min": f, "max": f, "unit": "..."}]
//! }

use crate::lv2host::{catalog, PluginInfo};
use crate::state::{URI_FADER, URI_PAN, URI_SEND, URI_VOLUME};
use serde_json::{json, Value};

fn mix_control() -> Value {
    json!({
        "index": 900,
        "symbol": "mix",
        "label": "Mix",
        "widget": "slider",
        "min": 0.0,
        "max": 1.0,
        "default": 1.0
    })
}

pub fn lv2_manifest(info: &PluginInfo) -> Value {
    let mut controls: Vec<Value> = Vec::new();
    for port in &info.ports {
        if port.is_latency {
            continue;
        }
        if port.is_control && port.is_input {
            let mut c = json!({
                "index": port.index,
                "symbol": port.symbol,
                "label": if port.name.is_empty() { port.symbol.clone() } else { port.name.clone() },
                "min": port.min,
                "max": port.max,
                "default": port.default,
            });
            if port.enumeration || !port.scale_points.is_empty() {
                c["widget"] = json!("select");
                let mut opts: Vec<Value> = port.scale_points.iter()
                    .map(|sp| json!({"label": sp.label, "value": sp.value}))
                    .collect();
                if opts.is_empty() {
                    // Enumeration without scale points: integer range.
                    opts.push(json!({"label": format!("{}", port.default as i32), "value": port.default}));
                }
                c["options"] = json!(opts);
            } else if port.integer && (port.max - port.min) <= 1.0 {
                c["widget"] = json!("toggle");
            } else {
                c["widget"] = json!("slider");
                if port.logarithmic {
                    c["curve"] = json!("logarithmic");
                }
                if port.integer {
                    c["integer"] = json!(true);
                }
            }
            if port.symbol == "mix" {
                // Framework `mix` (index 900) owns this address; the
                // plugin's own mix stays at its default.
                c["frameworkShadowed"] = json!(true);
            }
            controls.push(c);
        }
    }
    controls.push(mix_control());
    let meters: Vec<Value> = info.control_out_ports.iter().enumerate().filter_map(|(slot, pi)| {
        let p = info.ports.iter().find(|p| p.index == *pi)?;
        if p.is_latency {
            return None;
        }
        Some(json!({
            "index": slot,
            "symbol": p.symbol,
            "label": if p.name.is_empty() { p.symbol.clone() } else { p.name.clone() },
            "min": p.min,
            "max": p.max,
            "unit": "dB"
        }))
    }).collect();
    let audio_port = |idx: &usize| -> Value {
        let p = info.ports.iter().find(|p| p.index == *idx);
        json!({
            "index": idx,
            "symbol": p.map(|p| p.symbol.clone()).unwrap_or_default(),
            "name": p.map(|p| if p.name.is_empty() { p.symbol.clone() } else { p.name.clone() }).unwrap_or_default(),
            "designation": p.and_then(|p| p.designation.clone()),
        })
    };
    let kind = if info.is_midi_only() {
        "midi-processor"
    } else if info.is_instrument() {
        "instrument"
    } else if !info.has_audio() && !info.midi_out_ports.is_empty() {
        "midi-generator"
    } else if info.has_midi() {
        "audio+midi"
    } else {
        "audio"
    };
    json!({
        "uri": info.uri,
        "name": info.name,
        "source": "lv2",
        "kind": kind,
        "audioIn": info.audio_in_ports.len(),
        "audioOut": info.audio_out_ports.len(),
        "midiIn": info.midi_in_ports.len(),
        "midiOut": info.midi_out_ports.len(),
        "audioInputs": info.audio_in_ports.iter().map(audio_port).collect::<Vec<_>>(),
        "audioOutputs": info.audio_out_ports.iter().map(audio_port).collect::<Vec<_>>(),
        "midiInputs": info.midi_in_ports.iter().map(audio_port).collect::<Vec<_>>(),
        "midiOutputs": info.midi_out_ports.iter().map(audio_port).collect::<Vec<_>>(),
        "latencyPort": info.latency_port,
        "supported": info.supported,
        "unsupportedReason": info.unsupported_reason,
        "controls": controls,
        "meters": meters,
    })
}

pub fn faust_manifest(spec: &crate::faustfx::FaustSpec) -> Value {
    use crate::faust_shim::WidgetKind;
    let mut controls: Vec<Value> = Vec::new();
    for c in &spec.controls {
        let mut m = json!({
            "index": c.index,
            "symbol": c.label,
            "label": c.label,
            "min": c.min,
            "max": c.max,
            "default": c.init,
        });
        match c.kind {
            WidgetKind::Button => {
                m["widget"] = json!("button");
            }
            WidgetKind::CheckButton => {
                m["widget"] = json!("toggle");
            }
            _ => {
                m["widget"] = json!("slider");
                if crate::faustfx::is_log_symbol(&c.label) {
                    m["curve"] = json!("logarithmic");
                }
                if c.step >= 1.0 && c.min.fract() == 0.0 && c.max.fract() == 0.0 {
                    m["integer"] = json!(true);
                }
            }
        }
        if c.label == "mix" {
            m["frameworkShadowed"] = json!(true);
        }
        controls.push(m);
    }
    controls.push(mix_control());
    let meters: Vec<Value> = spec.meters.iter().enumerate().map(|(slot, m)| {
        json!({
            "index": slot,
            "symbol": m.label,
            "label": m.label,
            "min": m.min,
            "max": m.max,
            "unit": "dB"
        })
    }).collect();
    let faust_ports = |n: i32, kind: &str| -> Vec<Value> {
        (0..n)
            .map(|i| json!({"index": i, "symbol": format!("{kind}{i}"), "name": format!("{kind} {}", i + 1)}))
            .collect()
    };
    json!({
        "uri": spec.uri,
        "name": spec.name,
        "source": "faust",
        "audioIn": spec.dsp_inputs,
        "audioOut": spec.dsp_outputs,
        "audioInputs": faust_ports(spec.dsp_inputs, "in"),
        "audioOutputs": faust_ports(spec.dsp_outputs, "out"),
        "controls": controls,
        "meters": meters,
    })
}

pub fn manifest_for(uri: &str) -> Option<Value> {
    let mix_control = mix_control();
    match uri {
        URI_VOLUME => Some(json!({
            "uri": uri, "name": "Volume", "source": "native",
            "controls": [
                {"index": 0, "symbol": "level_db", "label": "Level", "widget": "slider",
                 "min": -60.0, "max": 12.0, "default": 0.0, "unit": "dB"},
                mix_control
            ],
            "meters": []
        })),
        URI_FADER => Some(json!({
            "uri": uri, "name": "Fader", "source": "native",
            "controls": [
                {"index": 0, "symbol": "level_db", "label": "Fader", "widget": "slider",
                 "min": -60.0, "max": 12.0, "default": 0.0, "unit": "dB"},
                mix_control
            ],
            "meters": []
        })),
        URI_PAN => Some(json!({
            "uri": uri, "name": "Pan", "source": "native",
            "controls": [
                {"index": 0, "symbol": "balance", "label": "Balance", "widget": "slider",
                 "min": -1.0, "max": 1.0, "default": 0.0},
                mix_control
            ],
            "meters": []
        })),
        URI_SEND => Some(json!({
            "uri": uri, "name": "Send", "source": "native",
            "controls": [
                {"index": 0, "symbol": "level_db", "label": "Send Level", "widget": "slider",
                 "min": -60.0, "max": 12.0, "default": -60.0, "unit": "dB"},
                {"index": 1, "symbol": "destination", "label": "Destination", "widget": "jackdest",
                 "default": ""}
            ],
            "meters": []
        })),
        crate::state::URI_SPLIT_MULTICHANNEL => Some(json!({
            "uri": uri, "name": "Split Multichannel", "source": "native",
            // Port counts follow the host channel width at graph build,
            // so the frontend derives them from the channel (dynamicPorts).
            "audioIn": 0, "audioOut": 0, "dynamicPorts": true,
            "controls": [mix_control],
            "meters": []
        })),
        crate::state::URI_COMBINE_MULTICHANNEL => Some(json!({
            "uri": uri, "name": "Combine Multichannel", "source": "native",
            "audioIn": 0, "audioOut": 0, "dynamicPorts": true,
            "controls": [mix_control],
            "meters": []
        })),
        crate::bungee::URI_PITCH => Some(json!({
            "uri": uri, "name": "Pitch Shifter (Bungee)", "source": "native",
            "controls": [
                {"index": 0, "symbol": "semitones", "label": "Pitch", "widget": "slider",
                 "min": -24.0, "max": 24.0, "default": 0.0, "unit": "st"},
                mix_control
            ],
            "meters": []
        })),
        _ => {
            if let Some(spec) = crate::faustfx::spec_for(uri) {
                return Some(faust_manifest(spec));
            }
            let cat = catalog()?;
            let info = cat.info(uri)?;
            Some(lv2_manifest(&info))
        }
    }
}

/// Effects-list JSON cached per catalog generation. `list_effects_json`
/// must stay cheap: the UI polls effects while a scan runs, and the
/// supervisor reads it during state pushes.
static EFFECTS_CACHE: std::sync::Mutex<Option<(u64, String)>> = std::sync::Mutex::new(None);

pub fn list_effects_json() -> String {
    let generation = crate::lv2host::catalog()
        .map(|c| c.generation())
        .unwrap_or(0);
    if let Some((gen, body)) = EFFECTS_CACHE.lock().unwrap().as_ref() {
        if *gen == generation {
            return body.clone();
        }
    }
    let uris = [
        URI_VOLUME,
        URI_FADER,
        URI_PAN,
        URI_SEND,
        crate::state::URI_SPLIT_MULTICHANNEL,
        crate::state::URI_COMBINE_MULTICHANNEL,
        crate::bungee::URI_PITCH,
    ];
    let mut manifests: Vec<Value> = uris.iter().filter_map(|u| manifest_for(u)).collect();
    for spec in crate::faustfx::all_specs() {
        manifests.push(faust_manifest(spec));
    }
    if let Some(cat) = crate::lv2host::catalog() {
        for info in cat.all_infos() {
            if info.supported {
                manifests.push(lv2_manifest(&info));
            }
        }
    }
    let scan = serde_json::to_value(crate::lv2host::scan_status()).unwrap_or(Value::Null);
    let body = serde_json::to_string(&json!({
        "effects": manifests,
        "scan": scan,
        "catalogGeneration": generation,
    }))
    .unwrap_or_else(|_| "{}".into());
    *EFFECTS_CACHE.lock().unwrap() = Some((generation, body.clone()));
    body
}

pub fn manifest_json(uri: &str) -> String {
    match manifest_for(uri) {
        Some(m) => serde_json::to_string(&m).unwrap_or_else(|_| "{}".into()),
        None => "{}".to_string(),
    }
}
