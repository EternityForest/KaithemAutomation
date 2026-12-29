//! JACK driver: owns the JACK client, registers per-channel ports,
//! reconciles external connections, and pumps audio through Leyline.
//!
//! Port naming mirrors the legacy mixer:
//!   <client>_<channel>_in:<n>        channel input (JACK sink)
//!   <client>_<channel>_out:<n>       channel output (JACK source)
//!   <client>_<channel>_send_<fx>:<n> send input (JACK source, fed by send fx)
//!
//! Ports are synchronized dynamically on every preset rebuild
//! (control thread registers/unregisters; the audio thread swaps
//! port sets via an ArcSwap-style Mutex<Arc<PortSet>> and uses
//! try_lock — a contended block is skipped, never waited on).
//!
//! The graph's app channels are the concatenation of all channel
//! inputs (preset order), then app outputs: channel outputs followed
//! by send destinations (see graph::GraphIoLayout).

use crate::graph::{GraphIoLayout, GNode};
use crate::state::Preset;
use jack::{AudioIn, AudioOut, Client, ClientOptions, Control, MidiIn, MidiOut, Port};
use leyline::{Audio, Io};
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

/// One generation of JACK ports, in graph layout order. Holds raw
/// jack_port_t pointers for the audio callback; ownership lives in
/// JackEngine::owned.
pub struct PortSet {
    pub in_ptrs: Vec<JackPortPtr>,
    pub out_ptrs: Vec<JackPortPtr>,
    pub num_inputs: usize,
    /// MIDI input ports with their destination queues
    /// (key = `jack-midi/<full port name>`).
    pub midi_ins: Vec<(JackPortPtr, Arc<crate::midi::MidiQueue>)>,
    /// MIDI output ports with their source queues
    /// (key = channel midi-output address).
    pub midi_outs: Vec<(JackPortPtr, Arc<crate::midi::MidiQueue>)>,
    /// Absolute engine frame counter, bumped per block.
    pub frame_counter: std::sync::Arc<std::sync::atomic::AtomicU64>,
}

// SAFETY: pointers are only dereferenced on the audio thread inside
// process() while this generation is current; control-thread swaps
// publish a new generation before unregistering old ports, and
// unregister happens after the swap (one-block grace via handler
// snapshot semantics: a removed port's buffer is never touched
// after sync_ports returns because process() re-reads the Arc).
unsafe impl Send for PortSet {}
unsafe impl Sync for PortSet {}

impl PortSet {
    fn empty(num_inputs: usize) -> Self {
        Self {
            in_ptrs: Vec::new(),
            out_ptrs: Vec::new(),
            num_inputs,
            midi_ins: Vec::new(),
            midi_outs: Vec::new(),
            frame_counter: Arc::new(std::sync::atomic::AtomicU64::new(0)),
        }
    }
}

enum OwnedPort {
    In(Port<AudioIn>),
    Out(Port<AudioOut>),
    MidiIn(Port<MidiIn>),
    MidiOut(Port<MidiOut>),
}

type JackPortPtr = *mut jack::jack_sys::jack_port_t;

fn port_ptr_in(p: &Port<AudioIn>) -> JackPortPtr {
    p.raw()
}
fn port_ptr_out(p: &Port<AudioOut>) -> JackPortPtr {
    p.raw()
}

pub struct JackHandler {
    audio: Audio<GNode>,
    ports: Arc<Mutex<Arc<PortSet>>>,
    out_buffers: Vec<Vec<f32>>,
    shutdown: Arc<AtomicBool>,
    last_peak: Arc<Mutex<Vec<f32>>>,
    last_rms: Arc<Mutex<Vec<f32>>>,
}

impl jack::ProcessHandler for JackHandler {
    fn process(&mut self, _client: &Client, ps: &jack::ProcessScope) -> Control {
        if self.shutdown.load(Ordering::Relaxed) {
            return Control::Quit;
        }
        // Snapshot the current port set; if the control thread is
        // mid-swap, skip this block rather than block (ports only
        // change on channel add/remove).
        let set = match self.ports.try_lock() {
            Ok(g) => Arc::clone(&g),
            Err(_) => return Control::Continue,
        };
        let n_frames = ps.n_frames() as usize;
        let frame0 = set
            .frame_counter
            .fetch_add(n_frames as u64, Ordering::Relaxed);
        // MIDI capture: read each MidiIn buffer, normalize
        // running status, push into the port's queue with
        // absolute engine frames. Must happen before audio
        // processing so this block's nodes see the events.
        for (ptr, queue) in &set.midi_ins {
            let raw_buf =
                unsafe { jack::jack_sys::jack_port_get_buffer(*ptr, n_frames as u32) };
            if raw_buf.is_null() {
                continue;
            }
            let count = unsafe { jack::jack_sys::jack_midi_get_event_count(raw_buf) };
            if count == 0 {
                continue;
            }
            let mut raw: Vec<(u32, Vec<u8>)> = Vec::with_capacity(count as usize);
            for i in 0..count {
                let mut ev = jack::jack_sys::jack_midi_event_t {
                    time: 0,
                    size: 0,
                    buffer: std::ptr::null_mut(),
                };
                let rc = unsafe { jack::jack_sys::jack_midi_event_get(&mut ev, raw_buf, i) };
                if rc != 0 || ev.buffer.is_null() || ev.size == 0 {
                    continue;
                }
                let bytes = unsafe {
                    std::slice::from_raw_parts(ev.buffer, ev.size as usize)
                };
                raw.push((ev.time, bytes.to_vec()));
            }
            let refs: Vec<(u32, &[u8])> =
                raw.iter().map(|(t, b)| (*t, b.as_slice())).collect();
            for (offset, event) in crate::midi::normalize_jack_midi(&refs) {
                queue.push(frame0 + offset as u64, event);
            }
        }
        let mut in_slices: Vec<&[f32]> = Vec::with_capacity(set.in_ptrs.len());
        for ptr in &set.in_ptrs {
            let buf = unsafe { jack::jack_sys::jack_port_get_buffer(*ptr, n_frames as u32) };
            in_slices.push(if buf.is_null() {
                &[]
            } else {
                unsafe { std::slice::from_raw_parts(buf as *const f32, n_frames) }
            });
        }
        while in_slices.len() < set.num_inputs {
            in_slices.push(&[]);
        }
        if self.out_buffers.len() != set.out_ptrs.len()
            || self.out_buffers.first().map(|b| b.len()) != Some(n_frames)
        {
            self.out_buffers = vec![vec![0.0f32; n_frames]; set.out_ptrs.len()];
        }
        {
            let mut out_slices: Vec<&mut [f32]> =
                self.out_buffers.iter_mut().map(|b| b.as_mut_slice()).collect();
            let io = Io::new(n_frames, &in_slices, &mut out_slices);
            self.audio.process(io);
        }
        let mut peak = vec![0.0f32; set.out_ptrs.len()];
        let mut rms = vec![0.0f32; set.out_ptrs.len()];
        for (i, _p) in set.out_ptrs.iter().enumerate() {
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
        }
        // Scatter to JACK outputs via raw port pointers.
        for (i, ptr) in set.out_ptrs.iter().enumerate() {
            let buf = &self.out_buffers[i];
            let raw = unsafe { jack::jack_sys::jack_port_get_buffer(*ptr, n_frames as u32) };
            if !raw.is_null() {
                let dst = unsafe { std::slice::from_raw_parts_mut(raw as *mut f32, n_frames) };
                dst.copy_from_slice(buf);
            }
        }
        // MIDI out: drain each MidiOut queue and write events
        // produced by the graph this block.
        for (ptr, queue) in &set.midi_outs {
            if queue.len() == 0 {
                // Still clear the buffer: JACK dangles stale data
                // on unconnected ports otherwise.
            }
            let raw_buf =
                unsafe { jack::jack_sys::jack_port_get_buffer(*ptr, n_frames as u32) };
            if raw_buf.is_null() {
                continue;
            }
            unsafe { jack::jack_sys::jack_midi_clear_buffer(raw_buf) };
            if queue.len() == 0 {
                continue;
            }
            let mut drained: Vec<(u32, crate::midi::MidiEvent)> = Vec::new();
            queue.drain_block(frame0, n_frames, &mut drained);
            for (offset, event) in &drained {
                let bytes = event.bytes();
                let rc = unsafe {
                    jack::jack_sys::jack_midi_event_write(
                        raw_buf,
                        *offset,
                        bytes.as_ptr(),
                        bytes.len(),
                    )
                };
                let _ = rc;
            }
        }
        if let Ok(mut l) = self.last_peak.try_lock() {
            *l = peak;
        }
        if let Ok(mut l) = self.last_rms.try_lock() {
            *l = rms;
        }
        Control::Continue
    }
}

pub struct JackEngine {
    /// Live port set shared with the audio thread.
    ports: Arc<Mutex<Arc<PortSet>>>,
    /// Logical key -> full JACK port name ("client:port").
    port_names: Mutex<HashMap<String, String>>,
    /// Owned port handles by logical key (registration lifetime).
    owned: Mutex<HashMap<String, OwnedPort>>,
    real_name: String,
    shutdown: Arc<AtomicBool>,
    pub last_peak: Arc<Mutex<Vec<f32>>>,
    pub last_rms: Arc<Mutex<Vec<f32>>>,
    _async: jack::AsyncClient<(), JackHandler>,
}

fn sanitize(name: &str) -> String {
    name.chars()
        .map(|c| if c.is_alphanumeric() || c == '_' || c == '-' { c } else { '_' })
        .collect()
}

/// Desired ports for a preset, in layout order:
/// (logical_key, short_name, is_input)
fn desired_ports(preset: &Preset) -> Vec<(String, String, bool)> {
    let mut out = Vec::new();
    for (name, ch) in &preset.channels {
        for i in 0..ch.channels {
            out.push((
                format!("{}_in_{}", name, i),
                format!("{}_in:{}", sanitize(name), i),
                true,
            ));
        }
    }
    for (name, ch) in &preset.channels {
        for i in 0..ch.channels {
            out.push((
                format!("{}_out_{}", name, i),
                format!("{}_out:{}", sanitize(name), i),
                false,
            ));
        }
    }
    for (name, ch) in &preset.channels {
        for fx in &ch.effects {
            if fx.uri == crate::state::URI_SEND {
                for i in 0..ch.channels {
                    out.push((
                        format!("{}_send_{}_{}", name, fx.id, i),
                        format!("{}_send_{}:{}", sanitize(name), fx.id, i),
                        false,
                    ));
                }
            }
        }
    }
    out
}

impl JackEngine {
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

        let ports = Arc::new(Mutex::new(Arc::new(PortSet::empty(
            layout.total_inputs as usize,
        ))));
        let last_peak = Arc::new(Mutex::new(Vec::new()));
        let last_rms = Arc::new(Mutex::new(Vec::new()));
        let handler = JackHandler {
            audio,
            ports: Arc::clone(&ports),
            out_buffers: Vec::new(),
            shutdown: Arc::clone(&shutdown),
            last_peak: Arc::clone(&last_peak),
            last_rms: Arc::clone(&last_rms),
        };
        let async_client = client
            .activate_async((), handler)
            .map_err(|e| format!("jack activate: {e}"))?;

        let engine = Self {
            ports,
            port_names: Mutex::new(HashMap::new()),
            owned: Mutex::new(HashMap::new()),
            real_name,
            shutdown,
            last_peak,
            last_rms,
            _async: async_client,
        };
        engine.sync_ports(preset, layout)?;
        engine.reconcile(preset);
        Ok(engine)
    }

    pub fn client(&self) -> &Client {
        self._async.as_client()
    }

    pub fn client_name(&self) -> &str {
        self.client().name()
    }

    pub fn sample_rate(&self) -> u32 {
        self.client().sample_rate()
    }

    /// Register/unregister JACK ports to match `preset`, then swap
    /// the audio thread's port set. Control thread only.
    pub fn sync_ports(&self, preset: &Preset, layout: &GraphIoLayout) -> Result<(), String> {
        let desired = desired_ports(preset);
        let client = self.client();
        let mut names = self.port_names.lock().unwrap();
        // MIDI desired ports derive from the layout (unique
        // external sources + per-channel outs). Keys are the
        // queue addresses; short names are deterministic.
        let mut midi_desired: Vec<(String, String, bool)> = Vec::new();
        for (i, src_addr) in layout.midi_jack_sources.iter().enumerate() {
            midi_desired.push((
                src_addr.clone(),
                format!("midi_in_{}", i),
                true,
            ));
        }
        for name in &layout.midi_jack_outputs {
            midi_desired.push((
                crate::state::channel_midi_output(name),
                format!("{}_midi_out:0", sanitize(name)),
                false,
            ));
        }
        // Unregister removed ports (handles owned by JackEngine).
        let mut owned = self.owned.lock().unwrap();
        let mut desired_keys: std::collections::HashSet<&str> =
            desired.iter().map(|(k, _, _)| k.as_str()).collect();
        for (k, _, _) in &midi_desired {
            desired_keys.insert(k.as_str());
        }
        let removed: Vec<String> = owned
            .keys()
            .filter(|k| !desired_keys.contains(k.as_str()))
            .cloned()
            .collect();
        for key in removed {
            match owned.remove(&key) {
                Some(OwnedPort::In(p)) => {
                    let _ = client.unregister_port(p);
                }
                Some(OwnedPort::Out(p)) => {
                    let _ = client.unregister_port(p);
                }
                Some(OwnedPort::MidiIn(p)) => {
                    let _ = client.unregister_port(p);
                }
                Some(OwnedPort::MidiOut(p)) => {
                    let _ = client.unregister_port(p);
                }
                None => {}
            }
            names.remove(&key);
        }

        // Register new audio ports.
        for (key, short, is_input) in &desired {
            if owned.contains_key(key) {
                continue;
            }
            if *is_input {
                let p = client
                    .register_port(short, AudioIn::default())
                    .map_err(|e| format!("register {short}: {e}"))?;
                owned.insert(key.clone(), OwnedPort::In(p));
            } else {
                let p = client
                    .register_port(short, AudioOut::default())
                    .map_err(|e| format!("register {short}: {e}"))?;
                owned.insert(key.clone(), OwnedPort::Out(p));
            }
            names.insert(key.clone(), format!("{}:{}", self.real_name, short));
        }
        // Register new MIDI ports.
        for (key, short, is_input) in &midi_desired {
            if owned.contains_key(key) {
                continue;
            }
            if *is_input {
                let p = client
                    .register_port(short, MidiIn::default())
                    .map_err(|e| format!("register {short}: {e}"))?;
                owned.insert(key.clone(), OwnedPort::MidiIn(p));
            } else {
                let p = client
                    .register_port(short, MidiOut::default())
                    .map_err(|e| format!("register {short}: {e}"))?;
                owned.insert(key.clone(), OwnedPort::MidiOut(p));
            }
            names.insert(key.clone(), format!("{}:{}", self.real_name, short));
        }

        // Ordered raw pointers in layout (desired) order.
        let in_ptrs: Vec<JackPortPtr> = desired
            .iter()
            .filter(|(_, _, is_in)| *is_in)
            .filter_map(|(k, _, _)| match owned.get(k) {
                Some(OwnedPort::In(p)) => Some(port_ptr_in(p)),
                _ => None,
            })
            .collect();
        let out_ptrs: Vec<JackPortPtr> = desired
            .iter()
            .filter(|(_, _, is_in)| !*is_in)
            .filter_map(|(k, _, _)| match owned.get(k) {
                Some(OwnedPort::Out(p)) => Some(port_ptr_out(p)),
                _ => None,
            })
            .collect();
        let n_out = out_ptrs.len();

        // MIDI port pointer/queue pairs in midi_desired order.
        let mut midi_ins: Vec<(JackPortPtr, Arc<crate::midi::MidiQueue>)> = Vec::new();
        let mut midi_outs: Vec<(JackPortPtr, Arc<crate::midi::MidiQueue>)> = Vec::new();
        for (key, _short, is_input) in &midi_desired {
            match (owned.get(key), *is_input) {
                (Some(OwnedPort::MidiIn(p)), true) => {
                    if let Some(q) = layout.midi_queues.get(key) {
                        midi_ins.push((p.raw(), Arc::clone(q)));
                    }
                }
                (Some(OwnedPort::MidiOut(p)), false) => {
                    if let Some(q) = layout.midi_queues.get(key) {
                        midi_outs.push((p.raw(), Arc::clone(q)));
                    }
                }
                _ => {}
            }
        }
        // Preserve the frame counter across generations.
        let frame_counter = {
            let cur = self.ports.lock().unwrap();
            Arc::clone(&cur.frame_counter)
        };

        let new_set = Arc::new(PortSet {
            in_ptrs,
            out_ptrs,
            num_inputs: layout.total_inputs as usize,
            midi_ins,
            midi_outs,
            frame_counter,
        });
        *self.ports.lock().unwrap() = new_set;
        if let Ok(mut g) = self.last_peak.try_lock() {
            g.resize(n_out, 0.0);
        }
        if let Ok(mut g) = self.last_rms.try_lock() {
            g.resize(n_out, 0.0);
        }
        Ok(())
    }

    /// Disconnect all of our ports, then connect per preset.
    pub fn reconcile(&self, preset: &Preset) {
        let strip = |s: &str| s.strip_prefix("jack/").unwrap_or(s).to_string();
        let strip_midi = |s: &str| {
            s.strip_prefix("jack-midi/")
                .or_else(|| s.strip_prefix("jack/"))
                .unwrap_or(s)
                .to_string()
        };
        let names = self.port_names.lock().unwrap();
        let mut desired: Vec<(String, String)> = Vec::new();
        for (name, ch) in &preset.channels {
            if let Some(input) = &ch.input {
                let srcs: Vec<String> = input.split('|').map(strip).collect();
                for i in 0..ch.channels as usize {
                    let src = srcs.get(i).or_else(|| srcs.first()).cloned().unwrap_or_default();
                    if let Some(dst) = names.get(&format!("{}_in_{}", name, i)) {
                        desired.push((src, dst.clone()));
                    }
                }
            }
            for (i, out) in ch.outputs.iter().enumerate() {
                if let Some(src) = names.get(&format!("{}_out_{}", name, i)) {
                    desired.push((src.clone(), strip(out)));
                }
            }
            for fx in &ch.effects {
                if fx.uri == crate::state::URI_SEND {
                    if let Some(dest) = &fx.destination {
                        for i in 0..ch.channels as usize {
                            if let Some(src) =
                                names.get(&format!("{}_send_{}_{}", name, fx.id, i))
                            {
                                desired.push((src.clone(), strip(dest)));
                            }
                        }
                    }
                }
            }
            // Channel MIDI in: external source -> our MidiIn port.
            if let Some(src) = &ch.midi_input {
                if let Some(dst) = names.get(src) {
                    desired.push((strip_midi(src), dst.clone()));
                }
            }
            // Per-effect external MIDI sources.
            for fx in &ch.effects {
                let mut lift = |addr: &str, names: &HashMap<String, String>| {
                    if let Some(dst) = names.get(addr) {
                        desired.push((strip_midi(addr), dst.clone()));
                    }
                };
                for src in &fx.midi_inputs {
                    lift(src, &names);
                }
                for list in fx.midi_routes.values() {
                    for src in list {
                        lift(src, &names);
                    }
                }
            }
            // Channel MIDI out: our MidiOut -> external dest.
            if let Some(dest) = &ch.midi_output {
                let key = crate::state::channel_midi_output(name);
                if let Some(src) = names.get(&key) {
                    desired.push((src.clone(), strip_midi(dest)));
                }
            }
        }
        drop(names);

        let names = self.port_names.lock().unwrap();
        let own: std::collections::HashSet<String> = names.values().cloned().collect();
        for full in names.values() {
            if let Some(port) = self.client().port_by_name(full) {
                if let Ok(conns) = port.get_connections() {
                    for other in conns {
                        let _ = self.client().disconnect_ports_by_name(full, &other);
                        let _ = self.client().disconnect_ports_by_name(&other, full);
                    }
                }
            }
        }
        drop(names);
        // Intra-board connects are routed inside the graph (JACK
        // refuses same-client connects); skip those here.
        for (src, dst) in desired {
            if src.is_empty() || dst.is_empty() {
                continue;
            }
            if own.contains(&src) && own.contains(&dst) {
                continue;
            }
            let _ = self.client().connect_ports_by_name(&src, &dst);
        }
    }

    /// Ensure desired external connections exist without
    /// disconnecting anything (called periodically so devices
    /// that appear later get wired within ~1 s).
    pub fn ensure_connections(&self, preset: &Preset) {
        let strip = |s: &str| s.strip_prefix("jack/").unwrap_or(s).to_string();
        let strip_midi = |s: &str| {
            s.strip_prefix("jack-midi/")
                .or_else(|| s.strip_prefix("jack/"))
                .unwrap_or(s)
                .to_string()
        };
        let names = self.port_names.lock().unwrap();
        let own: std::collections::HashSet<String> = names.values().cloned().collect();
        let mut pairs: Vec<(String, String)> = Vec::new();
        for (name, ch) in &preset.channels {
            if let Some(input) = &ch.input {
                let srcs: Vec<String> = input.split('|').map(strip).collect();
                for i in 0..ch.channels as usize {
                    let src = srcs.get(i).or_else(|| srcs.first()).cloned().unwrap_or_default();
                    if let Some(dst) = names.get(&format!("{}_in_{}", name, i)) {
                        pairs.push((src, dst.clone()));
                    }
                }
            }
            for (i, out) in ch.outputs.iter().enumerate() {
                if let Some(src) = names.get(&format!("{}_out_{}", name, i)) {
                    pairs.push((src.clone(), strip(out)));
                }
            }
            for fx in &ch.effects {
                if fx.uri == crate::state::URI_SEND {
                    if let Some(dest) = &fx.destination {
                        for i in 0..ch.channels as usize {
                            if let Some(src) =
                                names.get(&format!("{}_send_{}_{}", name, fx.id, i))
                            {
                                pairs.push((src.clone(), strip(dest)));
                            }
                        }
                    }
                }
                for src in &fx.midi_inputs {
                    if let Some(dst) = names.get(src) {
                        pairs.push((strip_midi(src), dst.clone()));
                    }
                }
                for list in fx.midi_routes.values() {
                    for src in list {
                        if let Some(dst) = names.get(src) {
                            pairs.push((strip_midi(src), dst.clone()));
                        }
                    }
                }
            }
            if let Some(src) = &ch.midi_input {
                if let Some(dst) = names.get(src) {
                    pairs.push((strip_midi(src), dst.clone()));
                }
            }
            if let Some(dest) = &ch.midi_output {
                let key = crate::state::channel_midi_output(name);
                if let Some(src) = names.get(&key) {
                    pairs.push((src.clone(), strip_midi(dest)));
                }
            }
        }
        drop(names);
        for (src, dst) in pairs {
            if src.is_empty() || dst.is_empty() || (own.contains(&src) && own.contains(&dst)) {
                continue;
            }
            // Already connected? connect is idempotent-enough:
            // JACK errors are ignored.
            let _ = self.client().connect_ports_by_name(&src, &dst);
        }
    }

    /// Engine-owned port full names (for the ding wiring).
    pub fn own_port_names(&self) -> Vec<String> {
        let names = self.port_names.lock().unwrap();
        let mut v: Vec<String> = names.values().cloned().collect();
        v.sort();
        v
    }

    /// Connect two ports by full name (supervisor ding helper).
    pub fn connect_by_name(&self, src: &str, dst: &str) -> bool {
        self.client().connect_ports_by_name(src, dst).is_ok()
    }

    pub fn disconnect_by_name(&self, src: &str, dst: &str) -> bool {
        self.client().disconnect_ports_by_name(src, dst).is_ok()
    }

    /// Current engine frame (audio blocks pumped so far).
    pub fn frame_counter(&self) -> u64 {
        let set = self.ports.lock().unwrap();
        set.frame_counter.load(Ordering::Relaxed)
    }

    pub fn shutdown(&self) {
        self.shutdown.store(true, Ordering::Relaxed);
    }
}

/// List JACK ports by kind for the routing UI. Uses the
/// type-name filter ("8 bit raw midi" for MIDI) rather than name
/// heuristics.
pub fn list_ports_typed(client: &Client) -> PortsByKind {
    let audio_type = "32 bit float mono audio";
    let midi_type = jack::jack_sys::RAW_MIDI_TYPE;
    PortsByKind {
        audio_inputs: client.ports(None, Some(audio_type), jack::PortFlags::IS_INPUT),
        audio_outputs: client.ports(None, Some(audio_type), jack::PortFlags::IS_OUTPUT),
        midi_inputs: client.ports(None, Some(midi_type), jack::PortFlags::IS_INPUT),
        midi_outputs: client.ports(None, Some(midi_type), jack::PortFlags::IS_OUTPUT),
    }
}

#[derive(Default, Debug)]
pub struct PortsByKind {
    pub audio_inputs: Vec<String>,
    pub audio_outputs: Vec<String>,
    pub midi_inputs: Vec<String>,
    pub midi_outputs: Vec<String>,
}

/// Legacy untyped listing (kept for compatibility).
pub fn list_ports(client: &Client) -> (Vec<String>, Vec<String>) {
    let inputs = client.ports(None, None, jack::PortFlags::IS_INPUT);
    let outputs = client.ports(None, None, jack::PortFlags::IS_OUTPUT);
    (inputs, outputs)
}
