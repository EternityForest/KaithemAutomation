//! LV2 hosting via lilv: catalog discovery, URID map feature,
//! instantiation, latency probing, and per-plugin port metadata.
//!
//! The catalog is process-global (one engine per process) behind a
//! OnceLock. All lilv access is serialized through a Mutex because
//! lilv::Plugin handles are not Sync; hosting calls happen only on
//! the control thread (graph publish / state creation), never on the
//! audio thread.
//!
//! Supported plugins: audio in/out FX whose required features are
//! within {urid#map, urid#unmap, lv2:isLive, lv2:hardRTCapable}.
//! Worker/state/parameterQuery/MIDI-requiring plugins are excluded
//! (reported with a reason via `unsupported_reason`).

use lilv::port::Port as Lv2Port;
use lilv::plugin::Plugin;
use lilv::World;
use lv2_raw::{LV2Feature, LV2UridMap};
use serde::Serialize;
use std::collections::HashMap;
use std::ffi::{CStr, CString};
use std::os::raw::{c_char, c_void};
use std::sync::{Mutex, RwLock};
use std::sync::Arc;

pub const LV2_CORE: &str = "http://lv2plug.in/ns/lv2core#";
pub const PORT_CONTROL: &str = "http://lv2plug.in/ns/lv2core#ControlPort";
pub const PORT_AUDIO: &str = "http://lv2plug.in/ns/lv2core#AudioPort";
pub const PORT_CV: &str = "http://lv2.in/ns/ext/cv#CVPort";
pub const PORT_INPUT: &str = "http://lv2plug.in/ns/lv2core#InputPort";
pub const PORT_OUTPUT: &str = "http://lv2plug.in/ns/lv2core#OutputPort";
pub const CLASS_ATOM_PORT: &str = "http://lv2plug.in/ns/ext/atom#AtomPort";
pub const MIDI_EVENT_URI: &str = "http://lv2plug.in/ns/ext/midi#MidiEvent";
pub const ATOM_SEQUENCE_URI: &str = "http://lv2plug.in/ns/ext/atom#Sequence";
pub const ATOM_FRAME_TIME_URI: &str = "http://lv2plug.in/ns/ext/atom#frameTime";
pub const PROP_INTEGER: &str = "http://lv2plug.in/ns/lv2core#integer";
pub const PROP_LOGARITHMIC: &str = "http://lv2plug.in/ns/lv2core#logarithmic";
pub const PROP_ENUMERATION: &str = "http://lv2plug.in/ns/lv2core#enumeration";
pub const PROP_OPTIONAL: &str = "http://lv2plug.in/ns/lv2core#connectionOptional";
pub const FEAT_MAP: &str = "http://lv2plug.in/ns/ext/urid#map";
pub const FEAT_UNMAP: &str = "http://lv2plug.in/ns/ext/urid#unmap";
pub const FEAT_ISLIVE: &str = "http://lv2plug.in/ns/lv2core#isLive";
pub const FEAT_HARD_RT: &str = "http://lv2plug.in/ns/lv2core#hardRTCapable";

#[derive(Debug, Clone)]
pub struct ScalePointInfo {
    pub label: String,
    pub value: f32,
}

#[derive(Debug, Clone)]
pub struct PortInfo {
    pub index: usize,
    pub symbol: String,
    pub name: String,
    pub is_control: bool,
    pub is_audio: bool,
    pub is_input: bool,
    pub is_cv: bool,
    /// Atom/event port (MIDI in practice).
    pub is_atom: bool,
    pub optional: bool,
    pub is_latency: bool,
    pub default: f32,
    pub min: f32,
    pub max: f32,
    pub integer: bool,
    pub logarithmic: bool,
    pub enumeration: bool,
    pub scale_points: Vec<ScalePointInfo>,
    /// lv2:designation local name (left/right/center...) if present.
    pub designation: Option<String>,
}

#[derive(Debug, Clone)]
pub struct PluginInfo {
    pub uri: String,
    pub name: String,
    pub audio_in_ports: Vec<usize>,
    pub audio_out_ports: Vec<usize>,
    pub control_in_ports: Vec<usize>,
    pub control_out_ports: Vec<usize>,
    /// Atom input port indexes (MIDI events in practice).
    pub midi_in_ports: Vec<usize>,
    /// Atom output port indexes.
    pub midi_out_ports: Vec<usize>,
    pub ports: Vec<PortInfo>,
    pub latency_port: Option<usize>,
    pub supported: bool,
    pub unsupported_reason: Option<String>,
}

impl PluginInfo {
    pub fn has_any_io(&self) -> bool {
        !self.audio_in_ports.is_empty()
            || !self.audio_out_ports.is_empty()
            || !self.midi_in_ports.is_empty()
            || !self.midi_out_ports.is_empty()
    }

    /// Does this plugin participate in the audio chain?
    /// MIDI-only processors (no audio I/O) are transparent to audio.
    pub fn has_audio(&self) -> bool {
        !self.audio_in_ports.is_empty() || !self.audio_out_ports.is_empty()
    }

    pub fn is_midi_only(&self) -> bool {
        !self.has_audio() && !self.midi_in_ports.is_empty()
    }

    pub fn is_instrument(&self) -> bool {
        self.audio_in_ports.is_empty()
            && !self.audio_out_ports.is_empty()
            && !self.midi_in_ports.is_empty()
    }

    pub fn has_midi(&self) -> bool {
        !self.midi_in_ports.is_empty() || !self.midi_out_ports.is_empty()
    }
}

/// URID map/unmap state. Handle passed to plugins points at a
/// leaked `UridMapInner` (catalog lives for process lifetime).
struct UridMapInner {
    forward: Mutex<HashMap<String, u32>>,
    next: Mutex<u32>,
}

extern "C" fn urid_map(handle: *mut c_void, uri: *const c_char) -> u32 {
    if handle.is_null() || uri.is_null() {
        return 0;
    }
    let inner = unsafe { &*(handle as *const UridMapInner) };
    let s = unsafe { CStr::from_ptr(uri) }.to_string_lossy().into_owned();
    let mut fwd = inner.forward.lock().unwrap();
    if let Some(id) = fwd.get(&s) {
        return *id;
    }
    let mut next = inner.next.lock().unwrap();
    *next += 1;
    let id = *next;
    fwd.insert(s, id);
    id
}

extern "C" fn urid_unmap(handle: *mut c_void, id: u32) -> *const c_char {
    if handle.is_null() {
        return std::ptr::null();
    }
    let inner = unsafe { &*(handle as *const UridMapInner) };
    let fwd = inner.forward.lock().unwrap();
    for (uri, v) in fwd.iter() {
        if *v == id {
            // Leak a CString per distinct URI (bounded by URI count).
            let cs = CString::new(uri.clone()).unwrap();
            return Box::leak(cs.into_boxed_c_str()).as_ptr();
        }
    }
    std::ptr::null()
}

/// C-layout twin of LV2_URID_Unmap (lv2_raw does not export it
/// without the sys feature).
#[repr(C)]
struct UridUnmapHost {
    handle: *mut c_void,
    unmap: Option<extern "C" fn(handle: *mut c_void, id: u32) -> *const c_char>,
}

pub struct Lv2Catalog {
    world: World,
    /// Scan generation that produced this catalog (0 = none yet).
    generation: u64,
    /// plugin uri -> info
    infos: Mutex<HashMap<String, PluginInfo>>,
    /// plugin uri -> latency frames (probed lazily)
    latency: Mutex<HashMap<String, u32>>,
    map_feature: LV2Feature,
    unmap_feature: LV2Feature,
    live_feature: LV2Feature,
    _strings: Vec<CString>,
    #[allow(dead_code)]
    map_struct: LV2UridMap,
    _inner: &'static UridMapInner,
}

// SAFETY: feature pointers reference process-lifetime leaked strings
// and the leaked UridMapInner; they are only read (URI compared,
// handle passed to our map callbacks, which lock internally).
unsafe impl Send for Lv2Catalog {}
unsafe impl Sync for Lv2Catalog {}

static CATALOG: RwLock<Option<Arc<Lv2Catalog>>> = RwLock::new(None);

/// Current catalog generation, if a scan has completed. Old
/// generations stay alive as long as any holder keeps an Arc
/// (plugin instances reference their catalog's World through the
/// runtime), so rescanning never invalidates live plugins.
pub fn catalog() -> Option<Arc<Lv2Catalog>> {
    CATALOG.read().ok().and_then(|g| g.clone())
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum ScanState {
    Idle,
    Running,
    Ready,
    Failed,
}

#[derive(Debug, Clone, Serialize)]
pub struct ScanStatus {
    pub state: ScanState,
    pub generation: u64,
    /// Plugins known (supported + unsupported) in the last
    /// completed scan; 0 while a scan has never completed.
    pub plugin_count: usize,
    pub supported_count: usize,
    pub started_at_ms: u64,
    pub finished_at_ms: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

impl Default for ScanStatus {
    fn default() -> Self {
        Self {
            state: ScanState::Idle,
            generation: 0,
            plugin_count: 0,
            supported_count: 0,
            started_at_ms: 0,
            finished_at_ms: 0,
            error: None,
        }
    }
}

static SCAN_STATUS: Mutex<Option<ScanStatus>> = Mutex::new(None);
static SCAN_RUNNING: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

pub fn scan_status() -> ScanStatus {
    SCAN_STATUS.lock().unwrap().clone().unwrap_or_default()
}

fn set_scan_status(status: ScanStatus) {
    *SCAN_STATUS.lock().unwrap() = Some(status);
}

/// Start a background LV2 scan unless one is already running.
/// Returns true if a scan was started. `on_done` runs on the scan
/// thread after the new catalog is installed (READY) or on failure;
/// it may be None. The initial scan at engine startup passes no
/// callback (telemetry notification is emitted by the REST layer
/// through the status watcher), manual rescans pass one if needed.
pub fn start_scan_async() -> bool {
    use std::sync::atomic::Ordering;
    if SCAN_RUNNING.compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst).is_err() {
        return false;
    }
    let prev = scan_status();
    let generation = prev.generation + 1;
    set_scan_status(ScanStatus {
        state: ScanState::Running,
        generation,
        plugin_count: prev.plugin_count,
        supported_count: prev.supported_count,
        started_at_ms: now_ms(),
        finished_at_ms: prev.finished_at_ms,
        error: None,
    });
    std::thread::Builder::new()
        .name("lv2-scan".to_string())
        .spawn(move || {
            let result = std::panic::catch_unwind(|| build_catalog(generation));
            match result {
                Ok(Ok(catalog)) => {
                    let (plugin_count, supported_count) = {
                        let infos = catalog.infos.lock().unwrap();
                        (infos.len(), infos.values().filter(|i| i.supported).count())
                    };
                    {
                        let mut slot = CATALOG.write().unwrap();
                        *slot = Some(Arc::clone(&catalog));
                    }
                    set_scan_status(ScanStatus {
                        state: ScanState::Ready,
                        generation,
                        plugin_count,
                        supported_count,
                        started_at_ms: scan_status().started_at_ms,
                        finished_at_ms: now_ms(),
                        error: None,
                    });
                }
                Ok(Err(e)) => {
                    set_scan_status(ScanStatus {
                        state: ScanState::Failed,
                        generation,
                        plugin_count: prev.plugin_count,
                        supported_count: prev.supported_count,
                        started_at_ms: scan_status().started_at_ms,
                        finished_at_ms: now_ms(),
                        error: Some(e),
                    });
                }
                Err(_) => {
                    set_scan_status(ScanStatus {
                        state: ScanState::Failed,
                        generation,
                        plugin_count: prev.plugin_count,
                        supported_count: prev.supported_count,
                        started_at_ms: scan_status().started_at_ms,
                        finished_at_ms: now_ms(),
                        error: Some("LV2 scan panicked".to_string()),
                    });
                }
            }
            SCAN_RUNNING.store(false, Ordering::SeqCst);
        })
        .expect("spawn lv2 scan thread");
    true
}

fn now_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

/// Synchronous catalog build used by the async scanner and by
/// tests that need a catalog immediately.
fn build_catalog(generation: u64) -> Result<Arc<Lv2Catalog>, String> {
    let world = World::with_load_all();
    let inner: &'static UridMapInner = Box::leak(Box::new(UridMapInner {
        forward: Mutex::new(HashMap::new()),
        next: Mutex::new(0),
    }));
        let map_struct: &'static LV2UridMap = Box::leak(Box::new(LV2UridMap {
            handle: inner as *const UridMapInner as *mut c_void,
            map: urid_map,
        }));
        let s_map = CString::new(FEAT_MAP).unwrap();
        let s_unmap = CString::new(FEAT_UNMAP).unwrap();
        let s_live = CString::new(FEAT_ISLIVE).unwrap();
        // Feature data must point at the LV2UridMap struct itself;
        // plugins call map(handle, uri) through it.
        let map_feature = LV2Feature {
            uri: s_map.as_ptr(),
            data: map_struct as *const LV2UridMap as *mut c_void,
        };
        let unmap_struct = Box::leak(Box::new(UridUnmapHost {
            handle: inner as *const UridMapInner as *mut c_void,
            unmap: Some(urid_unmap),
        }));
        let unmap_feature = LV2Feature {
            uri: s_unmap.as_ptr(),
            data: unmap_struct as *const UridUnmapHost as *mut c_void,
        };
        let live_feature = LV2Feature {
            uri: s_live.as_ptr(),
            data: std::ptr::null_mut(),
        };
        let catalog = Lv2Catalog {
            world,
            generation,
            infos: Mutex::new(HashMap::new()),
            latency: Mutex::new(HashMap::new()),
            map_feature,
            unmap_feature,
            live_feature,
            _strings: vec![s_map, s_unmap, s_live],
            map_struct: LV2UridMap {
                handle: inner as *const UridMapInner as *mut c_void,
                map: urid_map,
            },
            _inner: inner,
        };
        let arc = Arc::new(catalog);
        arc.build_infos();
        Ok(arc)
}

fn node_str(n: &lilv::node::Node) -> String {
    n.as_str().map(|s| s.to_string()).unwrap_or_default()
}

fn port_classes(p: &Lv2Port) -> Vec<String> {
    p.classes().iter().map(|n| n.as_uri().unwrap_or("").to_string()).collect()
}

fn has_class(classes: &[String], uri: &str) -> bool {
    classes.iter().any(|c| c == uri)
}

impl Lv2Catalog {
    /// Synchronous load for tests: builds and installs a catalog
    /// if none exists yet, otherwise returns the current one.
    pub fn load() -> Arc<Self> {
        if let Some(existing) = catalog() {
            return existing;
        }
        let started = now_ms();
        let generation = scan_status().generation + 1;
        let arc = build_catalog(generation).expect("lv2 catalog build");
        let (plugin_count, supported_count) = {
            let infos = arc.infos.lock().unwrap();
            (infos.len(), infos.values().filter(|i| i.supported).count())
        };
        {
            let mut slot = CATALOG.write().unwrap();
            if slot.is_none() {
                *slot = Some(Arc::clone(&arc));
            }
        }
        set_scan_status(ScanStatus {
            state: ScanState::Ready,
            generation,
            plugin_count,
            supported_count,
            started_at_ms: started,
            finished_at_ms: now_ms(),
            error: None,
        });
        arc
    }

    pub fn generation(&self) -> u64 {
        self.generation
    }

    fn features(&self) -> Vec<&LV2Feature> {
        vec![&self.map_feature, &self.unmap_feature, &self.live_feature]
    }

    fn build_infos(&self) {
        let plugins = self.world.plugins();
        let mut infos = self.infos.lock().unwrap();
        for plugin in plugins.iter() {
            if let Some(info) = self.info_for(&plugin) {
                infos.insert(info.uri.clone(), info);
            }
        }
    }

    fn info_for(&self, plugin: &Plugin) -> Option<PluginInfo> {
        let uri = plugin.uri().as_uri()?.to_string();
        let name = node_str(&plugin.name());
        let name = if name.is_empty() { uri.clone() } else { name };

        // Required features gate.
        let supported_features = [FEAT_MAP, FEAT_UNMAP, FEAT_ISLIVE, FEAT_HARD_RT];
        let mut unsupported_reason: Option<String> = None;
        for f in plugin.required_features().iter() {
            let fu = f.as_uri().unwrap_or("").to_string();
            if !supported_features.contains(&fu.as_str()) {
                unsupported_reason = Some(format!("requires feature {fu}"));
                break;
            }
        }

        let latency_port = plugin.latency_port_index();
        let mut ports: Vec<PortInfo> = Vec::new();
        let mut audio_in_ports = Vec::new();
        let mut audio_out_ports = Vec::new();
        let mut control_in_ports = Vec::new();
        let mut control_out_ports = Vec::new();
        let mut midi_in_ports = Vec::new();
        let mut midi_out_ports = Vec::new();

        let float_ranges = plugin.port_ranges_float();
        for port in plugin.iter_ports() {
            let classes = port_classes(&port);
            let is_control = has_class(&classes, PORT_CONTROL);
            let is_audio = has_class(&classes, PORT_AUDIO);
            let is_cv = has_class(&classes, PORT_CV);
            let is_atom = has_class(&classes, CLASS_ATOM_PORT);
            let is_input = has_class(&classes, PORT_INPUT);
            let is_output = has_class(&classes, PORT_OUTPUT);
            if !is_control && !is_audio && !is_cv && !is_atom {
                continue;
            }
            let symbol = port.symbol().map(|n| node_str(&n)).unwrap_or_default();
            let pname = port.name().map(|n| node_str(&n)).unwrap_or_else(|| symbol.clone());
            let idx_for_range = port.index();
            let (default, min, max) = float_ranges
                .get(idx_for_range)
                .map(|r| (r.default, r.min, r.max))
                .unwrap_or((0.0, 0.0, 0.0));
            let mut scale_points = Vec::new();
            for sp in port.scale_points().iter() {
                let label = node_str(&sp.label());
                if let Some(v) = sp.value().as_float() {
                    scale_points.push(ScalePointInfo { label, value: v });
                }
            }
            let designation_pred = self.world.new_uri("http://lv2plug.in/ns/lv2core#designation");
            let designation = port.value(&designation_pred).iter().next().and_then(|n| {
                let u = n.as_uri().unwrap_or("");
                u.rsplit('#').next().map(|s| s.to_string())
            });
            let integer = port.has_property(&self.world.new_uri(PROP_INTEGER));
            let logarithmic = port.has_property(&self.world.new_uri(PROP_LOGARITHMIC));
            let enumeration = port.has_property(&self.world.new_uri(PROP_ENUMERATION));
            let optional = port.has_property(&self.world.new_uri(PROP_OPTIONAL));
            let idx = port.index();
            let info = PortInfo {
                index: idx,
                symbol,
                name: pname,
                is_control,
                is_audio,
                is_input,
                is_cv,
                is_atom,
                optional,
                is_latency: latency_port == Some(idx),
                default,
                min,
                max,
                integer,
                logarithmic,
                enumeration,
                scale_points,
                designation,
            };
            if is_atom && is_input {
                midi_in_ports.push(idx);
            } else if is_atom && is_output {
                midi_out_ports.push(idx);
            } else if is_audio && is_input {
                audio_in_ports.push(idx);
            } else if is_audio && is_output {
                audio_out_ports.push(idx);
            } else if is_control && is_input {
                control_in_ports.push(idx);
            } else if is_control && is_output {
                control_out_ports.push(idx);
            }
            ports.push(info);
        }

        // Supported = we can host it in some role: audio FX,
        // generator, instrument, MIDI processor, or audio->MIDI.
        // A plugin with no usable ports at all is not.
        let mut supported = unsupported_reason.is_none();
        let has_any_io = !audio_in_ports.is_empty()
            || !audio_out_ports.is_empty()
            || !midi_in_ports.is_empty()
            || !midi_out_ports.is_empty();
        if supported && !has_any_io {
            supported = false;
            unsupported_reason = Some("no audio or MIDI ports".into());
        }

        Some(PluginInfo {
            uri,
            name,
            audio_in_ports,
            audio_out_ports,
            control_in_ports,
            control_out_ports,
            midi_in_ports,
            midi_out_ports,
            ports,
            latency_port,
            supported,
            unsupported_reason,
        })
    }

    pub fn info(&self, uri: &str) -> Option<PluginInfo> {
        self.infos.lock().unwrap().get(uri).cloned()
    }

    pub fn all_infos(&self) -> Vec<PluginInfo> {
        let guard = self.infos.lock().unwrap();
        let mut v: Vec<PluginInfo> = guard.values().cloned().collect();
        v.sort_by(|a, b| a.name.cmp(&b.name));
        v
    }

    pub fn plugin(&self, uri: &str) -> Option<Plugin> {
        let node = self.world.new_uri(uri);
        self.world.plugins().plugin(&node)
    }

    /// Map a URI through this catalog's URID map (host side; used
    /// to pre-map atom/midi URIDs for sequence buffers).
    pub fn map_uri(&self, uri: &str) -> u32 {
        let c = CString::new(uri).unwrap();
        urid_map(
            self._inner as *const UridMapInner as *mut c_void,
            c.as_ptr(),
        )
    }

    /// URIDs needed for MIDI atom sequences, mapped once.
    pub fn atom_urids(&self) -> AtomUrids {
        AtomUrids {
            sequence: self.map_uri(ATOM_SEQUENCE_URI),
            frame_time: self.map_uri(ATOM_FRAME_TIME_URI),
            midi_event: self.map_uri(MIDI_EVENT_URI),
        }
    }

    /// Instantiate (not activated). Control-thread only.
    pub unsafe fn instantiate(&self, uri: &str, sample_rate: f64) -> Option<lilv::instance::Instance> {
        let plugin = self.plugin(uri)?;
        plugin.instantiate(sample_rate, self.features())
    }

    /// Probed sample-rate latency in frames (0 if none/unknown).
    /// Probes lazily at sample_rate and caches.
    pub fn latency_frames(&self, uri: &str, sample_rate: u32) -> u32 {
        if let Some(v) = self.latency.lock().unwrap().get(uri) {
            return *v;
        }
        let probed = self.probe_latency(uri, sample_rate).unwrap_or(0);
        self.latency.lock().unwrap().insert(uri.to_string(), probed);
        probed
    }

    fn probe_latency(&self, uri: &str, sample_rate: u32) -> Option<u32> {
        let info = self.info(uri)?;
        let lat_idx = info.latency_port?;
        let plugin = self.plugin(uri)?;
        let frames = 64usize;
        let mut instance = unsafe { plugin.instantiate(sample_rate as f64, self.features())? };
        let mut ins: Vec<Vec<f32>> = info.audio_in_ports.iter().map(|_| vec![0.0; frames]).collect();
        let mut outs: Vec<Vec<f32>> = info.audio_out_ports.iter().map(|_| vec![0.0; frames]).collect();
        let mut controls: HashMap<usize, f32> = HashMap::new();
        for p in &info.ports {
            if p.is_cv {
                controls.insert(p.index, 0.0);
            }
            if p.is_control {
                controls.insert(p.index, p.default);
            }
        }
        let mut cv_bufs: HashMap<usize, Vec<f32>> = HashMap::new();
        for p in &info.ports {
            if p.is_cv {
                cv_bufs.insert(p.index, vec![0.0; frames]);
            }
        }
        let urids = self.atom_urids();
        let mut atom_bufs: HashMap<usize, Vec<u8>> = HashMap::new();
        for &idx in info.midi_in_ports.iter().chain(info.midi_out_ports.iter()) {
            let mut buf = vec![0u8; ATOM_BUFFER_BYTES];
            write_empty_sequence(&mut buf, &urids);
            atom_bufs.insert(idx, buf);
        }
        for (k, (idx, buf)) in info.audio_in_ports.iter().zip(ins.iter_mut()).enumerate() {
            let _ = k;
            unsafe { instance.connect_port_mut(*idx, buf.as_mut_ptr()) };
        }
        for (idx, buf) in info.audio_out_ports.iter().zip(outs.iter_mut()) {
            unsafe { instance.connect_port_mut(*idx, buf.as_mut_ptr()) };
        }
        for (idx, v) in controls.iter_mut() {
            unsafe { instance.connect_port_mut(*idx, v as *mut f32) };
        }
        for (idx, buf) in cv_bufs.iter_mut() {
            unsafe { instance.connect_port_mut(*idx, buf.as_mut_ptr()) };
        }
        for (idx, buf) in atom_bufs.iter_mut() {
            unsafe { instance.connect_port_mut(*idx, buf.as_mut_ptr() as *mut c_void) };
        }
        let mut active = unsafe { instance.activate() };
        unsafe { active.run(frames) };
        let lat = controls.get(&lat_idx).copied().unwrap_or(0.0);
        Some(lat.max(0.0) as u32)
    }
}

/// Capacity of one LV2 atom buffer per MIDI port. Sequences that
/// do not fit are truncated at event granularity (newest events
/// dropped), never partially written.
pub const ATOM_BUFFER_BYTES: usize = 8192;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AtomUrids {
    pub sequence: u32,
    pub frame_time: u32,
    pub midi_event: u32,
}

fn align_up_8(n: usize) -> usize {
    (n + 7) & !7
}

fn put_u32(buf: &mut [u8], offset: usize, value: u32) {
    buf[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
}

fn get_u32(buf: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes([buf[offset], buf[offset + 1], buf[offset + 2], buf[offset + 3]])
}

fn get_i64(buf: &[u8], offset: usize) -> i64 {
    i64::from_le_bytes([
        buf[offset],
        buf[offset + 1],
        buf[offset + 2],
        buf[offset + 3],
        buf[offset + 4],
        buf[offset + 5],
        buf[offset + 6],
        buf[offset + 7],
    ])
}

/// Write an empty atom:Sequence (frameTime unit) header.
pub fn write_empty_sequence(buf: &mut [u8], urids: &AtomUrids) {
    for b in buf.iter_mut() {
        *b = 0;
    }
    if buf.len() < 16 {
        return;
    }
    // LV2_Atom: size = body size (unit + pad only), type = Sequence.
    put_u32(buf, 0, 8);
    put_u32(buf, 4, urids.sequence);
    // LV2_Atom_Sequence_Body: unit URID + pad.
    put_u32(buf, 8, urids.frame_time);
    put_u32(buf, 12, 0);
}

/// Write MIDI events [(frame_offset, bytes)] as an LV2 atom
/// sequence into `buf`. Returns the number of events written.
/// Events are assumed sorted by frame; an event that would
/// overflow the buffer (or whose timestamp goes backwards) stops
/// the sequence there — earlier events remain valid.
pub fn write_midi_sequence(
    buf: &mut [u8],
    urids: &AtomUrids,
    events: &[(u32, &[u8])],
) -> usize {
    write_empty_sequence(buf, urids);
    if buf.len() < 16 {
        return 0;
    }
    let mut offset = 16usize;
    let mut written = 0usize;
    // LV2_Atom_Event: int64 frames, then the MIDI atom payload:
    // LV2_Atom header (size = midi byte count, type = MidiEvent)
    // followed by the raw MIDI bytes, atom padded to 8.
    for &(frame, bytes) in events {
        if bytes.is_empty() || bytes.len() > 64 {
            continue;
        }
        let payload = 8 + bytes.len();
        let total = 8 + align_up_8(payload);
        if offset + total > buf.len() {
            break;
        }
        buf[offset..offset + 8].copy_from_slice(&(frame as i64).to_le_bytes());
        put_u32(buf, offset + 8, bytes.len() as u32);
        put_u32(buf, offset + 12, urids.midi_event);
        buf[offset + 16..offset + 16 + bytes.len()].copy_from_slice(bytes);
        for b in &mut buf[offset + 16 + bytes.len()..offset + total] {
            *b = 0;
        }
        offset += total;
        written += 1;
    }
    // Atom size := everything after the LV2_Atom header (unit+pad
    // at 8..16 plus all events).
    put_u32(buf, 0, (offset - 8) as u32);
    written
}

/// Parse MIDI events out of an LV2 atom sequence buffer (plugin
/// output). Malformed/truncated tails stop parsing cleanly.
/// Returns (frame_offset, bytes) pairs; `out` buffers are reused.
pub fn read_midi_sequence(buf: &[u8], urids: &AtomUrids, out: &mut Vec<(u32, Vec<u8>)>) {
    out.clear();
    if buf.len() < 16 {
        return;
    }
    let atom_type = get_u32(buf, 4);
    if atom_type != urids.sequence {
        return;
    }
    let total_size = get_u32(buf, 0) as usize;
    let end = (total_size + 8).min(buf.len());
    let mut offset = 16usize;
    while offset + 16 <= end {
        let frames = get_i64(buf, offset);
        let payload_size = get_u32(buf, offset + 8) as usize;
        let payload_type = get_u32(buf, offset + 12);
        let event_total = 8 + align_up_8(8 + payload_size);
        if offset + event_total > end + 8 || offset + 16 + payload_size > buf.len() {
            break;
        }
        if payload_type == urids.midi_event && payload_size > 0 && payload_size <= 64 {
            let bytes = buf[offset + 16..offset + 16 + payload_size].to_vec();
            out.push((frames.max(0) as u32, bytes));
        }
        offset += event_total;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn catalog_loads() {
        let cat = Lv2Catalog::load();
        let all = cat.all_infos();
        assert!(!all.is_empty(), "expected LV2 plugins discovered");
        let supported: Vec<_> = all.iter().filter(|i| i.supported).collect();
        assert!(!supported.is_empty(), "expected some supported plugins");
        assert!(
            supported.iter().all(|i| i.has_any_io()),
            "supported plugins must have audio or MIDI I/O"
        );
    }

    #[test]
    fn atom_sequence_roundtrip() {
        let cat = Lv2Catalog::load();
        let urids = cat.atom_urids();
        let mut buf = vec![0u8; ATOM_BUFFER_BYTES];
        let events: [(u32, &[u8]); 3] = [
            (0, &[0x90, 60, 100]),
            (128, &[0x80, 60, 0]),
            (512, &[0xB0, 7, 90]),
        ];
        let written = write_midi_sequence(&mut buf, &urids, &events);
        assert_eq!(written, 3);
        let mut parsed: Vec<(u32, Vec<u8>)> = Vec::new();
        read_midi_sequence(&buf, &urids, &mut parsed);
        assert_eq!(parsed.len(), 3);
        assert_eq!(parsed[0], (0, vec![0x90, 60, 100]));
        assert_eq!(parsed[1], (128, vec![0x80, 60, 0]));
        assert_eq!(parsed[2], (512, vec![0xB0, 7, 90]));
    }

    #[test]
    fn atom_sequence_truncates_cleanly() {
        let urids = AtomUrids { sequence: 1, frame_time: 2, midi_event: 3 };
        let mut buf = vec![0u8; 64];
        let many: Vec<(u32, Vec<u8>)> = (0..50u32).map(|i| (i * 10, vec![0x90, 60, 100])).collect();
        let refs: Vec<(u32, &[u8])> = many.iter().map(|(f, b)| (*f, b.as_slice())).collect();
        let written = write_midi_sequence(&mut buf, &urids, &refs);
        assert!(written >= 1 && written < 50, "written={written}");
        let mut parsed: Vec<(u32, Vec<u8>)> = Vec::new();
        read_midi_sequence(&buf, &urids, &mut parsed);
        assert_eq!(parsed.len(), written);
        // Corrupt tail must not panic or over-read.
        buf[20] = 0xFF;
        read_midi_sequence(&buf, &urids, &mut parsed);
    }

    #[test]
    fn midi_plugins_in_catalog() {
        let cat = Lv2Catalog::load();
        let all = cat.all_infos();
        let midi_capable: Vec<_> = all.iter().filter(|i| i.supported && i.has_midi()).collect();
        eprintln!(
            "midi-capable supported plugins: {} (instruments: {})",
            midi_capable.len(),
            midi_capable.iter().filter(|i| i.is_instrument()).count()
        );
        for i in &midi_capable {
            eprintln!(
                "  {} midi_in={} midi_out={} audio_in={} audio_out={}",
                i.uri,
                i.midi_in_ports.len(),
                i.midi_out_ports.len(),
                i.audio_in_ports.len(),
                i.audio_out_ports.len()
            );
        }
        assert!(
            !midi_capable.is_empty(),
            "expected at least one MIDI-capable supported plugin in the system catalog"
        );
    }

    #[test]
    fn urid_map_roundtrip() {
        let cat = Lv2Catalog::load();
        let handle = cat.map_struct.handle;
        let uri = CString::new("http://example.com/test").unwrap();
        let id1 = urid_map(handle, uri.as_ptr());
        let id2 = urid_map(handle, uri.as_ptr());
        assert!(id1 > 0 && id1 == id2);
        let back = urid_unmap(handle, id1);
        assert!(!back.is_null());
        let s = unsafe { CStr::from_ptr(back) }.to_str().unwrap();
        assert_eq!(s, "http://example.com/test");
    }
#[test]
fn raw_sidechain_isolation() {
    // Raw lilv hosting of Calf SidechainCompressor: does the sidechain
    // input duck the main output at all? Isolates hosting vs plugin.
    let cat = crate::lv2host::Lv2Catalog::load();
    let uri = "http://calf.sourceforge.net/plugins/SidechainCompressor";
    let info = cat.info(uri).expect("sc comp");
    let run_full = |sc_amp: f32, sc_mode: f32| -> f32 {
        let frames = 48000usize;
        let main: Vec<f32> = (0..frames)
            .map(|i| 0.05 * (2.0 * std::f32::consts::PI * 440.0 * i as f32 / 48000.0).sin())
            .collect();
        let sc: Vec<f32> = (0..frames)
            .map(|i| sc_amp * (2.0 * std::f32::consts::PI * 440.0 * i as f32 / 48000.0).sin())
            .collect();
        let mut out_l = vec![0.0f32; frames];
        let mut out_r = vec![0.0f32; frames];
        let mut ins: Vec<Vec<f32>> = vec![main.clone(), main, sc.clone(), sc];
        let plugin = cat.plugin(uri).unwrap();
        let mut inst = unsafe { plugin.instantiate(48000.0, []).expect("instantiate") };
        let mut controls: std::collections::HashMap<usize, f32> = std::collections::HashMap::new();
        for p in &info.ports {
            if p.is_control {
                let mut v = p.default;
                if p.symbol == "threshold" { v = -30.0; }
                if p.symbol == "ratio" { v = 20.0; }
                if p.symbol == "sc_mode" { v = sc_mode; }
                controls.insert(p.index, v);
            }
        }
        for (k, idx) in info.audio_in_ports.iter().enumerate() {
            unsafe { inst.connect_port_mut(*idx, ins[k].as_mut_ptr()) };
        }
        for (k, idx) in info.audio_out_ports.iter().enumerate() {
            let buf = if k == 0 { &mut out_l } else { &mut out_r };
            unsafe { inst.connect_port_mut(*idx, buf.as_mut_ptr()) };
        }
        for (idx, v) in controls.iter_mut() {
            unsafe { inst.connect_port_mut(*idx, v as *mut f32) };
        }
        let mut active = unsafe { inst.activate() };
        unsafe { active.run(frames) };
        (out_l.iter().skip(8192).map(|x| (*x as f64) * (*x as f64)).sum::<f64>()
            / (frames - 8192) as f64)
            .sqrt() as f32
    };
    for mode in [0.0f32, 1.0, 2.0] {
        let q = run_full(0.0, mode);
        let l = run_full(0.5, mode);
        eprintln!("raw sc_mode={mode}: silent-sc rms={q:.4} loud-sc rms={l:.4}");
        // Documented: Calf's sidechain detector does not respond to
        // the sidechain inputs under any sc_mode here, so hosting
        // behavior is identical either way. If a future Calf version
        // changes this, the graph-level test should be revisited.
        assert!(q > 0.01 && l > 0.01, "main signal passes in both cases");
    }
}

}
