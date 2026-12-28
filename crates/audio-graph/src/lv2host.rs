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
use std::collections::HashMap;
use std::ffi::{CStr, CString};
use std::os::raw::{c_char, c_void};
use std::sync::{Mutex, OnceLock};
use std::sync::Arc;

pub const LV2_CORE: &str = "http://lv2plug.in/ns/lv2core#";
pub const PORT_CONTROL: &str = "http://lv2plug.in/ns/lv2core#ControlPort";
pub const PORT_AUDIO: &str = "http://lv2plug.in/ns/lv2core#AudioPort";
pub const PORT_CV: &str = "http://lv2.in/ns/ext/cv#CVPort";
pub const PORT_INPUT: &str = "http://lv2plug.in/ns/lv2core#InputPort";
pub const PORT_OUTPUT: &str = "http://lv2plug.in/ns/lv2core#OutputPort";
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
    pub ports: Vec<PortInfo>,
    pub latency_port: Option<usize>,
    pub supported: bool,
    pub unsupported_reason: Option<String>,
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

static CATALOG: OnceLock<Arc<Lv2Catalog>> = OnceLock::new();

pub fn catalog() -> Option<Arc<Lv2Catalog>> {
    CATALOG.get().cloned()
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
    /// Load the world and build the catalog. Runs at engine start.
    pub fn load() -> Arc<Self> {
        if let Some(existing) = CATALOG.get() {
            return Arc::clone(existing);
        }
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
        let _ = CATALOG.set(Arc::clone(&arc));
        arc.build_infos();
        arc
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

        let float_ranges = plugin.port_ranges_float();
        for port in plugin.iter_ports() {
            let classes = port_classes(&port);
            let is_control = has_class(&classes, PORT_CONTROL);
            let is_audio = has_class(&classes, PORT_AUDIO);
            let is_cv = has_class(&classes, PORT_CV);
            let is_input = has_class(&classes, PORT_INPUT);
            let is_output = has_class(&classes, PORT_OUTPUT);
            if !is_control && !is_audio && !is_cv {
                continue; // atom/event ports ignored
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
            if is_audio && is_input {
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

        let mut supported = unsupported_reason.is_none();
        if supported && audio_in_ports.is_empty() {
            supported = false;
            unsupported_reason = Some("no audio inputs (generator/MIDI only)".into());
        }
        if supported && audio_out_ports.is_empty() {
            supported = false;
            unsupported_reason = Some("no audio outputs".into());
        }

        Some(PluginInfo {
            uri,
            name,
            audio_in_ports,
            audio_out_ports,
            control_in_ports,
            control_out_ports,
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
        let mut active = unsafe { instance.activate() };
        unsafe { active.run(frames) };
        let lat = controls.get(&lat_idx).copied().unwrap_or(0.0);
        Some(lat.max(0.0) as u32)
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
            supported.iter().all(|i| !i.audio_in_ports.is_empty() && !i.audio_out_ports.is_empty()),
            "supported plugins must have audio I/O"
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
}
