# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for the voice agent resource config and supervisor helpers."""

import json
import sys
import time

import pytest

from kaithem.src.plugins import CorePluginVoiceAgent as voice_agent
from kaithem.src.plugins.CorePluginVoiceAgent import (
    DEFAULT_MOONSHINE_MODEL,
    KEYTERM_BOOST,
    MOONSHINE_MODELS,
    MoonshineSTT,
    VoiceConfig,
    _coerce_moonshine_model,
    _data_from_kwargs,
    _handle_engine_event,
    _moonshine_engine_cmd,
    _stt_restart_needed,
)


def test_create_defaults_title_to_resource_name():
    data = _data_from_kwargs(
        {},
        {
            "name": "agent1",
            "title": "",
            "jack_input": "mic:input_1",
            "moonshine_model": "tiny-streaming",
            "keywords": "[]",
        },
    )

    assert data["title"] == "agent1"
    assert data["jack_input"] == "mic:input_1"
    assert data["moonshine_model"] == "tiny-streaming"
    assert data["wake_timeout"] == 3.0
    assert data["output_tokens"] == 240
    assert data["keywords"] == []


def test_submitted_empty_values_clear_existing_fields():
    existing = {
        "title": "Old Title",
        "jack_input": "Old Port",
        "moonshine_model": "tiny-streaming",
        "wake_phrase": "old wake",
        "wake_timeout": 7.5,
        "agent_id": "old:agent",
        "output_tokens": 123,
        "tts_model": "old-model",
        "tts_device": "Old Output",
        "keywords": [{"keyword": "old", "shortcut": "old:shortcut"}],
    }

    data = _data_from_kwargs(
        existing,
        {
            "title": "",
            "jack_input": "",
            "moonshine_model": "medium-streaming",
            "wake_phrase": "",
            "wake_timeout": "2.5",
            "agent_id": "",
            "output_tokens": "42",
            "tts_model": "",
            "tts_device": "",
            "keywords": "[]",
        },
    )

    assert data == {
        "title": "",
        "jack_input": "",
        "moonshine_model": "medium-streaming",
        "wake_phrase": "",
        "wake_timeout": 2.5,
        "agent_id": "",
        "output_tokens": 42,
        "tts_model": "",
        "tts_device": "",
        "keywords": [],
    }


def test_fields_missing_from_the_form_keep_existing_values():
    existing = {
        "title": "Keep",
        "jack_input": "some:port",
        "moonshine_model": "tiny-streaming",
        "wake_phrase": "wake",
        "wake_timeout": 5.0,
        "agent_id": "a:b",
        "output_tokens": 100,
        "tts_model": "model",
        "tts_device": "output",
        "keywords": [{"keyword": "k", "shortcut": "s"}],
    }

    data = _data_from_kwargs(existing, {"title": "Changed"})

    assert data["title"] == "Changed"
    assert data["jack_input"] == "some:port"
    assert data["moonshine_model"] == "tiny-streaming"
    assert data["wake_phrase"] == "wake"
    assert data["wake_timeout"] == 5.0
    assert data["output_tokens"] == 100
    assert data["keywords"] == [{"keyword": "k", "shortcut": "s"}]


def test_coerce_moonshine_model_defaults_and_validates():
    assert _coerce_moonshine_model(None) == DEFAULT_MOONSHINE_MODEL
    assert _coerce_moonshine_model("") == DEFAULT_MOONSHINE_MODEL
    assert _coerce_moonshine_model("  ") == DEFAULT_MOONSHINE_MODEL
    for slug in MOONSHINE_MODELS:
        assert _coerce_moonshine_model(slug) == slug
    with pytest.raises(ValueError, match="Unknown Moonshine model"):
        _coerce_moonshine_model("base-streaming")


def test_voice_config_from_raw_and_recognition_keywords():
    config = VoiceConfig.from_raw(
        {
            "jack_input": "  mic:in  ",
            "moonshine_model": "tiny-streaming",
            "wake_phrase": " hey ",
            "keywords": [
                {"keyword": " lights on ", "shortcut": "s"},
                {"keyword": "", "shortcut": "ignored"},
            ],
        }
    )

    assert config.jack_input == "mic:in"
    assert config.moonshine_model == "tiny-streaming"
    assert config.wake_phrase == "hey"
    assert config.recognition_keywords() == ["hey", "lights on"]


def test_stt_restart_needed_only_for_model_change():
    old = VoiceConfig.from_raw({"moonshine_model": "small-streaming"})
    assert not _stt_restart_needed(old, VoiceConfig.from_raw({}))

    jack_only = VoiceConfig.from_raw(
        {"moonshine_model": "small-streaming", "jack_input": "mic:in"}
    )
    assert not _stt_restart_needed(old, jack_only)

    keywords_only = VoiceConfig.from_raw(
        {
            "moonshine_model": "small-streaming",
            "wake_phrase": "hey",
            "keywords": [{"keyword": "lights", "shortcut": "s"}],
        }
    )
    assert not _stt_restart_needed(old, keywords_only)

    model_change = VoiceConfig.from_raw({"moonshine_model": "tiny-streaming"})
    assert _stt_restart_needed(old, model_change)


def test_handle_engine_event_dispatches_finals_and_errors():
    utterances = []
    errors = []

    _handle_engine_event(
        {"type": "final", "text": "  hello world  "},
        utterances.append,
        errors.append,
    )
    _handle_engine_event({"type": "final", "text": "   "},
                         utterances.append, errors.append)
    _handle_engine_event({"type": "partial", "text": "hel"},
                         utterances.append, errors.append)
    _handle_engine_event({"type": "error", "message": "boom"},
                         utterances.append, errors.append)
    _handle_engine_event({"type": "error", "text": "bang"},
                         utterances.append, errors.append)
    _handle_engine_event({"type": "error"}, utterances.append, errors.append)

    assert utterances == ["hello world"]
    assert errors == ["boom", "bang", "engine error"]


def test_moonshine_engine_cmd_pipewire_prefix(monkeypatch):
    monkeypatch.setenv("KAITHEM_AUDIO_API", "pipewire")
    cmd = _moonshine_engine_cmd(
        "/models", "small-streaming", "kaithem-voice", "mic:in", "hey,lights"
    )
    assert cmd[0] == "pw-jack"
    assert cmd[1] == sys.executable
    assert cmd[-6:] == [
        "/models",
        "small-streaming",
        "kaithem-voice",
        "mic:in",
        "hey,lights",
        repr(KEYTERM_BOOST),
    ]


def test_moonshine_engine_cmd_without_pipewire(monkeypatch):
    monkeypatch.setenv("KAITHEM_AUDIO_API", "jack")
    cmd = _moonshine_engine_cmd(
        "/models", "tiny-streaming", "kaithem-voice", "", ""
    )
    assert cmd[0] == sys.executable
    assert cmd[1] == "-c"


_FAKE_ENGINE = """
import json
import sys

print(json.dumps({"type": "ready", "jack_client": "fake",
                  "jack_port": "input", "sample_rate": 48000}),
      flush=True)
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    if msg.get("type") == "shutdown":
        break
    if msg.get("type") == "set_keyterms":
        print(json.dumps({"type": "final", "text": "fake utterance"}),
              flush=True)
"""


def test_moonshine_supervisor_drives_fake_engine(monkeypatch, tmp_path):
    """The supervisor starts, pushes live updates, and stops cleanly."""
    script = tmp_path / "fake_engine.py"
    script.write_text(_FAKE_ENGINE)

    monkeypatch.setattr(
        voice_agent, "_ensure_moonshine_model", lambda arch: str(tmp_path)
    )
    monkeypatch.setattr(
        voice_agent,
        "_moonshine_engine_cmd",
        lambda *args: [sys.executable, str(script)],
    )

    utterances = []
    errors = []
    config = VoiceConfig.from_raw(
        {
            "jack_input": "fake:in",
            "moonshine_model": "tiny-streaming",
            "wake_phrase": "hey",
        }
    )
    supervisor = MoonshineSTT(config, utterances.append, errors.append)
    supervisor.start()
    try:
        # Updates are only delivered once the engine is running, and every
        # one that is delivered makes the fake engine answer. So wait for
        # the engine, then send exactly one.
        deadline = time.monotonic() + 10
        while supervisor._proc is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert supervisor._proc is not None

        supervisor.update_config(
            VoiceConfig.from_raw(
                {
                    "jack_input": "fake:in2",
                    "moonshine_model": "tiny-streaming",
                    "wake_phrase": "hey",
                    "keywords": [{"keyword": "lights", "shortcut": "s"}],
                }
            )
        )
        supervisor.set_muted(True)

        while not utterances and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        supervisor.stop()

    assert utterances == ["fake utterance"]
    assert errors == []
    assert supervisor._proc is None
