# SPDX-License-Identifier: GPL-3.0-or-later
"""Translate legacy (GStreamer) mixer presets to the Rust engine format.

Pure functions, no JACK/engine dependencies — unit-tested directly.

Legacy shapes (from CorePluginJackMixer):
  preset  = {channel_name: channel_dict}
  channel = {type, effects: [effect...], input: "port" | "",
             output: "port,port" | "", fader: dB, soundFuse, mute?,
             channels?: 1|2, label_image?}
  effect  = {id, type, params: {name: {value, ...}}, ...}

New preset (crates/audio-graph state.rs):
  {"channels": {name: {channels, input: "jack/<src>"|null,
                        outputs: ["jack/<dst>", ...],
                        effects: [{id, uri, inputs, params, destination?}],
                        fader_db}}}

Effects without a close equivalent are skipped and reported.
"""

from __future__ import annotations

import math
from typing import Any

EQ3P = "https://kaithem.invalid/audio-graph/eq3parametric"
EQ10 = "https://kaithem.invalid/audio-graph/eq10band"
COMP = "https://kaithem.invalid/audio-graph/compressor"
DELAY = "https://kaithem.invalid/audio-graph/delay"
AUTOPAN = "https://kaithem.invalid/audio-graph/autopan"
ROTARY = "https://kaithem.invalid/audio-graph/rotary"
DISTORTION = "https://kaithem.invalid/audio-graph/distortion"
ZITA = "https://kaithem.invalid/audio-graph/zita-reverb"
PITCH = "https://kaithem.invalid/audio-graph/pitch-bungee"

SKIPPED_TYPES = {
    "ringmod",
    "audiotestsrc",
    "swhmetronome",
    "webrtcdsp",
    "cabinet3",
    "ampvts",
    "multichorus",
    "noiseGate",
    "queue",
}


def _pv(params: dict, name: str, default: float) -> float:
    """Legacy param value by name (params are {name: {value: v}})."""
    entry = params.get(name)
    if isinstance(entry, dict):
        v = entry.get("value", default)
    elif entry is None:
        v = default
    else:
        v = entry
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _fx(
    fx_id: str,
    uri: str,
    params: dict[str, float] | None = None,
    destination: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": fx_id,
        "uri": uri,
        "inputs": [],
        "params": params or {"mix": 1.0},
    }
    if destination is not None:
        out["destination"] = destination
    return out


def translate_effect(
    fx: dict, channel_fader_db: float
) -> dict[str, Any] | None:
    """Translate one legacy effect. Returns new effect dict or None
    (skipped / handled by caller, e.g. fader)."""
    ftype = fx.get("type", "")
    fid = fx.get("id") or "e"
    params = fx.get("params") or {}

    if ftype == "fader":
        level = -999.0 if channel_fader_db <= -60 else float(channel_fader_db)
        return _fx(fid, "builtin:fader", {"level_db": level, "mix": 1.0})

    if ftype == "send":
        dest_entry = (params.get("*destination") or {}).get("value", "")
        return _fx(
            fid,
            "builtin:send",
            {"level_db": _pv(params, "*db_volume", -60.0)},
            destination=str(dest_entry) if dest_entry else None,
        )

    if ftype == "volume":
        # Legacy volume param is linear gain 0..2 (template default 1).
        lin = _pv(params, "volume", 1.0)
        db = 20 * math.log10(lin) if lin > 0 else -999.0
        return _fx(
            fid, "builtin:volume", {"level_db": round(db, 2), "mix": 1.0}
        )

    if ftype == "3beqp":
        bw = _pv(params, "1:bandwidth", 0)
        freq = _pv(params, "1:freq", 2000)
        q = (freq / bw) if bw and bw > 0 else 0.9
        q = min(max(q, 0.3), 10.0)
        return _fx(
            fid,
            EQ3P,
            {
                "low_freq": _pv(params, "0:freq", 200),
                "low_gain": _pv(params, "0:gain", 0),
                "mid_freq": freq,
                "mid_gain": _pv(params, "1:gain", 0),
                "mid_q": round(q, 3),
                "high_freq": _pv(params, "2:freq", 8000),
                "high_gain": _pv(params, "2:gain", 0),
                "mix": 1.0,
            },
        )

    if ftype == "3beq":
        # Non-parametric -> parametric with sensible defaults; the
        # legacy mid freq was user-settable (200..8000).
        return _fx(
            fid,
            EQ3P,
            {
                "low_freq": 100,
                "low_gain": _pv(params, "0:gain", 0),
                "mid_freq": _pv(params, "1:freq", 2000),
                "mid_gain": _pv(params, "1:gain", 0),
                "mid_q": 0.9,
                "high_freq": 8000,
                "high_gain": _pv(params, "2:gain", 0),
                "mix": 1.0,
            },
        )

    if ftype in ("tenband", "tenband12db"):
        band_keys = [
            "param-31-hz",
            "param-63-hz",
            "param-125-hz",
            "param-250-hz",
            "param-500-hz",
            "param-1-khz",
            "param-2-khz",
            "param-4-khz",
            "param-8-khz",
            "param-16-khz",
        ]
        p: dict[str, float] = {"mix": 1.0}
        for i, key in enumerate(band_keys, start=1):
            p[f"g{i}"] = _pv(params, key, 0.0)
        return _fx(fid, EQ10, p)

    if ftype == "sc1Compressor":
        return _fx(
            fid,
            COMP,
            {
                "threshold_db": _pv(params, "threshold-level", -12.0),
                "attack_ms": _pv(params, "attack-time", 100.0),
                "release_ms": _pv(params, "release-time", 200.0),
                "ratio": _pv(params, "ratio", 2.5),
                "knee_db": _pv(params, "knee-radius", 0.0) * 2.4,
                "makeup_db": _pv(params, "makeup-gain", 0.0),
                "mix": 1.0,
            },
        )

    if ftype == "echo":
        return _fx(
            fid,
            DELAY,
            {
                "time_ms": _pv(params, "delay", 250.0),
                "feedback": _pv(params, "feedback", 0.0),
                "mix": 1.0,
            },
        )

    if ftype == "pitchshift":
        return _fx(
            fid,
            PITCH,
            {
                "semitones": _pv(params, "semitone-shift", 0.0),
                "mix": 1.0,
            },
        )

    if ftype == "hqpitchshift":
        coef = _pv(params, "pitch-co-efficient", 1.0)
        semis = 12 * math.log2(coef) if coef > 0 else 0.0
        return _fx(fid, PITCH, {"semitones": round(semis, 3), "mix": 1.0})

    if ftype == "ladspa-tap-rotspeak-so-tap-rotspeak":
        return _fx(
            fid,
            ROTARY,
            {
                "speed_hz": _pv(params, "horn-frequency", 5.0),
                "mix": 1.0,
            },
        )

    if ftype == "ladspa-tap-autopan-so-tap-autopan":
        return _fx(
            fid,
            AUTOPAN,
            {
                "depth": _pv(params, "depth", 50.0) / 100.0,
                "rate_hz": _pv(params, "frequency", 2.0),
                "mix": 1.0,
            },
        )

    if ftype == "plateReverb":
        tail = _pv(params, "tail", 0.75)
        return _fx(
            fid,
            ZITA,
            {
                "predelay_ms": 20.0,
                "t60dc_s": round(0.5 + tail * 4.0, 2),
                "t60m_s": round(0.5 + tail * 3.0, 2),
                "mix": 1.0,
            },
        )

    if ftype == "gverb":
        return _fx(
            fid,
            ZITA,
            {
                "predelay_ms": 20.0,
                "t60dc_s": _pv(params, "reverb-time", 7.5),
                "t60m_s": _pv(params, "reverb-time", 7.5),
                "mix": 1.0,
            },
        )

    if ftype == "valvesaturation":
        return _fx(
            fid,
            DISTORTION,
            {
                "drive": round(_pv(params, "distortion-level", 0.0) * 50.0, 2),
                "mix": 1.0,
            },
        )

    return None


def translate_channel(name: str, ch: dict) -> tuple[dict[str, Any], list[str]]:
    """Returns (new_channel, skipped_effect_types)."""
    effects: list[dict[str, Any]] = []
    skipped: list[str] = []
    fader_db = float(ch.get("fader", -60))
    if ch.get("mute"):
        fader_db = -999.0

    saw_fader = False
    prev_addr = f"channel/{name}/input"
    for fx in ch.get("effects") or []:
        ftype = fx.get("type", "")
        if ftype == "fader":
            saw_fader = True
        new_fx = translate_effect(fx, fader_db)
        if new_fx is None:
            skipped.append(ftype or "?")
            continue
        if fx.get("sidechain"):
            # Legacy sidechain: parallel tap fed from the chain signal
            # before this effect; its output did not continue the main
            # chain. Route port 0 from prev and do not advance prev.
            new_fx["input_routes"] = {"0": [prev_addr]}
            new_fx["inputs"] = []
        elif new_fx["uri"] != "builtin:send":
            prev_addr = f"channel/{name}/effect/{new_fx['id']}"
        effects.append(new_fx)

    if not saw_fader:
        effects.append(
            {
                "id": "fader",
                "uri": "builtin:fader",
                "inputs": [],
                "params": {
                    "level_db": fader_db if fader_db > -60 else -999.0,
                    "mix": 1.0,
                },
            }
        )

    raw_input = (ch.get("input") or "").strip()
    raw_output = (ch.get("output") or "").strip()
    outputs = (
        [f"jack/{p.strip()}" for p in raw_output.split(",") if p.strip()]
        if raw_output
        else []
    )

    new_ch: dict[str, Any] = {
        "channels": int(ch.get("channels", 2)),
        "input": f"jack/{raw_input}" if raw_input else None,
        "outputs": outputs,
        "effects": effects,
        "fader_db": fader_db,
    }
    return new_ch, skipped


def translate_preset(
    old_channels: dict[str, dict],
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """Translate a whole legacy preset (channels dict).

    Returns (new_preset, report) where report maps channel name to
    skipped legacy effect types.
    """
    channels: dict[str, Any] = {}
    report: dict[str, list[str]] = {}
    for name, ch in (old_channels or {}).items():
        new_ch, skipped = translate_channel(name, ch or {})
        channels[name] = new_ch
        if skipped:
            report[name] = skipped
    return {"channels": channels}, report
