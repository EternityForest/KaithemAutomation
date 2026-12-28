//! JACK driver: owns the JACK client, registers per-channel ports,
//! reconciles external connections, and pumps audio through Leyline.
//!
//! Port naming mirrors the legacy mixer:
//!   <client>_<channel>_in:<n>        channel input (JACK sink)
//!   <client>_<channel>_out:<n>       channel output (JACK source)
//!   <client>_<channel>_send_<fx>:<n> send input (JACK source, fed by send fx)
//!
//! The graph's app channels are the concatenation of all channel
//! inputs (preset order), then app outputs: channel outputs followed
//! by send destinations (see graph::GraphIoLayout). External wiring
//! is reconciled by name on every preset change (control thread).

use crate::graph::{GraphIoLayout, GNode};
use crate::state::Preset;
use jack::{AudioIn, AudioOut, Client, ClientOptions, Control, Port};
use leyline::{Audio, Io};
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

pub struct JackHandler {
    audio: Audio<GNode>,
    in_ports: Vec<Port<AudioIn>>,
    out_ports: Vec<Port<AudioOut>>,
    num_inputs: usize,
    out_buffers: Vec<Vec<f32>>,
    shutdown: Arc<AtomicBool>,
    /// Per app-output-channel peak/rms of the last block (channel
    /// outputs are read from these by the telemetry thread).
    last_peak: Arc<std::sync::Mutex<Vec<f32>>>,
    last_rms: Arc<std::sync::Mutex<Vec<f32>>>,
    pub silent_blocks: Arc<std::sync::atomic::AtomicU64>,
}

impl jack::ProcessHandler for JackHandler {
    fn process(&mut self, _client: &Client, ps: &jack::ProcessScope) -> Control {
        let n_frames = ps.n_frames() as usize;
        let mut in_slices: Vec<&[f32]> = Vec::with_capacity(self.in_ports.len());
        for p in &self.in_ports {
            in_slices.push(p.as_slice(ps));
        }
        while in_slices.len() < self.num_inputs {
            in_slices.push(&[]);
        }
        if self.out_buffers.is_empty() || self.out_buffers[0].len() != n_frames {
            self.out_buffers = vec![vec![0.0f32; n_frames]; self.out_ports.len()];
        }
        {
            let mut out_slices: Vec<&mut [f32]> =
                self.out_buffers.iter_mut().map(|b| b.as_mut_slice()).collect();
            let io = Io::new(n_frames, &in_slices, &mut out_slices);
            self.audio.process(io);
        }
        let mut peak = vec![0.0f32; self.out_ports.len()];
        let mut rms = vec![0.0f32; self.out_ports.len()];
        for (i, p) in self.out_ports.iter_mut().enumerate() {
            let buf = &self.out_buffers[i];
            let mut s = 0.0f64;
            let mut pk = 0.0f32;
            for &x in buf.iter() {
                let a = x.abs();
                if a > pk {
                    pk = a;
                }
                s += (x as f64) * (x as f64);
            }
            peak[i] = pk;
            rms[i] = if n_frames > 0 { (s / n_frames as f64).sqrt() as f32 } else { 0.0 };
            p.as_mut_slice(ps).copy_from_slice(buf);
        }
        if let Ok(mut l) = self.last_peak.try_lock() {
            *l = peak;
        }
        if let Ok(mut l) = self.last_rms.try_lock() {
            *l = rms;
        }
        if self.shutdown.load(Ordering::Relaxed) {
            Control::Quit
        } else {
            Control::Continue
        }
    }
}

pub struct JackEngine {
    #[allow(dead_code)]
    client: Option<Client>,
    /// Port full names by logical key, e.g. "vox_in_0" -> "board_vox_in:0".
    port_names: HashMap<String, String>,
    shutdown: Arc<AtomicBool>,
    pub last_peak: Arc<std::sync::Mutex<Vec<f32>>>,
    pub last_rms: Arc<std::sync::Mutex<Vec<f32>>>,
    _async: jack::AsyncClient<(), JackHandler>,
}

fn sanitize(name: &str) -> String {
    name.chars()
        .map(|c| if c.is_alphanumeric() || c == '_' || c == '-' { c } else { '_' })
        .collect()
}

impl JackEngine {
    /// Register ports for `preset` and activate. JACK client name is
    /// the board name; JACK may suffix it if taken, so read back the
    /// real name for port prefixes.
    pub fn start(
        board_name: &str,
        preset: &Preset,
        layout: &GraphIoLayout,
        audio: Audio<GNode>,
        shutdown: Arc<AtomicBool>,
    ) -> Result<Self, String> {
        let (client, _status) = Client::new(board_name, ClientOptions::NO_START_SERVER)
            .map_err(|e| format!("jack client: {e}"))?;
        let real_name = client.name().to_string();
        let mut port_names: HashMap<String, String> = HashMap::new();
        let mut in_ports: Vec<Port<AudioIn>> = Vec::new();
        let mut out_ports: Vec<Port<AudioOut>> = Vec::new();

        for (name, ch) in &preset.channels {
            for i in 0..ch.channels {
                let pname = format!("{}_{}_in:{}", real_name, sanitize(name), i);
                let p = client
                    .register_port(&format!("{}_in:{}", sanitize(name), i), AudioIn::default())
                    .map_err(|e| e.to_string())?;
                port_names.insert(format!("{}_in_{}", name, i), pname);
                in_ports.push(p);
            }
        }
        for (name, ch) in &preset.channels {
            for i in 0..ch.channels {
                let pname = format!("{}_{}_out:{}", real_name, sanitize(name), i);
                let p = client
                    .register_port(&format!("{}_out:{}", sanitize(name), i), AudioOut::default())
                    .map_err(|e| e.to_string())?;
                port_names.insert(format!("{}_out_{}", name, i), pname);
                out_ports.push(p);
            }
        }
        for (name, ch) in &preset.channels {
            for fx in &ch.effects {
                if fx.uri == crate::state::URI_SEND {
                    for i in 0..ch.channels {
                        let pname = format!("{}_{}_send_{}:{}", real_name, sanitize(name), fx.id, i);
                        let p = client
                            .register_port(
                                &format!("{}_send_{}:{}", sanitize(name), fx.id, i),
                                AudioOut::default(),
                            )
                            .map_err(|e| e.to_string())?;
                        port_names.insert(format!("{}_send_{}_{}", name, fx.id, i), pname);
                        out_ports.push(p);
                    }
                }
            }
        }

        let last_peak = Arc::new(std::sync::Mutex::new(vec![0.0; out_ports.len()]));
        let last_rms = Arc::new(std::sync::Mutex::new(vec![0.0; out_ports.len()]));
        let handler = JackHandler {
            audio,
            in_ports,
            out_ports,
            num_inputs: layout.total_inputs as usize,
            out_buffers: Vec::new(),
            shutdown: Arc::clone(&shutdown),
            last_peak: Arc::clone(&last_peak),
            last_rms: Arc::clone(&last_rms),
            silent_blocks: Arc::new(std::sync::atomic::AtomicU64::new(0)),
        };
        let async_client = client
            .activate_async((), handler)
            .map_err(|e| format!("jack activate: {e}"))?;
        Ok(Self {
            client: None,
            port_names,
            shutdown,
            last_peak,
            last_rms,
            _async: async_client,
        })
    }

    pub fn client_name(&self) -> &str {
        self._async.as_client().name()
    }

    pub fn client(&self) -> &Client {
        self._async.as_client()
    }

    pub fn sample_rate(&self) -> u32 {
        self._async.as_client().sample_rate()
    }

    pub fn port_names(&self) -> &HashMap<String, String> {
        &self.port_names
    }

    /// Disconnect all of our ports, then connect per preset:
    ///   channel.input    "jack/<src>[|<src2>]" -> <chan>_in:<i>
    ///   channel.outputs  ["jack/<dst>", ...]  <- <chan>_out:<i>
    ///   send fx destination param             <- <chan>_send_<fx>:<i>
    /// "jack/" prefix is optional in stored values (legacy presets
    /// often omit it); a leading "jack/" is stripped if present.
    pub fn reconcile(&self, preset: &Preset) {
        let strip = |s: &str| s.strip_prefix("jack/").unwrap_or(s).to_string();

        // Desired connections: (src_name, dst_name).
        let mut desired: Vec<(String, String)> = Vec::new();
        for (name, ch) in &preset.channels {
            if let Some(input) = &ch.input {
                let srcs: Vec<String> = input.split('|').map(strip).collect();
                for i in 0..ch.channels as usize {
                    let src = srcs.get(i).or_else(|| srcs.first()).cloned().unwrap_or_default();
                    if let Some(dst) = self.port_names.get(&format!("{}_in_{}", name, i)) {
                        desired.push((src, dst.clone()));
                    }
                }
            }
            for (i, out) in ch.outputs.iter().enumerate() {
                if let Some(src) = self.port_names.get(&format!("{}_out_{}", name, i)) {
                    desired.push((src.clone(), strip(out)));
                }
            }
            for fx in &ch.effects {
                if fx.uri == crate::state::URI_SEND {
                    if let Some(dest) = &fx.destination {
                        for i in 0..ch.channels as usize {
                            if let Some(src) =
                                self.port_names.get(&format!("{}_send_{}_{}", name, fx.id, i))
                            {
                                desired.push((src.clone(), strip(dest)));
                            }
                        }
                    }
                }
            }
        }

        // Disconnect everything touching our ports (best effort).
        for full in self.port_names.values() {
            if let Some(port) = self.client().port_by_name(full) {
                if let Ok(conns) = port.get_connections() {
                    for other in conns {
                        let _ = self.client().disconnect_ports_by_name(full, &other);
                        let _ = self.client().disconnect_ports_by_name(&other, full);
                    }
                }
            }
        }
        for (src, dst) in desired {
            if !src.is_empty() && !dst.is_empty() {
                let _ = self.client().connect_ports_by_name(&src, &dst);
            }
        }
    }

    pub fn shutdown(&self) {
        self.shutdown.store(true, Ordering::Relaxed);
    }
}

/// List audio input/output port full names for the routing UI.
pub fn list_ports(client: &Client) -> (Vec<String>, Vec<String>) {
    let inputs = client.ports(None, None, jack::PortFlags::IS_INPUT);
    let outputs = client.ports(None, None, jack::PortFlags::IS_OUTPUT);
    (inputs, outputs)
}
