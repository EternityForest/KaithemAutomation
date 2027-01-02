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


_FLAKY_ENGINE = """
import json
import pathlib
import sys

log = pathlib.Path(sys.argv[1])
starts = len(log.read_text().splitlines()) if log.exists() else 0
with log.open("a") as f:
    f.write("start\\n")


def say(**msg):
    print(json.dumps(msg), flush=True)


if starts == 0:
    sys.exit(3)
if starts == 1:
    # Stopped listening but the process never exits by itself
    say(type="ready")
    say(type="fatal", message="JACK server stopped")
    sys.stdin.read()
    sys.exit(0)
say(type="ready")
for line in sys.stdin:
    msg = json.loads(line)
    if msg["type"] == "set_muted":
        say(type="final", text="muted" if msg["muted"] else "unmuted")
    if msg["type"] == "shutdown":
        break
"""


def _wait_for(condition, timeout=15):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()


def _use_engine(monkeypatch, tmp_path, source):
    script = tmp_path / "engine.py"
    script.write_text(source)
    log = tmp_path / "starts"
    monkeypatch.setattr(
        voice_agent, "_ensure_moonshine_model", lambda arch: str(tmp_path)
    )
    monkeypatch.setattr(
        voice_agent,
        "_moonshine_engine_cmd",
        lambda *args: [sys.executable, str(script), str(log)],
    )
    return log


def test_engine_restarts_after_crash_and_lost_jack(monkeypatch, tmp_path):
    """Both ways to stop lead to a restart, and mute survives them."""
    log = _use_engine(monkeypatch, tmp_path, _FLAKY_ENGINE)
    utterances = []
    statuses = []
    supervisor = MoonshineSTT(
        VoiceConfig.from_raw({}),
        utterances.append,
        lambda message: None,
        lambda status, message: statuses.append((status, message)),
    )
    supervisor.set_muted(True)
    supervisor.start()
    try:
        _wait_for(lambda: utterances)
    finally:
        supervisor.stop()

    assert utterances == ["muted"]
    assert statuses == [
        ("starting", ""),
        ("failed", "Engine exited with code 3. Restarting in 1 s"),
        ("starting", ""),
        ("running", ""),
        ("failed", "JACK server stopped. Restarting in 2 s"),
        ("starting", ""),
        ("running", ""),
    ]
    # Stopping on purpose is not a failure
    time.sleep(0.2)
    assert len(statuses) == 7
    assert log.read_text().count("start") == 3


def test_stop_during_restart_delay(monkeypatch, tmp_path):
    log = _use_engine(monkeypatch, tmp_path, "import sys; sys.exit(1)")
    statuses = []
    supervisor = MoonshineSTT(
        VoiceConfig.from_raw({}),
        lambda text: None,
        lambda message: None,
        lambda status, message: statuses.append(status),
    )
    supervisor.start()
    _wait_for(lambda: "failed" in statuses)
    supervisor.stop()
    time.sleep(1.5)
    assert statuses == ["starting", "failed"]
    assert not log.exists()


def test_model_download_is_retried(monkeypatch, tmp_path):
    _use_engine(
        monkeypatch,
        tmp_path,
        'import sys; print(\'{"type": "ready"}\', flush=True);'
        "sys.stdin.read()",
    )
    attempts = []

    def fetch(arch):
        attempts.append(arch)
        if len(attempts) == 1:
            raise OSError("no network")
        return str(tmp_path)

    monkeypatch.setattr(voice_agent, "_ensure_moonshine_model", fetch)
    statuses = []
    supervisor = MoonshineSTT(
        VoiceConfig.from_raw({}),
        lambda text: None,
        lambda message: None,
        lambda status, message: statuses.append((status, message)),
    )
    supervisor.start()
    try:
        _wait_for(lambda: ("running", "") in statuses)
    finally:
        supervisor.stop()
    assert statuses[1][0] == "failed"
    assert "no network" in statuses[1][1]


def test_bad_utterance_handler_does_not_stop_engine(monkeypatch, tmp_path):
    _use_engine(
        monkeypatch,
        tmp_path,
        "import sys\n"
        "for t in ('one', 'two'):\n"
        '    print(\'{"type": "final", "text": "%s"}\' % t, flush=True)\n'
        "sys.stdin.read()\n",
    )
    heard = []

    def handler(text):
        heard.append(text)
        raise ValueError("bad handler")

    supervisor = MoonshineSTT(
        VoiceConfig.from_raw({}), handler, lambda message: None
    )
    supervisor.start()
    try:
        _wait_for(lambda: len(heard) == 2)
    finally:
        supervisor.stop()
    assert heard == ["one", "two"]


def test_engine_failure_alarm(monkeypatch):
    """Alarm on a lost engine, hold it through a crash loop, then clear."""
    monkeypatch.setattr(MoonshineSTT, "start", lambda self: None)
    runtime = voice_agent.VoiceAgentRuntime("testmod", "alarm", {"data": {}})
    try:
        alert = runtime._stt_alert
        events = []
        runtime.add_listener(events.append)

        # Never ran yet: JACK may still be starting
        runtime._on_stt_status("failed", "no JACK")
        runtime._on_stt_status("failed", "no JACK")
        assert alert.sm.state == "normal"
        runtime._on_stt_status("running", "")
        runtime._on_stt_status("stable", "")

        # It was working, so the first failure counts
        runtime._on_stt_status("failed", "crashed")
        _wait_for(lambda: alert.sm.state == "active")
        assert alert.trip_message == "crashed"
        assert runtime.snapshot()["stt_status"] == "failed"
        assert {"error", "stt_status"} <= {e["type"] for e in events}

        runtime._on_stt_status("running", "")
        assert alert.sm.state == "active"
        runtime._on_stt_status("stable", "")
        assert alert.sm.state == "cleared"
        assert runtime.snapshot()["stt_status"] == "running"
    finally:
        runtime.close()
    assert alert.sm.state == "normal"
