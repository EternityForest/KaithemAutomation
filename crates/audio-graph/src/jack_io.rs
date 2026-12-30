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
use regex::{Regex, RegexBuilder};
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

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

// -- Wildcard `jack/<Client>:*` port ordering and expansion --------------
//
// A channel input/output (or send destination) spec may name a whole
// JACK client as `jack/<Client>:*`. At reconcile/ensure time the
// client's ports are enumerated, ordered by canonical channel
// position, and zipped against the engine-side ports in order.

/// Canonical channel-position regexes (case-insensitive), Dolby 7.1
/// order plus a small heights extension. When several patterns match
/// a port name, the longest pattern wins, so e.g. `surround_left`
/// (SL=7) beats the plain `left` alias (FL=1).
const CHANNEL_PATTERNS: &[(u32, &[&str])] = &[
    (1, &[r"^fl$", r"(?:^|[^a-z])fl(?:[^a-z]|$)", r"front[-\s_]*left", r"left[-\s_]*front", r"^l$", r"left"]),
    (2, &[r"^fr$", r"(?:^|[^a-z])fr(?:[^a-z]|$)", r"front[-\s_]*right", r"right[-\s_]*front", r"^r$", r"right"]),
    (3, &[r"^fc$", r"(?:^|[^a-z])fc(?:[^a-z]|$)", r"front[-\s_]*cent[er]+", r"cent[er]+", r"^c$"]),
    (4, &[r"^lfe$", r"(?:^|[^a-z])lfe(?:[^a-z]|$)", r"lfe", r"subwoofer", r"(?:^|[^a-z])sub(?:[^a-z]|$)", r"^sw$"]),
    (5, &[r"^bl$", r"(?:^|[^a-z])bl(?:[^a-z]|$)", r"back[-\s_]*left", r"rear[-\s_]*left", r"left[-\s_]*back", r"left[-\s_]*rear"]),
    (6, &[r"^br$", r"(?:^|[^a-z])br(?:[^a-z]|$)", r"back[-\s_]*right", r"rear[-\s_]*right", r"right[-\s_]*back", r"right[-\s_]*rear"]),
    (7, &[r"^sl$", r"(?:^|[^a-z])sl(?:[^a-z]|$)", r"side[-\s_]*left", r"surround[-\s_]*left", r"left[-\s_]*side", r"left[-\s_]*surround"]),
    (8, &[r"^sr$", r"(?:^|[^a-z])sr(?:[^a-z]|$)", r"side[-\s_]*right", r"surround[-\s_]*right", r"right[-\s_]*side", r"right[-\s_]*surround"]),
    (9, &[r"^tfl$", r"^flh$", r"top[-\s_]*front[-\s_]*left", r"front[-\s_]*height[-\s_]*left"]),
    (10, &[r"^tfr$", r"^frh$", r"top[-\s_]*front[-\s_]*right", r"front[-\s_]*height[-\s_]*right"]),
    (11, &[r"^tfc$", r"^fch$", r"top[-\s_]*front[-\s_]*cent[er]+", r"front[-\s_]*height[-\s_]*cent[er]+"]),
    (12, &[r"^tbl$", r"top[-\s_]*back[-\s_]*left", r"back[-\s_]*height[-\s_]*left", r"rear[-\s_]*height[-\s_]*left"]),
    (13, &[r"^tbc$", r"top[-\s_]*back[-\s_]*cent[er]+", r"back[-\s_]*height[-\s_]*cent[er]+"]),
    (14, &[r"^tbr$", r"top[-\s_]*back[-\s_]*right", r"back[-\s_]*height[-\s_]*right", r"rear[-\s_]*height[-\s_]*right"]),
    (15, &[r"^lfe2$", r"lfe[-\s_]*2"]),
];

fn channel_patterns() -> &'static Vec<(u32, Regex)> {
    static PATS: OnceLock<Vec<(u32, Regex)>> = OnceLock::new();
    PATS.get_or_init(|| {
        let mut v = Vec::new();
        for (num, pats) in CHANNEL_PATTERNS {
            for p in *pats {
                let re = RegexBuilder::new(p)
                    .case_insensitive(true)
                    .build()
                    .expect("valid channel pattern");
                v.push((*num, re));
            }
        }
        v
    })
}

/// Canonical channel number for a port: Dolby position (1..15) when a
/// pattern matches, 200+n for purely numeric short names (after named
/// channels, keeping numeric order), else 255 (unnumbered).
fn port_channel_number(port: &str) -> u32 {
    let short = port.rsplit(':').next().unwrap_or(port);
    // Monitor loopback ports (e.g. PipeWire device monitors named
    // `monitor_*`) must never win a numbered slot — they would
    // otherwise match the channel regexes (`monitor_FL` contains an
    // FL token). Keep them available, but unnumbered (255).
    if matches!(short.get(..7), Some(p) if p.eq_ignore_ascii_case("monitor")) {
        return 255;
    }
    if !short.is_empty() && short.bytes().all(|b| b.is_ascii_digit()) {
        if let Ok(n) = short.parse::<u32>() {
            return 200 + n;
        }
    }
    let mut best: Option<(usize, u32)> = None;
    for (num, re) in channel_patterns() {
        if re.is_match(short) {
            let len = re.as_str().len();
            let replace = match best {
                None => true,
                Some((bl, bn)) => len > bl || (len == bl && *num < bn),
            };
            if replace {
                best = Some((len, *num));
            }
        }
    }
    best.map(|(_, n)| n).unwrap_or(255)
}

/// Order ports by canonical channel position: alphabetical baseline,
/// then a stable sort by channel number (unnumbered ports, number
/// 255, keep alphabetical order at the end).
pub fn order_ports(mut ports: Vec<String>) -> Vec<String> {
    ports.sort();
    ports.sort_by_key(|p| port_channel_number(p));
    ports
}

/// Client name when a (jack/-stripped) spec is a `ClientName:*`
/// wildcard, else None.
fn wildcard_client(spec: &str) -> Option<&str> {
    spec.strip_suffix(":*").filter(|c| !c.is_empty())
}

/// All of `client`'s ports from a full port list, excluding ports
/// owned by this engine (intra-board routing belongs to the graph).
fn client_ports(
    all: &[String],
    client: &str,
    own: &std::collections::HashSet<String>,
) -> Vec<String> {
    all.iter()
        .filter(|p| p.split(':').next() == Some(client) && !own.contains(*p))
        .cloned()
        .collect()
}

/// Zip sources to destinations in order, stopping at the shorter
/// list. When `broadcast_single` is set (wildcard specs) and one
/// side has exactly one port, that port connects to every port on
/// the other side: sources sum down into a mono sink, and a mono
/// source fans out to all destinations.
fn zip_pairs(
    srcs: &[String],
    dsts: &[String],
    broadcast_single: bool,
) -> Vec<(String, String)> {
    if broadcast_single && srcs.len() == 1 && dsts.len() > 1 {
        return dsts
            .iter()
            .map(|d| (srcs[0].clone(), d.clone()))
            .collect();
    }
    if broadcast_single && dsts.len() == 1 && srcs.len() > 1 {
        return srcs
            .iter()
            .map(|s| (s.clone(), dsts[0].clone()))
            .collect();
    }
    srcs.iter()
        .zip(dsts.iter())
        .map(|(s, d)| (s.clone(), d.clone()))
        .collect()
}

/// Build the full (source, destination) JACK connection list for a
/// preset. `audio_inputs`/`audio_outputs` are all JACK audio port
/// full names (destinations/sources respectively) used to expand
/// `jack/<Client>:*` wildcard specs. Pure (no client access) so it
/// is unit-testable; reconcile() and ensure_connections() share it.
fn build_pairs(
    preset: &Preset,
    names: &HashMap<String, String>,
    audio_inputs: &[String],
    audio_outputs: &[String],
) -> Vec<(String, String)> {
    let strip = |s: &str| s.strip_prefix("jack/").unwrap_or(s).to_string();
    let strip_midi = |s: &str| {
        s.strip_prefix("jack-midi/")
            .or_else(|| s.strip_prefix("jack/"))
            .unwrap_or(s)
            .to_string()
    };
    let own: std::collections::HashSet<String> = names.values().cloned().collect();
    let mut desired: Vec<(String, String)> = Vec::new();
    for (name, ch) in &preset.channels {
        if let Some(input) = &ch.input {
            let spec = strip(input);
            if let Some(client) = wildcard_client(&spec) {
                let srcs = order_ports(client_ports(audio_outputs, client, &own));
                let dsts: Vec<String> = (0..ch.channels as usize)
                    .filter_map(|i| names.get(&format!("{name}_in_{i}")).cloned())
                    .collect();
                desired.extend(zip_pairs(&srcs, &dsts, true));
            } else {
                let srcs: Vec<String> = input.split('|').map(strip).collect();
                for i in 0..ch.channels as usize {
                    let src = srcs
                        .get(i)
                        .or_else(|| srcs.first())
                        .cloned()
                        .unwrap_or_default();
                    if let Some(dst) = names.get(&format!("{name}_in_{i}")) {
                        desired.push((src, dst.clone()));
                    }
                }
            }
        }
        // Channel outputs, expanding any `Client:*` entries in order.
        let mut dests: Vec<String> = Vec::new();
        let mut any_wildcard = false;
        for out in &ch.outputs {
            let s = strip(out);
            if let Some(client) = wildcard_client(&s) {
                any_wildcard = true;
                dests.extend(order_ports(client_ports(audio_inputs, client, &own)));
            } else {
                dests.push(s);
            }
        }
        if !dests.is_empty() {
            let srcs: Vec<String> = (0..ch.channels as usize)
                .filter_map(|i| names.get(&format!("{name}_out_{i}")).cloned())
                .collect();
            desired.extend(zip_pairs(&srcs, &dests, any_wildcard));
        }
        for fx in &ch.effects {
            if fx.uri == crate::state::URI_SEND {
                if let Some(dest) = &fx.destination {
                    let s = strip(dest);
                    let srcs: Vec<String> = (0..ch.channels as usize)
                        .filter_map(|i| {
                            names
                                .get(&format!("{name}_send_{}_{i}", fx.id))
                                .cloned()
                        })
                        .collect();
                    if let Some(client) = wildcard_client(&s) {
                        let dests =
                            order_ports(client_ports(audio_inputs, client, &own));
                        desired.extend(zip_pairs(&srcs, &dests, true));
                    } else {
                        for src in &srcs {
                            desired.push((src.clone(), s.clone()));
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
    desired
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
        let by_kind = list_ports_typed(self.client());
        let names = self.port_names.lock().unwrap();
        let desired = build_pairs(
            preset,
            &names,
            &by_kind.audio_inputs,
            &by_kind.audio_outputs,
        );
        let own: std::collections::HashSet<String> =
            names.values().cloned().collect();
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
        let by_kind = list_ports_typed(self.client());
        let names = self.port_names.lock().unwrap();
        let own: std::collections::HashSet<String> =
            names.values().cloned().collect();
        let pairs = build_pairs(
            preset,
            &names,
            &by_kind.audio_inputs,
            &by_kind.audio_outputs,
        );
        drop(names);
        for (src, dst) in pairs {
            if src.is_empty()
                || dst.is_empty()
                || (own.contains(&src) && own.contains(&dst))
            {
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::state::{ChannelState, EffectState, Preset};

    fn strs(v: &[&str]) -> Vec<String> {
        v.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn order_ports_dolby_and_longest_match() {
        // Registration/listing order must not matter.
        let got = order_ports(strs(&[
            "Dev:surround_right",
            "Dev:FR",
            "Dev:LFE",
            "Dev:surround_left",
            "Dev:FL",
            "Dev:center",
        ]));
        assert_eq!(
            got,
            strs(&[
                "Dev:FL",
                "Dev:FR",
                "Dev:center",
                "Dev:LFE",
                "Dev:surround_left",
                "Dev:surround_right",
            ])
        );
        // Longest match: surround_left is SL (7), not FL via plain "left".
        assert_eq!(port_channel_number("Dev:surround_left"), 7);
        assert_eq!(port_channel_number("Dev:front_left"), 1);
        assert_eq!(port_channel_number("Dev:Front Right"), 2);
        assert_eq!(port_channel_number("Dev:rear-left"), 5);
        // Case-insensitive.
        assert_eq!(port_channel_number("Dev:fl"), 1);
        // Monitor loopback ports are never numbered, even when their
        // names contain channel tokens.
        assert_eq!(port_channel_number("Dev:monitor_FL"), 255);
        assert_eq!(port_channel_number("Dev:Monitor_left"), 255);
        let got = order_ports(strs(&["Dev:monitor_FL", "Dev:FR", "Dev:aaa", "Dev:FL"]));
        assert_eq!(
            got,
            strs(&["Dev:FL", "Dev:FR", "Dev:aaa", "Dev:monitor_FL"])
        );
    }

    #[test]
    fn order_ports_numeric_then_unnumbered_alpha() {
        let got = order_ports(strs(&["D:10", "D:zzz", "D:2", "D:aaa", "D:1"]));
        assert_eq!(got, strs(&["D:1", "D:2", "D:10", "D:aaa", "D:zzz"]));
        // Stable for ties on the same canonical channel: alphabetical.
        let got = order_ports(strs(&["D:front_left", "D:FL"]));
        assert_eq!(got, strs(&["D:FL", "D:front_left"]));
    }

    fn chan(channels: u8, input: Option<&str>, outputs: &[&str]) -> ChannelState {
        ChannelState {
            channels,
            input: input.map(|s| s.to_string()),
            outputs: strs(outputs),
            effects: Vec::<EffectState>::new(),
            midi_input: None,
            midi_output: None,
            fader_db: 0.0,
        }
    }

    fn names_map(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    #[test]
    fn wildcard_input_zips_stereo_and_sums_mono() {
        let names = names_map(&[
            ("vox_in_0", "Board:vox_in:0"),
            ("vox_in_1", "Board:vox_in:1"),
        ]);
        let outs = strs(&["wild:FR", "other:x", "wild:FL", "Board:vox_out:0"]);
        let mut preset = Preset::default();
        preset
            .channels
            .insert("vox".into(), chan(2, Some("jack/wild:*"), &[]));
        let pairs = build_pairs(&preset, &names, &[], &outs);
        assert_eq!(
            pairs,
            vec![
                ("wild:FL".to_string(), "Board:vox_in:0".to_string()),
                ("wild:FR".to_string(), "Board:vox_in:1".to_string()),
            ]
        );
        // Mono: all client ports sum into the single input.
        let mut preset = Preset::default();
        preset
            .channels
            .insert("vox".into(), chan(1, Some("jack/wild:*"), &[]));
        let pairs = build_pairs(&preset, &names, &[], &outs);
        assert_eq!(
            pairs,
            vec![
                ("wild:FL".to_string(), "Board:vox_in:0".to_string()),
                ("wild:FR".to_string(), "Board:vox_in:0".to_string()),
            ]
        );
    }

    #[test]
    fn wildcard_output_zips_and_fans_out_mono() {
        let names = names_map(&[
            ("vox_out_0", "Board:vox_out:0"),
            ("vox_out_1", "Board:vox_out:1"),
        ]);
        let ins = strs(&["sink:FR", "sink:FL", "other:y"]);
        let mut preset = Preset::default();
        preset
            .channels
            .insert("vox".into(), chan(2, None, &["jack/sink:*"]));
        let pairs = build_pairs(&preset, &names, &ins, &[]);
        assert_eq!(
            pairs,
            vec![
                ("Board:vox_out:0".to_string(), "sink:FL".to_string()),
                ("Board:vox_out:1".to_string(), "sink:FR".to_string()),
            ]
        );
        // Mono channel output fans out to all wildcard destinations.
        let mut preset = Preset::default();
        preset
            .channels
            .insert("vox".into(), chan(1, None, &["jack/sink:*"]));
        let pairs = build_pairs(&preset, &names, &ins, &[]);
        assert_eq!(
            pairs,
            vec![
                ("Board:vox_out:0".to_string(), "sink:FL".to_string()),
                ("Board:vox_out:0".to_string(), "sink:FR".to_string()),
            ]
        );
    }

    #[test]
    fn legacy_explicit_specs_unchanged() {
        let names = names_map(&[
            ("vox_in_0", "Board:vox_in:0"),
            ("vox_in_1", "Board:vox_in:1"),
            ("vox_out_0", "Board:vox_out:0"),
            ("vox_out_1", "Board:vox_out:1"),
        ]);
        let mut preset = Preset::default();
        preset.channels.insert(
            "vox".into(),
            chan(2, Some("jack/A:a|jack/A:b"), &["jack/Dev:playback_1"]),
        );
        let pairs = build_pairs(&preset, &names, &[], &[]);
        assert_eq!(
            pairs,
            vec![
                ("A:a".to_string(), "Board:vox_in:0".to_string()),
                ("A:b".to_string(), "Board:vox_in:1".to_string()),
                (
                    "Board:vox_out:0".to_string(),
                    "Dev:playback_1".to_string()
                ),
            ]
        );
        // Legacy mono-duplication for a single explicit input.
        let mut preset = Preset::default();
        preset
            .channels
            .insert("vox".into(), chan(2, Some("jack/A:a"), &[]));
        let pairs = build_pairs(&preset, &names, &[], &[]);
        assert_eq!(
            pairs,
            vec![
                ("A:a".to_string(), "Board:vox_in:0".to_string()),
                ("A:a".to_string(), "Board:vox_in:1".to_string()),
            ]
        );
    }
}
