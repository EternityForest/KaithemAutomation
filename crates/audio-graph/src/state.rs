//! Preset/state model and LV2-esque addressing.
//!
//! Addresses (single canonical format for channels, effects, ports):
//!   channel/<name>/input                 JACK-fed channel input (virtual)
//!   channel/<name>/output                channel output (after fader)
//!   channel/<name>/effect/<id>           effect node output (wet, pre-mix)
//!   channel/<name>/effect/<id>/<port>    effect audio input port
//!   recorder/<name>/input                recorder combined input (sink)
//!   recorder/<name>/in<N>                recorder per-channel input (sink)
//!   jack/<client>:<port>                 external JACK endpoint
//!
//! Preset JSON:
//! {
//!   "channels": {
//!     "<name>": {
//!       "channels": 1 | 2,
//!       "input": "jack/System:capture_1" | null,
//!       "outputs": ["jack/System:playback_1", ...],
//!       "effects": [
//!         {"id": "e1", "uri": "builtin:volume", "inputs": ["<addr>", ...],
//!          "params": {"level_db": -6.0, "mix": 1.0}}
//!       ],
//!       "fader": -inf..+12 (dB)   // convenience, mirrored into fader effect
//!     }
//!   },
//!   "recorders": {
//!     "<name>": {
//!       "channels": 2, "individual_ports": false,
//!       "inputs": ["channel/<name>/output"],
//!       "format": "opus_mp4", "bitrate_kbps": 128, "vbr": true,
//!       "split_minutes": 0, "target_module": "<module>"
//!     }
//!   }
//! }

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const URI_VOLUME: &str = "builtin:volume";
pub const URI_PAN: &str = "builtin:pan";
pub const URI_SEND: &str = "builtin:send";
pub const URI_FADER: &str = "builtin:fader";
pub const URI_SPLIT_MULTICHANNEL: &str = "builtin:split-multichannel";
pub const URI_COMBINE_MULTICHANNEL: &str = "builtin:combine-multichannel";

/// File/container formats a recorder can write. The Python supervisor
/// owns the path scheme (module dir + recordings/<name>/YYYY/MM/) and
/// passes an absolute first-segment path; the engine derives segment
/// suffixes and writes metadata/timecode from CompilerConfig.
pub const RECORDER_FORMATS: [&str; 4] = ["opus_mp4", "ogg_opus", "mp3", "wav_bwf"];

fn default_stereo() -> u8 {
    2
}

fn default_recorder_format() -> String {
    "opus_mp4".to_string()
}

fn default_recorder_bitrate() -> u32 {
    128
}

fn default_true() -> bool {
    true
}

/// A named top-level recording sink, sibling to channels in the
/// preset. Contained in the engine graph but has no audio output; it
/// captures whatever addresses are routed into its input(s).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct RecorderState {
    #[serde(default = "default_stereo")]
    pub channels: u8,
    /// False: one combined multichannel graph input (fed by `inputs`,
    /// summed). True: one mono graph input per channel (fed per-port
    /// by `input_routes`, falling back to `inputs[i]`).
    #[serde(default)]
    pub individual_ports: bool,
    #[serde(default)]
    pub inputs: Vec<String>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub input_routes: BTreeMap<String, Vec<String>>,
    #[serde(default = "default_recorder_format")]
    pub format: String,
    #[serde(default = "default_recorder_bitrate")]
    pub bitrate_kbps: u32,
    #[serde(default = "default_true")]
    pub vbr: bool,
    /// Rotate to a new file after this many minutes (0 = never).
    #[serde(default)]
    pub split_minutes: u32,
    /// Kaithem module recordings are written into. Interpreted by the
    /// Python supervisor only (path resolution); empty = board module.
    #[serde(default)]
    pub target_module: String,
}

impl RecorderState {
    /// Graph input port widths in port order: `[channels]` combined,
    /// or `[1; channels]` for individual ports.
    pub fn port_widths(&self) -> Vec<u16> {
        let n = (self.channels.max(1)) as usize;
        if self.individual_ports {
            vec![1; n]
        } else {
            vec![self.channels as u16]
        }
    }

    pub fn total_channels(&self) -> usize {
        self.channels.max(1) as usize
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct EffectState {
    pub id: String,
    pub uri: String,
    /// Input addresses summed into the effect's audio input.
    /// Empty means "previous node in chain" (resolved at graph build).
    #[serde(default)]
    pub inputs: Vec<String>,
    #[serde(default)]
    pub params: BTreeMap<String, f64>,
    /// Send destination JACK port name (send effects only).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub destination: Option<String>,
    /// Per-graph-input-port source lists for multi-input effects
    /// (e.g. sidechain inputs). Keys are graph input port indexes
    /// (0 = first plugin input group). When present and non-empty,
    /// supersedes `inputs`.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub input_routes: BTreeMap<String, Vec<String>>,
    /// Graph output port index feeding the chain (multi-output
    /// effects, e.g. crossovers). Default 0. Other outputs remain
    /// addressable as `.../effect/<id>/out<N>`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub output: Option<usize>,
    /// MIDI/event input source addresses summed into the effect's
    /// first MIDI input port. Empty = previous MIDI source in the
    /// channel's MIDI chain.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub midi_inputs: Vec<String>,
    /// Per-MIDI-input-port source lists (multi-input plugins).
    /// Keys are MIDI input port indexes. Supersedes `midi_inputs`
    /// for the ports it names.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub midi_routes: BTreeMap<String, Vec<String>>,
    /// MIDI/event output port index that feeds the downstream
    /// MIDI chain. Default 0.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub midi_output: Option<usize>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ChannelState {
    #[serde(default = "default_stereo")]
    pub channels: u8,
    #[serde(default)]
    pub input: Option<String>,
    #[serde(default)]
    pub outputs: Vec<String>,
    /// External JACK MIDI source (`jack/<client>:<port>`) or a
    /// graph address (`channel/<other>/midi-output`) feeding this
    /// channel's MIDI chain head.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub midi_input: Option<String>,
    /// External JACK MIDI destination receiving the channel's
    /// final MIDI chain (`jack/<client>:<port>`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub midi_output: Option<String>,
    #[serde(default)]
    pub effects: Vec<EffectState>,
    /// Fader level in dB (-inf represented as -999.0).
    #[serde(default)]
    pub fader_db: f64,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct Preset {
    #[serde(default)]
    pub channels: BTreeMap<String, ChannelState>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub recorders: BTreeMap<String, RecorderState>,
}

impl Preset {
    pub fn get_channel(&self, name: &str) -> Option<&ChannelState> {
        self.channels.get(name)
    }
    pub fn get_channel_mut(&mut self, name: &str) -> Option<&mut ChannelState> {
        self.channels.get_mut(name)
    }
    pub fn get_recorder(&self, name: &str) -> Option<&RecorderState> {
        self.recorders.get(name)
    }
    pub fn find_effect<'a>(&'a self, channel: &str, effect_id: &str) -> Option<&'a EffectState> {
        self.channels
            .get(channel)?
            .effects
            .iter()
            .find(|e| e.id == effect_id)
    }
}

/// Parsed address. Unknown/unparseable addresses return None.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Address {
    ChannelInput { channel: String },
    ChannelOutput { channel: String },
    /// Channel MIDI chain head source (`channel/<n>/midi`).
    ChannelMidiInput { channel: String },
    /// Channel MIDI chain tail (`channel/<n>/midi-output`).
    ChannelMidiOutput { channel: String },
    /// Effect node output port (whole effect wet output).
    EffectOutput { channel: String, effect: String },
    /// Effect audio input port by symbol/index-string ("in", "0", "1"...).
    EffectInput { channel: String, effect: String, port: String },
    /// Specific graph output port of a multi-output effect: `out<N>`.
    EffectOutputPort { channel: String, effect: String, port: usize },
    /// Effect MIDI output (whole / selected): `.../effect/<id>/midi`.
    EffectMidiOutput { channel: String, effect: String },
    /// Specific MIDI output port: `.../effect/<id>/midi<N>`.
    EffectMidiOutputPort { channel: String, effect: String, port: usize },
    /// Effect MIDI input port: `.../effect/<id>/midi-in<N>`.
    EffectMidiInput { channel: String, effect: String, port: usize },
    Jack { port: String },
    /// External JACK MIDI endpoint: `jack-midi/<client>:<port>`.
    JackMidi { port: String },
    /// Recorder combined input: `recorder/<name>/input`.
    RecorderInput { recorder: String },
    /// Recorder per-channel input: `recorder/<name>/in<N>`.
    RecorderPortInput { recorder: String, port: usize },
}

pub fn parse_address(addr: &str) -> Option<Address> {
    if let Some(rest) = addr.strip_prefix("jack-midi/") {
        return Some(Address::JackMidi { port: rest.to_string() });
    }
    if let Some(rest) = addr.strip_prefix("jack/") {
        return Some(Address::Jack { port: rest.to_string() });
    }
    let parts: Vec<&str> = addr.split('/').collect();
    match parts.as_slice() {
        ["recorder", name, "input"] => Some(Address::RecorderInput { recorder: name.to_string() }),
        ["recorder", name, port] => {
            let n = port.strip_prefix("in")?.parse::<usize>().ok()?;
            Some(Address::RecorderPortInput { recorder: name.to_string(), port: n })
        }
        ["channel", name, "input"] => Some(Address::ChannelInput { channel: name.to_string() }),
        ["channel", name, "output"] => Some(Address::ChannelOutput { channel: name.to_string() }),
        ["channel", name, "midi"] => Some(Address::ChannelMidiInput { channel: name.to_string() }),
        ["channel", name, "midi-output"] => {
            Some(Address::ChannelMidiOutput { channel: name.to_string() })
        }
        ["channel", name, "effect", id] => Some(Address::EffectOutput {
            channel: name.to_string(),
            effect: id.to_string(),
        }),
        ["channel", name, "effect", id, port] => {
            if let Some(rest) = port.strip_prefix("midi-in") {
                if let Ok(n) = rest.parse::<usize>() {
                    return Some(Address::EffectMidiInput {
                        channel: name.to_string(),
                        effect: id.to_string(),
                        port: n,
                    });
                }
            }
            if *port == "midi" {
                return Some(Address::EffectMidiOutput {
                    channel: name.to_string(),
                    effect: id.to_string(),
                });
            }
            if let Some(rest) = port.strip_prefix("midi") {
                if let Ok(n) = rest.parse::<usize>() {
                    return Some(Address::EffectMidiOutputPort {
                        channel: name.to_string(),
                        effect: id.to_string(),
                        port: n,
                    });
                }
            }
            if let Some(rest) = port.strip_prefix("out") {
                if let Ok(n) = rest.parse::<usize>() {
                    return Some(Address::EffectOutputPort {
                        channel: name.to_string(),
                        effect: id.to_string(),
                        port: n,
                    });
                }
            }
            Some(Address::EffectInput {
                channel: name.to_string(),
                effect: id.to_string(),
                port: port.to_string(),
            })
        }
        _ => None,
    }
}

/// Format helpers so callers never hand-assemble address strings.
pub fn channel_input(channel: &str) -> String {
    format!("channel/{channel}/input")
}
pub fn channel_output(channel: &str) -> String {
    format!("channel/{channel}/output")
}
pub fn channel_midi_input(channel: &str) -> String {
    format!("channel/{channel}/midi")
}
pub fn channel_midi_output(channel: &str) -> String {
    format!("channel/{channel}/midi-output")
}
pub fn effect_output(channel: &str, effect: &str) -> String {
    format!("channel/{channel}/effect/{effect}")
}
pub fn effect_midi_output(channel: &str, effect: &str) -> String {
    format!("channel/{channel}/effect/{effect}/midi")
}
pub fn recorder_input(recorder: &str) -> String {
    format!("recorder/{recorder}/input")
}
pub fn recorder_port_input(recorder: &str, port: usize) -> String {
    format!("recorder/{recorder}/in{port}")
}

/// Native builtin URIs available without LV2/Faust (Phase 2). Faust and
/// LV2 URIs are added in Phases 3-4.
pub fn is_native_uri(uri: &str) -> bool {
    matches!(
        uri,
        URI_VOLUME | URI_PAN | URI_SEND | URI_FADER | URI_SPLIT_MULTICHANNEL | URI_COMBINE_MULTICHANNEL
    )
}

/// Default parameter values for native builtins. Every effect also gets
/// a framework-level `mix` parameter (0=dry, 1=wet, default 1).
pub fn native_param_defaults(uri: &str) -> BTreeMap<String, f64> {
    let mut m = BTreeMap::new();
    m.insert("mix".to_string(), 1.0);
    match uri {
        URI_VOLUME | URI_FADER | URI_SEND => {
            m.insert("level_db".to_string(), 0.0);
        }
        URI_PAN => {
            m.insert("balance".to_string(), 0.0);
        }
        _ => {}
    }
    m
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_addresses() {
        assert_eq!(
            parse_address("channel/vox/input"),
            Some(Address::ChannelInput { channel: "vox".into() })
        );
        assert_eq!(
            parse_address("channel/vox/effect/e3/out_1"),
            Some(Address::EffectInput {
                channel: "vox".into(),
                effect: "e3".into(),
                port: "out_1".into()
            })
        );
        assert_eq!(
            parse_address("jack/System:capture_1"),
            Some(Address::Jack { port: "System:capture_1".into() })
        );
        assert_eq!(parse_address("channel/vox"), None);
        assert_eq!(parse_address("bogus/x"), None);
        assert_eq!(
            parse_address("recorder/main/input"),
            Some(Address::RecorderInput { recorder: "main".into() })
        );
        assert_eq!(
            parse_address("recorder/main/in3"),
            Some(Address::RecorderPortInput { recorder: "main".into(), port: 3 })
        );
        assert_eq!(parse_address("recorder/main/nope"), None);
    }

    #[test]
    fn preset_roundtrip() {
        let json = r#"{"channels":{"vox":{"channels":2,"input":"jack/System:capture_1","outputs":[],"effects":[{"id":"e1","uri":"builtin:volume","inputs":[],"params":{"level_db":-6.0}}],"fader_db":0.0}}}"#;
        let preset: Preset = serde_json::from_str(json).unwrap();
        let ch = preset.get_channel("vox").unwrap();
        assert_eq!(ch.channels, 2);
        assert_eq!(ch.effects[0].uri, URI_VOLUME);
        assert_eq!(preset.find_effect("vox", "e1").unwrap().params["level_db"], -6.0);
        assert!(preset.recorders.is_empty());
    }

    #[test]
    fn recorder_preset_roundtrip() {
        let json = r#"{"channels":{},"recorders":{
            "main":{"channels":4,"individual_ports":true,
                "input_routes":{"0":["channel/vox/effect/s1/out1"]},
                "format":"ogg_opus","bitrate_kbps":192,"vbr":false,
                "split_minutes":60,"target_module":"mod1"},
            "bare":{}}}"#;
        let preset: Preset = serde_json::from_str(json).unwrap();
        let rec = preset.get_recorder("main").unwrap();
        assert_eq!(rec.channels, 4);
        assert!(rec.individual_ports);
        assert_eq!(rec.port_widths(), vec![1, 1, 1, 1]);
        assert_eq!(rec.format, "ogg_opus");
        assert_eq!(rec.bitrate_kbps, 192);
        assert!(!rec.vbr);
        assert_eq!(rec.split_minutes, 60);
        assert_eq!(rec.target_module, "mod1");
        let bare = preset.get_recorder("bare").unwrap();
        assert_eq!(bare.channels, 2);
        assert_eq!(bare.format, "opus_mp4");
        assert_eq!(bare.bitrate_kbps, 128);
        assert!(bare.vbr);
        assert_eq!(bare.port_widths(), vec![2]);
    }
}
