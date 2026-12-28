//! Preset/state model and LV2-esque addressing.
//!
//! Addresses (single canonical format for channels, effects, ports):
//!   channel/<name>/input                 JACK-fed channel input (virtual)
//!   channel/<name>/output                channel output (after fader)
//!   channel/<name>/effect/<id>           effect node output (wet, pre-mix)
//!   channel/<name>/effect/<id>/<port>    effect audio input port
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
//!   }
//! }

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const URI_VOLUME: &str = "builtin:volume";
pub const URI_PAN: &str = "builtin:pan";
pub const URI_SEND: &str = "builtin:send";
pub const URI_FADER: &str = "builtin:fader";
pub const URI_RECORDER: &str = "builtin:recorder";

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
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ChannelState {
    #[serde(default = "default_stereo")]
    pub channels: u8,
    #[serde(default)]
    pub input: Option<String>,
    #[serde(default)]
    pub outputs: Vec<String>,
    #[serde(default)]
    pub effects: Vec<EffectState>,
    /// Fader level in dB (-inf represented as -999.0).
    #[serde(default)]
    pub fader_db: f64,
}

fn default_stereo() -> u8 {
    2
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct Preset {
    #[serde(default)]
    pub channels: BTreeMap<String, ChannelState>,
}

impl Preset {
    pub fn get_channel(&self, name: &str) -> Option<&ChannelState> {
        self.channels.get(name)
    }
    pub fn get_channel_mut(&mut self, name: &str) -> Option<&mut ChannelState> {
        self.channels.get_mut(name)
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
    /// Effect node output port (whole effect wet output).
    EffectOutput { channel: String, effect: String },
    /// Effect audio input port by symbol/index-string ("in", "0", "1"...).
    EffectInput { channel: String, effect: String, port: String },
    Jack { port: String },
}

pub fn parse_address(addr: &str) -> Option<Address> {
    if let Some(rest) = addr.strip_prefix("jack/") {
        return Some(Address::Jack { port: rest.to_string() });
    }
    let parts: Vec<&str> = addr.split('/').collect();
    match parts.as_slice() {
        ["channel", name, "input"] => Some(Address::ChannelInput { channel: name.to_string() }),
        ["channel", name, "output"] => Some(Address::ChannelOutput { channel: name.to_string() }),
        ["channel", name, "effect", id] => Some(Address::EffectOutput {
            channel: name.to_string(),
            effect: id.to_string(),
        }),
        ["channel", name, "effect", id, port] => Some(Address::EffectInput {
            channel: name.to_string(),
            effect: id.to_string(),
            port: port.to_string(),
        }),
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
pub fn effect_output(channel: &str, effect: &str) -> String {
    format!("channel/{channel}/effect/{effect}")
}

/// Native builtin URIs available without LV2/Faust (Phase 2). Faust and
/// LV2 URIs are added in Phases 3-4.
pub fn is_native_uri(uri: &str) -> bool {
    matches!(uri, URI_VOLUME | URI_PAN | URI_SEND | URI_FADER | URI_RECORDER)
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
    }

    #[test]
    fn preset_roundtrip() {
        let json = r#"{"channels":{"vox":{"channels":2,"input":"jack/System:capture_1","outputs":[],"effects":[{"id":"e1","uri":"builtin:volume","inputs":[],"params":{"level_db":-6.0}}],"fader_db":0.0}}}"#;
        let preset: Preset = serde_json::from_str(json).unwrap();
        let ch = preset.get_channel("vox").unwrap();
        assert_eq!(ch.channels, 2);
        assert_eq!(ch.effects[0].uri, URI_VOLUME);
        assert_eq!(preset.find_effect("vox", "e1").unwrap().params["level_db"], -6.0);
    }
}
