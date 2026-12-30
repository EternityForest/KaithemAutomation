//! Engine orchestration: preset state <-> Leyline graph <-> JACK.
//!
//! The control thread (REST handlers) owns `Engine`. Graph changes
//! republish a full Description (Leyline keeps node state across
//! publishes by NodeId). Parameter-only changes go through
//! `Control::set_param` without a rebuild.

use crate::graph::{build_description, carried_params, GNode, GraphIoLayout};
use crate::jack_io::JackEngine;
use crate::state::{Preset, URI_PAN, URI_VOLUME};
use crate::telemetry::TelemetrySender;
use leyline::{Change, Control as LeylineControl, Time, When};
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

pub struct Engine {
    pub preset: Preset,
    control: Option<LeylineControl<GNode>>,
    pub jack: Option<Arc<JackEngine>>,
    pub layout: GraphIoLayout,
    board_name: String,
    sample_rate: Option<u32>,
    recorders: HashMap<String, Arc<crate::recorder::RecorderControl>>,
    taps: crate::monitor::TapMap,
    midi_queues: crate::midi::MidiQueueMap,
    shutdown: Arc<AtomicBool>,
    /// Last telemetry emission per channel id (rate policy).
    last_level_at: HashMap<u32, Instant>,
    last_level_db: HashMap<u32, f32>,
    quiet_since: HashMap<u32, Instant>,
}

impl Engine {
    pub fn new(board_name: String) -> Self {
        Self {
            preset: Preset::default(),
            control: None,
            jack: None,
            layout: GraphIoLayout::default(),
            board_name,
            sample_rate: None,
            recorders: HashMap::new(),
            taps: HashMap::new(),
            midi_queues: HashMap::new(),
            shutdown: Arc::new(AtomicBool::new(false)),
            last_level_at: HashMap::new(),
            last_level_db: HashMap::new(),
            quiet_since: HashMap::new(),
        }
    }

    pub fn board_name(&self) -> &str {
        &self.board_name
    }

    pub fn has_preset_content(&self) -> bool {
        !self.preset.channels.is_empty()
    }

    pub fn sample_rate(&self) -> Option<u32> {
        self.sample_rate
    }

    pub fn shutdown_flag(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.shutdown)
    }

    /// (Re)build the Leyline engine + JACK from the current preset.
    /// Called when the preset structure changes (channels/effects).
    /// JACK is started once; later structural changes require an
    /// engine restart for port-count changes (noted as limitation;
    /// per-channel port (un)registration lands with Phase 6 supervisor
    /// restart policy).
    pub fn rebuild_graph(&mut self) -> Result<(), String> {
        // Sample rate known after first JACK start; probe on first build.
        let rate = self.sample_rate.unwrap_or_else(|| {
            probe_sample_rate(&self.board_name).unwrap_or(48_000)
        });
        let (mut desc, layout) =
            build_description(&self.preset, rate, &mut self.recorders, &mut self.taps, &mut self.midi_queues)?;
        let carried = carried_params(&self.preset, &layout);
        for (node, index, value) in &carried {
            desc.set_initial_param(*node, *index, *value);
        }

        if self.control.is_none() {
            let rate = probe_sample_rate(&self.board_name)?;
            self.sample_rate = Some(rate);
            let mut config = leyline::Config::new(rate, 8192);
            // Generous fixed app-IO caps: channel add/remove must be
            // in-process (no restart), so size once for up to 128
            // channels in and out and let layouts use subsets.
            config.input_channels = 128;
            config.output_channels = 128;
            let (control, audio) = leyline::new::<GNode>(config).map_err(|e| e.to_string())?;
            self.control = Some(control);
            let jack = JackEngine::start(
                &self.board_name,
                &self.preset,
                &layout,
                audio,
                Arc::clone(&self.shutdown),
            )?;
            self.jack = Some(Arc::new(jack));
        }
        self.layout = layout.clone();

        for (node, index, value) in carried_params(&self.preset, &layout) {
            desc.set_param(node, index, value);
        }
        if let Some(control) = self.control.as_mut() {
            control.publish(desc, When::Asap).map_err(|e| e.to_string())?;
        }
        if let Some(jack) = self.jack.clone() {
            jack.sync_ports(&self.preset, &layout)?;
            jack.reconcile(&self.preset);
        }
        Ok(())
    }

    /// Apply parameter changes by address, e.g.
    /// "channel/vox/effect/e1/level_db" -> -6.0. Returns count applied.
    /// Param-only changes never rebuild the graph (except `destination`
    /// on sends, which affects JACK wiring only).
    pub fn set_params(&mut self, params: &HashMap<String, f64>) -> Result<usize, String> {
        let mut applied = 0usize;
        let mut wiring_changed = false;
        for (addr, value) in params {
            let parsed = crate::state::parse_address(addr).ok_or_else(|| format!("bad address {addr}"))?;
            match parsed {
                crate::state::Address::EffectInput { channel, effect, port } => {
                    let ch = self
                        .preset
                        .get_channel_mut(&channel)
                        .ok_or_else(|| format!("unknown channel {channel}"))?;
                    let fx = ch
                        .effects
                        .iter_mut()
                        .find(|e| e.id == effect)
                        .ok_or_else(|| format!("unknown effect {effect}"))?;
                    fx.params.insert(port.clone(), *value);
                    let _ = ch;
                    applied += 1;
                    // Push to Leyline: native params, framework mix,
                    // or LV2 control by symbol.
                    if let Some(control) = self.control.as_mut() {
                        let eff_addr = format!("channel/{channel}/effect/{effect}");
                        if let Some(&(eff_node, mix_node)) = self.layout.effect_nodes.get(&eff_addr) {
                            let uri = fx_uri(&self.preset, &channel, &effect);
                            let mut pushed = false;
                            match (uri.as_str(), port.as_str()) {
                                (URI_VOLUME, "level_db") | (crate::state::URI_FADER, "level_db") | (crate::state::URI_SEND, "level_db") => {
                                    let _ = control.set_param(eff_node, 0, Change::Step(*value), Time::Now);
                                    pushed = true;
                                }
                                (URI_PAN, "balance") => {
                                    let _ = control.set_param(eff_node, 0, Change::Step(*value), Time::Now);
                                    pushed = true;
                                }
                                (crate::bungee::URI_PITCH, "semitones") => {
                                    let _ = control.set_param(eff_node, 0, Change::Step(*value), Time::Now);
                                    pushed = true;
                                }
                                (_, "mix") => {
                                    if let Some(mn) = mix_node {
                                        let _ = control.set_param(mn, 0, Change::Step(*value), Time::Now);
                                        pushed = true;
                                    }
                                }
                                _ => {}
                            }
                            if !pushed {
                                // Faust or LV2 symbol -> control index.
                                if let Some(spec) = crate::faustfx::spec_for(&uri) {
                                    for (pos, c) in spec.controls.iter().enumerate() {
                                        if c.label == port {
                                            let _ = control.set_param(eff_node, pos as leyline::ParamIndex, Change::Step(*value), Time::Now);
                                            break;
                                        }
                                    }
                                } else if let Some(cat) = crate::lv2host::catalog() {
                                    if let Some(info) = cat.info(&uri) {
                                        for (pos, port_idx) in info.control_in_ports.iter().enumerate() {
                                            if let Some(p) = info.ports.iter().find(|p| p.index == *port_idx) {
                                                if p.symbol == port {
                                                    let _ = control.set_param(eff_node, pos as leyline::ParamIndex, Change::Step(*value), Time::Now);
                                                    break;
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    if port == "destination" {
                        wiring_changed = true;
                    }
                }
                crate::state::Address::EffectOutput { channel, effect } => {
                    // "<effect>/output" style param writes target the
                    // framework mix of that effect.
                    let eff_addr = format!("channel/{channel}/effect/{effect}");
                    if let Some(&(_, Some(mix_node))) = self.layout.effect_nodes.get(&eff_addr) {
                        if let Some(control) = self.control.as_mut() {
                            let _ = control.set_param(mix_node, 0, Change::Step(*value), Time::Now);
                        }
                        applied += 1;
                    }
                }
                crate::state::Address::ChannelOutput { channel } => {
                    // Fader convenience: "channel/<n>/output" writes the
                    // fader_db of the channel (applied via rebuild of
                    // the implicit fader). Stored on channel state.
                    if let Some(ch) = self.preset.get_channel_mut(&channel) {
                        ch.fader_db = *value;
                        applied += 1;
                        wiring_changed = false; // handled below via fader push
                        self.push_fader(&channel, *value);
                    }
                }
                _ => return Err(format!("address not settable: {addr}")),
            }
        }
        if wiring_changed {
            if let Some(jack) = self.jack.clone() {
                jack.reconcile(&self.preset);
            }
        }
        Ok(applied)
    }

    fn push_fader(&mut self, channel: &str, db: f64) {
        // The fader is an explicit effect in presets produced by the
        // translator/UI. If present, push its level_db directly.
        let Some(ch) = self.preset.get_channel(channel) else { return };
        let fader_id = ch
            .effects
            .iter()
            .find(|e| e.uri == crate::state::URI_FADER)
            .map(|e| e.id.clone());
        if let Some(fid) = fader_id {
            let eff_addr = format!("channel/{channel}/effect/{fid}");
            if let Some(&(node, _)) = self.layout.effect_nodes.get(&eff_addr) {
                if let Some(control) = self.control.as_mut() {
                    let _ = control.set_param(node, 0, Change::Step(db), Time::Now);
                }
            }
        }
    }

    /// Emit level telemetry for all channels. Called from a control
    /// thread ticker (REST server idle loop or supervisor-driven).
    /// Rate policy: ~20 Hz while audible/recently audible; ~1 Hz
    /// after a channel has been silent with no live output for
    /// several seconds. Never blocks: TelemetrySender drops on full.
    pub fn emit_levels(&mut self, telemetry: &Arc<Mutex<TelemetrySender>>) {
        let Some(jack) = self.jack.clone() else { return };
        let peaks = jack.last_peak.lock().map(|g| g.clone()).unwrap_or_default();
        let rmss = jack.last_rms.lock().map(|g| g.clone()).unwrap_or_default();
        let now = Instant::now();
        let mut sender = match telemetry.lock() {
            Ok(g) => g,
            Err(_) => return,
        };
        // Channel output bases in app-output order: peaks index by
        // app output channel. Channel -> base from layout.
        for (name, base) in &self.layout.channel_output_base {
            let ch_count = self
                .preset
                .get_channel(name)
                .map(|c| c.channels as usize)
                .unwrap_or(0);
            let mut peak = 0.0f32;
            let mut sumsq = 0.0f64;
            for i in 0..ch_count {
                let idx = (*base as usize) + i;
                if let Some(p) = peaks.get(idx) {
                    peak = peak.max(*p);
                }
                if let Some(r) = rmss.get(idx) {
                    sumsq += (*r as f64) * (*r as f64);
                }
            }
            let rms = (sumsq / ch_count.max(1) as f64).sqrt() as f32;
            let peak_db = lin_to_db(peak);
            let rms_db = lin_to_db(rms);
            let cid = *self.layout.channel_ids.get(name).unwrap_or(&0);
            let audible = peak > 1e-5;
            if audible {
                self.quiet_since.remove(&cid);
            } else {
                self.quiet_since.entry(cid).or_insert(now);
            }
            let quiet_for = self
                .quiet_since
                .get(&cid)
                .map(|t| now.duration_since(*t))
                .unwrap_or_default();
            let interval = if quiet_for.as_secs() >= 3 {
                std::time::Duration::from_secs(1)
            } else {
                std::time::Duration::from_millis(50)
            };
            let due = self
                .last_level_at
                .get(&cid)
                .map(|t| now.duration_since(*t) >= interval)
                .unwrap_or(true);
            let changed = self.last_level_db.get(&cid).map(|v| (*v - peak_db).abs() > 0.1).unwrap_or(true);
            if due || changed {
                sender.send_level(cid, peak_db, rms_db);
                self.last_level_at.insert(cid, now);
                self.last_level_db.insert(cid, peak_db);
            }
        }
        // LV2 meter telemetry (type 2): {effect_hash: u32, slot: u16, value: f32}
        for (addr, meters_arc) in &self.layout.effect_meters {
            let values = match meters_arc.lock() {
                Ok(g) => g.clone(),
                Err(_) => continue,
            };
            let hash = addr_hash(addr);
            for (slot, v) in values.iter().enumerate() {
                let mut payload = [0u8; 10];
                payload[0..4].copy_from_slice(&hash.to_le_bytes());
                payload[4..6].copy_from_slice(&(slot as u16).to_le_bytes());
                payload[6..10].copy_from_slice(&v.to_le_bytes());
                sender.send(crate::telemetry::TYPE_METER, &payload);
            }
        }
    }

    pub fn request_shutdown(&self) {
        self.shutdown.store(true, Ordering::Relaxed);
    }

    /// Start/stop a top-level recorder by name. `path` (start only) is
    /// the absolute first-segment file path, resolved by the Python
    /// supervisor (module dir + recordings/<name>/YYYY/MM/ scheme).
    /// Returns a JSON string result for the REST layer.
    pub fn recorder_action(
        &mut self,
        name: &str,
        action: &str,
        path: Option<&str>,
    ) -> Result<String, String> {
        let key = format!("recorder/{name}");
        let ctl = self
            .layout
            .recorders
            .get(&key)
            .cloned()
            .or_else(|| self.recorders.get(&key).cloned())
            .ok_or_else(|| format!("no recorder at {key}"))?;
        let rec = self
            .preset
            .get_recorder(name)
            .ok_or_else(|| format!("unknown recorder {name}"))?
            .clone();
        let sr = self.sample_rate.unwrap_or(48_000);
        match action {
            "start" => {
                let p = path
                    .ok_or_else(|| "missing path for recorder start".to_string())?
                    .to_string();
                if let Some(parent) = std::path::Path::new(&p).parent() {
                    let _ = std::fs::create_dir_all(parent);
                }
                let now_ms = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .map(|d| d.as_millis() as i64)
                    .unwrap_or(0);
                let format = crate::recorder::RecorderFormat::parse(&rec.format)?;
                let config = crate::recorder::RecorderConfig {
                    name: name.to_string(),
                    sample_rate: sr,
                    channels: rec.channels.max(1) as usize,
                    format,
                    bitrate_kbps: rec.bitrate_kbps.max(8),
                    vbr: rec.vbr,
                    split_frames: if rec.split_minutes > 0 {
                        Some(rec.split_minutes as u64 * 60 * sr as u64)
                    } else {
                        None
                    },
                    start_epoch_ms: now_ms,
                };
                let started = ctl.start(&p, &config)?;
                Ok(serde_json::json!({
                    "ok": true,
                    "action": "start",
                    "path": started,
                    "startedEpochMs": now_ms,
                })
                .to_string())
            }
            "stop" => {
                // Tolerate a writer that already exited on error:
                // report status instead of failing the stop.
                match ctl.stop() {
                    Ok(stats) => Ok(serde_json::json!({
                        "ok": true,
                        "action": "stop",
                        "path": stats.path,
                        "frames": stats.frames,
                        "droppedBlocks": stats.dropped_blocks,
                        "segments": stats.segments.iter().map(|s| serde_json::json!({
                            "path": s.path,
                            "frames": s.frames,
                            "startEpochMs": s.start_epoch_ms,
                        })).collect::<Vec<_>>(),
                    })
                    .to_string()),
                    Err(e) if e == "not recording" => Ok(self.recorder_status_json(name, &ctl)),
                    Err(e) => Err(e),
                }
            }
            _ => Err(format!("unknown action {action}")),
        }
    }

    pub fn recorder_status(&mut self, name: &str) -> Result<String, String> {
        let key = format!("recorder/{name}");
        let ctl = self
            .layout
            .recorders
            .get(&key)
            .cloned()
            .or_else(|| self.recorders.get(&key).cloned())
            .ok_or_else(|| format!("no recorder at {key}"))?;
        Ok(self.recorder_status_json(name, &ctl))
    }

    fn recorder_status_json(
        &self,
        name: &str,
        ctl: &crate::recorder::RecorderControl,
    ) -> String {
        let st = ctl.status();
        serde_json::json!({
            "ok": true,
            "name": name,
            "recording": st.recording,
            "framesWritten": st.frames_written,
            "droppedBlocks": st.dropped_blocks,
            "currentPath": st.current_path,
            "error": st.error,
            "startedEpochMs": if st.started_epoch_ms > 0 { Some(st.started_epoch_ms) } else { None },
            "sampleRate": st.sample_rate,
            "channels": st.channels,
            "segments": st.segments.iter().map(|s| serde_json::json!({
                "path": s.path,
                "frames": s.frames,
                "startEpochMs": s.start_epoch_ms,
            })).collect::<Vec<_>>(),
        })
        .to_string()
    }

    pub fn is_shutdown(&self) -> bool {
        self.shutdown.load(Ordering::Relaxed)
    }

    /// Inject MIDI events into a graph target queue (virtual
    /// piano). Targets are queue addresses:
    /// `channel/<n>/midi`, `.../effect/<id>/midi-in<N>`, or
    /// `jack-midi/<port>` for external-source queues. Ephemeral:
    /// nothing here is stored in the preset.
    pub fn inject_midi(
        &self,
        target: &str,
        events: &[crate::midi::MidiEvent],
    ) -> Result<usize, String> {
        let queue = self
            .layout
            .midi_queues
            .get(target)
            .cloned()
            .or_else(|| self.midi_queues.get(target).cloned())
            .ok_or_else(|| format!("unknown midi target {target}"))?;
        // Timestamp at the current engine frame so events land
        // in the next block or two, not at time zero.
        let now_frame = self
            .jack
            .as_ref()
            .map(|j| j.frame_counter())
            .unwrap_or(0);
        let mut pushed = 0usize;
        for ev in events {
            queue.push(now_frame, *ev);
            pushed += 1;
        }
        Ok(pushed)
    }
}

fn addr_hash(addr: &str) -> u32 {
    let mut h: u32 = 0x811c_9dc5;
    for b in addr.bytes() {
        h ^= b as u32;
        h = h.wrapping_mul(0x0100_0193);
    }
    h
}

fn fx_uri(preset: &Preset, channel: &str, effect: &str) -> String {
    preset
        .find_effect(channel, effect)
        .map(|e| e.uri.clone())
        .unwrap_or_default()
}

fn lin_to_db(x: f32) -> f32 {
    if x <= 1e-9 {
        -99.0
    } else {
        20.0 * x.log10()
    }
}

/// Open a temporary JACK client to learn the server sample rate.
/// (Leyline needs the rate before activation; JACK itself is the
/// only authority.)
fn probe_sample_rate(board_name: &str) -> Result<u32, String> {
    // During supervisor restarts the previous client may still be
    // tearing down in PipeWire, making jack_get_sample_rate return
    // -1 (4294967295 as u32). Retry briefly and validate the range
    // Leyline accepts instead of propagating garbage.
    let mut last_err = String::new();
    for attempt in 0..20 {
        let probe_name = format!("{}_probe{}", board_name, attempt);
        match jack::Client::new(&probe_name, jack::ClientOptions::NO_START_SERVER) {
            Ok((client, _status)) => {
                let sr = client.sample_rate();
                if (8_000..=192_000).contains(&sr) {
                    return Ok(sr);
                }
                last_err = format!("probe sample rate {sr} out of range");
            }
            Err(e) => last_err = format!("jack probe: {e}"),
        }
        std::thread::sleep(std::time::Duration::from_millis(200));
    }
    Err(last_err)
}
