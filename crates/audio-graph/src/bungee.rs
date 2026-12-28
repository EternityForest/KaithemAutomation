//! Bungee pitch shifter (vendored MPL-2.0 C++ in thirdparty/bungee,
//! driven via a small C shim — see ag_bungee_shim.cpp).
//!
//! One instance per graph channel width (Bungee handles mono and
//! stereo natively). Param 0 = semitones (-24..+24, default 0).

use std::ffi::{c_double, c_int, c_void};
use std::ptr::NonNull;

pub const URI_PITCH: &str = "https://kaithem.invalid/audio-graph/pitch-bungee";

extern "C" {
    fn ag_bungee_create(sample_rate: c_int, channels: c_int, max_input_frames: c_int) -> *mut c_void;
    fn ag_bungee_process(
        handle: *mut c_void,
        input: *const *const f32,
        output: *mut *mut f32,
        input_frames: c_int,
        pitch: c_double,
    ) -> c_int;
    fn ag_bungee_latency(handle: *mut c_void) -> c_int;
    fn ag_bungee_destroy(handle: *mut c_void);
}

pub struct BungeePitch {
    handle: NonNull<c_void>,
    channels: usize,
    latency: u32,
}

// SAFETY: Bungee instances are used from a single audio thread at a
// time (Leyline state ownership); the pointer is not shared.
unsafe impl Send for BungeePitch {}

impl BungeePitch {
    pub fn new(sample_rate: u32, channels: usize) -> Option<Self> {
        let handle = unsafe {
            let p = ag_bungee_create(sample_rate as c_int, channels as c_int, 8192);
            NonNull::new(p)?
        };
        let latency = unsafe { ag_bungee_latency(handle.as_ptr()) as u32 };
        Some(Self { handle, channels, latency })
    }

    pub fn latency(&self) -> u32 {
        self.latency
    }

    /// Pitch-shift `inputs` (per-channel slices) into `outputs`.
    /// All slices must have equal length; returns frames written.
    pub fn process(&mut self, inputs: &[&[f32]], outputs: &mut [&mut [f32]], semitones: f32) -> usize {
        debug_assert_eq!(inputs.len(), self.channels);
        debug_assert_eq!(outputs.len(), self.channels);
        let n = inputs.first().map(|s| s.len()).unwrap_or(0);
        if n == 0 {
            return 0;
        }
        let in_ptrs: Vec<*const f32> = inputs.iter().map(|s| s.as_ptr()).collect();
        let out_ptrs: Vec<*mut f32> = outputs.iter().map(|s| s.as_ptr() as *mut f32).collect();
        let pitch = libm_pow(2.0f64, semitones as f64 / 12.0);
        let written = unsafe {
            ag_bungee_process(
                self.handle.as_ptr(),
                in_ptrs.as_ptr(),
                out_ptrs.as_ptr() as *mut *mut f32,
                n as c_int,
                pitch,
            )
        };
        written.max(0) as usize
    }
}

impl Drop for BungeePitch {
    fn drop(&mut self) {
        unsafe { ag_bungee_destroy(self.handle.as_ptr()) };
    }
}

fn libm_pow(a: f64, b: f64) -> f64 {
    // Avoid libm link dependency surprises: powf via f64::powf (intrinsic).
    a.powf(b)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pitch_shifts_sine() {
        // 440 Hz sine, +12 semitones -> peak should remain, roughly
        // 880 Hz (zero-crossing rate doubles). We measure zero
        // crossings in the steady-state region.
        let sr = 48_000u32;
        let mut dev = BungeePitch::new(sr, 1).expect("bungee create");
        let total = 48_000usize;
        let input: Vec<f32> = (0..total)
            .map(|i| 0.5 * (2.0 * std::f32::consts::PI * 440.0 * i as f32 / sr as f32).sin())
            .collect();
        let mut out = vec![0.0f32; total];
        // Feed in 512-frame blocks like a realtime callback.
        let mut off = 0;
        while off < total {
            let n = 512.min(total - off);
            dev.process(
                &[&input[off..off + n]],
                &mut [&mut out[off..off + n]],
                12.0,
            );
            off += n;
        }
        // Steady state: second half.
        let seg = &out[total / 2..];
        let peak = seg.iter().fold(0.0f32, |m, x| m.max(x.abs()));
        eprintln!("bungee +12st peak={peak:.4} latency={}", dev.latency());
        assert!(peak > 0.05, "pitched output present, peak={peak}");
        // Zero-crossing rate -> estimated frequency.
        let mut crossings = 0usize;
        for w in seg.windows(2) {
            if (w[0] < 0.0) != (w[1] < 0.0) {
                crossings += 1;
            }
        }
        let secs = seg.len() as f32 / sr as f32;
        let est = crossings as f32 / 2.0 / secs;
        eprintln!("bungee estimated freq={est:.1} Hz (expect ~880)");
        assert!((700.0..1100.0).contains(&est), "freq estimate {est}");
    }
}
