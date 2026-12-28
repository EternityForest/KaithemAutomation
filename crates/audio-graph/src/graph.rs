//! Leyline node type and graph builder.
//!
//! One enum covers every node kind. Phase 2 ships native nodes only
//! (volume/pan/send/fader/store/tap + framework wet/dry mix); Faust
//! builtins (Phase 4) and LV2 instances (Phase 3) slot in as new
//! variants with their own State arms.
//!
//! Framework mix: every effect is wrapped by a `Mix` node:
//!   effect.in  <- summed input sources (Leyline fan-in sums)
//!   dry        <- same summed input sources (aligned by Leyline)
//!   out = dry*(1-mix) + wet*mix
//! Leyline delay-compensates the two paths, so `mix` is sample-aligned
//! without a manual delay line. `send` effects bypass the mix wrapper
//! (a send's "output" goes to a JACK destination, not the chain).
//!
//! I/O model: the whole graph is one Leyline engine. App input
//! channels carry every channel's JACK inputs concatenated; app
//! output channels carry every channel's JACK outputs plus every
//! send destination. The JACK layer (jack_io.rs) owns that mapping.

use crate::lv2host::{catalog, PluginInfo};
use crate::state::{Address, Preset, URI_FADER, URI_PAN, URI_SEND, URI_VOLUME};
use leyline::{Description, Env, Node, NodeId, ParamIndex, Ports, Process};
use std::collections::HashMap;
use std::sync::Arc;

/// Leyline-shaped node description (control-thread value).
#[derive(Clone)]
pub enum GNode {
    /// Gain in dB, param 0 = level_db. Mono or stereo by port count.
    Volume { channels: u8 },
    /// Stereo balance, param 0 = balance (-1..1). Stereo only.
    Pan,
    /// Sum node: N inputs (each `channels` wide) -> 1 output. Used to
    /// resolve arbitrary multi-source effect inputs explicitly.
    Sum { sources: u8, channels: u8 },
    /// Framework wet/dry mixer. Ports: in0=dry, in1=wet, out.
    /// Param 0 = mix.
    Mix { channels: u8 },
    /// Passthrough tap that records peak/RMS into shared state.
    /// State carries the level atomics; see LevelMeter.
    Tap { channels: u8, level_index: usize },
    /// Stateful storage: copies input to output untouched. Used when
    /// an effect's declared latency must be made explicit (Phase 4
    /// Faust/LV2 wrappers) and as chain anchor points.
    Store { channels: u8 },
    /// Silent sink (absorbs a connection that must exist but goes
    /// nowhere this block). Rarely used; keeps builder total.
    Sink { channels: u8 },
    /// External LV2 plugin. Ports are the *graph* width (1 or 2);
    /// adaptation between graph width and plugin audio ports happens
    /// inside process() per the mono/stereo rule. Params are the
    /// plugin's control-input ports in index order.
    Lv2 {
        uri: String,
        channels: u8,
        info: Arc<PluginInfo>,
        latency: u32,
        /// Meter readback shared with the telemetry thread
        /// (control-out port values, try_lock only on audio thread).
        meters: Arc<std::sync::Mutex<Vec<f32>>>,
    },
    /// Faust-generated builtin DSP. Ports are graph width; spec
    /// io (1/1 mono or 2/2 stereo-native) adapted like LV2.
    /// Params are the DSP's non-meter controls in Faust index order.
    Faust {
        uri: String,
        channels: u8,
        spec: &'static crate::faustfx::FaustSpec,
        meters: Arc<std::sync::Mutex<Vec<f32>>>,
    },
    /// Bungee pitch shifter. Param 0 = semitones.
    Bungee {
        channels: u8,
        latency: u32,
    },
    /// Recorder tap: passthrough + WAV capture when armed via action.
    Recorder {
        channels: u8,
        control: Arc<crate::recorder::RecorderControl>,
    },
    /// Monitor tap: passthrough + Opus monitoring copy when armed
    /// via a /monitor lease.
    MonitorTap {
        channels: u8,
        tap: Arc<crate::monitor::MonitorTap>,
    },
}

impl std::fmt::Debug for GNode {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            GNode::Lv2 { uri, channels, latency, .. } => {
                f.debug_struct("Lv2").field("uri", uri).field("channels", channels).field("latency", latency).finish()
            }
            GNode::Faust { uri, channels, .. } => {
                f.debug_struct("Faust").field("uri", uri).field("channels", channels).finish()
            }
            GNode::Bungee { channels, latency } => {
                f.debug_struct("Bungee").field("channels", channels).field("latency", latency).finish()
            }
            GNode::Recorder { channels, .. } => {
                f.debug_struct("Recorder").field("channels", channels).finish()
            }
            GNode::MonitorTap { channels, .. } => {
                f.debug_struct("MonitorTap").field("channels", channels).finish()
            }
            other => write!(f, "{other:?}"),
        }
    }
}

pub struct GState {
    pub peak: f32,
    pub rms_sum_sq: f64,
    pub frames: u64,
    /// Faust/LV2 instance storage lands here in Phases 3-4.
    #[allow(dead_code)]
    pub opaque: Option<Box<dyn std::any::Any + Send>>,
    /// LV2 runtime (Phase 3): one entry per adapted instance.
    pub lv2: Option<Lv2Runtime>,
    /// Faust builtin runtime (Phase 4).
    pub faust: Option<FaustRuntime>,
    /// Bungee pitch runtime (Phase 4).
    pub bungee: Option<crate::bungee::BungeePitch>,
    /// Recorder interleave scratch (reused per block).
    pub rec_scratch: Vec<f32>,
}

impl Default for GState {
    fn default() -> Self {
        Self { peak: 0.0, rms_sum_sq: 0.0, frames: 0, opaque: None, lv2: None, faust: None, bungee: None, rec_scratch: Vec::new() }
    }
}

/// Runtime for one GNode::Faust instance group.
pub struct FaustRuntime {
    instances: Vec<Box<dyn crate::faustfx::FaustInstance>>,
    /// Dual-feed scratch (stereo DSP on mono graph).
    feed_a: Vec<f32>,
    feed_b: Vec<f32>,
    feed_out_a: Vec<f32>,
    feed_out_b: Vec<f32>,
}

/// Runtime for one GNode::Lv2 instance group.
pub struct Lv2Runtime {
    /// One entry per plugin instance (1 or 2 by adaptation).
    instances: Vec<Lv2Instance>,
    /// Control-input values (shared shape per instance count 1;
    /// dual-mono instances each get copies updated per block).
    control_values: Vec<f32>,
    cv_scratch: Vec<Vec<f32>>,
    /// Dual-feed scratch (mono duplicated to both plugin inputs).
    feed_a: Vec<f32>,
    feed_b: Vec<f32>,
    /// Dual-feed output scratch (plugin writes here, then summed).
    feed_out_a: Vec<f32>,
    feed_out_b: Vec<f32>,
    /// Reusable meter slots (control-out values), one per plugin
    /// control-output port.
    meter_values: Vec<f32>,
    /// Dummy audio buffers connected before activate (see
    /// make_lv2_runtime); replaced by Leyline buffers in process().
    /// Kept alive so plugin-cached pointers stay valid until then.
    #[allow(dead_code)]
    dummy_in: Vec<Vec<f32>>,
    #[allow(dead_code)]
    dummy_out: Vec<Vec<f32>>,
}

pub struct Lv2Instance {
    pub active: lilv::instance::ActiveInstance,
}

fn db_to_gain(db: f64) -> f32 {
    if db <= -999.0 || !db.is_finite() {
        0.0
    } else {
        (10f64).powf(db / 20.0) as f32
    }
}

impl Node for GNode {
    type State = GState;
    type Event = ();

    fn ports(&self) -> Ports<'_> {
        match self {
            GNode::Volume { channels } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
            GNode::Pan => Ports::new(leak1(2), leak1(2)),
            GNode::Sum { sources, channels } => {
                // Port channel-count slices must outlive the call; the
                // builder only queries ports during publish. Leak tiny
                // slices intentionally (bounded by node count; graphs
                // rebuild rarely).
                let inputs: &[u16] = Box::leak(vec![*channels as u16; *sources as usize].into_boxed_slice());
                Ports::new(inputs, leak1(*channels as u16))
            }
            GNode::Mix { channels } => Ports::new(leak2(*channels as u16), leak1(*channels as u16)),
            GNode::Tap { channels, .. } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
            GNode::Store { channels } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
            GNode::Sink { channels } => Ports::new(leak1(*channels as u16), &[]),
            GNode::Lv2 { channels, .. } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
            GNode::Faust { channels, .. } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
            GNode::Bungee { channels, .. } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
            GNode::Recorder { channels, .. } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
            GNode::MonitorTap { channels, .. } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
        }
    }

    fn latency(&self) -> u32 {
        match self {
            GNode::Lv2 { latency, .. } => *latency,
            GNode::Bungee { latency, .. } => *latency,
            _ => 0,
        }
    }

    fn param_count(&self) -> u16 {
        match self {
            GNode::Volume { .. } => 1,
            GNode::Pan => 1,
            GNode::Mix { .. } => 1,
            GNode::Lv2 { info, .. } => info.control_in_ports.len() as u16,
            GNode::Faust { spec, .. } => spec.controls.len() as u16,
            GNode::Bungee { .. } => 1,
            _ => 0,
        }
    }

    fn param_default(&self, index: ParamIndex) -> f64 {
        match self {
            GNode::Volume { .. } => 0.0,
            GNode::Pan => 0.0,
            GNode::Mix { .. } => 1.0,
            GNode::Lv2 { info, .. } => {
                let port_idx = info.control_in_ports.get(index as usize).copied();
                port_idx
                    .and_then(|pi| info.ports.iter().find(|p| p.index == pi))
                    .map(|p| p.default as f64)
                    .unwrap_or(0.0)
            }
            GNode::Faust { spec, .. } => spec
                .controls
                .get(index as usize)
                .map(|c| c.init as f64)
                .unwrap_or(0.0),
            _ => 0.0,
        }
    }

    fn compatible_with(&self, older: &Self) -> bool {
        match (self, older) {
            (GNode::Lv2 { uri: a, .. }, GNode::Lv2 { uri: b, .. }) => a == b,
            (GNode::Faust { uri: a, .. }, GNode::Faust { uri: b, .. }) => a == b,
            (GNode::Bungee { .. }, GNode::Bungee { .. }) => true,
            (GNode::Recorder { .. }, GNode::Recorder { .. }) => true,
            (GNode::MonitorTap { .. }, GNode::MonitorTap { .. }) => true,
            _ => std::mem::discriminant(self) == std::mem::discriminant(older),
        }
    }

    fn make_state(&self, env: &Env) -> GState {
        let mut st = GState::default();
        if let GNode::Lv2 { uri, channels, info, .. } = self {
            st.lv2 = make_lv2_runtime(uri, *channels, info, env.sample_rate);
        }
        if let GNode::Faust { channels, spec, .. } = self {
            st.faust = make_faust_runtime(*channels, spec, env.sample_rate);
        }
        if let GNode::Bungee { channels, .. } = self {
            st.bungee = crate::bungee::BungeePitch::new(env.sample_rate, *channels as usize);
        }
        st
    }

    fn process(&self, state: &mut GState, cx: &mut Process<'_>) {
        match self {
            GNode::Volume { .. } => {
                let g = db_to_gain(cx.param(0));
                let (inputs, mut outputs) = cx.split();
                let inp = inputs.port(0);
                let mut out = outputs.port(0);
                for ch in 0..out.channels() {
                    for (o, i) in out.channel(ch).iter_mut().zip(inp.channel(ch)) {
                        *o = g * *i;
                    }
                }
            }
            GNode::Pan => {
                let b = (cx.param(0) as f32).clamp(-1.0, 1.0);
                let (inputs, mut outputs) = cx.split();
                let inp = inputs.port(0);
                let mut out = outputs.port(0);
                let lg = if b < 0.0 { 1.0 } else { 1.0 - b };
                let rg = if b > 0.0 { 1.0 } else { 1.0 + b };
                for (o, i) in out.channel(0).iter_mut().zip(inp.channel(0)) {
                    *o = lg * *i;
                }
                if out.channels() > 1 {
                    for (o, i) in out.channel(1).iter_mut().zip(inp.channel(1)) {
                        *o = rg * *i;
                    }
                }
            }
            GNode::Sum { sources, .. } => {
                let (inputs, mut outputs) = cx.split();
                let mut out = outputs.port(0);
                for o in out.channel(0).iter_mut() {
                    *o = 0.0;
                }
                for src in 0..*sources as usize {
                    let inp = inputs.port(src);
                    for ch in 0..out.channels() {
                        for (o, i) in out.channel(ch).iter_mut().zip(inp.channel(ch)) {
                            *o += *i;
                        }
                    }
                }
            }
            GNode::Mix { .. } => {
                let mix = cx.param(0) as f32;
                let dry_gain = 1.0 - mix;
                let (inputs, mut outputs) = cx.split();
                let dry = inputs.port(0);
                let wet = inputs.port(1);
                let mut out = outputs.port(0);
                for ch in 0..out.channels() {
                    for ((o, d), w) in out
                        .channel(ch)
                        .iter_mut()
                        .zip(dry.channel(ch))
                        .zip(wet.channel(ch))
                    {
                        *o = dry_gain * *d + mix * *w;
                    }
                }
            }
            GNode::Tap { .. } => {
                let (inputs, mut outputs) = cx.split();
                let inp = inputs.port(0);
                let mut out = outputs.port(0);
                let mut peak = state.peak;
                let mut ss = state.rms_sum_sq;
                for ch in 0..out.channels() {
                    for (o, i) in out.channel(ch).iter_mut().zip(inp.channel(ch)) {
                        *o = *i;
                        let a = i.abs();
                        if a > peak {
                            peak = a;
                        }
                        ss += (*i as f64) * (*i as f64);
                    }
                }
                state.peak = peak;
                state.rms_sum_sq = ss;
                state.frames += cx.frames() as u64;
            }
            GNode::Store { .. } => {
                let (inputs, mut outputs) = cx.split();
                let inp = inputs.port(0);
                let mut out = outputs.port(0);
                for ch in 0..out.channels() {
                    for (o, i) in out.channel(ch).iter_mut().zip(inp.channel(ch)) {
                        *o = *i;
                    }
                }
            }
            GNode::Sink { .. } => {}
            GNode::Lv2 { info, meters, channels, .. } => {
                process_lv2(state, cx, info, meters, *channels);
            }
            GNode::Faust { spec, meters, channels, .. } => {
                process_faust(state, cx, spec, meters, *channels);
            }
            GNode::Bungee { channels, .. } => {
                process_bungee(state, cx, *channels);
            }
            GNode::Recorder { channels, control } => {
                process_recorder(state, cx, control, *channels);
            }
            GNode::MonitorTap { channels, tap } => {
                process_monitor_tap(state, cx, tap, *channels);
            }
        }
    }
}

fn process_monitor_tap(
    state: &mut GState,
    cx: &mut Process<'_>,
    tap: &Arc<crate::monitor::MonitorTap>,
    channels: u8,
) {
    if !tap.is_armed() {
        // Passthrough without interleave copy.
        let (inputs, mut outputs) = cx.split();
        let inp = inputs.port(0);
        let mut out = outputs.port(0);
        for ch in 0..out.channels() {
            for (o, i) in out.channel(ch).iter_mut().zip(inp.channel(ch)) {
                *o = *i;
            }
        }
        return;
    }
    let n_frames = cx.frames();
    let w = channels as usize;
    if state.rec_scratch.len() < n_frames * w {
        state.rec_scratch.resize(n_frames * w, 0.0);
    }
    let interleaved = &mut state.rec_scratch[..n_frames * w];
    {
        let (inputs, mut outputs) = cx.split();
        let inp = inputs.port(0);
        let mut out = outputs.port(0);
        for ch in 0..w {
            let src = inp.channel(ch);
            let dst = out.channel(ch);
            let n = n_frames.min(src.len()).min(dst.len());
            for i in 0..n {
                interleaved[i * w + ch] = src[i];
                dst[i] = src[i];
            }
        }
    }
    tap.push(interleaved, n_frames);
}

fn process_bungee(state: &mut GState, cx: &mut Process<'_>, channels: u8) {
    let Some(dev) = state.bungee.as_mut() else { return };
    let semitones = cx.param(0) as f32;
    let n_frames = cx.frames();
    let w = channels as usize;
    let (inputs, mut outputs) = cx.split();
    let inp = inputs.port(0);
    let mut out = outputs.port(0);
    let mut srcs: Vec<&[f32]> = Vec::with_capacity(w);
    for ch in 0..w {
        srcs.push(inp.channel(ch));
    }
    let mut dsts: Vec<&mut [f32]> = out.iter_mut().collect();
    dev.process(&srcs, &mut dsts, semitones);
    let _ = n_frames;
}

fn process_recorder(
    state: &mut GState,
    cx: &mut Process<'_>,
    control: &Arc<crate::recorder::RecorderControl>,
    channels: u8,
) {
    let n_frames = cx.frames();
    let w = channels as usize;
    if state.rec_scratch.len() < n_frames * w {
        state.rec_scratch.resize(n_frames * w, 0.0);
    }
    let interleaved = &mut state.rec_scratch[..n_frames * w];
    {
        let (inputs, mut outputs) = cx.split();
        let inp = inputs.port(0);
        let mut out = outputs.port(0);
        for ch in 0..w {
            let src = inp.channel(ch);
            let dst = out.channel(ch);
            let n = n_frames.min(src.len()).min(dst.len());
            for i in 0..n {
                interleaved[i * w + ch] = src[i];
                dst[i] = src[i];
            }
        }
    }
    control.push(interleaved, n_frames);
}

fn make_faust_runtime(
    graph_channels: u8,
    spec: &crate::faustfx::FaustSpec,
    sample_rate: u32,
) -> Option<FaustRuntime> {
    let count = lv2_instance_count(
        spec.dsp_inputs as usize,
        spec.dsp_outputs as usize,
        graph_channels,
    );
    let mut instances = Vec::new();
    for _ in 0..count {
        let mut inst = (spec.make)();
        inst.init(sample_rate as i32);
        instances.push(inst);
    }
    Some(FaustRuntime {
        instances,
        feed_a: vec![0.0f32; 8192],
        feed_b: vec![0.0f32; 8192],
        feed_out_a: vec![0.0f32; 8192],
        feed_out_b: vec![0.0f32; 8192],
    })
}

fn process_faust(
    state: &mut GState,
    cx: &mut Process<'_>,
    spec: &crate::faustfx::FaustSpec,
    meters: &Arc<std::sync::Mutex<Vec<f32>>>,
    graph_channels: u8,
) {
    let Some(rt) = state.faust.as_mut() else { return };
    let n_frames = cx.frames();
    // Push Leyline params into every adapted instance.
    for inst in rt.instances.iter_mut() {
        for (pos, ctrl) in spec.controls.iter().enumerate() {
            inst.set_param(ctrl.index, cx.param(pos as ParamIndex) as f32);
        }
    }
    let w = graph_channels as usize;
    let (inputs, mut outputs) = cx.split();
    let inp = inputs.port(0);
    let mut out = outputs.port(0);
    let mut graph_in: Vec<&[f32]> = Vec::with_capacity(w);
    for ch in 0..w {
        graph_in.push(inp.channel(ch));
    }
    let p_in = spec.dsp_inputs as usize;
    let p_out = spec.dsp_outputs as usize;
    let dual_mono = p_in == 1 && p_out == 1 && w == 2;
    let dual_feed = p_in == 2 && p_out == 2 && w == 1;

    let FaustRuntime {
        instances,
        feed_a,
        feed_b,
        feed_out_a,
        feed_out_b,
    } = rt;

    if dual_mono {
        let mut dsts: Vec<&mut [f32]> = out.iter_mut().collect();
        for inst_i in 0..2 {
            if let (Some(inst), Some(dst)) = (instances.get_mut(inst_i), dsts.get_mut(inst_i)) {
                let src = graph_in[inst_i];
                inst.compute(n_frames as i32, &[src], &mut [&mut **dst]);
            }
        }
    } else if dual_feed {
        if let Some(inst) = instances.first_mut() {
            let mono = graph_in[0];
            let n = mono.len().min(n_frames);
            if feed_a.len() < n_frames {
                feed_a.resize(n_frames, 0.0);
                feed_b.resize(n_frames, 0.0);
                feed_out_a.resize(n_frames, 0.0);
                feed_out_b.resize(n_frames, 0.0);
            }
            feed_a[..n].copy_from_slice(&mono[..n]);
            feed_b[..n].copy_from_slice(&mono[..n]);
            inst.compute(
                n_frames as i32,
                &[&feed_a[..n_frames], &feed_b[..n_frames]],
                &mut [&mut feed_out_a[..n_frames], &mut feed_out_b[..n_frames]],
            );
            let out0 = out.channel(0);
            let m = n_frames.min(out0.len());
            for i in 0..m {
                out0[i] = (feed_out_a[i] + feed_out_b[i]) * 0.5;
            }
        }
    } else {
        // Direct mapping.
        if let Some(inst) = instances.first_mut() {
            let mut srcs: Vec<&[f32]> = Vec::new();
            for k in 0..p_in.min(w) {
                srcs.push(graph_in[k]);
            }
            while srcs.len() < p_in {
                srcs.push(&[]);
            }
            let mut dsts: Vec<&mut [f32]> = out.iter_mut().collect();
            dsts.truncate(p_out.min(w));
            inst.compute(n_frames as i32, &srcs, &mut dsts);
        }
    }

    // Meters: read bargraph params from first instance.
    if !spec.meters.is_empty() {
        if let Some(inst) = instances.first() {
            let vals: Vec<f32> = spec
                .meters
                .iter()
                .map(|m| inst.get_param(m.index).unwrap_or(0.0))
                .collect();
            if let Ok(mut g) = meters.try_lock() {
                *g = vals;
            }
        }
    }
}

/// Adaptation instance count per the mono/stereo rule.
pub fn lv2_instance_count(plugin_in: usize, plugin_out: usize, graph_channels: u8) -> usize {
    let w = graph_channels as usize;
    if plugin_in == w && plugin_out == w {
        1
    } else if plugin_in == 1 && plugin_out == 1 && w == 2 {
        2 // dual-mono
    } else if plugin_in == 2 && plugin_out == 2 && w == 1 {
        1 // dual-feed, summed output
    } else {
        1 // fallback: direct map truncated in process_lv2
    }
}

fn make_lv2_runtime(
    uri: &str,
    graph_channels: u8,
    info: &PluginInfo,
    sample_rate: u32,
) -> Option<Lv2Runtime> {
    let cat = catalog()?;
    let count = lv2_instance_count(
        info.audio_in_ports.len(),
        info.audio_out_ports.len(),
        graph_channels,
    );
    let control_values: Vec<f32> = info
        .control_in_ports
        .iter()
        .map(|pi| {
            info.ports
                .iter()
                .find(|p| p.index == *pi)
                .map(|p| p.default)
                .unwrap_or(0.0)
        })
        .collect();
    let cv_scratch: Vec<Vec<f32>> = info
        .ports
        .iter()
        .filter(|p| p.is_cv)
        .map(|_| vec![0.0f32; 8192])
        .collect();
    let meter_values: Vec<f32> = info
        .control_out_ports
        .iter()
        .map(|pi| {
            info.ports
                .iter()
                .find(|p| p.index == *pi)
                .map(|p| p.default)
                .unwrap_or(0.0)
        })
        .collect();
    let mut dummy_in: Vec<Vec<f32>> = info
        .audio_in_ports
        .iter()
        .map(|_| vec![0.0f32; 8192])
        .collect();
    let mut dummy_out: Vec<Vec<f32>> = info
        .audio_out_ports
        .iter()
        .map(|_| vec![0.0f32; 8192])
        .collect();
    let mut instances = Vec::new();
    for inst_i in 0..count {
        let _ = inst_i;
        let inst = unsafe { cat.instantiate(uri, sample_rate as f64) };
        let Some(mut inst) = inst else {
            return None;
        };
        // Connect every port BEFORE activate: several plugin families
        // (e.g. Calf) read control values inside activate() to init
        // their DSP; connecting afterwards leaves zeroed coefficients
        // (permanent silence / NaN). Control/CV/meter pointers target
        // the runtime-owned buffers below (stable heap addresses).
        for (k, port_idx) in info.audio_in_ports.iter().enumerate() {
            unsafe { inst.connect_port_mut(*port_idx, dummy_in[k].as_mut_ptr()) };
        }
        for (k, port_idx) in info.audio_out_ports.iter().enumerate() {
            unsafe { inst.connect_port_mut(*port_idx, dummy_out[k].as_mut_ptr()) };
        }
        let active = unsafe { inst.activate() };
        instances.push(Lv2Instance { active });
    }
    Some(Lv2Runtime {
        instances,
        control_values,
        cv_scratch,
        feed_a: vec![0.0f32; 8192],
        feed_b: vec![0.0f32; 8192],
        feed_out_a: vec![0.0f32; 8192],
        feed_out_b: vec![0.0f32; 8192],
        meter_values,
        dummy_in,
        dummy_out,
    })
}

fn process_lv2(
    state: &mut GState,
    cx: &mut Process<'_>,
    info: &PluginInfo,
    meters: &Arc<std::sync::Mutex<Vec<f32>>>,
    graph_channels: u8,
) {
    let Some(rt) = state.lv2.as_mut() else { return };
    let n_frames = cx.frames();
    // Refresh control values from Leyline params.
    for (i, v) in rt.control_values.iter_mut().enumerate() {
        *v = cx.param(i as ParamIndex) as f32;
    }
    let w = graph_channels as usize;
    let p_in = info.audio_in_ports.len();
    let p_out = info.audio_out_ports.len();

    let (inputs, mut outputs) = cx.split();
    let inp = inputs.port(0);
    let mut out = outputs.port(0);

    // Collect graph input channels.
    let mut graph_in: Vec<&[f32]> = Vec::with_capacity(w);
    for ch in 0..w {
        graph_in.push(inp.channel(ch));
    }

    // Ensure scratch sized (growth happens here, control-rate; blocks
    // are bounded by Config::max_block so this converges quickly).
    for buf in rt.cv_scratch.iter_mut() {
        if buf.len() < n_frames {
            buf.resize(n_frames, 0.0);
        }
    }
    if rt.feed_a.len() < n_frames {
        rt.feed_a.resize(n_frames, 0.0);
        rt.feed_b.resize(n_frames, 0.0);
    }

    let dual_mono = p_in == 1 && p_out == 1 && w == 2;
    let dual_feed = p_in == 2 && p_out == 2 && w == 1;

    // Destructure for disjoint field borrows in helper calls.
    let Lv2Runtime {
        instances,
        control_values,
        cv_scratch,
        feed_a,
        feed_b,
        feed_out_a,
        feed_out_b,
        meter_values,
        dummy_in: _,
        dummy_out: _,
    } = rt;

    if dual_mono {
        // Two instances, one per graph channel.
        let mut dsts: Vec<&mut [f32]> = out.iter_mut().collect();
        for inst_i in 0..2 {
            if let (Some(inst), Some(dst)) = (instances.get_mut(inst_i), dsts.get_mut(inst_i)) {
                let src = graph_in[inst_i];
                run_lv2_instance(
                    &mut inst.active,
                    info,
                    control_values,
                    cv_scratch,
                    meter_values,
                    &[src],
                    &mut [dst],
                    n_frames,
                );
            }
        }
    } else if dual_feed {
        if let Some(inst) = instances.first_mut() {
            let mono = graph_in[0];
            let n = mono.len().min(n_frames);
            if feed_a.len() < n_frames {
                feed_a.resize(n_frames, 0.0);
                feed_b.resize(n_frames, 0.0);
                feed_out_a.resize(n_frames, 0.0);
                feed_out_b.resize(n_frames, 0.0);
            }
            feed_a[..n].copy_from_slice(&mono[..n]);
            feed_b[..n].copy_from_slice(&mono[..n]);
            let mut outs: Vec<&mut [f32]> =
                vec![&mut feed_out_a[..n_frames], &mut feed_out_b[..n_frames]];
            run_lv2_instance(
                &mut inst.active,
                info,
                control_values,
                cv_scratch,
                meter_values,
                &[&feed_a[..n_frames], &feed_b[..n_frames]],
                &mut outs,
                n_frames,
            );
            let out0 = out.channel(0);
            let m = n_frames.min(out0.len());
            for i in 0..m {
                out0[i] = (feed_out_a[i] + feed_out_b[i]) * 0.5;
            }
        }
    } else {
        // Direct mapping (builder guarantees matching counts).
        if let Some(inst) = instances.first_mut() {
            let mut srcs: Vec<&[f32]> = Vec::new();
            for k in 0..p_in.min(w) {
                srcs.push(graph_in[k]);
            }
            while srcs.len() < p_in {
                srcs.push(&[]);
            }
            let mut dsts: Vec<&mut [f32]> = out.iter_mut().collect();
            dsts.truncate(p_out.min(w));
            run_lv2_instance(
                &mut inst.active,
                info,
                control_values,
                cv_scratch,
                meter_values,
                &srcs,
                &mut dsts,
                n_frames,
            );
        }
    }

    // Publish meters (non-blocking; drop if contended).
    if !meter_values.is_empty() {
        if let Ok(mut g) = meters.try_lock() {
            g.clone_from(meter_values);
        }
    }
}

fn run_lv2_instance(
    active: &mut lilv::instance::ActiveInstance,
    info: &PluginInfo,
    control_values: &mut [f32],
    cv_scratch: &mut [Vec<f32>],
    meter_values: &mut [f32],
    srcs: &[&[f32]],
    dsts: &mut [&mut [f32]],
    n_frames: usize,
) {
    let inst = active.instance_mut();
    // Audio inputs.
    for (k, port_idx) in info.audio_in_ports.iter().enumerate() {
        let data: *const f32 = srcs.get(k).map(|s| s.as_ptr()).unwrap_or(std::ptr::null());
        unsafe { inst.connect_port(*port_idx, data) };
    }
    // Audio outputs.
    for (k, port_idx) in info.audio_out_ports.iter().enumerate() {
        let data: *mut f32 = dsts.get_mut(k).map(|s| s.as_mut_ptr()).unwrap_or(std::ptr::null_mut());
        unsafe { inst.connect_port_mut(*port_idx, data) };
    }
    // Control inputs.
    for (k, port_idx) in info.control_in_ports.iter().enumerate() {
        if let Some(slot) = control_values.get_mut(k) {
            let ptr = slot as *mut f32;
            unsafe { inst.connect_port_mut(*port_idx, ptr) };
        }
    }
    // CV ports -> zeroed scratch.
    let mut cv_i = 0;
    for p in &info.ports {
        if p.is_cv {
            if let Some(buf) = cv_scratch.get_mut(cv_i) {
                if buf.len() < n_frames {
                    buf.resize(n_frames, 0.0);
                }
                let ptr = buf.as_mut_ptr();
                unsafe { inst.connect_port_mut(p.index, ptr) };
            }
            cv_i += 1;
        }
    }
    // Control outputs (meters, incl. latency) -> meter slots.
    for (m_i, port_idx) in info.control_out_ports.iter().enumerate() {
        if let Some(slot) = meter_values.get_mut(m_i) {
            let ptr = slot as *mut f32;
            unsafe { inst.connect_port_mut(*port_idx, ptr) };
        }
    }
    unsafe { active.run(n_frames) };
}

// Tiny leak helpers for Ports slices (see Sum comment above).
fn leak1(v: u16) -> &'static [u16] {
    Box::leak(vec![v].into_boxed_slice())
}
fn leak2(v: u16) -> &'static [u16] {
    Box::leak(vec![v, v].into_boxed_slice())
}

/// Everything the JACK layer needs to know about the compiled graph.
#[derive(Clone, Default)]
pub struct GraphIoLayout {
    /// App input channel index per (channel name) start.
    pub channel_input_base: HashMap<String, u16>,
    /// App output channel index per channel name start.
    pub channel_output_base: HashMap<String, u16>,
    /// App output channel index per send destination address
    /// (`jack/...`) start. Multiple sends to one dest share channels
    /// (Leyline sums contributions into app outputs).
    pub send_output_base: HashMap<String, u16>,
    pub total_inputs: u16,
    pub total_outputs: u16,
    /// NodeId for every effect address -> (effect node, mix node).
    pub effect_nodes: HashMap<String, (NodeId, Option<NodeId>)>,
    /// NodeId for every channel output address.
    pub channel_output_node: HashMap<String, NodeId>,
    /// Level tap index per channel name (into the levels table).
    pub level_index: HashMap<String, usize>,
    /// Stable numeric id per channel name for telemetry frames.
    pub channel_ids: HashMap<String, u32>,
    /// Meter readback per effect address (LV2 control-out values).
    pub effect_meters: HashMap<String, Arc<std::sync::Mutex<Vec<f32>>>>,
    /// Recorder controls per effect address (action dispatch).
    pub recorders: HashMap<String, Arc<crate::recorder::RecorderControl>>,
    /// Monitor taps per address (channel input/output, effect outputs).
    pub monitor_taps: crate::monitor::TapMap,
}

fn bungee_latency(channels: u8) -> u32 {
    // Probe once per channel count at 48k: create + measure + drop.
    // (Latency is sample-rate dependent in seconds; frames scale
    // approximately linearly — engine rebuilds with real rate via
    // make_state-created instance latency for telemetry only;
    // Leyline compensation uses this static value.)
    match crate::bungee::BungeePitch::new(48_000, channels as usize) {
        Some(d) => d.latency(),
        None => 0,
    }
}

impl std::fmt::Debug for GraphIoLayout {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("GraphIoLayout")
            .field("total_inputs", &self.total_inputs)
            .field("total_outputs", &self.total_outputs)
            .field("channels", &self.channel_ids.len())
            .field("effects", &self.effect_nodes.len())
            .finish_non_exhaustive()
    }
}

fn faust_gnode(uri: &str, channels: u8) -> Option<GNode> {
    let spec = crate::faustfx::spec_for(uri)?;
    let w = channels as usize;
    let (pi, po) = (spec.dsp_inputs as usize, spec.dsp_outputs as usize);
    let shape_ok = (pi == w && po == w)
        || (pi == 1 && po == 1 && w == 2)
        || (pi == 2 && po == 2 && w == 1);
    if !shape_ok {
        return None;
    }
    Some(GNode::Faust {
        uri: uri.to_string(),
        channels,
        spec,
        meters: Arc::new(std::sync::Mutex::new(Vec::new())),
    })
}

fn lv2_gnode(uri: &str, channels: u8, sample_rate: u32) -> Option<GNode> {
    let cat = catalog()?;
    let info = cat.info(uri)?;
    if !info.supported {
        return None;
    }
    // Only the three adaptation shapes are hosted; anything else
    // falls back to passthrough in the builder.
    let w = channels as usize;
    let (pi, po) = (info.audio_in_ports.len(), info.audio_out_ports.len());
    let shape_ok = (pi == w && po == w)
        || (pi == 1 && po == 1 && w == 2)
        || (pi == 2 && po == 2 && w == 1);
    if !shape_ok {
        return None;
    }
    let latency = cat.latency_frames(uri, sample_rate);
    Some(GNode::Lv2 {
        uri: uri.to_string(),
        channels,
        info: Arc::new(info),
        latency,
        meters: Arc::new(std::sync::Mutex::new(Vec::new())),
    })
}

/// Build a Leyline Description + IO layout from a preset.
///
/// NodeId allocation is deterministic per build (counter), but
/// Leyline state continuity keys on NodeId across publishes, so IDs
/// must be stable for a given preset shape. We derive them from a
/// hash of the address string (stable across rebuilds when the
/// preset structure is unchanged).
pub fn build_description(
    preset: &Preset,
    sample_rate: u32,
    recorders: &mut HashMap<String, Arc<crate::recorder::RecorderControl>>,
    taps: &mut crate::monitor::TapMap,
) -> (Description<GNode>, GraphIoLayout) {
    let mut desc = Description::new();
    let mut layout = GraphIoLayout::default();
    let mut next_app_in: u16 = 0;
    let mut next_app_out: u16 = 0;
    let mut level_counter: usize = 0;

    let node_id = |addr: &str| -> NodeId {
        // FNV-1a style hash -> stable u64 id (nonzero).
        let mut h: u64 = 0xcbf2_9ce4_8422_2325;
        for b in addr.bytes() {
            h ^= b as u64;
            h = h.wrapping_mul(0x100_0000_01b3);
        }
        NodeId(((h % (u64::MAX - 1)) + 1) as u128)
    };

    // Monitor tap helper: get-or-create the persistent tap for an
    // address and add its node to the description.
    let mut add_tap = |desc: &mut Description<GNode>,
                       layout: &mut GraphIoLayout,
                       taps: &mut crate::monitor::TapMap,
                       addr: &str,
                       chn: u8,
                       from: leyline::PortRef|
     -> leyline::PortRef {
        let tap = taps
            .entry(addr.to_string())
            .or_insert_with(|| Arc::new(crate::monitor::MonitorTap::new(chn as usize)))
            .clone();
        layout.monitor_taps.insert(addr.to_string(), Arc::clone(&tap));
        let id = node_id(&format!("{addr}#tap"));
        desc.add(id, GNode::MonitorTap { channels: chn, tap });
        desc.connect(from, id.port(0));
        id.port(0)
    };

    // First pass: assign app IO bases and level indexes.
    for (name, ch) in &preset.channels {
        layout.channel_input_base.insert(name.clone(), next_app_in);
        next_app_in += ch.channels as u16;
        layout.channel_output_base.insert(name.clone(), next_app_out);
        next_app_out += ch.channels as u16;
        layout.level_index.insert(name.clone(), level_counter);
        level_counter += 1;
        layout.channel_ids.insert(name.clone(), (level_counter as u32) - 1);
    }

    // Channel input anchor nodes: Store fed from app inputs.
    for (name, ch) in &preset.channels {
        let chn = ch.channels;
        let id = node_id(&format!("{}#in", name));
        desc.add(id, GNode::Store { channels: chn });
        desc.connect_input(*layout.channel_input_base.get(name).unwrap_or(&0), id.port(0));
    }

    // Effect chains.
    for (name, ch) in &preset.channels {
        let chn = ch.channels;
        // Chain head source = channel input anchor -> monitor tap.
        let mut prev_addr = crate::state::channel_input(name);
        let anchor_id = node_id(&format!("{}#in", name));
        let mut prev_port: leyline::PortRef =
            add_tap(&mut desc, &mut layout, taps, &prev_addr.clone(), chn, anchor_id.port(0));
        let mut prev_node = anchor_id;

        for fx in &ch.effects {
            let fx_in_addr = format!("channel/{}/effect/{}", name, fx.id);
            let eff_node = node_id(&fx_in_addr);
            let is_send = fx.uri == URI_SEND;

            // Resolve input sources.
            let sources: Vec<String> = if fx.inputs.is_empty() {
                vec![prev_addr.clone()]
            } else {
                fx.inputs.clone()
            };

            // Build the (possibly summed) input feed for this effect.
            let feed_node: NodeId;
            let feed_port: leyline::PortRef;
            if sources.len() == 1 {
                let (_n, p) = resolve_source(&sources[0], &node_id, &layout, preset);
                feed_port = p;
            } else {
                feed_node = node_id(&format!("{}#sum", fx_in_addr));
                desc.add(feed_node, GNode::Sum { sources: sources.len() as u8, channels: chn });
                for (i, src) in sources.iter().enumerate() {
                    let (_n, p) = resolve_source(src, &node_id, &layout, preset);
                    desc.connect(p, feed_node.port(i as u16));
                }
                feed_port = feed_node.port(0);
            }

            if is_send {
                // Send: volume node straight to a JACK app output.
                // Destination is fx.destination (wired below).
                desc.add(eff_node, GNode::Volume { channels: chn });
                desc.connect(feed_port, eff_node.port(0));
                layout.effect_nodes.insert(fx_in_addr.clone(), (eff_node, None));
                let _ = add_tap(&mut desc, &mut layout, taps, &fx_in_addr, chn, eff_node.port(0));
                // Chain continues from previous node (send is a tap,
                // it does not replace the chain signal).
                continue;
            }

            // Regular effect node.
            let gnode = match fx.uri.as_str() {
                URI_VOLUME | URI_FADER => GNode::Volume { channels: chn },
                URI_PAN => GNode::Pan,
                crate::state::URI_RECORDER => {
                    // Reuse across rebuilds so in-progress recordings survive.
                    let ctl = recorders
                        .entry(fx_in_addr.clone())
                        .or_insert_with(|| Arc::new(crate::recorder::RecorderControl::new()))
                        .clone();
                    layout.recorders.insert(fx_in_addr.clone(), Arc::clone(&ctl));
                    GNode::Recorder { channels: chn, control: ctl }
                }
                crate::bungee::URI_PITCH => GNode::Bungee {
                    channels: chn,
                    latency: bungee_latency(chn),
                },
                _ => match faust_gnode(&fx.uri, chn) {
                    Some(n) => {
                        if let GNode::Faust { meters, spec, .. } = &n {
                            let sizes = vec![0.0f32; spec.meters.len()];
                            *meters.lock().unwrap() = sizes;
                            layout.effect_meters.insert(fx_in_addr.clone(), meters.clone());
                        }
                        n
                    }
                    None => match lv2_gnode(&fx.uri, chn, sample_rate) {
                        Some(n) => {
                            if let GNode::Lv2 { meters, info, .. } = &n {
                                let sizes = vec![0.0f32; info.control_out_ports.len()];
                                *meters.lock().unwrap() = sizes;
                                layout.effect_meters.insert(fx_in_addr.clone(), meters.clone());
                            }
                            n
                        }
                        None => GNode::Store { channels: chn },
                    },
                },
            };
            desc.add(eff_node, gnode);
            desc.connect(feed_port, eff_node.port(0));

            // Framework mix wrapper.
            let mix_node = node_id(&format!("{}#mix", fx_in_addr));
            desc.add(mix_node, GNode::Mix { channels: chn });
            desc.connect(feed_port, mix_node.port(0)); // dry
            desc.connect(eff_node.port(0), mix_node.port(1)); // wet

            layout.effect_nodes.insert(fx_in_addr.clone(), (eff_node, Some(mix_node)));

            prev_addr = fx_in_addr.clone();
            prev_node = mix_node;
            prev_port = add_tap(&mut desc, &mut layout, taps, &fx_in_addr, chn, mix_node.port(0));
            let _ = prev_node;
        }

        // Channel out: tap (levels) -> app outputs.
        let tap_node = node_id(&format!("{}#tap", name));
        let lvl_idx = *layout.level_index.get(name).unwrap_or(&0);
        desc.add(tap_node, GNode::Tap { channels: chn, level_index: lvl_idx });
        desc.connect(prev_port, tap_node.port(0));
        let out_addr = crate::state::channel_output(name);
        let out_port = add_tap(&mut desc, &mut layout, taps, &out_addr, chn, tap_node.port(0));
        desc.connect_output(out_port, *layout.channel_output_base.get(name).unwrap_or(&0));
        layout.channel_output_node.insert(name.clone(), tap_node);
        let _ = prev_addr;
    }

    // Send destinations get app-output bases (after all channel
    // outputs; destinations are jack destinations like
    // "System:playback_3").
    for (_name, ch) in &preset.channels {
        for fx in &ch.effects {
            if fx.uri == URI_SEND {
                if let Some(dest) = &fx.destination {
                    let key = format!("jack/{dest}");
                    if !layout.send_output_base.contains_key(&key) {
                        layout.send_output_base.insert(key, next_app_out);
                        next_app_out += ch.channels as u16;
                    }
                }
            }
        }
    }
    // Wire send nodes to their app outputs.
    for (name, ch) in &preset.channels {
        for fx in &ch.effects {
            if fx.uri == URI_SEND {
                if let Some(dest) = &fx.destination {
                    let key = format!("jack/{dest}");
                    let base = *layout.send_output_base.get(&key).unwrap_or(&0);
                    let eff_node = node_id(&format!("channel/{}/effect/{}", name, fx.id));
                    desc.connect_output(eff_node.port(0), base);
                }
            }
        }
    }

    layout.total_inputs = next_app_in;
    layout.total_outputs = next_app_out;
    (desc, layout)
}

fn resolve_source(
    addr: &str,
    node_id: &dyn Fn(&str) -> NodeId,
    _layout: &GraphIoLayout,
    _preset: &Preset,
) -> (NodeId, leyline::PortRef) {
    match crate::state::parse_address(addr) {
        Some(Address::ChannelInput { channel }) => {
            let id = node_id(&format!("channel/{channel}/input#tap"));
            (id, id.port(0))
        }
        Some(Address::ChannelOutput { channel }) => {
            let id = node_id(&format!("channel/{channel}/output#tap"));
            (id, id.port(0))
        }
        Some(Address::EffectOutput { channel, effect }) => {
            // Effect output as seen by other nodes is its monitor tap
            // (post-mix; for sends, post-volume).
            let id = node_id(&format!("channel/{}/effect/{}#tap", channel, effect));
            (id, id.port(0))
        }
        _ => {
            // Unknown source: feed silence via a fresh Sink-fed Store
            // is overkill; use a dedicated silence node id.
            let id = node_id("silence#src");
            (id, id.port(0))
        }
    }
}

/// Collect initial param values to carry into a published plan:
/// (node, param index, value) for every effect param we know.
pub fn carried_params(
    preset: &Preset,
    layout: &GraphIoLayout,
) -> Vec<(NodeId, ParamIndex, f64)> {
    let mut out = Vec::new();
    for (name, ch) in &preset.channels {
        for fx in &ch.effects {
            let eff_addr = format!("channel/{}/effect/{}", name, fx.id);
            let Some(&(eff_node, mix_node)) = layout.effect_nodes.get(&eff_addr) else {
                continue;
            };
            match fx.uri.as_str() {
                URI_VOLUME | URI_FADER | URI_SEND => {
                    if let Some(v) = fx.params.get("level_db") {
                        out.push((eff_node, 0, *v));
                    }
                }
                URI_PAN => {
                    if let Some(v) = fx.params.get("balance") {
                        out.push((eff_node, 0, *v));
                    }
                }
                crate::bungee::URI_PITCH => {
                    if let Some(v) = fx.params.get("semitones") {
                        out.push((eff_node, 0, *v));
                    }
                }
                _ => {
                    // LV2 or Faust: map params by symbol.
                    if let Some(spec) = crate::faustfx::spec_for(&fx.uri) {
                        for (pos, c) in spec.controls.iter().enumerate() {
                            if let Some(v) = fx.params.get(&c.label) {
                                out.push((eff_node, pos as ParamIndex, *v));
                            }
                        }
                    } else if let Some(cat) = catalog() {
                        if let Some(info) = cat.info(&fx.uri) {
                            for (pos, port_idx) in info.control_in_ports.iter().enumerate() {
                                if let Some(p) = info.ports.iter().find(|p| p.index == *port_idx) {
                                    if let Some(v) = fx.params.get(&p.symbol) {
                                        out.push((eff_node, pos as ParamIndex, *v));
                                    }
                                }
                            }
                        }
                    }
                }
            }
            if let Some(mn) = mix_node {
                let mix = fx.params.get("mix").copied().unwrap_or(1.0);
                out.push((mn, 0, mix));
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::state::{ChannelState, EffectState, Preset};
    use std::collections::BTreeMap;

    fn sample_preset() -> Preset {
        let mut p = Preset::default();
        let mut fx1 = EffectState {
            id: "e1".into(),
            uri: URI_VOLUME.into(),
            inputs: vec![],
            params: BTreeMap::new(),
            destination: None,
        };
        fx1.params.insert("level_db".into(), -6.0);
        let ch = ChannelState {
            channels: 2,
            input: None,
            outputs: vec![],
            effects: vec![fx1],
            fader_db: 0.0,
        };
        p.channels.insert("vox".into(), ch);
        p
    }

    #[test]
    fn builds_description() {
        let preset = sample_preset();
        let (desc, layout) = build_description(&preset, 48_000, &mut HashMap::new(), &mut HashMap::new());
        assert_eq!(layout.total_inputs, 2);
        assert_eq!(layout.total_outputs, 2);
        assert!(layout.effect_nodes.contains_key("channel/vox/effect/e1"));
        // Compile-check via a real engine publish.
        let config = leyline::Config::new(48_000, 256);
        let (mut control, _audio) = leyline::new::<GNode>(config).unwrap();
        control.publish(desc, leyline::When::Asap).expect("publish ok");
    }

    #[test]
    fn carried_params_include_mix() {
        let preset = sample_preset();
        let (_desc, layout) = build_description(&preset, 48_000, &mut HashMap::new(), &mut HashMap::new());
        let carried = carried_params(&preset, &layout);
        assert!(carried.iter().any(|(_, i, v)| *i == 0 && *v == 1.0), "mix carried");
        assert!(carried.iter().any(|(_, _, v)| *v == -6.0), "level carried");
    }
// Offline integration test: sine through a real LV2 plugin via Leyline.

use super::*;

fn sine(n: usize, freq: f32, sr: f32, amp: f32) -> Vec<f32> {
    (0..n)
        .map(|i| amp * (2.0 * std::f32::consts::PI * freq * i as f32 / sr).sin())
        .collect()
}

#[test]
fn lv2_sine_through_calf_compressor() {
    crate::lv2host::Lv2Catalog::load();
    let cat = crate::lv2host::catalog().expect("catalog");
    let uri = "http://calf.sourceforge.net/plugins/Compressor";
    let info = cat.info(uri).expect("calf compressor in catalog");
    assert!(info.supported, "unsupported: {:?}", info.unsupported_reason);
    let latency = cat.latency_frames(uri, 48_000);
    let node = GNode::Lv2 {
        uri: uri.to_string(),
        channels: 2,
        info: Arc::new(info.clone()),
        latency,
        meters: Arc::new(std::sync::Mutex::new(Vec::new())),
    };
    let mut engine = leyline::Offline::<GNode>::new(leyline::Config::new(48_000, 512))
        .expect("config");
    let id = NodeId(42);
    let mut desc = Description::new();
    desc.add(id, node);
    desc.connect_input(0, id.port(0));
    desc.connect_output(id.port(0), 0);
    engine.control.publish(desc, leyline::When::Asap).expect("publish");

    let frames = 48_000; // 1 second
    let input = sine(frames, 440.0, 48_000.0, 0.5);
    let mut out_l = vec![0.0f32; frames];
    let mut out_r = vec![0.0f32; frames];
    let ins: [&[f32]; 2] = [&input, &input];
    let mut outs: [&mut [f32]; 2] = [&mut out_l, &mut out_r];
    engine.render(leyline::Io::new(frames, &ins, &mut outs));

    let rms = (out_l.iter().skip(4096).map(|x| (*x as f64) * (*x as f64)).sum::<f64>()
        / (frames - 4096) as f64)
        .sqrt();
    let peak = out_l.iter().fold(0.0f32, |m, x| m.max(x.abs()));
    eprintln!("calf compressor: rms={rms:.4} peak={peak:.4} (in rms ~0.354)");
    assert!(rms > 0.01, "signal must pass through LV2 plugin, rms={rms}");
}

#[test]
fn lv2_sine_through_meters_passthrough() {
    crate::lv2host::Lv2Catalog::load();
    let cat = crate::lv2host::catalog().expect("catalog");
    // Any supported stereo plugin from the catalog.
    let info = cat
        .all_infos()
        .into_iter()
        .find(|i| i.supported && i.audio_in_ports.len() == 2 && i.audio_out_ports.len() == 2)
        .expect("a supported stereo plugin");
    let uri = info.uri.clone();
    let latency = cat.latency_frames(&uri, 48_000);
    let node = GNode::Lv2 {
        uri: uri.clone(),
        channels: 2,
        info: Arc::new(info),
        latency,
        meters: Arc::new(std::sync::Mutex::new(Vec::new())),
    };
    let mut engine = leyline::Offline::<GNode>::new(leyline::Config::new(48_000, 512))
        .expect("config");
    let id = NodeId(43);
    let mut desc = Description::new();
    desc.add(id, node);
    desc.connect_input(0, id.port(0));
    desc.connect_output(id.port(0), 0);
    engine.control.publish(desc, leyline::When::Asap).expect("publish");
    let frames = 24_000;
    let input = sine(frames, 440.0, 48_000.0, 0.5);
    let mut out_l = vec![0.0f32; frames];
    let mut out_r = vec![0.0f32; frames];
    let ins: [&[f32]; 2] = [&input, &input];
    let mut outs: [&mut [f32]; 2] = [&mut out_l, &mut out_r];
    engine.render(leyline::Io::new(frames, &ins, &mut outs));
    let rms = (out_l.iter().skip(2048).map(|x| (*x as f64) * (*x as f64)).sum::<f64>()
        / (frames - 2048) as f64)
        .sqrt();
    eprintln!("{uri}: rms={rms:.4}");
    assert!(rms > 0.01, "signal must pass, rms={rms}");
}


#[test]
fn faust_eq3p_sine_through_node() {
    let spec = crate::faustfx::spec_for(crate::faustfx::URI_EQ3P).unwrap();
    let mut engine = leyline::Offline::<GNode>::new(leyline::Config::new(48_000, 512)).expect("cfg");
    let id = NodeId(901);
    let mut desc = Description::new();
    desc.add(id, GNode::Faust {
        uri: spec.uri.to_string(), channels: 1, spec,
        meters: Arc::new(std::sync::Mutex::new(Vec::new())),
    });
    desc.connect_input(0, id.port(0));
    desc.connect_output(id.port(0), 0);
    engine.control.publish(desc, leyline::When::Asap).expect("publish");
    let frames = 24_000usize;
    let input = sine(frames, 1000.0, 48_000.0, 0.5);
    let mut out = vec![0.0f32; frames];
    let ins: [&[f32]; 1] = [&input];
    let mut outs: [&mut [f32]; 1] = [&mut out];
    engine.render(leyline::Io::new(frames, &ins, &mut outs));
    let rms = (out.iter().skip(2048).map(|x| (*x as f64) * (*x as f64)).sum::<f64>()
        / (frames - 2048) as f64).sqrt();
    assert!(rms > 0.1, "eq3p node rms={rms}");
}

#[test]
fn faust_comp_meter_moves() {
    crate::lv2host::Lv2Catalog::load();
    let spec = crate::faustfx::spec_for(crate::faustfx::URI_COMP).unwrap();
    let meters = Arc::new(std::sync::Mutex::new(Vec::new()));
    let mut engine = leyline::Offline::<GNode>::new(leyline::Config::new(48_000, 512)).expect("cfg");
    let id = NodeId(902);
    let mut desc = Description::new();
    desc.add(id, GNode::Faust {
        uri: spec.uri.to_string(), channels: 1, spec,
        meters: Arc::clone(&meters),
    });
    desc.connect_input(0, id.port(0));
    desc.connect_output(id.port(0), 0);
    engine.control.publish(desc, leyline::When::Asap).expect("publish");
    let frames = 48_000usize;
    let input = sine(frames, 440.0, 48_000.0, 0.9);
    let mut out = vec![0.0f32; frames];
    let ins: [&[f32]; 1] = [&input];
    let mut outs: [&mut [f32]; 1] = [&mut out];
    engine.render(leyline::Io::new(frames, &ins, &mut outs));
    let m = meters.lock().unwrap().clone();
    eprintln!("comp meters after loud sine: {m:?}");
    assert!(!m.is_empty(), "meter values present");
    assert!(m.iter().any(|v| *v < -1.0), "GR meter should show reduction: {m:?}");
}

}
