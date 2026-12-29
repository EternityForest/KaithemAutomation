# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for legacy mixer preset translation (pure, no JACK)."""

from kaithem.src.plugins.CorePluginJackMixer.legacy_translate import (
    translate_channel,
    translate_preset,
)


def _fx(fid, ftype, **params):
    return {
        "id": fid,
        "type": ftype,
        "params": {k: {"value": v} for k, v in params.items()},
    }


def test_basic_channel():
    ch = {
        "type": "audio",
        "channels": 2,
        "input": "System:capture_1",
        "output": "System:playback_1,System:playback_2",
        "fader": -6.0,
        "effects": [_fx("f1", "fader")],
    }
    new, skipped = translate_channel("vox", ch)
    assert skipped == []
    assert new["channels"] == 2
    assert new["input"] == "jack/System:capture_1"
    assert new["outputs"] == [
        "jack/System:playback_1",
        "jack/System:playback_2",
    ]
    fader = new["effects"][0]
    assert fader["uri"] == "builtin:fader"
    assert fader["params"]["level_db"] == -6.0


def test_mute_sets_fader_silence():
    ch = {"mute": True, "fader": -3.0, "effects": [_fx("f1", "fader")]}
    new, _ = translate_channel("vox", ch)
    assert new["fader_db"] == -999.0
    assert new["effects"][0]["params"]["level_db"] == -999.0


def test_missing_fader_effect_added():
    ch = {"effects": [_fx("e1", "volume", volume=0.5)]}
    new, _ = translate_channel("vox", ch)
    uris = [e["uri"] for e in new["effects"]]
    assert "builtin:volume" in uris
    assert "builtin:fader" in uris
    vol = next(e for e in new["effects"] if e["uri"] == "builtin:volume")
    assert abs(vol["params"]["level_db"] - (-6.02)) < 0.1


def test_send():
    ch = {
        "effects": [
            _fx(
                "s1",
                "send",
                **{"*db_volume": -12.0, "*destination": "System:playback_3"},
            ),
            _fx("f1", "fader"),
        ]
    }
    new, _ = translate_channel("vox", ch)
    send = next(e for e in new["effects"] if e["uri"] == "builtin:send")
    assert send["destination"] == "System:playback_3"
    assert send["params"]["level_db"] == -12.0


def test_eq3p_mapping():
    ch = {
        "effects": [
            _fx(
                "e1",
                "3beqp",
                **{
                    "0:gain": 3,
                    "0:freq": 100,
                    "1:gain": -2,
                    "1:freq": 1000,
                    "1:bandwidth": 500,
                    "2:gain": 4,
                    "2:freq": 9000,
                },
            ),
            _fx("f1", "fader"),
        ]
    }
    new, _ = translate_channel("vox", ch)
    eq = new["effects"][0]
    assert eq["uri"].endswith("eq3parametric")
    assert eq["params"]["low_gain"] == 3
    assert eq["params"]["mid_freq"] == 1000
    assert eq["params"]["mid_q"] == 2.0


def test_tenband():
    params = {
        f"param-{i}-hz": float(i) for i in ["31", "63", "125", "250", "500"]
    }
    params.update(
        {
            "param-1-khz": 1.0,
            "param-2-khz": 2.0,
            "param-4-khz": 3.0,
            "param-8-khz": 4.0,
            "param-16-khz": 5.0,
        }
    )
    ch = {"effects": [_fx("e1", "tenband12db", **params), _fx("f1", "fader")]}
    new, _ = translate_channel("vox", ch)
    eq = new["effects"][0]
    assert eq["uri"].endswith("eq10band")
    assert eq["params"]["g1"] == 31.0
    assert eq["params"]["g10"] == 5.0


def test_pitch_variants():
    ch = {
        "effects": [
            _fx("e1", "pitchshift", **{"semitone-shift": -3}),
            _fx("e2", "hqpitchshift", **{"pitch-co-efficient": 2.0}),
            _fx("f1", "fader"),
        ]
    }
    new, _ = translate_channel("vox", ch)
    p1 = new["effects"][0]
    p2 = new["effects"][1]
    assert p1["params"]["semitones"] == -3
    assert p2["params"]["semitones"] == 12.0


def test_skipped_effects_reported():
    ch = {
        "effects": [
            _fx("e1", "ringmod", frequency=440),
            _fx("e2", "noiseGate", open=-40),
            _fx("f1", "fader"),
        ]
    }
    new, skipped = translate_channel("vox", ch)
    assert skipped == ["ringmod", "noiseGate"]
    assert len(new["effects"]) == 1  # only fader remains


def test_full_preset():
    preset = {
        "vox": {
            "input": "",
            "output": "",
            "fader": -60,
            "effects": [_fx("f1", "fader")],
        },
        "keys": {
            "channels": 1,
            "input": "in_1",
            "fader": 0.0,
            "effects": [
                _fx("e1", "echo", delay=300, feedback=0.4),
                _fx("f2", "fader"),
            ],
        },
    }
    new, report = translate_preset(preset)
    assert set(new["channels"]) == {"vox", "keys"}
    assert report == {}
    keys = new["channels"]["keys"]
    assert keys["channels"] == 1
    delay = keys["effects"][0]
    assert delay["uri"].endswith("/delay")
    assert delay["params"]["time_ms"] == 300


def test_sidechain_tap_routing():
    fx_comp = _fx("e1", "sc1Compressor", **{"threshold-level": -20})
    fx_gate = _fx("e2", "3beqp", **{"0:gain": 3})
    fx_gate["sidechain"] = True
    ch = {"effects": [fx_comp, fx_gate, _fx("f1", "fader")]}
    new, skipped = translate_channel("vox", ch)
    assert skipped == []
    gate = next(e for e in new["effects"] if e["id"] == "e2")
    assert gate["input_routes"] == {"0": ["channel/vox/effect/e1"]}
    assert gate["inputs"] == []
