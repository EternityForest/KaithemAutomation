// SPDX-License-Identifier: GPL-3.0-or-later
//! Flicker generator.
//!
//! A Rust port of the Python flicker blend mode
//! (`kaithem/src/chandler/blendmodes.py`), adapted to the generator
//! protocol:
//!
//! * Input values are constants: they are passed through unchanged
//!   as the output values.
//! * The flicker simulation drives the output *alpha* instead of
//!   scaling values below this layer. The blend mode's per-channel
//!   `values[k] / 255.0` depth term is replaced by the global
//!   `amount` parameter, so everything flickers equally regardless
//!   of its value.
//! * Channels are grouped by `fixture_id` from their channel
//!   metadata (consecutive channels with equal fixture IDs flicker
//!   together). There is no channel-count "group" parameter.
//! * Missing inputs (the auto sentinel) are always transparent:
//!   output value 0 with alpha 0, and they do not advance the
//!   simulation. That makes this generator composable/stackable
//!   over whatever is below it.
//!
//! Output layout: N values followed by N alphas (see
//! `generator_plugins.Loader.process` on the host).
use extism_pdk::*;
use picojson::{Event, PullParser, SliceParser};

use wasm_kegs_sdk::KegsPayload;

const MAX_CHANNELS: usize = 65536;
const MISSING_INPUT: f32 = -1000_001.0;
/// Upper bound on frame time in 60ths of a second, so a long pause
/// does not produce one huge simulation step.
const MAX_T60: f32 = 10.0;

#[derive(Copy, Clone, PartialEq)]
struct ChannelMetadata {
    typecode: i64,
    fixture_id: i64,
}

static mut METADATA: [ChannelMetadata; MAX_CHANNELS] = [ChannelMetadata {
    typecode: -1,
    fixture_id: -1,
}; MAX_CHANNELS];

static mut INPUT_DATA: [f32; MAX_CHANNELS] = [0.0; MAX_CHANNELS];

/// Per-channel flicker heights (the raw simulation state).
static mut HEIGHTS: [f32; MAX_CHANNELS] = [1.0; MAX_CHANNELS];
/// Low-pass filtered heights; these become the output alphas.
static mut HEIGHTS_LP: [f32; MAX_CHANNELS] = [1.0; MAX_CHANNELS];

/// Triangular random values, mode 0.35, like the blend mode's table.
static mut TRI_TABLE: [f32; 256] = [0.0; 256];
static mut TRI_INITIALIZED: bool = false;

// Parameters (set via set_config; defaults mirror keg.toml).
static mut AMOUNT: f32 = 1.0;
static mut GUSTINESS: f32 = 0.17;
static mut LOWPASS: f32 = 0.19;
static mut TOPPLE_CHANCE: f32 = 0.07;
static mut AGILITY: f32 = 0.02;

// Simulation state.
static mut WIND: f32 = 1.0;
static mut RISERATE: f32 = 0.04;
/// Last process() timestamp in microseconds; i64::MIN = no frame yet.
static mut LAST_TIME_US: i64 = i64::MIN;

static mut PRNG_STATE: u64 = 0x853c_49e6_748f_ea9b;
static mut RESET_COUNTER: u64 = 0;

unsafe fn next_u64() -> u64 {
    // xorshift64*
    let mut x = PRNG_STATE;
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    PRNG_STATE = x;
    x.wrapping_mul(0x2545_F491_4F6C_DD1D)
}

unsafe fn next_f32() -> f32 {
    // Uniform in [0, 1) with 24 bits of precision.
    (next_u64() >> 40) as f32 / (1u32 << 24) as f32
}

unsafe fn normal_f32(mean: f32, sigma: f32) -> f32 {
    // Box-Muller; no spare-value caching, frames are cheap enough.
    let u1 = next_f32().max(f32::MIN_POSITIVE);
    let u2 = next_f32();
    let z = (-2.0 * u1.ln()).sqrt() * (2.0 * std::f32::consts::PI * u2).cos();
    mean + sigma * z
}

unsafe fn seed_rng() {
    RESET_COUNTER = RESET_COUNTER.wrapping_add(1);
    // Distinct seed per reset so successive resets do not replay
    // the same flicker sequence, but deterministic per instance.
    let mut seed = 0x853c_49e6_748f_ea9b
        ^ RESET_COUNTER.wrapping_mul(0x9E37_79B9_7F4A_7C15);
    if seed == 0 {
        seed = 0x2545_F491_4F6C_DD1D;
    }
    PRNG_STATE = seed;

    // Inverse CDF of triangular(0, 1, mode=0.35), matching
    // random.triangular(0, 1, 0.35) in the blend mode.
    let mode = 0.35f32;
    for i in 0..256 {
        let u = (i as f32 + 0.5) / 256.0;
        TRI_TABLE[i] = if u < mode {
            (mode * u).sqrt()
        } else {
            1.0 - ((1.0 - mode) * (1.0 - u)).sqrt()
        };
    }
    TRI_INITIALIZED = true;
}

#[plugin_fn]
pub unsafe fn set_channel_metadata(input: Vec<u8>) -> FnResult<()> {
    let mut keg_payload: KegsPayload = KegsPayload::from_bytes(input);

    let mut channel = keg_payload.read_i64();

    while keg_payload.available() >= 24 {
        let fixture_id = keg_payload.read_i64();
        let typecode = keg_payload.read_i64();

        let _ext_json = keg_payload.read_bytes();

        if channel >= 0 && (channel as usize) < MAX_CHANNELS {
            METADATA[channel as usize] = ChannelMetadata {
                typecode,
                fixture_id,
            };
        }

        channel += 1;
    }

    Ok(())
}

#[plugin_fn]
pub unsafe fn set_input_values(input: Vec<u8>) -> FnResult<()> {
    let mut keg_payload: KegsPayload = KegsPayload::from_bytes(input);
    let mut channel = keg_payload.read_i64();

    while keg_payload.available() >= 4 {
        let value = keg_payload.read_f32();

        if channel >= 0 && (channel as usize) < MAX_CHANNELS {
            INPUT_DATA[channel as usize] = value;
        }

        channel += 1;
    }

    Ok(())
}

#[plugin_fn]
pub unsafe fn set_config(json: Vec<u8>) -> FnResult<()> {
    // Start from the keg.toml defaults, then apply whatever the
    // host sent. The host guarantees declared number parameters
    // arrive as finite numbers; anything else is ignored here.
    AMOUNT = 1.0;
    GUSTINESS = 0.17;
    LOWPASS = 0.19;
    TOPPLE_CHANCE = 0.07;
    AGILITY = 0.02;

    let Ok(text) = std::str::from_utf8(&json) else {
        return Ok(());
    };

    let mut scratch: [u8; 256] = [0; 256];
    let mut parser = SliceParser::with_buffer(text, &mut scratch);

    let mut key: Option<String> = None;

    loop {
        let event = match parser.next() {
            Some(Ok(event)) => event,
            _ => break,
        };

        match event {
            Event::Key(value) => {
                key = Some(value.to_string());
            }
            Event::Number(number) => {
                let Some(value) = number.parse::<f32>().ok().filter(|v| {
                    v.is_finite()
                }) else {
                    continue;
                };

                match key.as_deref() {
                    Some("amount") => AMOUNT = value,
                    Some("gustiness") => GUSTINESS = value,
                    Some("lowpass") => LOWPASS = value,
                    Some("topple_chance") => TOPPLE_CHANCE = value,
                    Some("agility") => AGILITY = value,
                    _ => {}
                }
            }
            Event::EndDocument => break,
            _ => {}
        }
    }

    Ok(())
}

#[plugin_fn]
pub unsafe fn reset_state() -> FnResult<()> {
    WIND = 1.0;
    RISERATE = 0.04;
    LAST_TIME_US = i64::MIN;
    HEIGHTS = [1.0; MAX_CHANNELS];
    HEIGHTS_LP = [1.0; MAX_CHANNELS];
    seed_rng();
    Ok(())
}

#[plugin_fn]
pub unsafe fn process(input: Vec<u8>) -> FnResult<Vec<u8>> {
    let mut keg_payload: KegsPayload = KegsPayload::from_bytes(input);
    let start = keg_payload.read_i64();
    let len = keg_payload.read_i64();
    let time_us = keg_payload.read_i64();

    if !TRI_INITIALIZED {
        seed_rng();
    }

    // Frame time in 60ths of a second, as in the blend mode.
    let t60 = if LAST_TIME_US == i64::MIN {
        1.0
    } else {
        ((time_us - LAST_TIME_US) as f32 * 60.0 / 1_000_000.0)
            .clamp(0.0, MAX_T60)
    };
    LAST_TIME_US = time_us;

    // Global wind/gust simulation, once per frame.
    let wind_lp = (t60 * 0.05).clamp(0.0, 1.0);
    WIND = wind_lp + WIND * (1.0 - wind_lp);

    if next_f32() < GUSTINESS * t60 {
        WIND = normal_f32(1.3, 1.0).max(1.2);
    }

    if next_f32() < 0.08 {
        RISERATE = normal_f32(AGILITY, AGILITY / 4.0);
    }

    let lowpass_f = (LOWPASS * t60).clamp(0.0, 1.0);

    let start = start.max(0);
    let end = (start + len.max(0)).min(MAX_CHANNELS as i64);

    let mut out: KegsPayload =
        KegsPayload::preallocated(len.max(0) as usize * 8);
    let mut alphas: Vec<f32> = Vec::with_capacity(len.max(0) as usize);

    // One topple randomizer per fixture, rolled when the fixture
    // changes. Missing channels do not disturb the current fixture.
    let mut current_fixture: i64 = i64::MIN;
    let mut topple_randomizer: f32 = 0.0;
    let mut nv: f32 = 0.0;
    let mut rise: f32 = 0.0;

    let mut ptr = start;
    while ptr < end {
        let idx = ptr as usize;
        let fixture_id = METADATA[idx].fixture_id;
        let value = INPUT_DATA[idx];

        if value == MISSING_INPUT || fixture_id == -1 {
            // Always transparent, never advances the simulation.
            out.write_f32(0.0);
            alphas.push(0.0);
            ptr += 1;
            continue;
        }

        if fixture_id != current_fixture {
            current_fixture = fixture_id;
            topple_randomizer = next_f32();
            nv = TRI_TABLE[(next_u64() % 256) as usize];
            rise = next_f32() * RISERATE * t60;
        }

        if topple_randomizer < TOPPLE_CHANCE * WIND * t60 {
            let target = 1.0 - nv * AMOUNT;
            HEIGHTS[idx] = target.min(HEIGHTS[idx] + 0.1);
        } else if HEIGHTS[idx] < 1.0 {
            // `rise` already includes one factor of t60, exactly as
            // in the blend mode; identical behaviour at 60 fps.
            HEIGHTS[idx] += rise * t60;
        } else {
            HEIGHTS[idx] = 1.0;
        }

        HEIGHTS_LP[idx] =
            HEIGHTS_LP[idx] * (1.0 - lowpass_f) + HEIGHTS[idx] * lowpass_f;

        out.write_f32(value);
        alphas.push(HEIGHTS_LP[idx].clamp(0.0, 1.0));

        ptr += 1;
    }

    for alpha in alphas {
        out.write_f32(alpha);
    }

    Ok(out.into_bytes())
}
