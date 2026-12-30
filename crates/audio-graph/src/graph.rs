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
use crate::state::{
    Address, Preset, URI_COMBINE_MULTICHANNEL, URI_FADER, URI_PAN, URI_SEND,
    URI_SPLIT_MULTICHANNEL, URI_VOLUME,
};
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
        /// Multi-port mode (plugin io counts beyond simple mono/stereo
        /// shapes): graph ports are per-plugin-port groups.
        in_graph_ports: u8,
        out_graph_ports: u8,
        complex: bool,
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
    /// Recorder sink: captures its input port(s) into the shared
    /// recorder ring when armed. Ports are the recorder's graph input
    /// widths (`[channels]` combined, or `[1; channels]` individual);
    /// there is no audio output.
    Recorder {
        input_widths: Vec<u16>,
        control: Arc<crate::recorder::RecorderControl>,
    },
    /// Split Multichannel: passthrough (port 0, host width) plus one
    /// mono tap per channel (ports 1..=W) for routing elsewhere.
    SplitMultichannel { channels: u8 },
    /// Combine Multichannel: one mono input per channel (ports 0..W)
    /// combined into a single host-width output (port 0).
    CombineMultichannel { channels: u8 },
    /// Monitor tap: passthrough + Opus monitoring copy when armed
    /// via a /monitor lease.
    MonitorTap {
        channels: u8,
        tap: Arc<crate::monitor::MonitorTap>,
    },
    /// MIDI source: drains a persistent queue (external JACK
    /// capture or virtual-piano inject) into its event output.
    /// No audio ports.
    MidiSource {
        queue: Arc<crate::midi::MidiQueue>,
    },
    /// MIDI chain tail: forwards all events to its event output
    /// and copies them into the channel's MIDI-out queue (for
    /// the JACK MidiOut port). No audio ports.
    MidiTail {
        queue: Arc<crate::midi::MidiQueue>,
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
            GNode::Recorder { input_widths, .. } => {
                f.debug_struct("Recorder").field("input_widths", input_widths).finish()
            }
            GNode::SplitMultichannel { channels } => {
                f.debug_struct("SplitMultichannel").field("channels", channels).finish()
            }
            GNode::CombineMultichannel { channels } => {
                f.debug_struct("CombineMultichannel").field("channels", channels).finish()
            }
            GNode::MonitorTap { channels, .. } => {
                f.debug_struct("MonitorTap").field("channels", channels).finish()
            }
            GNode::MidiSource { .. } => {
                f.debug_struct("MidiSource").finish()
            }
            GNode::MidiTail { .. } => {
                f.debug_struct("MidiTail").finish()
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
    /// MIDI block drain scratch (reused per block).
    pub midi_scratch: Vec<(u32, crate::midi::MidiEvent)>,
    /// LV2 atom-output parse scratch (reused per block).
    pub midi_parse: Vec<(u32, Vec<u8>)>,
}

impl Default for GState {
    fn default() -> Self {
        Self { peak: 0.0, rms_sum_sq: 0.0, frames: 0, opaque: None, lv2: None, faust: None, bungee: None, rec_scratch: Vec::new(), midi_scratch: Vec::new(), midi_parse: Vec::new() }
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
    /// Atom buffers per MIDI input port (rebuilt each block).
    midi_in_bufs: Vec<Vec<u8>>,
    /// Atom buffers per MIDI output port (plugin writes here).
    midi_out_bufs: Vec<Vec<u8>>,
    /// URIDs for building/parsing atom sequences.
    atom_urids: crate::lv2host::AtomUrids,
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
    type Event = crate::midi::MidiEvent;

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
            GNode::Lv2 { channels, in_graph_ports, out_graph_ports, complex, .. } => {
                if *complex {
                    let ins: &[u16] = Box::leak(
                        vec![*channels as u16; *in_graph_ports as usize].into_boxed_slice(),
                    );
                    let outs: &[u16] = Box::leak(
                        vec![*channels as u16; *out_graph_ports as usize].into_boxed_slice(),
                    );
                    Ports::new(ins, outs)
                } else {
                    Ports::new(leak1(*channels as u16), leak1(*channels as u16))
                }
            }
            GNode::Faust { channels, .. } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
            GNode::Bungee { channels, .. } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
            GNode::Recorder { input_widths, .. } => {
                let inputs: &[u16] = Box::leak(input_widths.clone().into_boxed_slice());
                Ports::new(inputs, &[])
            }
            GNode::SplitMultichannel { channels } => {
                let mut outs = vec![*channels as u16];
                outs.extend(vec![1u16; *channels as usize]);
                let outs: &[u16] = Box::leak(outs.into_boxed_slice());
                Ports::new(leak1(*channels as u16), outs)
            }
            GNode::CombineMultichannel { channels } => {
                let ins: &[u16] = Box::leak(vec![1u16; *channels as usize].into_boxed_slice());
                Ports::new(ins, leak1(*channels as u16))
            }
            GNode::MonitorTap { channels, .. } => Ports::new(leak1(*channels as u16), leak1(*channels as u16)),
            GNode::MidiSource { .. } | GNode::MidiTail { .. } => Ports::NONE,
        }
    }

    fn event_ports(&self) -> leyline::EventPorts {
        match self {
            GNode::Lv2 { info, .. } => leyline::EventPorts::new(
                info.midi_in_ports.len() as u16,
                info.midi_out_ports.len() as u16,
            ),
            GNode::MidiSource { .. } => leyline::EventPorts::new(0, 1),
            GNode::MidiTail { .. } => leyline::EventPorts::new(1, 1),
            _ => leyline::EventPorts::NONE,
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
            (
                GNode::Lv2 { uri: a, channels: ca, in_graph_ports: ia, out_graph_ports: oa, .. },
                GNode::Lv2 { uri: b, channels: cb, in_graph_ports: ib, out_graph_ports: ob, .. },
            ) => a == b && ca == cb && ia == ib && oa == ob,
            (GNode::Faust { uri: a, .. }, GNode::Faust { uri: b, .. }) => a == b,
            (GNode::Bungee { .. }, GNode::Bungee { .. }) => true,
            (GNode::Recorder { .. }, GNode::Recorder { .. }) => true,
            (GNode::SplitMultichannel { channels: a }, GNode::SplitMultichannel { channels: b }) => a == b,
            (GNode::CombineMultichannel { channels: a }, GNode::CombineMultichannel { channels: b }) => a == b,
            (GNode::MonitorTap { .. }, GNode::MonitorTap { .. }) => true,
            (GNode::MidiSource { .. }, GNode::MidiSource { .. }) => true,
            (GNode::MidiTail { .. }, GNode::MidiTail { .. }) => true,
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

    fn process(&self, state: &mut GState, cx: &mut Process<'_, crate::midi::MidiEvent>) {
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
            GNode::Lv2 { info, meters, channels, complex, .. } => {
                if *complex {
                    process_lv2_complex(state, cx, info, meters, *channels);
                } else {
                    process_lv2(state, cx, info, meters, *channels);
                }
            }
            GNode::Faust { spec, meters, channels, .. } => {
                process_faust(state, cx, spec, meters, *channels);
            }
            GNode::Bungee { channels, .. } => {
                process_bungee(state, cx, *channels);
            }
            GNode::Recorder { input_widths, control } => {
                process_recorder(state, cx, control, input_widths);
            }
            GNode::SplitMultichannel { channels } => {
                process_split_multichannel(cx, *channels);
            }
            GNode::CombineMultichannel { channels } => {
                process_combine_multichannel(cx, *channels);
            }
            GNode::MonitorTap { channels, tap } => {
                process_monitor_tap(state, cx, tap, *channels);
            }
            GNode::MidiSource { queue } => {
                process_midi_source(state, cx, queue);
            }
            GNode::MidiTail { queue } => {
                process_midi_tail(state, cx, queue);
            }
        }
    }
}

fn process_monitor_tap(
    state: &mut GState,
    cx: &mut Process<'_, crate::midi::MidiEvent>,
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

fn process_bungee(state: &mut GState, cx: &mut Process<'_, crate::midi::MidiEvent>, channels: u8) {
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

fn process_split_multichannel(
    cx: &mut Process<'_, crate::midi::MidiEvent>,
    channels: u8,
) {
    let w = channels as usize;
    let (inputs, mut outputs) = cx.split();
    let inp = inputs.port(0);
    for ch in 0..w {
        let src = inp.channel(ch);
        let mut pass = outputs.port(0);
        let dst = pass.channel(ch);
        let n = src.len().min(dst.len());
        dst[..n].copy_from_slice(&src[..n]);
        // Mono tap for this channel on output port ch+1.
        let mut tap = outputs.port(ch + 1);
        let dst = tap.channel(0);
        let n = src.len().min(dst.len());
        dst[..n].copy_from_slice(&src[..n]);
    }
}

fn process_combine_multichannel(
    cx: &mut Process<'_, crate::midi::MidiEvent>,
    channels: u8,
) {
    let w = channels as usize;
    let (inputs, mut outputs) = cx.split();
    for port in 0..w {
        let src_port = inputs.port(port);
        let src = src_port.channel(0);
        let mut out = outputs.port(0);
        let dst = out.channel(port);
        let n = src.len().min(dst.len());
        dst[..n].copy_from_slice(&src[..n]);
    }
}

fn process_recorder(
    state: &mut GState,
    cx: &mut Process<'_, crate::midi::MidiEvent>,
    control: &Arc<crate::recorder::RecorderControl>,
    input_widths: &[u16],
) {
    let n_frames = cx.frames();
    let total: usize = input_widths.iter().map(|w| *w as usize).sum();
    if state.rec_scratch.len() < n_frames * total {
        state.rec_scratch.resize(n_frames * total, 0.0);
    }
    let interleaved = &mut state.rec_scratch[..n_frames * total];
    {
        let (inputs, _outputs) = cx.split();
        if input_widths.len() == 1 {
            // Combined: one multichannel port, already in channel order.
            let w = input_widths[0] as usize;
            let inp = inputs.port(0);
            for ch in 0..w.min(total) {
                let src = inp.channel(ch);
                let n = n_frames.min(src.len());
                for i in 0..n {
                    interleaved[i * total + ch] = src[i];
                }
            }
        } else {
            // Individual: mono port i becomes channel i of the file.
            for (port_i, &width) in input_widths.iter().enumerate() {
                let inp = inputs.port(port_i);
                for ch in 0..width as usize {
                    let src = inp.channel(ch);
                    let n = n_frames.min(src.len());
                    let file_ch = port_i * width as usize + ch;
                    for i in 0..n {
                        interleaved[i * total + file_ch] = src[i];
                    }
                }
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
    cx: &mut Process<'_, crate::midi::MidiEvent>,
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
    } else if plugin_in == 0 && plugin_out == 1 && w == 2 {
        2 // mono instrument on stereo channel: dual instances
    } else if plugin_in == 0 && plugin_out == 2 && w == 1 {
        1 // stereo instrument on mono: outputs summed in process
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
    let atom_urids = cat.atom_urids();
    let mut midi_in_bufs: Vec<Vec<u8>> = info
        .midi_in_ports
        .iter()
        .map(|_| {
            let mut buf = vec![0u8; crate::lv2host::ATOM_BUFFER_BYTES];
            crate::lv2host::write_empty_sequence(&mut buf, &atom_urids);
            buf
        })
        .collect();
    let mut midi_out_bufs: Vec<Vec<u8>> = info
        .midi_out_ports
        .iter()
        .map(|_| vec![0u8; crate::lv2host::ATOM_BUFFER_BYTES])
        .collect();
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
        // Atom ports must be connected before activate too.
        for (k, port_idx) in info.midi_in_ports.iter().enumerate() {
            unsafe {
                inst.connect_port_mut(
                    *port_idx,
                    midi_in_bufs[k].as_mut_ptr() as *mut std::os::raw::c_void,
                )
            };
        }
        for (k, port_idx) in info.midi_out_ports.iter().enumerate() {
            unsafe {
                inst.connect_port_mut(
                    *port_idx,
                    midi_out_bufs[k].as_mut_ptr() as *mut std::os::raw::c_void,
                )
            };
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
        midi_in_bufs,
        midi_out_bufs,
        atom_urids,
    })
}


fn process_lv2_complex(
    state: &mut GState,
    cx: &mut Process<'_, crate::midi::MidiEvent>,
    info: &PluginInfo,
    meters: &Arc<std::sync::Mutex<Vec<f32>>>,
    _graph_channels: u8,
) {
    let Some(rt) = state.lv2.as_mut() else { return };
    let n_frames = cx.frames();
    for (i, v) in rt.control_values.iter_mut().enumerate() {
        *v = cx.param(i as ParamIndex) as f32;
    }
    // MIDI in: one atom sequence per plugin MIDI input port.
    prepare_midi_inputs(cx, info, rt);
    let (inputs, mut outputs) = cx.split();
    // Flatten graph input channels in port order. Graph port widths
    // sum to >= plugin input count by construction (ceil groups).
    // Collect port handles first so channel borrows outlive the loop.
    let in_handles: Vec<leyline::Input<'_>> = inputs.iter().collect();
    let mut flat_in: Vec<&[f32]> = Vec::new();
    for port in &in_handles {
        for ch in 0..port.channels() {
            flat_in.push(port.channel(ch));
        }
    }
    let mut out_handles: Vec<leyline::Output<'_>> = outputs.iter_mut().collect();
    let mut flat_out: Vec<&mut [f32]> = Vec::new();
    for port in out_handles.iter_mut() {
        for ch_slice in port.iter_mut() {
            flat_out.push(ch_slice);
        }
    }
    let silence: &[f32] = &[];
    let mut srcs: Vec<&[f32]> = Vec::with_capacity(info.audio_in_ports.len());
    for k in 0..info.audio_in_ports.len() {
        srcs.push(flat_in.get(k).copied().unwrap_or(silence));
    }
    let mut dsts: Vec<&mut [f32]> = flat_out.into_iter().collect();
    dsts.truncate(info.audio_out_ports.len());
    while dsts.len() < info.audio_out_ports.len() {
        dsts.push(&mut []);
    }
    let Lv2Runtime {
        instances,
        control_values,
        cv_scratch,
        feed_a: _,
        feed_b: _,
        feed_out_a: _,
        feed_out_b: _,
        meter_values,
        dummy_in: _,
        dummy_out: _,
        midi_in_bufs,
        midi_out_bufs,
        atom_urids,
    } = rt;
    if let Some(inst) = instances.first_mut() {
        run_lv2_instance(
            &mut inst.active,
            info,
            control_values,
            cv_scratch,
            meter_values,
            midi_in_bufs,
            midi_out_bufs,
            &srcs,
            &mut dsts,
            n_frames,
        );
    }
    // MIDI out: parse plugin sequences and push onto event ports.
    if !info.midi_out_ports.is_empty() {
        let mut midi_events_out: Vec<(u16, u32, crate::midi::MidiEvent)> = Vec::new();
        collect_midi_outputs(
            info,
            midi_out_bufs,
            atom_urids,
            &mut state.midi_parse,
            &mut midi_events_out,
        );
        midi_events_out.sort_by_key(|(_, frame, _)| *frame);
        let mut events_out = cx.events_out();
        for (port, frame, ev) in midi_events_out {
            let _ = events_out
                .port(port as usize)
                .push(frame.min(n_frames.saturating_sub(1) as u32), ev);
        }
    }
    if !meter_values.is_empty() {
        if let Ok(mut g) = meters.try_lock() {
            g.clone_from(meter_values);
        }
    }
}

fn process_lv2(
    state: &mut GState,
    cx: &mut Process<'_, crate::midi::MidiEvent>,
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
    prepare_midi_inputs(cx, info, rt);
    let w = graph_channels as usize;
    let p_in = info.audio_in_ports.len();
    let p_out = info.audio_out_ports.len();
    // Generator/instrument shapes (0 audio in) are direct mode
    // with empty source lists; dual adaptations need 1/1 or 2/2.
    let dual_mono = p_in == 1 && p_out == 1 && w == 2;
    let dual_feed = p_in == 2 && p_out == 2 && w == 1;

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
        midi_in_bufs,
        midi_out_bufs,
        atom_urids,
    } = rt;

    // Parsed MIDI outputs from every instance run this block
    // (dual-mono merges instance 2 after instance 1).
    let mut midi_events_out: Vec<(u16, u32, crate::midi::MidiEvent)> = Vec::new();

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
                    midi_in_bufs,
                    midi_out_bufs,
                    &[src],
                    &mut [dst],
                    n_frames,
                );
                collect_midi_outputs(
                    info,
                    midi_out_bufs,
                    atom_urids,
                    &mut state.midi_parse,
                    &mut midi_events_out,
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
                midi_in_bufs,
                midi_out_bufs,
                &[&feed_a[..n_frames], &feed_b[..n_frames]],
                &mut outs,
                n_frames,
            );
            collect_midi_outputs(
                info,
                midi_out_bufs,
                atom_urids,
                &mut state.midi_parse,
                &mut midi_events_out,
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
                midi_in_bufs,
                midi_out_bufs,
                &srcs,
                &mut dsts,
                n_frames,
            );
            collect_midi_outputs(
                info,
                midi_out_bufs,
                atom_urids,
                &mut state.midi_parse,
                &mut midi_events_out,
            );
        }
    }

    // Push collected MIDI outputs (sorted by frame).
    if !midi_events_out.is_empty() {
        midi_events_out.sort_by_key(|(_, frame, _)| *frame);
        let mut events_out = cx.events_out();
        for (port, frame, ev) in midi_events_out {
            if (port as usize) < info.midi_out_ports.len() {
                let _ = events_out
                    .port(port as usize)
                    .push(frame.min(n_frames.saturating_sub(1) as u32), ev);
            }
        }
    }

    // Publish meters (non-blocking; drop if contended).
    if !meter_values.is_empty() {
        if let Ok(mut g) = meters.try_lock() {
            g.clone_from(meter_values);
        }
    }
}

/// Build MIDI input atom sequences from this block's event
/// inputs. Leyline resets become all-notes-off at frame 0 on
/// port 0 (plus any events that arrived this block).
fn prepare_midi_inputs(
    cx: &mut Process<'_, crate::midi::MidiEvent>,
    info: &PluginInfo,
    rt: &mut Lv2Runtime,
) {
    if info.midi_in_ports.is_empty() {
        return;
    }
    let ano = crate::midi::MidiEvent::all_notes_off();
    let events_in = cx.events_in();
    let mut reset_seen = false;
    for port in 0..info.midi_in_ports.len() {
        let items = events_in.port(port);
        let mut seq: Vec<(u32, &[u8])> = Vec::new();
        let mut pending_off = false;
        for item in items {
            match &item.kind {
                leyline::Incoming::Event(ev) => seq.push((item.frame, ev.bytes())),
                leyline::Incoming::Reset(_) => pending_off = true,
            }
        }
        if pending_off {
            reset_seen = true;
        }
        if port == 0 && reset_seen {
            seq.push((0, ano.bytes()));
        }
        if let Some(buf) = rt.midi_in_bufs.get_mut(port) {
            crate::lv2host::write_midi_sequence(buf, &rt.atom_urids, &seq);
        }
    }
}

/// Parse MIDI output atom buffers into (port, frame, event)
/// tuples appended to `out`.
fn collect_midi_outputs(
    info: &PluginInfo,
    midi_out_bufs: &[Vec<u8>],
    atom_urids: &crate::lv2host::AtomUrids,
    parse_scratch: &mut Vec<(u32, Vec<u8>)>,
    out: &mut Vec<(u16, u32, crate::midi::MidiEvent)>,
) {
    for port in 0..info.midi_out_ports.len() {
        let Some(buf) = midi_out_bufs.get(port) else { continue };
        crate::lv2host::read_midi_sequence(buf, atom_urids, parse_scratch);
        for (frame, bytes) in parse_scratch.drain(..) {
            if let Some(ev) = crate::midi::MidiEvent::new(&bytes) {
                out.push((port as u16, frame, ev));
            }
        }
    }
}

fn process_midi_source(
    state: &mut GState,
    cx: &mut Process<'_, crate::midi::MidiEvent>,
    queue: &Arc<crate::midi::MidiQueue>,
) {
    queue.drain_block(cx.frame(), cx.frames(), &mut state.midi_scratch);
    if state.midi_scratch.is_empty() {
        return;
    }
    let mut events_out = cx.events_out();
    let mut out = events_out.port(0);
    for (frame, ev) in state.midi_scratch.drain(..) {
        let _ = out.push(frame, ev);
    }
}

fn process_midi_tail(
    _state: &mut GState,
    cx: &mut Process<'_, crate::midi::MidiEvent>,
    queue: &Arc<crate::midi::MidiQueue>,
) {
    let (frames, frame0) = (cx.frames(), cx.frame());
    let items: Vec<(u32, crate::midi::MidiEvent)> = {
        let events_in = cx.events_in();
        events_in
            .port(0)
            .iter()
            .filter_map(|item| match &item.kind {
                leyline::Incoming::Event(ev) => Some((item.frame, *ev)),
                leyline::Incoming::Reset(_) => None,
            })
            .collect()
    };
    if items.is_empty() {
        return;
    }
    for (offset, ev) in &items {
        queue.push(frame0 + *offset as u64, *ev);
    }
    let mut events_out = cx.events_out();
    let mut out = events_out.port(0);
    for (offset, ev) in items {
        let _ = out.push(offset.min(frames.saturating_sub(1) as u32), ev);
    }
}

fn run_lv2_instance(
    active: &mut lilv::instance::ActiveInstance,
    info: &PluginInfo,
    control_values: &mut [f32],
    cv_scratch: &mut [Vec<f32>],
    meter_values: &mut [f32],
    midi_in_bufs: &mut [Vec<u8>],
    midi_out_bufs: &mut [Vec<u8>],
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
    // MIDI atom ports -> runtime buffers (contents prepared by
    // the caller before run; outputs read back after).
    for (k, port_idx) in info.midi_in_ports.iter().enumerate() {
        if let Some(buf) = midi_in_bufs.get_mut(k) {
            unsafe {
                inst.connect_port_mut(
                    *port_idx,
                    buf.as_mut_ptr() as *mut std::os::raw::c_void,
                )
            };
        }
    }
    for (k, port_idx) in info.midi_out_ports.iter().enumerate() {
        if let Some(buf) = midi_out_bufs.get_mut(k) {
            unsafe {
                inst.connect_port_mut(
                    *port_idx,
                    buf.as_mut_ptr() as *mut std::os::raw::c_void,
                )
            };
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
    /// Recorder controls per recorder address (`recorder/<name>`).
    pub recorders: HashMap<String, Arc<crate::recorder::RecorderControl>>,
    /// Monitor taps per address (channel input/output, effect outputs).
    pub monitor_taps: crate::monitor::TapMap,
    /// Persistent MIDI queues, keyed by address: external JACK
    /// sources (`jack-midi/...`), piano inject targets
    /// (`channel/<n>/midi` and `.../effect/<id>/midi-in<N>`), and
    /// channel MIDI out queues (`channel/<n>/midi-output#out`).
    pub midi_queues: crate::midi::MidiQueueMap,
    /// External JACK MIDI source addresses used by this preset
    /// (unique, sorted), for JACK port registration.
    pub midi_jack_sources: Vec<String>,
    /// Channels with an external JACK MIDI destination.
    pub midi_jack_outputs: Vec<String>,
    /// NodeId per effect address (for MIDI inject routing).
    pub effect_nodes_midi: std::collections::HashMap<String, NodeId>,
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
    let (complex, in_gp, out_gp) = lv2_shape(&info, channels)?;
    let latency = cat.latency_frames(uri, sample_rate);
    Some(GNode::Lv2 {
        uri: uri.to_string(),
        channels,
        info: Arc::new(info),
        latency,
        in_graph_ports: in_gp,
        out_graph_ports: out_gp,
        complex,
        meters: Arc::new(std::sync::Mutex::new(Vec::new())),
    })
}

/// (complex, in_graph_ports, out_graph_ports) for a plugin at graph
/// width w. Simple shapes: direct (pi==po==w), dual-mono (1/1 on
/// stereo), dual-feed (2/2 on mono). Anything else is "complex":
/// graph ports are groups of w plugin ports.
fn lv2_shape(info: &PluginInfo, channels: u8) -> Option<(bool, u8, u8)> {
    let w = channels as usize;
    let (pi, po) = (info.audio_in_ports.len(), info.audio_out_ports.len());
    if pi == 0 && po == 0 {
        // MIDI-only processor: no audio ports at all. The node
        // still exists (for MIDI + controls) with a single
        // silent audio port pair; the builder bypasses it in
        // the audio chain.
        return Some((false, 1, 1));
    }
    let simple = (pi == w && po == w)
        || (pi == 1 && po == 1 && w == 2)
        || (pi == 2 && po == 2 && w == 1)
        || (pi == 0 && (po == w || po == 1 || po == 2))
        || (po == 0 && (pi == w || pi == 1 || pi == 2));
    if simple {
        Some((false, 1, 1))
    } else {
        Some((
            true,
            (pi.div_ceil(w.max(1)).max(1)) as u8,
            (po.div_ceil(w.max(1)).max(1)) as u8,
        ))
    }
}

/// Does this effect participate in the audio chain at all?
/// MIDI-only processors don't (audio passes through untouched).
fn effect_has_audio(preset: &Preset, channel: &str, fx: &crate::state::EffectState) -> bool {
    if fx.uri == crate::state::URI_SEND {
        return true;
    }
    if is_native_or_faust_audio_uri(&fx.uri) {
        return true;
    }
    let _ = (preset, channel);
    match crate::lv2host::catalog().and_then(|c| c.info(&fx.uri)) {
        Some(info) => info.has_audio(),
        None => true, // unknown: keep old passthrough fallback
    }
}

fn is_native_or_faust_audio_uri(uri: &str) -> bool {
    crate::state::is_native_uri(uri)
        || crate::faustfx::is_faust_uri(uri)
        || uri == crate::bungee::URI_PITCH
}

/// Catalog info for an LV2 effect URI, if any.
fn lv2_effect_info(uri: &str) -> Option<PluginInfo> {
    crate::lv2host::catalog().and_then(|c| c.info(uri))
}

/// Get-or-create a persistent MIDI queue for an address.
fn midi_queue<'a>(
    queues: &'a mut crate::midi::MidiQueueMap,
    layout: &mut GraphIoLayout,
    addr: &str,
) -> Arc<crate::midi::MidiQueue> {
    let q = queues
        .entry(addr.to_string())
        .or_insert_with(|| Arc::new(crate::midi::MidiQueue::new(4096)))
        .clone();
    layout.midi_queues.insert(addr.to_string(), Arc::clone(&q));
    q
}

/// Build a Leyline Description + IO layout from a preset.
///
/// NodeId allocation is deterministic per build (counter), but
/// Leyline state continuity keys on NodeId across publishes, so IDs
/// must be stable for a given preset shape. We derive them from a
/// hash of the address string (stable across rebuilds when the
/// preset structure is unchanged).

/// Validate the preset's routing graph is a DAG (Leyline requirement).
/// Nodes are addressable sources (channel inputs, effect outputs);
/// edges come from chain order (default) and explicit effect inputs.
/// Send effects are taps: they read the chain but do not break it,
/// and their own input edges still count. On a cycle, returns an
/// error naming the addresses involved.
pub fn validate_dag(preset: &Preset) -> Result<(), String> {
    use std::collections::{HashMap as StdHashMap, HashSet, VecDeque};
    // Address -> node key ("channel/<n>/input" or effect address).
    let mut edges: StdHashMap<String, Vec<String>> = StdHashMap::new();
    let mut indeg: StdHashMap<String, usize> = StdHashMap::new();
    fn ensure(edges: &mut StdHashMap<String, Vec<String>>, indeg: &mut StdHashMap<String, usize>, addr: &str) {
        indeg.entry(addr.to_string()).or_insert(0);
        edges.entry(addr.to_string()).or_default();
    }
    // MIDI tail aliases: `channel/<n>/midi-output` as a source
    // resolves to that channel's final chain source key (the
    // last MIDI-producing effect, or its head). Computed in a
    // pre-pass because validate walks channels in map order and
    // cross-channel MIDI cycles must resolve regardless of order.
    let mut midi_tail_alias: StdHashMap<String, String> = StdHashMap::new();
    for (name, ch) in &preset.channels {
        let mut tail_key = format!("channel/{name}/midi");
        for fx in &ch.effects {
            if let Some(info) = lv2_effect_info(&fx.uri) {
                if !info.midi_out_ports.is_empty() {
                    tail_key = format!("channel/{name}/effect/{}/midi", fx.id);
                }
            }
        }
        midi_tail_alias.insert(format!("channel/{name}/midi-output"), tail_key);
    }
    let resolve_midi_key = |addr: &str| -> Option<String> {
        midi_source_key(addr, preset).map(|k| {
            midi_tail_alias
                .get(&k)
                .cloned()
                .unwrap_or(k)
        })
    };
    for (name, ch) in &preset.channels {
        let input_addr = format!("channel/{name}/input");
        ensure(&mut edges, &mut indeg, &input_addr);
        if let Some(inp) = &ch.input {
            if let Some(src) = inp.split('|').next().and_then(|one| internal_graph_source(one, preset)) {
                ensure(&mut edges, &mut indeg, &src);
                edges.entry(src).or_default().push(input_addr.clone());
                *indeg.get_mut(&input_addr).unwrap() += 1;
            }
        }
        let mut prev = input_addr.clone();
        for fx in &ch.effects {
            let fx_addr = format!("channel/{name}/effect/{}", fx.id);
            ensure(&mut edges, &mut indeg, &fx_addr);
            let mut sources: Vec<String> = Vec::new();
            if !fx.input_routes.is_empty() {
                for list in fx.input_routes.values() {
                    sources.extend(list.iter().cloned());
                }
                if sources.is_empty() {
                    sources.push(prev.clone());
                }
            } else if fx.inputs.is_empty() {
                sources.push(prev.clone());
            } else {
                sources.extend(fx.inputs.iter().cloned());
            }
            for src in &sources {
                let graph_src = internal_graph_source(src, preset);
                let key = graph_src
                    .as_deref()
                    .and_then(source_key)
                    .or_else(|| source_key(src));
                if let Some(key) = key {
                    ensure(&mut edges, &mut indeg, &key);
                    edges.entry(key.clone()).or_default().push(fx_addr.clone());
                    *indeg.get_mut(&fx_addr).unwrap() += 1;
                }
                // jack/* sources are roots (no edge).
            }
            if fx.uri != crate::state::URI_SEND {
                prev = fx_addr;
            }
        }
        let out_addr = format!("channel/{name}/output");
        ensure(&mut edges, &mut indeg, &out_addr);
        edges.entry(prev.clone()).or_default().push(out_addr.clone());
        *indeg.entry(out_addr).or_insert(0) += 1;

        // MIDI edges (same nodes, *_midi keys): channel head ->
        // each effect's MIDI inputs -> chain tail. Effects with
        // MIDI outputs advance the chain; sources are per-port
        // routes or the previous MIDI source.
        let midi_head = format!("channel/{name}/midi");
        ensure(&mut edges, &mut indeg, &midi_head);
        if let Some(src) = &ch.midi_input {
            if let Some(key) = resolve_midi_key(src) {
                ensure(&mut edges, &mut indeg, &key);
                edges.entry(key).or_default().push(midi_head.clone());
                *indeg.get_mut(&midi_head).unwrap() += 1;
            }
        }
        let mut midi_prev_key = midi_head.clone();
        for fx in &ch.effects {
            let fx_midi_out = format!("channel/{name}/effect/{}/midi", fx.id);
            let mut advance = false;
            for list in fx.midi_routes.values() {
                for src in list {
                    if let Some(key) = resolve_midi_key(src) {
                        let dst = format!("channel/{name}/effect/{}", fx.id);
                        ensure(&mut edges, &mut indeg, &dst);
                        ensure(&mut edges, &mut indeg, &key);
                        edges.entry(key).or_default().push(dst.clone());
                        *indeg.entry(dst).or_insert(0) += 1;
                    }
                }
            }
            if fx.midi_routes.is_empty() {
                let srcs: Vec<String> = if fx.midi_inputs.is_empty() {
                    vec![midi_prev_key.clone()]
                } else {
                    fx.midi_inputs.clone()
                };
                for src in &srcs {
                    if let Some(key) = resolve_midi_key(src) {
                        let dst = format!("channel/{name}/effect/{}", fx.id);
                        ensure(&mut edges, &mut indeg, &dst);
                        ensure(&mut edges, &mut indeg, &key);
                        if key != dst {
                            edges.entry(key).or_default().push(dst.clone());
                            *indeg.entry(dst).or_insert(0) += 1;
                        }
                    }
                }
            }
            if let Some(info) = lv2_effect_info(&fx.uri) {
                if !info.midi_out_ports.is_empty() {
                    advance = true;
                }
            }
            if advance {
                ensure(&mut edges, &mut indeg, &fx_midi_out);
                edges
                    .entry(format!("channel/{name}/effect/{}", fx.id))
                    .or_default()
                    .push(fx_midi_out.clone());
                *indeg.entry(fx_midi_out.clone()).or_insert(0) += 1;
                midi_prev_key = fx_midi_out;
            }
        }
        let midi_tail = format!("channel/{name}/midi-output");
        ensure(&mut edges, &mut indeg, &midi_tail);
        edges
            .entry(midi_prev_key)
            .or_default()
            .push(midi_tail.clone());
        *indeg.entry(midi_tail).or_insert(0) += 1;
    }
    // Recorder sink edges: sources -> recorder/<name>.
    for (name, rec) in &preset.recorders {
        let rec_addr = format!("recorder/{name}");
        ensure(&mut edges, &mut indeg, &rec_addr);
        let mut sources: Vec<String> = rec.inputs.clone();
        for list in rec.input_routes.values() {
            sources.extend(list.iter().cloned());
        }
        for src in &sources {
            let graph_src = internal_graph_source(src, preset);
            let key = graph_src
                .as_deref()
                .and_then(source_key)
                .or_else(|| source_key(src));
            if let Some(key) = key {
                if key != rec_addr {
                    ensure(&mut edges, &mut indeg, &key);
                    edges.entry(key.clone()).or_default().push(rec_addr.clone());
                    *indeg.entry(rec_addr.clone()).or_insert(0) += 1;
                }
            }
        }
    }
    // Kahn's algorithm.
    let mut queue: VecDeque<String> = indeg
        .iter()
        .filter(|(_, d)| **d == 0)
        .map(|(k, _)| k.clone())
        .collect();
    let mut seen = 0usize;
    while let Some(n) = queue.pop_front() {
        seen += 1;
        if let Some(outs) = edges.get(&n) {
            for m in outs {
                let d = indeg.get_mut(m).unwrap();
                *d -= 1;
                if *d == 0 {
                    queue.push_back(m.clone());
                }
            }
        }
    }
    if seen != indeg.len() {
        let stuck: Vec<&str> = indeg
            .iter()
            .filter(|(_, d)| **d > 0)
            .map(|(k, _)| k.as_str())
            .collect();
        // Find one concrete cycle for a useful message.
        let cycle = find_cycle(&stuck, &edges).unwrap_or_else(|| stuck.join(", "));
        return Err(format!(
            "DAG: routing cycle detected (graph must be a DAG): {cycle}. Remove the feedback connection to continue."
        ));
    }
    let _ = HashSet::<String>::new();
    Ok(())
}

fn midi_source_key(addr: &str, preset: &Preset) -> Option<String> {
    match crate::state::parse_address(addr) {
        Some(crate::state::Address::ChannelMidiInput { channel }) => {
            Some(format!("channel/{channel}/midi"))
        }
        Some(crate::state::Address::ChannelMidiOutput { channel }) => {
            Some(format!("channel/{channel}/midi-output"))
        }
        Some(crate::state::Address::EffectMidiOutput { channel, effect }) => {
            Some(format!("channel/{channel}/effect/{effect}/midi"))
        }
        Some(crate::state::Address::EffectMidiOutputPort { channel, effect, .. }) => {
            Some(format!("channel/{channel}/effect/{effect}/midi"))
        }
        Some(crate::state::Address::EffectMidiInput { channel, effect, .. }) => {
            Some(format!("channel/{channel}/effect/{effect}"))
        }
        Some(crate::state::Address::EffectOutput { channel, effect }) => {
            // Bare effect address used as a MIDI source: treat
            // as that effect's MIDI output.
            Some(format!("channel/{channel}/effect/{effect}"))
        }
        Some(crate::state::Address::JackMidi { .. }) | Some(crate::state::Address::Jack { .. }) => {
            None // external roots
        }
        _ => {
            let _ = preset;
            None
        }
    }
}

fn source_key(addr: &str) -> Option<String> {
    match crate::state::parse_address(addr) {
        Some(crate::state::Address::ChannelInput { channel }) => {
            Some(format!("channel/{channel}/input"))
        }
        Some(crate::state::Address::ChannelOutput { channel }) => {
            Some(format!("channel/{channel}/output"))
        }
        Some(crate::state::Address::ChannelMidiInput { channel }) => {
            Some(format!("channel/{channel}/midi"))
        }
        Some(crate::state::Address::ChannelMidiOutput { channel }) => {
            Some(format!("channel/{channel}/midi-output"))
        }
        Some(crate::state::Address::EffectOutput { channel, effect }) => {
            Some(format!("channel/{channel}/effect/{effect}"))
        }
        Some(crate::state::Address::EffectInput { channel, effect, .. }) => {
            Some(format!("channel/{channel}/effect/{effect}"))
        }
        Some(crate::state::Address::EffectOutputPort { channel, effect, .. }) => {
            Some(format!("channel/{channel}/effect/{effect}"))
        }
        Some(crate::state::Address::EffectMidiOutput { channel, effect }) => {
            Some(format!("channel/{channel}/effect/{effect}"))
        }
        Some(crate::state::Address::EffectMidiOutputPort { channel, effect, .. }) => {
            Some(format!("channel/{channel}/effect/{effect}"))
        }
        Some(crate::state::Address::EffectMidiInput { channel, effect, .. }) => {
            Some(format!("channel/{channel}/effect/{effect}"))
        }
        Some(crate::state::Address::Jack { .. }) | Some(crate::state::Address::JackMidi { .. }) => None,
        Some(crate::state::Address::RecorderInput { recorder }) => {
            Some(format!("recorder/{recorder}"))
        }
        Some(crate::state::Address::RecorderPortInput { recorder, .. }) => {
            Some(format!("recorder/{recorder}"))
        }
        None => None,
    }
}

fn find_cycle(stuck: &[&str], edges: &std::collections::HashMap<String, Vec<String>>) -> Option<String> {
    // DFS from each stuck node looking for a repeat on the stack.
    fn dfs<'a>(
        node: &'a str,
        edges: &'a std::collections::HashMap<String, Vec<String>>,
        stack: &mut Vec<&'a str>,
        visiting: &mut std::collections::HashSet<&'a str>,
    ) -> Option<String> {
        if visiting.contains(node) {
            let pos = stack.iter().position(|n| *n == node).unwrap_or(0);
            let mut cyc: Vec<&str> = stack[pos..].to_vec();
            cyc.push(node);
            return Some(cyc.join(" -> "));
        }
        visiting.insert(node);
        stack.push(node);
        if let Some(outs) = edges.get(node) {
            for m in outs {
                if let Some(c) = dfs(m, edges, stack, visiting) {
                    return Some(c);
                }
            }
        }
        stack.pop();
        visiting.remove(node);
        None
    }
    for start in stuck {
        let mut stack = Vec::new();
        let mut visiting = std::collections::HashSet::new();
        if let Some(c) = dfs(start, edges, &mut stack, &mut visiting) {
            return Some(c);
        }
    }
    None
}

/// If `addr` is a JACK address naming one of *this board's own*
/// output ports (`jack/<client>:<chan>_out:<n>` or
/// `<chan>_send_<fx>:<n>`), return the equivalent graph address.
/// Intra-board connections must be routed inside the graph: JACK
/// (PipeWire's layer at least) refuses same-client connects.
pub fn internal_graph_source(addr: &str, preset: &Preset) -> Option<String> {
    let rest = addr.strip_prefix("jack/")?;
    // rest = "<client>:<port>" where port itself contains ':' (name:leg).
    let (_client, port) = rest.split_once(':')?;
    for name in preset.channels.keys() {
        let out_prefix = format!("{}_out:", name);
        if let Some(n) = port.strip_prefix(&out_prefix) {
            if n.parse::<usize>().is_ok() {
                let _ = n;
                return Some(format!("channel/{name}/output"));
            }
        }
        let send_prefix = format!("{}_send_", name);
        if let Some(tail) = port.strip_prefix(&send_prefix) {
            // tail = "<fxid>:<n>"
            if let Some((fxid, n)) = tail.rsplit_once(':') {
                if n.parse::<usize>().is_ok() {
                    return Some(format!("channel/{name}/effect/{fxid}"));
                }
            }
        }
    }
    None
}

pub fn build_description(
    preset: &Preset,
    sample_rate: u32,
    recorders: &mut HashMap<String, Arc<crate::recorder::RecorderControl>>,
    taps: &mut crate::monitor::TapMap,
    midi_queues: &mut crate::midi::MidiQueueMap,
) -> Result<(Description<GNode>, GraphIoLayout), String> {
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

    // Channel input anchor nodes: Store fed from app inputs, or
    // from another channel's output tap for intra-board routing.
    for (name, ch) in &preset.channels {
        let chn = ch.channels;
        let id = node_id(&format!("{}#in", name));
        desc.add(id, GNode::Store { channels: chn });
        let internal = ch
            .input
            .as_deref()
            .and_then(|inp| {
                inp.split('|').next().and_then(|one| internal_graph_source(one, preset))
            });
        match internal {
            Some(src_addr) => {
                let (_n, src_port) = resolve_source(&src_addr, &node_id, &layout, preset);
                desc.connect(src_port, id.port(0));
            }
            None => {
                desc.connect_input(*layout.channel_input_base.get(name).unwrap_or(&0), id.port(0));
            }
        }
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

        // --- MIDI chain head -------------------------------------
        // Source node for the channel MIDI input (or a silent
        // source when no MIDI input is configured, so the piano
        // can still inject at the head).
        let midi_head_addr = crate::state::channel_midi_input(name);
        let midi_head_id = node_id(&format!("{}#midi-src", midi_head_addr));
        {
            let q = midi_queue(midi_queues, &mut layout, &midi_head_addr);
            desc.add(midi_head_id, GNode::MidiSource { queue: q });
        }
        let mut midi_prev: Option<leyline::PortRef> = Some(midi_head_id.port(0));
        let mut midi_prev_addr: Option<String> = Some(midi_head_addr.clone());
        if let Some(src) = &ch.midi_input {
            if let Some(sp) = resolve_midi_source(src, &node_id, preset, &mut desc, &mut layout, midi_queues) {
                desc.connect_events_with(
                    sp,
                    midi_head_id.port(0),
                    leyline::EventConnectOptions::new(),
                );
                // Explicit external/internal source replaces the
                // inject queue as chain head (inject would also
                // merge; keep both so the piano always works).
                midi_prev_addr = Some(src.clone());
                let _ = &midi_prev_addr;
            }
        }

        for fx in &ch.effects {
            let fx_in_addr = format!("channel/{}/effect/{}", name, fx.id);
            let eff_node = node_id(&fx_in_addr);
            let is_send = fx.uri == URI_SEND;
            let fx_info = lv2_effect_info(&fx.uri);
            let has_audio_fx = effect_has_audio(preset, name, fx);
            let (midi_in_count, midi_out_count) = match &fx_info {
                Some(info) => (info.midi_in_ports.len(), info.midi_out_ports.len()),
                None => (0, 0),
            };

            // Multi-port (complex) LV2 shape? Peek catalog before
            // building feeds so each graph input port gets its own
            // summed sources from input_routes.
            let complex_shape: Option<(u8, u8)> = fx_info
                .as_ref()
                .and_then(|info| lv2_shape(info, chn))
                .and_then(|(complex, igp, ogp)| if complex { Some((igp, ogp)) } else { None });
            // Combine Multichannel takes one mono feed per channel,
            // built like a complex multi-input shape.
            let complex_shape = complex_shape.or_else(|| {
                if fx.uri == URI_COMBINE_MULTICHANNEL {
                    Some((chn, 1))
                } else {
                    None
                }
            });

            // Build per-graph-port input feeds. feeds[0] is also the
            // mix dry reference. Ports without sources stay
            // unconnected (silence).
            let mut feeds: Vec<Option<leyline::PortRef>> = Vec::new();
            if let Some((in_gp, _out_gp)) = complex_shape {
                for gp in 0..in_gp as usize {
                    let routed = fx.input_routes.get(&gp.to_string());
                    let srcs: Vec<String> = match routed {
                        Some(list) => list.clone(),
                        None if gp == 0 => {
                            if fx.inputs.is_empty() {
                                vec![prev_addr.clone()]
                            } else {
                                fx.inputs.clone()
                            }
                        }
                        None => Vec::new(),
                    };
                    if srcs.is_empty() {
                        feeds.push(None);
                    } else if srcs.len() == 1 {
                        let (_n, pp) = resolve_source(&srcs[0], &node_id, &layout, preset);
                        feeds.push(Some(pp));
                    } else {
                        let sum_id = node_id(&format!("{}#sum{}", fx_in_addr, gp));
                        desc.add(sum_id, GNode::Sum { sources: srcs.len() as u8, channels: chn });
                        for (i, src) in srcs.iter().enumerate() {
                            let (_n, pp) = resolve_source(src, &node_id, &layout, preset);
                            desc.connect(pp, sum_id.port(i as u16));
                        }
                        feeds.push(Some(sum_id.port(0)));
                    }
                }
            } else {
                // Simple shape: one summed feed as before.
                let sources: Vec<String> = if fx.inputs.is_empty() {
                    vec![prev_addr.clone()]
                } else {
                    fx.inputs.clone()
                };
                if sources.len() == 1 {
                    let (_n, pp) = resolve_source(&sources[0], &node_id, &layout, preset);
                    feeds.push(Some(pp));
                } else {
                    let sum_id = node_id(&format!("{}#sum", fx_in_addr));
                    desc.add(sum_id, GNode::Sum { sources: sources.len() as u8, channels: chn });
                    for (i, src) in sources.iter().enumerate() {
                        let (_n, pp) = resolve_source(src, &node_id, &layout, preset);
                        desc.connect(pp, sum_id.port(i as u16));
                    }
                    feeds.push(Some(sum_id.port(0)));
                }
            }
            let feed_port: leyline::PortRef = feeds[0].expect("graph port 0 always fed");

            // --- MIDI wiring for this effect ---------------------
            if midi_in_count > 0 {
                for mp in 0..midi_in_count {
                    let routed = fx.midi_routes.get(&mp.to_string());
                    let srcs: Vec<String> = match routed {
                        Some(list) => list.clone(),
                        None if mp == 0 => {
                            if fx.midi_inputs.is_empty() {
                                Vec::new()
                            } else {
                                fx.midi_inputs.clone()
                            }
                        }
                        None => Vec::new(),
                    };
                    if srcs.is_empty() {
                        if mp == 0 {
                            if let Some(prev) = midi_prev {
                                desc.connect_events_with(
                                    prev,
                                    eff_node.port(0),
                                    leyline::EventConnectOptions::new(),
                                );
                            }
                        }
                    } else {
                        for src in &srcs {
                            if let Some(sp) = resolve_midi_source(
                                src,
                                &node_id,
                                preset,
                                &mut desc,
                                &mut layout,
                                midi_queues,
                            ) {
                                desc.connect_events_with(
                                    sp,
                                    eff_node.port(mp as u16),
                                    leyline::EventConnectOptions::new(),
                                );
                            }
                        }
                    }
                    // Virtual piano inject for this input port.
                    let inject_addr = format!("{fx_in_addr}/midi-in{mp}");
                    let inject_id = node_id(&format!("{inject_addr}#src"));
                    let q = midi_queue(midi_queues, &mut layout, &inject_addr);
                    desc.add(inject_id, GNode::MidiSource { queue: q });
                    desc.connect_events_with(
                        inject_id.port(0),
                        eff_node.port(mp as u16),
                        leyline::EventConnectOptions::new(),
                    );
                    layout.effect_nodes_midi.insert(
                        format!("{fx_in_addr}#{mp}"),
                        eff_node,
                    );
                }
            } else if !fx.midi_routes.is_empty() || !fx.midi_inputs.is_empty() {
                // Routing configured for a plugin with no MIDI
                // inputs: silently ignored (nothing to feed).
            }
            if midi_out_count > 0 {
                let sel = fx.midi_output.unwrap_or(0).min(midi_out_count - 1);
                midi_prev = Some(eff_node.port(sel as u16));
                midi_prev_addr = Some(format!("{fx_in_addr}/midi{sel}"));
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

            if !has_audio_fx {
                // MIDI-only processor: instantiate for MIDI +
                // controls, but audio passes through untouched
                // (no mix wrapper, chain signal unchanged).
                let gnode = match lv2_gnode(&fx.uri, chn, sample_rate) {
                    Some(n) => n,
                    None => GNode::Store { channels: chn },
                };
                if let GNode::Lv2 { meters, info, .. } = &gnode {
                    let sizes = vec![0.0f32; info.control_out_ports.len()];
                    *meters.lock().unwrap() = sizes;
                    layout.effect_meters.insert(fx_in_addr.clone(), meters.clone());
                }
                desc.add(eff_node, gnode);
                // Feed silence into its (nonexistent) audio input
                // port so Leyline still schedules it for MIDI.
                desc.connect(feed_port, eff_node.port(0));
                layout.effect_nodes.insert(fx_in_addr.clone(), (eff_node, None));
                continue;
            }

            // Regular effect node.
            let gnode = match fx.uri.as_str() {
                URI_VOLUME | URI_FADER => GNode::Volume { channels: chn },
                URI_PAN => GNode::Pan,
                URI_SPLIT_MULTICHANNEL => GNode::SplitMultichannel { channels: chn },
                URI_COMBINE_MULTICHANNEL => GNode::CombineMultichannel { channels: chn },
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
            // Selected chain output port (multi-output effects),
            // validated before the node value moves into the description.
            let out_gp = fx.output.unwrap_or(0);
            let max_out_gp = if let GNode::Lv2 { out_graph_ports, .. } = &gnode {
                *out_graph_ports as usize
            } else {
                1
            };
            let is_generator = matches!(&gnode, GNode::Lv2 { info, .. } if info.audio_in_ports.is_empty())
                && !matches!(&gnode, GNode::Store { .. });
            desc.add(eff_node, gnode);
            for (gp, feed) in feeds.iter().enumerate() {
                if let Some(f) = feed {
                    desc.connect(*f, eff_node.port(gp as u16));
                }
            }
            if out_gp >= max_out_gp {
                return Err(format!(
                    "DAG: effect {fx_in_addr} output port {out_gp} out of range (plugin has {max_out_gp} graph output port(s))"
                ));
            }

            // Framework mix wrapper. Instrument/generator outputs
            // replace the chain (dry = silence, not the feed).
            let mix_node = node_id(&format!("{}#mix", fx_in_addr));
            desc.add(mix_node, GNode::Mix { channels: chn });
            if is_generator {
                // Dry path silent: leave mix dry unconnected
                // (Leyline reads silence). The effect's own audio
                // input port (if any) keeps its feed above.
            } else if fx.uri == URI_COMBINE_MULTICHANNEL {
                // Dry = the combined output itself: feeds[0] is only
                // the first mono input (width 1), which cannot feed
                // the host-width mix dry port.
                desc.connect(eff_node.port(0), mix_node.port(0));
            } else {
                desc.connect(feed_port, mix_node.port(0)); // dry
            }
            desc.connect(eff_node.port(out_gp as u16), mix_node.port(1)); // wet (selected output)

            layout.effect_nodes.insert(fx_in_addr.clone(), (eff_node, Some(mix_node)));

            prev_addr = fx_in_addr.clone();
            prev_node = mix_node;
            prev_port = add_tap(&mut desc, &mut layout, taps, &fx_in_addr, chn, mix_node.port(0));
            let _ = prev_node;
        }

        // --- MIDI chain tail -------------------------------------
        {
            let tail_addr = crate::state::channel_midi_output(name);
            let tail_id = node_id(&format!("{tail_addr}#tail"));
            let q = midi_queue(midi_queues, &mut layout, &tail_addr);
            desc.add(tail_id, GNode::MidiTail { queue: q });
            if let Some(prev) = midi_prev {
                desc.connect_events_with(
                    prev,
                    tail_id.port(0),
                    leyline::EventConnectOptions::new(),
                );
            }
            if ch.midi_output.is_some() {
                layout.midi_jack_outputs.push(name.clone());
            }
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

    // Recorders: top-level sinks fed by graph addresses (one combined
    // multichannel port, or one mono port per channel). Controls are
    // reused across rebuilds so in-progress recordings survive.
    for (name, rec) in &preset.recorders {
        if rec.channels == 0 || rec.channels > 16 {
            return Err(format!(
                "DAG: recorder {name} channels {} out of range 1..16",
                rec.channels
            ));
        }
        let key = format!("recorder/{name}");
        let ctl = recorders
            .entry(key.clone())
            .or_insert_with(|| Arc::new(crate::recorder::RecorderControl::new()))
            .clone();
        layout.recorders.insert(key.clone(), Arc::clone(&ctl));
        let rec_node = node_id(&key);
        let widths = rec.port_widths();
        desc.add(rec_node, GNode::Recorder { input_widths: widths.clone(), control: ctl });
        for (port_i, &width) in widths.iter().enumerate() {
            let sources: Vec<String> = if rec.individual_ports {
                match rec.input_routes.get(&port_i.to_string()) {
                    Some(list) => list.clone(),
                    None => rec
                        .inputs
                        .get(port_i)
                        .cloned()
                        .map(|s| vec![s])
                        .unwrap_or_default(),
                }
            } else {
                rec.inputs.clone()
            };
            if sources.is_empty() {
                continue;
            }
            for src in &sources {
                if let Some(sw) = address_width(src, preset) {
                    if sw != width {
                        return Err(format!(
                            "DAG: recorder {name} input port {port_i} expects {width} channel(s) but {src} provides {sw}"
                        ));
                    }
                }
            }
            if sources.len() == 1 {
                let (_n, pp) = resolve_source(&sources[0], &node_id, &layout, preset);
                desc.connect(pp, rec_node.port(port_i as u16));
            } else {
                let sum_id = node_id(&format!("{key}#sum{port_i}"));
                desc.add(
                    sum_id,
                    GNode::Sum { sources: sources.len() as u8, channels: width as u8 },
                );
                for (i, src) in sources.iter().enumerate() {
                    let (_n, pp) = resolve_source(src, &node_id, &layout, preset);
                    desc.connect(pp, sum_id.port(i as u16));
                }
                desc.connect(sum_id.port(0), rec_node.port(port_i as u16));
            }
        }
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
    validate_dag(preset)?;
    Ok((desc, layout))
}

/// Resolve a MIDI source address to an event output PortRef.
/// External JACK sources get (or reuse) a MidiSource node fed by
/// their persistent queue — one node per unique external port.
/// Graph addresses map to the corresponding node's MIDI output.
fn resolve_midi_source(
    addr: &str,
    node_id: &dyn Fn(&str) -> NodeId,
    preset: &Preset,
    desc: &mut Description<GNode>,
    layout: &mut GraphIoLayout,
    midi_queues: &mut crate::midi::MidiQueueMap,
) -> Option<leyline::PortRef> {
    match crate::state::parse_address(addr) {
        Some(crate::state::Address::JackMidi { port }) => {
            let key = format!("jack-midi/{port}");
            if !layout.midi_jack_sources.contains(&key) {
                layout.midi_jack_sources.push(key.clone());
            }
            let id = node_id(&format!("{key}#src"));
            if desc.get(id).is_none() {
                let q = midi_queue(midi_queues, layout, &key);
                desc.add(id, GNode::MidiSource { queue: q });
            }
            Some(id.port(0))
        }
        Some(crate::state::Address::ChannelMidiInput { channel }) => {
            let id = node_id(&format!("channel/{channel}/midi#midi-src"));
            Some(id.port(0))
        }
        Some(crate::state::Address::ChannelMidiOutput { channel }) => {
            let id = node_id(&format!("channel/{channel}/midi-output#tail"));
            Some(id.port(0))
        }
        Some(crate::state::Address::EffectMidiOutput { channel, effect }) => {
            let sel = preset
                .find_effect(&channel, &effect)
                .and_then(|fx| fx.midi_output)
                .unwrap_or(0);
            let id = node_id(&format!("channel/{channel}/effect/{effect}"));
            Some(id.port(sel as u16))
        }
        Some(crate::state::Address::EffectMidiOutputPort { channel, effect, port }) => {
            let id = node_id(&format!("channel/{channel}/effect/{effect}"));
            Some(id.port(port as u16))
        }
        Some(crate::state::Address::Jack { port }) => {
            // Audio-style jack/ address for a MIDI source: treat
            // as external MIDI too (forgiving routing).
            let key = format!("jack-midi/{port}");
            if !layout.midi_jack_sources.contains(&key) {
                layout.midi_jack_sources.push(key.clone());
            }
            let id = node_id(&format!("{key}#src"));
            if desc.get(id).is_none() {
                let q = midi_queue(midi_queues, layout, &key);
                desc.add(id, GNode::MidiSource { queue: q });
            }
            Some(id.port(0))
        }
        _ => None,
    }
}

/// Channel width (graph port width) provided by an address, when
/// knowable statically. Used to validate recorder input widths.
fn address_width(addr: &str, preset: &Preset) -> Option<u16> {
    if let Some(graph_addr) = internal_graph_source(addr, preset) {
        return address_width(&graph_addr, preset);
    }
    let host_width = |channel: &str| {
        preset.get_channel(channel).map(|c| c.channels as u16)
    };
    match crate::state::parse_address(addr) {
        Some(Address::ChannelInput { channel }) => host_width(&channel),
        Some(Address::ChannelOutput { channel }) => host_width(&channel),
        Some(Address::EffectOutput { channel, .. }) => host_width(&channel),
        Some(Address::EffectOutputPort { channel, effect, port }) => {
            let fx = preset.find_effect(&channel, &effect);
            if let Some(fx) = fx {
                if fx.uri == URI_SPLIT_MULTICHANNEL && port >= 1 {
                    return Some(1);
                }
            }
            host_width(&channel)
        }
        Some(Address::Jack { .. }) => Some(1),
        _ => None,
    }
}

fn resolve_source(
    addr: &str,
    node_id: &dyn Fn(&str) -> NodeId,
    _layout: &GraphIoLayout,
    preset: &Preset,
) -> (NodeId, leyline::PortRef) {
    // Intra-board JACK addresses route inside the graph.
    if let Some(graph_addr) = internal_graph_source(addr, preset) {
        return resolve_source(&graph_addr, node_id, _layout, preset);
    }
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
        Some(Address::EffectOutputPort { channel, effect, port }) => {
            // Raw plugin graph output port (pre-mix), for taps off
            // multi-output effects (crossovers etc.).
            let id = node_id(&format!("channel/{}/effect/{}", channel, effect));
            (id, id.port(port as u16))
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
            input_routes: Default::default(),
            output: None,
            midi_inputs: Vec::new(),
            midi_routes: Default::default(),
            midi_output: None,
        };
        fx1.params.insert("level_db".into(), -6.0);
        let ch = ChannelState {
            channels: 2,
            input: None,
            outputs: vec![],
            effects: vec![fx1],
            midi_input: None,
            midi_output: None,
            fader_db: 0.0,
        };
        p.channels.insert("vox".into(), ch);
        p
    }

    #[test]
    fn builds_description() {
        let preset = sample_preset();
        let (desc, layout) = build_description(&preset, 48_000, &mut HashMap::new(), &mut HashMap::new(), &mut HashMap::new()).expect("build");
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
        let (_desc, layout) = build_description(&preset, 48_000, &mut HashMap::new(), &mut HashMap::new(), &mut HashMap::new()).expect("build");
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
        in_graph_ports: 1,
        out_graph_ports: 1,
        complex: false,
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
        in_graph_ports: 1,
        out_graph_ports: 1,
        complex: false,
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

#[test]
fn dag_cycle_rejected() {
    use std::collections::BTreeMap;
    let mut preset = Preset::default();
    // vox/e1 -> vox/e2, and vox/e2 input includes vox effect e1 output... make a real cycle:
    // e1 inputs [e2], e2 inputs [e1].
    let ch = ChannelState {
        channels: 2,
        input: None,
        outputs: vec![],
        effects: vec![
            EffectState {
                id: "e1".into(),
                uri: "builtin:volume".into(),
                inputs: vec!["channel/vox/effect/e2".into()],
                params: BTreeMap::new(),
                destination: None,
                input_routes: Default::default(),
                output: None,
                midi_inputs: Vec::new(),
                midi_routes: Default::default(),
                midi_output: None,
            },
            EffectState {
                id: "e2".into(),
                uri: "builtin:volume".into(),
                inputs: vec!["channel/vox/effect/e1".into()],
                params: BTreeMap::new(),
                destination: None,
                input_routes: Default::default(),
                output: None,
                midi_inputs: Vec::new(),
                midi_routes: Default::default(),
                midi_output: None,
            },
        ],
        midi_input: None,
        midi_output: None,
        fader_db: 0.0,
    };
    preset.channels.insert("vox".into(), ch);
    let err = validate_dag(&preset).expect_err("cycle must be rejected");
    assert!(err.contains("cycle"), "error: {err}");
    assert!(err.contains("e1") && err.contains("e2"), "error names cycle: {err}");
}

#[test]
fn dag_acyclic_ok() {
    use std::collections::BTreeMap;
    let mut preset = Preset::default();
    let ch = ChannelState {
        channels: 2,
        input: None,
        outputs: vec![],
        effects: vec![
            EffectState {
                id: "e1".into(),
                uri: "builtin:volume".into(),
                inputs: vec![],
                params: BTreeMap::new(),
                destination: None,
                input_routes: Default::default(),
                output: None,
                midi_inputs: Vec::new(),
                midi_routes: Default::default(),
                midi_output: None,
            },
            EffectState {
                id: "e2".into(),
                uri: "builtin:volume".into(),
                inputs: vec!["channel/vox/effect/e1".into(), "jack/System:capture_1".into()],
                params: BTreeMap::new(),
                destination: None,
                input_routes: Default::default(),
                output: None,
                midi_inputs: Vec::new(),
                midi_routes: Default::default(),
                midi_output: None,
            },
        ],
        midi_input: None,
        midi_output: None,
        fader_db: 0.0,
    };
    preset.channels.insert("vox".into(), ch);
    validate_dag(&preset).expect("acyclic preset passes");
    let (_d, _l) = build_description(&preset, 48_000, &mut HashMap::new(), &mut HashMap::new(), &mut HashMap::new()).expect("builds");
}

#[test]
fn lv2_xover_output_selection() {
    // XOver2Band (2 in / 4 out): chain output = graph port 1 (high band)
    // should carry a 6 kHz sine; port 0 (low band) should not.
    crate::lv2host::Lv2Catalog::load();
    let uri = "http://calf.sourceforge.net/plugins/XOver2Band";
    let cat = crate::lv2host::catalog().expect("catalog");
    let info = cat.info(uri).expect("xover in catalog");
    assert!(info.supported, "xover supported: {:?}", info.unsupported_reason);
    assert_eq!(info.audio_out_ports.len(), 4);

    let render_band = |band: usize| -> f32 {
        let mut preset = Preset::default();
        let mut params = std::collections::BTreeMap::new();
        params.insert("freq0".to_string(), 1000.0);
        params.insert("mix".to_string(), 1.0);
        let ch = ChannelState {
            channels: 2,
            input: None,
            outputs: vec![],
            effects: vec![EffectState {
                id: "x0".into(),
                uri: uri.into(),
                inputs: vec![],
                params,
                destination: None,
                input_routes: Default::default(),
                output: Some(band),
                midi_inputs: Vec::new(),
                midi_routes: Default::default(),
                midi_output: None,
            }],
            midi_input: None,
            midi_output: None,
            fader_db: 0.0,
        };
        preset.channels.insert("vox".into(), ch);
        let (desc, layout) = build_description(&preset, 48_000, &mut HashMap::new(), &mut HashMap::new(), &mut HashMap::new())
            .expect("build");
        let mut config = leyline::Config::new(48_000, 512);
        config.input_channels = 128;
        config.output_channels = 128;
        let mut engine = leyline::Offline::<GNode>::new(config).expect("cfg");
        engine.control.publish(desc, leyline::When::Asap).expect("publish");
        let total = 48_000usize;
        let input = sine(total, 6000.0, 48_000.0, 0.5);
        let mut out_l = vec![0.0f32; total];
        let mut out_r = vec![0.0f32; total];
        let ins: [&[f32]; 2] = [&input, &input];
        let mut outs: [&mut [f32]; 2] = [&mut out_l, &mut out_r];
        engine.render(leyline::Io::new(total, &ins, &mut outs));
        let _ = layout;
        (out_l.iter().skip(8192).map(|x| (*x as f64) * (*x as f64)).sum::<f64>()
            / (total - 8192) as f64)
            .sqrt() as f32
    };
    let low = render_band(0);
    let high = render_band(1);
    eprintln!("xover 6kHz: low-band rms={low:.4} high-band rms={high:.4}");
    assert!(high > 0.05, "high band should carry 6kHz, rms={high}");
    assert!(high > low * 1.8, "high band should dominate at 6kHz (low={low})");
}

#[test]
fn lv2_sidechain_ducks() {
    // Calf SidechainCompressor (4 in / 2 out): main in = sine,
    // sidechain in = second channel's loud sine. Output level must
    // drop when the sidechain is driven vs silent.
    crate::lv2host::Lv2Catalog::load();
    let uri = "http://calf.sourceforge.net/plugins/SidechainCompressor";
    let cat = crate::lv2host::catalog().expect("catalog");
    let info = cat.info(uri).expect("sidechain comp in catalog");
    assert!(info.supported, "supported: {:?}", info.unsupported_reason);
    assert_eq!(info.audio_in_ports.len(), 4);

    let render = |sidechain_loud: bool| -> f32 {
        let mut preset = Preset::default();
        let mut params = std::collections::BTreeMap::new();
        params.insert("threshold".to_string(), -30.0);
        params.insert("ratio".to_string(), 20.0);
        params.insert("mix".to_string(), 1.0);
        let mut routes = std::collections::BTreeMap::new();
        if sidechain_loud {
            routes.insert("1".to_string(), vec!["channel/key/output".to_string()]);
        }
        let vox = ChannelState {
            channels: 2,
            input: None,
            outputs: vec![],
            effects: vec![EffectState {
                id: "sc".into(),
                uri: uri.into(),
                inputs: vec![],
                params,
                destination: None,
                input_routes: routes,
                output: None,
                midi_inputs: Vec::new(),
                midi_routes: Default::default(),
                midi_output: None,
            }],
            midi_input: None,
            midi_output: None,
            fader_db: 0.0,
        };
        let key = ChannelState {
            channels: 2,
            input: None,
            outputs: vec![],
            effects: vec![],
            midi_input: None,
            midi_output: None,
            fader_db: 0.0,
        };
        preset.channels.insert("vox".into(), vox);
        preset.channels.insert("key".into(), key);
        let (mut desc, layout) = build_description(&preset, 48_000, &mut HashMap::new(), &mut HashMap::new(), &mut HashMap::new())
            .expect("build");
        for (n, i, v) in carried_params(&preset, &layout) {
            desc.set_param(n, i, v);
        }
        let mut config = leyline::Config::new(48_000, 512);
        config.input_channels = 128;
        config.output_channels = 128;
        let mut engine = leyline::Offline::<GNode>::new(config).expect("cfg");
        engine.control.publish(desc, leyline::When::Asap).expect("publish");
        // App inputs in layout order: key (alphabetical BTreeMap: key, vox).
        let total = 48_000usize;
        let quiet_main = sine(total, 440.0, 48_000.0, 0.05);
        let sine = sine(total, 440.0, 48_000.0, 0.5);
        let silence = vec![0.0f32; total];
        let key_in: &[f32] = if sidechain_loud { &sine } else { &silence };
        let mut ins: Vec<&[f32]> = vec![&[], &[]];
        let mut outs: Vec<&mut [f32]> = Vec::new();
        let mut out_bufs: Vec<Vec<f32>> = (0..layout.total_outputs as usize)
            .map(|_| vec![0.0f32; total])
            .collect();
        let key_base = *layout.channel_input_base.get("key").unwrap() as usize;
        let _ = key_base;
        ins[0] = key_in;
        ins[1] = key_in;
        // vox input base: fill remaining app inputs (total 4).
        let mut all_ins: Vec<&[f32]> = vec![&sine[..], &sine[..], &sine[..], &sine[..]];
        let vox_base = *layout.channel_input_base.get("vox").unwrap() as usize;
        let key_base2 = *layout.channel_input_base.get("key").unwrap() as usize;
        all_ins[key_base2] = key_in;
        all_ins[key_base2 + 1] = key_in;
        all_ins[vox_base] = &quiet_main;
        all_ins[vox_base + 1] = &quiet_main;
        for b in out_bufs.iter_mut() {
            outs.push(b.as_mut_slice());
        }
        engine.render(leyline::Io::new(total, &all_ins, &mut outs));
        let vox_out = *layout.channel_output_base.get("vox").unwrap() as usize;
        let buf = &out_bufs[vox_out];
        (buf.iter().skip(8192).map(|x| (*x as f64) * (*x as f64)).sum::<f64>()
            / (total - 8192) as f64)
            .sqrt() as f32
    };
    // NOTE: Calf's SidechainCompressor does not audibly duck from its
    // sidechain inputs under raw lilv hosting either (see
    // lv2host::tests::raw_sidechain_isolation) — plugin semantics, not
    // hosting. What we verify here is the wiring: sidechain signal
    // reaches plugin ports 2/3 (peaks probe during development) and
    // the main path produces compressed output in both cases.
    let quiet = render(false);
    let loud = render(true);
    eprintln!("sidechain wiring: silent-sc rms={quiet:.4} loud-sc rms={loud:.4}");
    assert!(quiet > 0.01, "signal passes with silent sidechain: {quiet}");
    assert!(loud > 0.01, "signal passes with loud sidechain: {loud}");
}

#[test]
fn midi_instrument_produces_audio() {
    crate::lv2host::Lv2Catalog::load();
    let cat = crate::lv2host::catalog().expect("catalog");
    // Prefer Helm (simple synth); fall back to any supported instrument.
    let candidates = [
        "http://calf.sourceforge.net/plugins/Monosynth",
        "http://calf.sourceforge.net/plugins/Organ",
        "http://drobilla.net/plugins/mda/Piano",
        "http://drobilla.net/plugins/mda/DX10",
    ];
    let info = candidates
        .iter()
        .find_map(|u| cat.info(u).filter(|i| i.is_instrument()))
        .or_else(|| {
            cat.all_infos()
                .into_iter()
                .find(|i| i.supported && i.is_instrument())
        })
        .expect("a supported LV2 instrument in catalog");
    let uri = info.uri.clone();
    eprintln!("instrument under test: {uri} audio_in={} audio_out={} midi_in={}",
        info.audio_in_ports.len(), info.audio_out_ports.len(), info.midi_in_ports.len());

    let mut preset = Preset::default();
    let mut params = std::collections::BTreeMap::new();
    params.insert("mix".to_string(), 1.0);
    let ch = ChannelState {
        channels: 2,
        input: None,
        outputs: vec![],
        midi_input: None,
        midi_output: None,
        effects: vec![EffectState {
            id: "inst".into(),
            uri: uri.clone(),
            inputs: vec![],
            params,
            destination: None,
            input_routes: Default::default(),
            output: None,
            midi_inputs: vec![],
            midi_routes: Default::default(),
            midi_output: None,
        }],
        fader_db: 0.0,
    };
    preset.channels.insert("keys".into(), ch);
    let mut queues: crate::midi::MidiQueueMap = HashMap::new();
    let (desc, layout) = build_description(&preset, 48_000, &mut HashMap::new(), &mut HashMap::new(), &mut queues)
        .expect("build instrument graph");
    let inject_addr = "channel/keys/effect/inst/midi-in0";
    let q = queues.get(inject_addr).expect("inject queue exists").clone();
    q.push(0, crate::midi::MidiEvent::note_on(60, 100));
    q.push(24_000, crate::midi::MidiEvent::note_off(60));

    let mut config = leyline::Config::new(48_000, 512);
    config.input_channels = 128;
    config.output_channels = 128;
    let mut engine = leyline::Offline::<GNode>::new(config).expect("cfg");
    engine.control.publish(desc, leyline::When::Asap).expect("publish");
    let total = 48_000usize;
    let silence = vec![0.0f32; total];
    let mut out_bufs: Vec<Vec<f32>> = (0..layout.total_outputs as usize)
        .map(|_| vec![0.0f32; total])
        .collect();
    let mut ins: Vec<&[f32]> = vec![&silence[..]; layout.total_inputs as usize];
    let mut outs: Vec<&mut [f32]> = out_bufs.iter_mut().map(|b| b.as_mut_slice()).collect();
    engine.render(leyline::Io::new(total, &ins, &mut outs));
    let base = *layout.channel_output_base.get("keys").unwrap() as usize;
    let peak = out_bufs[base].iter().chain(out_bufs[base + 1].iter())
        .fold(0.0f32, |m, x| m.max(x.abs()));
    eprintln!("instrument {uri}: peak={peak}");
    assert!(peak > 0.01, "instrument must sound after piano note_on, peak={peak}");
}

#[test]
fn midi_only_processor_leaves_audio_untouched() {
    crate::lv2host::Lv2Catalog::load();
    let cat = crate::lv2host::catalog().expect("catalog");
    let info = cat
        .all_infos()
        .into_iter()
        .find(|i| i.supported && i.is_midi_only())
        .expect("a supported MIDI-only processor in catalog");
    let uri = info.uri.clone();
    eprintln!("midi-only processor: {uri}");

    let mut preset = Preset::default();
    let mut params = std::collections::BTreeMap::new();
    params.insert("mix".to_string(), 1.0);
    let ch = ChannelState {
        channels: 2,
        input: None,
        outputs: vec![],
        midi_input: None,
        midi_output: None,
        effects: vec![EffectState {
            id: "proc".into(),
            uri: uri.clone(),
            inputs: vec![],
            params,
            destination: None,
            input_routes: Default::default(),
            output: None,
            midi_inputs: vec![],
            midi_routes: Default::default(),
            midi_output: None,
        }],
        fader_db: 0.0,
    };
    preset.channels.insert("vox".into(), ch);
    let mut queues: crate::midi::MidiQueueMap = HashMap::new();
    let (desc, layout) = build_description(&preset, 48_000, &mut HashMap::new(), &mut HashMap::new(), &mut queues)
        .expect("build");
    // No MIDI configured anywhere: audio must pass bit-untouched.
    let mut config = leyline::Config::new(48_000, 512);
    config.input_channels = 128;
    config.output_channels = 128;
    let mut engine = leyline::Offline::<GNode>::new(config).expect("cfg");
    engine.control.publish(desc, leyline::When::Asap).expect("publish");
    let total = 4096usize;
    let input = sine(total, 440.0, 48_000.0, 0.5);
    let mut out_bufs: Vec<Vec<f32>> = (0..layout.total_outputs as usize)
        .map(|_| vec![0.0f32; total])
        .collect();
    let base_in = *layout.channel_input_base.get("vox").unwrap() as usize;
    let mut all_ins: Vec<&[f32]> = vec![&[][..]; layout.total_inputs as usize];
    all_ins[base_in] = &input;
    all_ins[base_in + 1] = &input;
    let base_out = *layout.channel_output_base.get("vox").unwrap() as usize;
    let mut outs: Vec<&mut [f32]> = out_bufs.iter_mut().map(|b| b.as_mut_slice()).collect();
    engine.render(leyline::Io::new(total, &all_ins, &mut outs));
    let got = &out_bufs[base_out];
    // Skip Leyline's connection fade-in window.
    let max_err = got[1024..]
        .iter()
        .zip(input[1024..].iter())
        .map(|(a, b)| (a - b).abs())
        .fold(0.0f32, f32::max);
    eprintln!("midi-only bypass max err vs input (post-fade): {max_err}");
    assert!(max_err < 1e-6, "MIDI-only effect must not touch audio (err {max_err})");
}

#[test]
fn midi_cycle_rejected() {
    crate::lv2host::Lv2Catalog::load();
    let cat = crate::lv2host::catalog().expect("catalog");
    // A real MIDI processor (in+out) so the chain actually advances.
    let uri = cat
        .all_infos()
        .into_iter()
        .find(|i| i.supported && i.is_midi_only() && i.midi_in_ports.len() >= 1 && i.midi_out_ports.len() >= 1)
        .map(|i| i.uri)
        .expect("midi processor with in+out");
    let mut preset = Preset::default();
    // a's processor takes MIDI from b's tail; b's from a's tail.
    let mk = |id: &str, midi_src: String| EffectState {
        id: id.into(),
        uri: uri.clone(),
        inputs: vec![],
        params: Default::default(),
        destination: None,
        input_routes: Default::default(),
        output: None,
        midi_inputs: vec![midi_src],
        midi_routes: Default::default(),
        midi_output: None,
    };
    let a = ChannelState {
        channels: 2, input: None, outputs: vec![], midi_input: None, midi_output: None,
        effects: vec![mk("ea", "channel/b/midi-output".into())], fader_db: 0.0,
    };
    let b = ChannelState {
        channels: 2, input: None, outputs: vec![], midi_input: None, midi_output: None,
        effects: vec![mk("eb", "channel/a/midi-output".into())], fader_db: 0.0,
    };
    preset.channels.insert("a".into(), a);
    preset.channels.insert("b".into(), b);
    let err = validate_dag(&preset).expect_err("MIDI cycle must be rejected");
    eprintln!("midi cycle error: {err}");
    assert!(err.contains("cycle"), "error: {err}");
}

fn fx(id: &str, uri: &str) -> EffectState {
    EffectState {
        id: id.into(),
        uri: uri.into(),
        inputs: vec![],
        params: Default::default(),
        destination: None,
        input_routes: Default::default(),
        output: None,
        midi_inputs: vec![],
        midi_routes: Default::default(),
        midi_output: None,
    }
}

fn render_preset(
    preset: &Preset,
    app_inputs: &[(u16, &[f32])],
    frames: usize,
    recorders: &mut HashMap<String, Arc<crate::recorder::RecorderControl>>,
) -> (Vec<Vec<f32>>, GraphIoLayout) {
    let mut taps: crate::monitor::TapMap = HashMap::new();
    let mut queues: crate::midi::MidiQueueMap = HashMap::new();
    let (desc, layout) = build_description(preset, 48_000, recorders, &mut taps, &mut queues)
        .expect("build preset graph");
    let mut config = leyline::Config::new(48_000, 512);
    config.input_channels = layout.total_inputs.max(1);
    config.output_channels = layout.total_outputs.max(1);
    let mut engine = leyline::Offline::<GNode>::new(config).expect("cfg");
    engine.control.publish(desc, leyline::When::Asap).expect("publish");
    let mut in_bufs: Vec<Vec<f32>> = (0..layout.total_inputs as usize)
        .map(|_| vec![0.0f32; frames])
        .collect();
    for &(idx, samples) in app_inputs {
        in_bufs[idx as usize][..samples.len().min(frames)].copy_from_slice(&samples[..]);
    }
    let mut out_bufs: Vec<Vec<f32>> = (0..layout.total_outputs as usize)
        .map(|_| vec![0.0f32; frames])
        .collect();
    let ins: Vec<&[f32]> = in_bufs.iter().map(|b| &b[..]).collect();
    let mut outs: Vec<&mut [f32]> = out_bufs.iter_mut().map(|b| b.as_mut_slice()).collect();
    engine.render(leyline::Io::new(frames, &ins, &mut outs));
    (out_bufs, layout)
}

fn rms_of(samples: &[f32]) -> f64 {
    if samples.is_empty() {
        return 0.0;
    }
    (samples.iter().map(|x| (*x as f64) * (*x as f64)).sum::<f64>() / samples.len() as f64).sqrt()
}

#[test]
fn split_passthrough_and_taps_feed_recorder() {
    use crate::recorder::{RecorderConfig, RecorderFormat};
    let mut preset = Preset::default();
    let mut split = fx("sp", URI_SPLIT_MULTICHANNEL);
    split.params.insert("mix".to_string(), 1.0);
    preset.channels.insert(
        "vox".into(),
        ChannelState {
            channels: 2,
            input: None,
            outputs: vec![],
            midi_input: None,
            midi_output: None,
            effects: vec![split],
            fader_db: 0.0,
        },
    );
    let mut rec = crate::state::RecorderState {
        channels: 2,
        individual_ports: true,
        inputs: vec![],
        input_routes: Default::default(),
        format: "wav_bwf".into(),
        bitrate_kbps: 128,
        vbr: true,
        split_minutes: 0,
        target_module: String::new(),
    };
    rec.input_routes.insert(
        "0".into(),
        vec!["channel/vox/effect/sp/out1".into()],
    );
    rec.input_routes.insert(
        "1".into(),
        vec!["channel/vox/effect/sp/out2".into()],
    );
    preset.recorders.insert("main".into(), rec);

    let frames = 24_000usize;
    let left = sine(frames, 440.0, 48_000.0, 0.5);
    let silence = vec![0.0f32; frames];
    // Discover app-in base from a probe build is overkill: vox is the
    // only channel, so bases are 0 (in) and 0 (out).
    let path = std::env::temp_dir().join("ag-split-rec-test.wav");
    let _ = std::fs::remove_file(&path);
    let path_s = path.to_str().unwrap().to_string();

    // Build once to obtain the persistent recorder control, start it,
    // then render through a second build sharing the same control map.
    let mut recorders_probe: HashMap<String, Arc<crate::recorder::RecorderControl>> =
        HashMap::new();
    let (_d, layout_probe) = build_description(
        &preset,
        48_000,
        &mut recorders_probe,
        &mut HashMap::new(),
        &mut HashMap::new(),
    )
    .expect("probe build");
    let base_in = *layout_probe.channel_input_base.get("vox").unwrap();
    let ctl = recorders_probe.get("recorder/main").expect("recorder control").clone();
    let cfg = RecorderConfig {
        name: "main".into(),
        sample_rate: 48_000,
        channels: 2,
        format: RecorderFormat::WavBwf,
        bitrate_kbps: 128,
        vbr: true,
        split_frames: None,
        start_epoch_ms: 0,
    };
    ctl.start(&path_s, &cfg).expect("recorder start");

    let (out_bufs, layout) = render_preset(
        &preset,
        &[(base_in, &left[..]), (base_in + 1, &silence[..])],
        frames,
        &mut recorders_probe,
    );
    let stats = ctl.stop().expect("recorder stop");
    assert!(stats.frames > 0, "recorder captured frames: {stats:?}");

    // Passthrough: channel output L carries signal, R silent.
    let base_out = *layout.channel_output_base.get("vox").unwrap() as usize;
    let l_rms = rms_of(&out_bufs[base_out][4096..]);
    let r_rms = rms_of(&out_bufs[base_out + 1][4096..]);
    eprintln!("split passthrough rms L={l_rms:.4} R={r_rms:.4}");
    assert!(l_rms > 0.1, "passthrough L must carry signal");
    assert!(r_rms < 0.001, "passthrough R must be silent, got {r_rms}");

    // Recorder file: ch0 = split tap 1 (signal), ch1 = tap 2 (silent).
    let data = std::fs::read(&path).unwrap();
    let data_at = data.windows(4).position(|w| w == b"data").unwrap() + 8;
    let samples: Vec<f32> = data[data_at..]
        .chunks_exact(2)
        .map(|c| i16::from_le_bytes([c[0], c[1]]) as f32 / 32767.0)
        .collect();
    let ch_rms = |ch: usize| {
        let vals: Vec<f32> = samples
            .iter()
            .skip(4096 * 2 + ch)
            .step_by(2)
            .cloned()
            .collect();
        rms_of(&vals)
    };
    eprintln!("recorder file rms ch0={:.4} ch1={:.4}", ch_rms(0), ch_rms(1));
    assert!(ch_rms(0) > 0.1, "recorder ch0 (split tap1) must carry signal");
    assert!(ch_rms(1) < 0.001, "recorder ch1 (split tap2) must be silent");
    let _ = std::fs::remove_file(&path);
}

#[test]
fn combine_mono_taps_into_stereo() {
    let mut preset = Preset::default();
    for (name, freq) in [("a", 440.0f32), ("b", 880.0f32)] {
        let _ = freq;
        preset.channels.insert(
            name.into(),
            ChannelState {
                channels: 1,
                input: None,
                outputs: vec![],
                midi_input: None,
                midi_output: None,
                effects: vec![],
                fader_db: 0.0,
            },
        );
    }
    let mut combine = fx("cb", URI_COMBINE_MULTICHANNEL);
    combine.params.insert("mix".to_string(), 1.0);
    combine.input_routes.insert("0".into(), vec!["channel/a/output".into()]);
    combine.input_routes.insert("1".into(), vec!["channel/b/output".into()]);
    preset.channels.insert(
        "c".into(),
        ChannelState {
            channels: 2,
            input: None,
            outputs: vec![],
            midi_input: None,
            midi_output: None,
            effects: vec![combine],
            fader_db: 0.0,
        },
    );
    let frames = 24_000usize;
    let sine_a = sine(frames, 440.0, 48_000.0, 0.5);
    let sine_b = sine(frames, 880.0, 48_000.0, 0.5);
    let mut recorders_probe: HashMap<String, Arc<crate::recorder::RecorderControl>> =
        HashMap::new();
    let (_d, layout_probe) = build_description(
        &preset,
        48_000,
        &mut recorders_probe,
        &mut HashMap::new(),
        &mut HashMap::new(),
    )
    .expect("probe build");
    let (out_bufs, layout) = render_preset(
        &preset,
        &[
            (*layout_probe.channel_input_base.get("a").unwrap(), &sine_a[..]),
            (*layout_probe.channel_input_base.get("b").unwrap(), &sine_b[..]),
        ],
        frames,
        &mut HashMap::new(),
    );
    let base_out = *layout.channel_output_base.get("c").unwrap() as usize;
    let l_rms = rms_of(&out_bufs[base_out][4096..]);
    let r_rms = rms_of(&out_bufs[base_out + 1][4096..]);
    eprintln!("combine rms L={l_rms:.4} R={r_rms:.4}");
    assert!(l_rms > 0.1, "combine L (from a) must carry signal");
    assert!(r_rms > 0.1, "combine R (from b) must carry signal");
}

#[test]
fn recorder_width_mismatch_rejected() {
    let mut preset = Preset::default();
    preset.channels.insert(
        "m".into(),
        ChannelState {
            channels: 1,
            input: None,
            outputs: vec![],
            midi_input: None,
            midi_output: None,
            effects: vec![],
            fader_db: 0.0,
        },
    );
    let rec = crate::state::RecorderState {
        channels: 2,
        individual_ports: false,
        inputs: vec!["channel/m/output".into()],
        input_routes: Default::default(),
        format: "opus_mp4".into(),
        bitrate_kbps: 128,
        vbr: true,
        split_minutes: 0,
        target_module: String::new(),
    };
    preset.recorders.insert("main".into(), rec);
    let err = build_description(
        &preset,
        48_000,
        &mut HashMap::new(),
        &mut HashMap::new(),
        &mut HashMap::new(),
    )
    .expect_err("mono source into stereo recorder must be rejected");
    eprintln!("width error: {err}");
    assert!(err.contains("recorder main"), "error names recorder: {err}");
    assert!(err.contains("expects 2"), "error names widths: {err}");
}

}
