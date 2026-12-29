//! Faust builtin effects registry.
//!
//! Each builtin is a Faust DSP compiled to Rust (`-lang rust`),
//! wrapped behind `FaustInstance`. URIs are fake-unsis pretended
//! LV2-style under `https://kaithem.invalid/audio-graph/` so the
//! addressing/manifest machinery treats builtins and real LV2
//! plugins uniformly.
//!
//! Mono/stereo adaptation happens in the Leyline node (graph.rs):
//! mono DSPs get one instance per graph channel on stereo channels;
//! stereo-native DSPs on mono channels get dual-feed + summed
//! output. `zita`, `autopan`, `rotary` are stereo-native (2/2).

use crate::faust_shim::{CaptureUi, FaustDsp, WidgetKind};
use std::sync::OnceLock;

pub const URI_PREFIX: &str = "https://kaithem.invalid/audio-graph/";

pub const URI_EQ3P: &str = "https://kaithem.invalid/audio-graph/eq3parametric";
pub const URI_EQ10: &str = "https://kaithem.invalid/audio-graph/eq10band";
pub const URI_COMP: &str = "https://kaithem.invalid/audio-graph/compressor";
pub const URI_DELAY: &str = "https://kaithem.invalid/audio-graph/delay";
pub const URI_AUTOPAN: &str = "https://kaithem.invalid/audio-graph/autopan";
pub const URI_ROTARY: &str = "https://kaithem.invalid/audio-graph/rotary";
pub const URI_DISTORTION: &str = "https://kaithem.invalid/audio-graph/distortion";
pub const URI_HPF: &str = "https://kaithem.invalid/audio-graph/highpass";
pub const URI_LPF: &str = "https://kaithem.invalid/audio-graph/lowpass";
pub const URI_ZITA: &str = "https://kaithem.invalid/audio-graph/zita-reverb";
pub const URI_TESTTONE: &str = "https://kaithem.invalid/audio-graph/testtone";

pub trait FaustInstance: Send {
    fn init(&mut self, sample_rate: i32);
    fn compute(&mut self, count: i32, inputs: &[&[f32]], outputs: &mut [&mut [f32]]);
    fn set_param(&mut self, index: usize, value: f32);
    fn get_param(&self, index: usize) -> Option<f32>;
}

pub struct FaustSpec {
    pub uri: &'static str,
    pub name: &'static str,
    pub dsp_inputs: i32,
    pub dsp_outputs: i32,
    /// Non-meter controls in Faust param-index order (index field
    /// holds the Faust ParamIndex).
    pub controls: Vec<crate::faust_shim::CapturedControl>,
    pub meters: Vec<crate::faust_shim::CapturedControl>,
    pub make: fn() -> Box<dyn FaustInstance>,
}

macro_rules! wrap_dsp {
    ($wrap:ident, $name:ident, $mod:ident) => {
        // Box the generated DSP immediately: `new()` returns the
        // whole struct by value, and large DSPs (Zita with a sane
        // fsmax) overflow a default thread stack if that value is
        // ever materialized on the stack.
        struct $wrap(Box<crate::faustgen::$mod::mydsp>);
        impl crate::faustfx::FaustInstance for $wrap {
            fn init(&mut self, sr: i32) {
                crate::faust_shim::FaustDsp::init(&mut *self.0, sr);
            }
            fn compute(&mut self, count: i32, inputs: &[&[f32]], outputs: &mut [&mut [f32]]) {
                crate::faust_shim::FaustDsp::compute(&mut *self.0, count, inputs, outputs);
            }
            fn set_param(&mut self, index: usize, value: f32) {
                crate::faust_shim::FaustDsp::set_param(
                    &mut *self.0,
                    crate::faust_shim::ParamIndex(index),
                    value,
                );
            }
            fn get_param(&self, index: usize) -> Option<f32> {
                crate::faust_shim::FaustDsp::get_param(
                    &*self.0,
                    crate::faust_shim::ParamIndex(index),
                )
            }
        }
        fn $name() -> Box<dyn crate::faustfx::FaustInstance> {
            // `new()` returns the struct by value on the stack;
            // default_boxed constructs it in place on the heap.
            Box::new($wrap(
                <crate::faustgen::$mod::mydsp as default_boxed::DefaultBoxed>::default_boxed(),
            ))
        }
    };
}

wrap_dsp!(WrapAutopan, make_autopan, autopan);
wrap_dsp!(WrapComp, make_comp, comp);
wrap_dsp!(WrapDelay, make_delay, delay);
wrap_dsp!(WrapDistortion, make_distortion, distortion);
wrap_dsp!(WrapEq10, make_eq10, eq10);
wrap_dsp!(WrapEq3p, make_eq3p, eq3p);
wrap_dsp!(WrapHpf, make_hpf, hpf);
wrap_dsp!(WrapLpf, make_lpf, lpf);
wrap_dsp!(WrapRotary, make_rotary, rotary);
wrap_dsp!(WrapZita, make_zita, zita);
wrap_dsp!(WrapTesttone, make_testtone, testtone);

fn capture<T: FaustDsp<T = f32> + default_boxed::DefaultBoxed>() -> (Vec<crate::faust_shim::CapturedControl>, Vec<crate::faust_shim::CapturedControl>, i32, i32) {
    let mut ui = CaptureUi::default();
    T::build_user_interface_static(&mut ui);
    let dsp = <T as default_boxed::DefaultBoxed>::default_boxed();
    let (ins, outs) = (dsp.get_num_inputs(), dsp.get_num_outputs());
    let mut controls = Vec::new();
    let mut meters = Vec::new();
    for c in ui.controls {
        if c.kind == WidgetKind::Bargraph {
            meters.push(c);
        } else {
            controls.push(c);
        }
    }
    controls.sort_by_key(|c| c.index);
    meters.sort_by_key(|c| c.index);
    (controls, meters, ins, outs)
}

fn specs() -> &'static Vec<FaustSpec> {
    static SPECS: OnceLock<Vec<FaustSpec>> = OnceLock::new();
    SPECS.get_or_init(|| {
        macro_rules! spec {
            ($uri:expr, $name:expr, $make:ident, $mod:ident) => {{
                let (controls, meters, ins, outs) =
                    capture::<crate::faustgen::$mod::mydsp>();
                FaustSpec {
                    uri: $uri,
                    name: $name,
                    dsp_inputs: ins,
                    dsp_outputs: outs,
                    controls,
                    meters,
                    make: $make,
                }
            }};
        }
        vec![
            spec!(URI_EQ3P, "3-Band Parametric EQ", make_eq3p, eq3p),
            spec!(URI_EQ10, "10-Band EQ", make_eq10, eq10),
            spec!(URI_COMP, "Compressor", make_comp, comp),
            spec!(URI_DELAY, "Delay", make_delay, delay),
            spec!(URI_AUTOPAN, "Auto Pan", make_autopan, autopan),
            spec!(URI_ROTARY, "Rotary Speaker", make_rotary, rotary),
            spec!(URI_DISTORTION, "Distortion", make_distortion, distortion),
            spec!(URI_HPF, "High Pass Filter", make_hpf, hpf),
            spec!(URI_LPF, "Low Pass Filter", make_lpf, lpf),
            spec!(URI_ZITA, "Zita Reverb", make_zita, zita),
            spec!(URI_TESTTONE, "Test Tone", make_testtone, testtone),
        ]
    })
}

pub fn is_faust_uri(uri: &str) -> bool {
    specs().iter().any(|s| s.uri == uri)
}

pub fn spec_for(uri: &str) -> Option<&'static FaustSpec> {
    specs().iter().find(|s| s.uri == uri)
}

pub fn all_specs() -> &'static [FaustSpec] {
    specs()
}

/// Log-curve parameters by symbol (manifest hint + UI guidance).
pub fn is_log_symbol(symbol: &str) -> bool {
    symbol.ends_with("_hz")
        || symbol.ends_with("_ms")
        || symbol.ends_with("_s")
        || symbol == "mid_q"
        || symbol == "q"
        || symbol == "rate_hz"
        || symbol == "freq"
        || symbol.contains("freq")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn registry_loads() {
        let all = all_specs();
        assert_eq!(all.len(), 11);
        for s in all {
            assert!(s.dsp_inputs >= 1 && s.dsp_outputs >= 1, "{} io", s.uri);
            assert!(!s.controls.is_empty(), "{} controls", s.uri);
        }
        assert!(is_faust_uri(URI_EQ3P));
        assert!(!is_faust_uri("builtin:volume"));
    }

    #[test]
    fn comp_has_meter() {
        let s = spec_for(URI_COMP).expect("comp");
        assert_eq!(s.meters.len(), 1);
        assert_eq!(s.meters[0].label, "gr_db");
    }

    #[test]
    fn testtone_generates() {
        let spec = spec_for(URI_TESTTONE).unwrap();
        let mut inst = (spec.make)();
        inst.init(48_000);
        let n = 512usize;
        let silence = vec![0.0f32; n];
        let mut out = vec![0.0f32; n];
        inst.compute(n as i32, &[&silence], &mut [&mut out]);
        let peak = out.iter().fold(0.0f32, |m, x| m.max(x.abs()));
        assert!(peak > 0.05, "testtone peak {peak}");
    }

    #[test]
    fn zita_impulse_produces_tail() {
        // Regression: zita.dsp passed fsmax=0.5 instead of a sample
        // rate in Hz, collapsing the FDN delay lines. An impulse must
        // produce energy well after the 20 ms predelay window.
        let spec = spec_for(URI_ZITA).unwrap();
        assert_eq!((spec.dsp_inputs, spec.dsp_outputs), (2, 2));
        let mut inst = (spec.make)();
        inst.init(48_000);
        let seconds = 2usize;
        let n = 48_000 * seconds;
        let mut in_l = vec![0.0f32; n];
        let mut in_r = vec![0.0f32; n];
        in_l[0] = 0.8;
        in_r[0] = 0.8;
        let mut out_l = vec![0.0f32; n];
        let mut out_r = vec![0.0f32; n];
        let block = 512usize;
        for start in (0..n).step_by(block) {
            let end = (start + block).min(n);
            inst.compute(
                (end - start) as i32,
                &[&in_l[start..end], &in_r[start..end]],
                &mut [&mut out_l[start..end], &mut out_r[start..end]],
            );
        }
        let window_peak = |from: usize, to: usize| -> f32 {
            out_l[from..to]
                .iter()
                .chain(out_r[from..to].iter())
                .fold(0.0f32, |m, x| m.max(x.abs()))
        };
        let early = window_peak(48_000 / 4, 48_000 / 2); // 0.25-0.5 s
        let late = window_peak(48_000, 48_000 * 3 / 2); // 1.0-1.5 s
        let overall_peak = window_peak(0, n);
        eprintln!("zita impulse: overall {overall_peak}, 0.25-0.5s {early}, 1.0-1.5s {late}");
        assert!(overall_peak > 0.01, "zita produced no output at all");
        assert!(
            early > 0.005,
            "zita tail missing at 0.25-0.5s (peak {early}); check fsmax"
        );
        assert!(
            late > early * 0.002 && late < early,
            "zita tail should decay audibly: early {early}, late {late}"
        );
    }

    #[test]
    fn dsp_runs() {
        // Sine through eq3p via the boxed instance.
        let spec = spec_for(URI_EQ3P).unwrap();
        let mut inst = (spec.make)();
        inst.init(48_000);
        let n = 512usize;
        let input: Vec<f32> = (0..n)
            .map(|i| 0.5 * (2.0 * std::f32::consts::PI * 440.0 * i as f32 / 48_000.0).sin())
            .collect();
        let mut out = vec![0.0f32; n];
        inst.compute(n as i32, &[&input], &mut [&mut out]);
        let peak = out.iter().fold(0.0f32, |m, x| m.max(x.abs()));
        assert!(peak > 0.1, "eq3p output peak {peak}");
    }
}
