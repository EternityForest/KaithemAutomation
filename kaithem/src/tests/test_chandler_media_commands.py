# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for cue media_commands, legacy migration, and the interpreter."""

import os
import sys
import uuid

import pytest

if "--collect-only" not in sys.argv:  # pragma: no cover
    from kaithem.src import modules, modules_state
    from kaithem.src.chandler import WebChandlerConsole, core, groups
    from kaithem.src.chandler import media_commands as mc

    from .test_chandler import TempGroup, board

    if "test_chandler_module" not in modules_state.ActiveModules:
        modules.newModule("test_chandler_module")
        modules.createResource(
            "test_chandler_module",
            "test_board",
            {"resource": {"type": "chandler_board", "modified": 1777171067}},
        )
    _board = core.boards["test_chandler_module:test_board"]
    assert isinstance(_board, WebChandlerConsole.WebConsole)


@pytest.fixture
def media_file(tmp_path):
    """A tiny fake mp3; duration maths is monkeypatched where needed."""
    path = tmp_path / "tone.mp3"
    path.write_bytes(b"ID3fake")
    return str(path)


def test_legacy_sound_migrates_to_play_command():
    with TempGroup() as g:
        cue = g.add_cue(
            "legacy_sound",
            sound="legacy.mp3",
            sound_volume=0.5,
            sound_loops=3,
            sound_start_position=4,
            media_speed=2,
            media_wind_up=1,
            sound_fade_in=2,
            sound_output="pulse",
        )
        assert cue._sound == ""
        assert cue.sound == "legacy.mp3"
        assert cue.media_commands == [
            {
                "op": "play",
                "file": "legacy.mp3",
                "output": "jack:pulse",
                "volume": 0.5,
                "loops": 3,
                "start": 4,
                "speed": 2,
                "wind_up": 1,
                "crossfade": 2,
            }
        ]


def test_legacy_webplayer_and_slide_migrate_to_screen():
    with TempGroup() as g:
        cue = g.add_cue(
            "legacy_both",
            sound="web.mp3",
            slide="deck.png",
            sound_output="groupwebplayer",
            sound_loops=-1,
            sound_fade_in=-1,
        )
        assert cue.media_commands == [
            {
                "op": "play",
                "file": "web.mp3",
                "output": "screen:",
                "loop_forever": True,
                "crossfade": 0,
            },
            {
                "op": "play",
                "channel": "slide",
                "file": "deck.png",
                "output": "screen:",
            },
        ]


def test_existing_media_commands_are_not_rewritten():
    with TempGroup() as g:
        commands = [{"op": "play", "file": "x.mp3", "loop_forever": True}]
        cue = g.add_cue("already", sound="legacy.mp3", media_commands=commands)
        assert cue.media_commands == commands


def test_keep_sound_migrates_to_nothing():
    with TempGroup() as g:
        cue = g.add_cue("keeper", sound="__keep__")
        assert cue.media_commands == []
        assert cue.sound == ""


def test_serialize_roundtrips_media_commands():
    with TempGroup() as g:
        cue = g.add_cue(
            "roundtrip",
            media_commands=[
                {"op": "play", "file": "a.mp3"},
                {"op": "volume", "channel": "music", "volume": 0.25, "fade": 3},
            ],
        )
        data = cue.serialize()
        assert data["media_commands"] == cue.media_commands
        assert "media_commands" not in data.get("sound", "x")


class _FakeScreen:
    def __init__(self):
        self.calls = []

    def play_media(self, url, **kw):
        self.calls.append(("play", url, kw))

    def stop_media(self, **kw):
        self.calls.append(("stop", kw))

    def set_volume(self, volume, **kw):
        self.calls.append(("volume", volume, kw))


def test_interpreter_play_volume_stop_and_alpha(monkeypatch, media_file):
    played = {}
    stopped = []
    volumes = []

    def fake_play_sound(filename, handle="PRIMARY", **kw):
        played[handle] = (filename, kw)

    def fake_stop(handle="PRIMARY"):
        stopped.append(handle)

    def fake_setvol(vol, channel="PRIMARY", **kw):
        volumes.append((channel, vol))

    monkeypatch.setattr(mc, "play_sound", fake_play_sound)
    monkeypatch.setattr(mc, "stop_sound", fake_stop)
    monkeypatch.setattr(mc.sound_player, "setvol", fake_setvol)
    monkeypatch.setattr(mc.sound_player, "is_playing", lambda handle="PRIMARY", refresh=False: True)

    # Duration is knowable: 10s file, start 2, speed 2 -> 4s to end.
    monkeypatch.setattr(mc.core, "get_audio_duration", lambda path: 10.0)
    monkeypatch.setattr(mc.core, "is_img_file", lambda path: str(path).endswith(".mp3") is False)

    with TempGroup() as g:
        interp = g.media_interpreter
        assert interp is g.media_player  # alias, not a second player

        cue = g.add_cue(
            "cmds",
            media_commands=[
                {
                    "op": "play",
                    "file": media_file,
                    "output": "jack:pulse",
                    "volume": 0.5,
                    "start": 2,
                    "speed": 2,
                },
                {"op": "volume", "channel": "", "volume": 0.25},
            ],
        )
        # The absolute path is not under a media folder; resolve_media
        # returns it unchanged because it is absolute and exists.
        g.goto_cue("cmds")
        core.wait_frame()

        state = interp.channel_state("")
        assert state is not None
        assert state["playing"] is True
        assert state["raw_volume"] == 0.25
        assert played[str(g.id)][1]["volume"] == 0.5  # alpha 1 at play time
        assert played[str(g.id)][1]["output"] == "pulse"
        assert volumes and volumes[-1] == (str(g.id), 0.25)

        assert interp.is_playing() is True
        end = interp.planned_end()["end_time"]
        assert end is not None and end > 0

        # Alpha is a multiplier over the raw volume.
        interp.set_alpha(0.4)
        assert volumes[-1] == (str(g.id), 0.25 * 0.4)
        assert interp.channel_state("")["raw_volume"] == 0.25

        # Cue change does not stop media.
        g.add_cue("quiet")
        g.goto_cue("quiet")
        assert interp.is_playing() is True
        assert stopped == []

        # Group stop stops every channel.
        g.stop()
        assert interp.is_playing() is False
        assert str(g.id) in stopped


def test_interpreter_screen_output_and_end_queries(monkeypatch, media_file):
    screen = _FakeScreen()
    monkeypatch.setattr(mc.MediaCommandInterpreter, "_virtual_screen_obj", lambda self: screen)
    monkeypatch.setattr(mc.core, "get_audio_duration", lambda path: 8.0)
    monkeypatch.setattr(mc.core, "is_img_file", lambda path: False)

    with TempGroup() as g:
        interp = g.media_interpreter
        cue = g.add_cue(
            "screen_cue",
            media_commands=[
                {
                    "op": "play",
                    "channel": "bg",
                    "file": media_file,
                    "output": "screen:",
                    "volume": 0.8,
                }
            ],
        )
        g.goto_cue("screen_cue")
        core.wait_frame()

        assert screen.calls, "screen play_media was not called"
        kind, url, kw = screen.calls[0]
        assert kind == "play"
        assert url.startswith("/chandler/WebMediaServer")
        assert kw["volume"] == 0.8

        state = interp.channel_state("bg")
        assert state["playing"] is True
        assert state["end_time"] is not None
        assert interp.planned_end()["end_time"] == state["end_time"]

        # Manual override: volume then stop.
        interp.override_channel("bg", volume=0.1)
        assert interp.channel_state("bg")["raw_volume"] == 0.1
        interp.override_channel("bg", stop=True)
        assert interp.is_playing() is False
        assert interp.planned_end() == {"end_time": 0.0}


def test_cue_media_end_offset_and_rel_length(monkeypatch, media_file):
    monkeypatch.setattr(mc.core, "get_audio_duration", lambda path: 6.0)
    monkeypatch.setattr(mc.core, "is_img_file", lambda path: False)
    with TempGroup() as g:
        cue = g.add_cue("rel", rel_length=True, length=2)
        cue.media_commands = [
            {"op": "play", "file": media_file},
            {"op": "play", "channel": "late", "offset": 4, "file": media_file},
        ]
        interp = g.media_interpreter
        # second file ends at 4 + 6 = 10
        assert interp.cue_media_end_offset(cue) == 10.0

        cue2 = g.add_cue(
            "inf",
            media_commands=[{"op": "play", "file": media_file, "loop_forever": True}],
        )
        assert interp.cue_media_end_offset(cue2) is None

        cue3 = g.add_cue("empty")
        assert interp.cue_media_end_offset(cue3) == 0.0


def test_group_default_screen_attribute():
    with TempGroup() as g:
        assert g.default_screen == ""
        g.default_screen = "main_hall"
        assert g.default_screen == "main_hall"


def test_missing_screen_id_falls_back_to_virtual_screen():
    """A typo or deleted screen must not stop the cue's media."""
    with TempGroup() as g:
        interp = g.media_interpreter
        assert (
            interp._resolve_screen("screen:no-such-screen")
            is interp._virtual_screen_obj()
        )


@pytest.mark.asyncio
async def test_screen_can_load_the_local_file_it_was_told_to_play(
    monkeypatch, tmp_path
):
    """The URL sent to a screen must actually serve the file."""
    from .helpers import make_client

    path = tmp_path / "slide.png"
    path.write_bytes(b"\x89PNG fake")
    screen = _FakeScreen()
    monkeypatch.setattr(
        mc.MediaCommandInterpreter, "_virtual_screen_obj", lambda self: screen
    )
    client = await make_client()

    with TempGroup() as g:
        # Reproduces a name relative to a media folder
        monkeypatch.setattr(
            g, "resolve_media", lambda f, cue=None: str(tmp_path / f)
        )
        g.add_cue(
            "slide",
            media_commands=[
                {"op": "play", "file": "slide.png", "output": "screen:"}
            ],
        )
        g.goto_cue("slide")
        core.wait_frame()

        url = screen.calls[0][1]

        # Not in a media folder, so it isn't served even while playing
        response = await client.get(url)
        assert response.status_code == 404

        monkeypatch.setattr(_board, "media_folders", [str(tmp_path)])
        response = await client.get(url)
        assert response.status_code in (200, 206)
        assert await response.get_data() == b"\x89PNG fake"

        # Nothing else on the computer is reachable this way
        other = tmp_path / "other.png"
        other.write_bytes(b"secret")
        response = await client.get(url.replace("slide.png", "other.png"))
        assert response.status_code == 404


def test_show_with_removed_cue_text_and_overlay_still_loads():
    g = groups.Group(_board, "old_show", slide_overlay_url="http://x.test/")
    try:
        cue = g.add_cue("old_cue", markdown="Hello", notes="kept")
        assert cue.notes == "kept"
        assert not cue.error_lockout
        assert "markdown" not in cue.serialize()
        assert "slide_overlay_url" not in g.toDict()
    finally:
        g.close()


def test_failed_screen_play_does_not_stay_playing(monkeypatch, media_file):
    class BrokenScreen(_FakeScreen):
        def play_media(self, *a, **k):
            raise ValueError("bad media")

    screen = BrokenScreen()
    monkeypatch.setattr(
        mc.MediaCommandInterpreter, "_virtual_screen_obj", lambda self: screen
    )
    with TempGroup() as g:
        g.add_cue(
            "broken",
            media_commands=[
                {"op": "play", "file": media_file, "output": "screen:"}
            ],
        )
        g.goto_cue("broken")
        core.wait_frame()
        assert g.media_interpreter.channel_state("")["playing"] is False
        assert g.media_interpreter.playing_path(media_file) is None
