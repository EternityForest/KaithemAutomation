# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for the voice agent resource data helpers."""

from kaithem.src.plugins.CorePluginVoiceAgent import _data_from_kwargs


def test_create_defaults_title_to_resource_name():
    data = _data_from_kwargs(
        {},
        {
            "name": "agent1",
            "title": "",
            "backend": "cactus-vad",
            "keywords": "[]",
        },
    )

    assert data["title"] == "agent1"
    assert data["backend"] == "cactus-vad"
    assert data["wake_timeout"] == 3.0
    assert data["output_tokens"] == 240
    assert data["keywords"] == []


def test_submitted_empty_values_clear_existing_fields():
    existing = {
        "title": "Old Title",
        "device_name": "Old Device",
        "backend": "cactus-vad",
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
            "device_name": "",
            "backend": "cactus-vad",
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
        "device_name": "",
        "backend": "cactus-vad",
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
        "device_name": "Device",
        "backend": "cactus-vad",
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
    assert data["device_name"] == "Device"
    assert data["wake_phrase"] == "wake"
    assert data["wake_timeout"] == 5.0
    assert data["output_tokens"] == 100
    assert data["keywords"] == [{"keyword": "k", "shortcut": "s"}]
