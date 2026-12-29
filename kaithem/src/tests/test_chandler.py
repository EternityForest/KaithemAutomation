# pyright: strict, reportOptionalMemberAccess=false,  reportUnknownMemberType=false, reportAttributeAccessIssue=false

import datetime
import gc
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from typing import Any

import pytest
import stamina
import yaml

if "--collect-only" not in sys.argv:  # pragma: no cover
    from kaithem.src import modules, modules_state
    from kaithem.src.chandler import WebChandlerConsole, core, cue, universes

    from . import helpers

    if "test_chandler_module" not in modules_state.ActiveModules:
        modules.newModule("test_chandler_module")
        modules.createResource(
            "test_chandler_module",
            "test_board",
            {"resource": {"type": "chandler_board", "modified": 1777171067}},
        )
    board = core.boards["test_chandler_module:test_board"]
    assert isinstance(board, WebChandlerConsole.WebConsole)


def test_universe_loading_from_resource():
    # Bad one creates  an error but doesn't block anything else
    modules.createResource(
        "test_chandler_module",
        "test_board_universes",
        {
            "resource": {"type": "chandler_board", "modified": 1777171067},
            "project": {
                "groups": {},
                "setup": {
                    "fixture_types": {},
                    "fixture_assignments": {},
                    "configured_universes": {
                        "testloadfromresources": {
                            "type": "dummy",
                            "channels": 79,
                        },
                        "testloadfromresourcesbad": {
                            "type": "bad",
                            "channels": 79,
                        },
                    },
                },
            },
        },
    )

    assert len(universes.universes["testloadfromresources"]().values) == 79
    assert len(universes.universes["testloadfromresources"]().alphas) == 79


def test_cue_names():
    assert cue.fnToCueName("10. foo.mp3") == "track_10_foo"
    assert cue.fnToCueName("1-foo.mp3") == "track_1_foo"
    assert cue.fnToCueName("1 - foo.mp3") == "track_1_foo"
    assert cue.fnToCueName("1.2-foo.mp3") == "track_1.2_foo"
    assert cue.fnToCueName("foo.mp3") == "foo"
    assert cue.fnToCueName("foo bar.mp3") == "foo_bar"
    assert cue.fnToCueName("foo__bar.mp3") == "foo_bar"
    assert cue.fnToCueName("foo___bar.mp3") == "foo_bar"
    assert cue.fnToCueName("foo____bar.mp3") == "foo_bar"
    assert cue.fnToCueName("$hockwayve.mp3") == "Shockwayve"


def getBoardResourceData():
    from kaithem.src import directories

    "Used for reading what we saved so we can check that saving works"
    fn = os.path.join(
        directories.vardir,
        "modules",
        "data",
        "test_chandler_module",
        "test_board.yaml",
    )
    assert os.path.exists(fn)
    with open(fn) as f:
        decoded = yaml.safe_load(f)
    return decoded


class TempGroup:
    """Gives a running group and then cleans it up.
    Asserts a whole bunch of stuff every time.
    """

    def __init__(self, name: str | None = None, **kw: Any):
        self.name = name or ("test_group_" + str(uuid.uuid4()).replace("-", ""))
        self.kw = kw

    def __enter__(self):
        from kaithem.src.chandler import (
            core,
            groups,
        )

        self.group = groups.Group(board, self.name, **self.kw)
        assert self.group.name == self.name
        board.addGroup(self.group)
        self.group.go()
        core.wait_frame()
        core.wait_frame()
        assert self.group.active
        assert self.group.is_active()
        assert self.group.alpha == 1
        assert self.group.cue.name == "default"
        assert self.name in board.groups_by_name
        assert self.group in board.active_groups
        assert self.group.id in board.groups
        assert self.group.id in groups.groups
        return self.group

    def __exit__(self, *_a, **_k):
        from kaithem.src.chandler import (
            core,
            groups,
        )

        self.group.close()
        core.wait_frame()
        core.wait_frame()
        board.rmGroup(self.group)
        core.wait_frame()
        core.wait_frame()
        assert self.name not in board.groups_by_name
        assert self.group not in board.active_groups
        assert self.group.id not in board.groups
        assert self.group.id not in groups.groups

        del self.group
        gc.collect()
        core.wait_frame()


staticdir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
staticdir = os.path.join(staticdir, "data", "static")


def test_bad_console_name():
    with pytest.raises(ValueError):
        WebChandlerConsole.WebConsole("bad/name")


def test_cue_unique():
    with TempGroup() as grp:
        with pytest.raises(ValueError):
            grp.add_cue("cue2", id=grp.cues["default"].id)


def test_cue_clone():
    with TempGroup() as grp:
        grp.cue.set_value_immediate("default", "kjhgfx", "1", 255)
        grp.cue.clone("clone")
        assert "clone" in grp.cues

        assert grp.cues["clone"].id != grp.cues["default"].id
        assert json.dumps(grp.cues["clone"].lighting_effects) == json.dumps(
            grp.cues["default"].lighting_effects
        )
        assert id(grp.cues["clone"].lighting_effects) != id(
            grp.cues["default"].lighting_effects
        )

        # No duplicate names
        with pytest.raises(ValueError):
            grp.cue.clone("clone")


def test_cue_provider():
    from kaithem.api.modules import modules_lock

    with TempGroup() as grp:
        tempdir = "/dev/shm/kaithem_unit_test_test_cue_provider"
        if os.path.exists(tempdir):
            shutil.rmtree(tempdir)

        shutil.copytree(os.path.join(staticdir, "sounds"), tempdir)

        shutil.copy(
            os.path.join(
                staticdir,
                "sounds",
                "331381__qubodup__public-domain-jump-sound.opus",
            ),
            os.path.join(tempdir, "SX303-test.opus"),
        )

        # Check to make sure it doesn't crash on a bad provider
        grp.cue_providers = [
            "file://" + tempdir + "?import_media=sound",
            "file://" + tempdir + "/NonexistingProvider?import_media=sound",
        ]

        for _i in range(30):
            if not len(grp.cues) > 2:
                time.sleep(0.1)

        assert len(grp.cues) > 2
        assert grp.cues_ordered[1].sound

        with pytest.raises(RuntimeError):
            grp.cues_ordered[1].sound = "foo"

        grp.cues_ordered[1].notes = "Test adding note to provider cue"

        with modules_lock:
            grp.board.ml_cl_check_autosave()
        time.sleep(2)

        for attempt in stamina.retry_context(on=AssertionError, attempts=20):
            with attempt:
                # it is really hard to find the file given the cue so just
                # make sure the text is in one and only one file
                found = 0
                for i in os.listdir(tempdir):
                    if i.endswith(".yaml"):
                        with open(os.path.join(tempdir, i)) as f:
                            if "Test adding note to provider cue" in f.read():
                                found += 1
                assert found == 1

        found = False
        for i in grp.cues:
            if grp.cues[i].number == 303_000:
                found = True
        assert found

        with pytest.raises(RuntimeError):
            grp.cues_ordered[1].sound = "foo"

        # External setting provider wouldn't make sense
        with pytest.raises(RuntimeError):
            grp.cues_ordered[1].provider = "foo"

        # This would only apply if imported in slide mode
        # with pytest.raises(RuntimeError):
        #     grp.cues_ordered[1].slide = "foo"

        # No number in filename in the special format so we can renumber
        grp.cues_ordered[-1].number = 60
        assert grp.cues_ordered[-1].number == 60

        # Can't just delete provider cue because we don't know how
        # we would save that.
        with pytest.raises(RuntimeError):
            grp.rmCue(grp.cues_ordered[1].name)

        grp.cue_providers = []

        for i in range(30):
            if not len(grp.cues) == 1:
                time.sleep(0.1)
        assert len(grp.cues) == 1

        # Now set it and make sure they come back
        grp.cue_providers = [
            "file://" + tempdir + "?import_media=sound",
        ]
        time.sleep(0.3)

        for attempt in stamina.retry_context(on=AssertionError, attempts=50):
            with attempt:
                assert len(grp.cues) > 2

        for i in os.listdir(tempdir):
            os.remove(os.path.join(tempdir, i))

        grp.refresh_cue_providers()

        for attempt in stamina.retry_context(on=AssertionError, attempts=50):
            with attempt:
                assert len(grp.cues) == 1

    with TempGroup() as grp:
        grp.cue_providers = [
            "file://"
            + os.path.join(staticdir, "sounds")
            + "?import_media=slide"
        ]
        time.sleep(0.3)
        assert len(grp.cues) > 2
        assert grp.cues_ordered[1].slide


def test_delete_cue():
    from kaithem.src.chandler import (
        core,
    )

    with TempGroup() as grp:
        grp.add_cue("cue2")
        grp.add_cue("cue3")

        assert len(grp.cues) == 3
        grp.rmCue("cue2")
        assert len(grp.cues) == 2
        assert "cue2" not in grp.cues

        with pytest.raises(RuntimeError):
            grp.rmCue("default")

        # Non-existent
        with pytest.raises(RuntimeError):
            grp.rmCue("kjhgfvtdtjvddrbvgfvfhtjvhdgf")

        grp.goto_cue("cue3")

        grp.rmCue("cue3")
        core.wait_frame()
        core.wait_frame()
        assert len(grp.cues) == 1
        assert "cue3" not in grp.cues
        assert grp.cue.name == "default"

        # This is for the "cannot have no cues" thing
        # which is probably redundant since we on't allow deleting default
        with pytest.raises(RuntimeError):
            grp.rmCue("default")

        grp.add_cue("cue4")
        assert len(grp.cues) == 2

        with TempGroup() as grp2:
            grp2.add_cue("cue4")
            # Can't delete from another group
            with pytest.raises(RuntimeError):
                grp.rmCue(grp2.cues["cue4"].id)

        assert len(grp.cues) == 2

        # Test deleting by ID
        grp.rmCue(grp.cues["cue4"].id)
        assert len(grp.cues) == 1


# TODO i feel like these low level things need more testing
def test_internal_action_queue():
    from kaithem.src.chandler import (
        core,
    )

    logs: list[float] = []

    def f():
        logs.append(time.time())

    def err():
        raise ValueError("test")

    core.serialized_async_with_core_lock(f)
    time.sleep(0.5)
    assert len(logs) == 1

    # Ensure that it runs in the background
    # not here in this thread crashing stuff
    core.serialized_async_with_core_lock(err)
    time.sleep(0.5)
    assert len(logs) == 1

    core.serialized_async_with_core_lock(f)
    time.sleep(0.5)
    assert len(logs) == 2


def test_slide_rel_len():
    with TempGroup() as grp:
        grp.cue.slide = os.path.join(
            staticdir, "sounds", "320181__dland__hint.opus"
        )
        grp.cue.rel_length = True
        grp.cue.length = 0.1
        grp.add_cue("cue2")
        grp.goto_cue("default")

        # Don't depend too much on the exact value
        assert grp.cuelen > 0.3
        assert grp.cuelen < 1
        time.sleep(2)
        assert grp.cue.name


def test_sound_rel_len():
    with TempGroup() as grp:
        grp.cue.sound = os.path.join(
            staticdir, "sounds", "320181__dland__hint.opus"
        )
        grp.cue.rel_length = True
        grp.cue.length = 0.1
        grp.goto_cue("default")

        # Don't depend too much on the exact value
        assert grp.cuelen > 0.3
        assert grp.cuelen < 1


def test_mqtt():
    """Spins up mosquitto and tests that the MQTT feature works"""

    cfg = """
persistence false
allow_anonymous true
listener 38527
"""
    with open("/dev/shm/kaithem_tests/mosquitto.conf", "w") as f:
        f.write(cfg)

    pr = subprocess.Popen(
        ["mosquitto", "-c", "/dev/shm/kaithem_tests/mosquitto.conf"],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    time.sleep(0.5)
    assert pr.poll() is None

    try:
        with TempGroup() as s:
            s.setMqttServer("localhost:38527")
            s.setMQTTFeature("syncGroup", True)
            s.add_cue("c2")

            with TempGroup() as s2:
                s2.setMqttServer("localhost:38527")
                s2.setMQTTFeature("syncGroup", True)
                s2.add_cue("c2")
                time.sleep(0.5)
                s.goto_cue("c2")
                time.sleep(0.2)

                for attempt in stamina.retry_context(
                    on=AssertionError, attempts=50
                ):
                    with attempt:
                        assert s2.cue.name == "c2"
    finally:
        pr.terminate()
        time.sleep(2)
        pr.kill()


def test_tap_tempo():
    from kaithem.src.chandler import core

    with TempGroup() as grp:
        grp.tap()
        time.sleep(0.5)
        grp.tap()
        time.sleep(0.5)
        grp.tap()

        core.wait_frame()
        assert abs(grp.bpm - 120) < 10


def test_midi():
    import time

    from scullery import jacktools

    from kaithem.api.midi import list_midi_inputs
    from kaithem.src.chandler import core
    from kaithem.src.midilistener import make_client_name

    from .helpers import JackMidiSender

    source = "Kaithem Test:virtualoutput"

    # Create a JACK MIDI output port and wait for it to show up as a
    # selectable source.
    with JackMidiSender("Kaithem Test", "virtualoutput") as midiout:
        for _ in range(40):
            x = list_midi_inputs(force_update=True)
            if source in x:
                break
            time.sleep(0.1)

        assert source in x

        note_on = [0x90, 60, 112]  # channel 1, middle C, velocity 112
        note_off = [0x80, 60, 0]

        with TempGroup() as grp:
            grp.add_cue("cue2")

            grp.enable_midi = True
            grp.midi_source = source
            assert grp.enable_midi

            # Ensure that this name is something a user could find
            # Via UI
            assert grp.midi_source in list_midi_inputs()

            # The group gets its own deterministic JACK client,
            # connected to the source.
            target = make_client_name(grp.name) + ":input"
            connected = False
            for _ in range(100):
                port_names = [
                    p.name
                    for p in jacktools.get_ports(
                        is_midi=True, is_output=False
                    )
                ]
                if target in port_names and jacktools.is_connected(
                    source, target
                ):
                    connected = True
                    break
                time.sleep(0.1)
            assert connected

            # Note we have converted to the note name here
            grp.cue.rules = [
                {
                    "event": "midi.note:1.C4",
                    "commands": [
                        {"command": "goto", "group": "=GROUP", "cue": "cue2"}
                    ],
                },
            ]

            grp.cues["cue2"].rules = [
                {
                    "event": "midi.noteoff:1.C4",
                    "commands": [
                        {
                            "command": "goto",
                            "group": "=GROUP",
                            "cue": "default",
                        }
                    ],
                },
            ]

            core.wait_frame()
            core.wait_frame()

            assert grp.cue.name == "default"
            midiout.send_message(note_on)
            core.wait_frame()
            core.wait_frame()
            time.sleep(0.2)

            assert grp.cue.name == "cue2"
            midiout.send_message(note_off)
            time.sleep(0.2)

            core.wait_frame()
            core.wait_frame()
            assert grp.cue.name == "default"


async def test_fixtures():
    """Create a universe, a fixture type, and a fixture,
    add the fixture to a group, che/ck the universe vals
    """
    from kaithem.api.modules import modules_lock
    from kaithem.src.chandler import (
        core,
        universes,
    )

    u = {
        "dmx": {
            "channels": 512,
            "framerate": 44,
            "number": 1,
            "type": "enttecopen",
        }
    }
    fixtypes = {
        "TestFixtureType": {
            "channels": [
                {"name": "red", "type": "red"},
                {"name": "green", "type": "green"},
                {"name": "blue", "type": "blue"},
                {"name": "dim", "type": "intensity"},
                {"name": "dim_fine", "type": "fine", "coarse": "dim"},
                {"name": "mode", "type": "fixed", "value": 4},
            ]
        }
    }

    # fixps = {"tst": {"blue": 42, "dim": 0, "green": 0, "red": 0}}
    fixture_assignments = {
        "testFixture": {
            "addr": 1,
            "name": "testFixture",
            "type": "TestFixtureType",
            "universe": "dmx",
        }
    }

    board._onmsg("__admin__", ["setconfuniverses", u], "test")

    tc = await helpers.make_client()
    await tc.put(
        f"/chandler/api/set-fixture-class/{board.name}/TestFixtureType",
        json=fixtypes["TestFixtureType"],
    )

    with modules_lock:
        board.ml_cl_check_autosave()

    assert board.cl_get_project_data()["setup"]["configured_universes"]["dmx"]
    # TODO more tests than just this of saving and loading

    saved = getBoardResourceData()
    assert (
        saved["project"]["setup"]["fixture_types"]["TestFixtureType"]
        == fixtypes["TestFixtureType"]
    )
    assert (
        saved["project"]["setup"]["configured_universes"]["dmx"]["type"]
        == "enttecopen"
    )

    assert (
        board.cl_get_project_data()["setup"]["fixture_types"][
            "TestFixtureType"
        ]["channels"][0]["name"]
        == "red"
    )

    board._onmsg(
        "__admin__",
        [
            "setFixtureAssignment",
            "testFixture",
            fixture_assignments["testFixture"],
        ],
        "test",
    )

    assert board.cl_get_project_data()["setup"]["fixture_assignments"][
        "testFixture"
    ]

    with modules_lock:
        board.ml_cl_check_autosave()

    # Really glad I did small changes with multiple saves,
    # i caught a bug that only showed up that way!
    saved = getBoardResourceData()
    assert (
        saved["project"]["setup"]["fixture_assignments"]["testFixture"]
        == fixture_assignments["testFixture"]
    )

    with TempGroup() as grp:
        cid = grp.cue.id
        ## 0s are the pattern spacing
        core.wait_frame()

        board._onmsg(
            "__admin__", ["add_cuef", cid, "default", "testFixture", 0], "test"
        )
        core.wait_frame()

        board._onmsg(
            "__admin__",
            ["scv", cid, "default", "@testFixture", "red", 39],
            "test",
        )
        board._onmsg(
            "__admin__",
            ["scv", cid, "default", "@testFixture", "dim", 64.5],
            "test",
        )

        core.wait_frame()

        assert universes.universes["dmx"]().values[0] == 0
        assert universes.universes["dmx"]().values[1] == 39

        assert int(universes.universes["dmx"]().values[4]) == 64
        assert int(universes.universes["dmx"]().values[5]) == 127
        assert int(universes.universes["dmx"]().values[6]) == 4

        assert board.cl_get_project_data()["setup"]["fixture_assignments"][
            "testFixture"
        ]


def test_duplicate_group_name():
    from kaithem.src.chandler import core, groups

    grp1 = groups.Group(board, "TestGroup1", id="TEST")
    board.addGroup(grp1)
    grp1.go()
    core.wait_frame()
    core.wait_frame()

    assert grp1 in board.active_groups

    with pytest.raises(RuntimeError):
        groups.Group(board, "TestGroup1", id="TEST")

    assert grp1 in board.active_groups

    grp1.close()
    core.wait_frame()
    core.wait_frame()

    assert grp1 not in board.active_groups
    board.rmGroup(grp1)


def test_cue_track_setting():
    from kaithem.src.chandler import core, universes

    u = {
        "dmx2": {
            "channels": 512,
            "framerate": 44,
            "number": 1,
            "type": "enttecopen",
        }
    }

    # Todo replace with a setter method
    board.configured_universes = u
    board.cl_create_universes(u)

    with TempGroup() as grp:
        grp.cue.set_value_immediate("default", "dmx2", "1", 255)

        # Non existant universes need test coverage to be sure
        # it doesn't crash anything
        grp.cue.set_value_immediate("default", "nonexistent", "1", 255)
        grp.cue.set_value_immediate(
            "default", "@nonexistentfixture", "nonexistent", 255
        )

        core.wait_frame()
        core.wait_frame()
        core.wait_frame()

        for attempt in stamina.retry_context(on=AssertionError):
            with attempt:
                assert int(universes.universes["dmx2"]().values[1]) == 255

        # This is a tracking cue so it keeps the value
        grp.add_cue("test1")
        grp.goto_cue("test1")
        assert grp.cue.track is True

        core.wait_frame()
        core.wait_frame()
        time.sleep(0.1)

        for attempt in stamina.retry_context(on=AssertionError):
            with attempt:
                assert grp.cue.name == "test1"
                assert int(universes.universes["dmx2"]().values[1]) == 255

        # This is not a tracking cue so it doesn't keep the value
        grp.add_cue("test2", track=False)
        grp.goto_cue("test2")
        core.wait_frame()
        core.wait_frame()
        time.sleep(0.1)

        for attempt in stamina.retry_context(on=AssertionError):
            with attempt:
                assert grp.cue.name == "test2"
                assert int(universes.universes["dmx2"]().values[1]) == 0

    board.configured_universes = {}
    board.cl_create_universes(board.configured_universes)

    core.wait_frame()
    core.wait_frame()

    assert "dmx2" not in universes.universes


def test_make_group():
    from kaithem.src.chandler import (
        core,
        groups,
    )

    s = groups.Group(board, "TestingGroup1", id="TEST")
    # Must add groups to the board so we can save them and test the saving
    board.addGroup(s)

    assert "TEST" in groups.groups

    s.go()

    assert s.active
    core.wait_frame()
    assert s in board.active_groups
    assert s.cue.name == "default"

    # Ensure the web render functions at least work
    # assert web.Web().editor("test_board")
    # assert web.Web().config("test_board")

    # # Make sure we can access it's web media display
    # assert web.Web().default("webmediadisplay", group=s.id)

    s.add_cue("cue2")
    s.goto_cue("cue2")
    assert s.cue.name == "cue2"

    s.close()
    board.rmGroup(s)
    core.wait_frame()

    assert "TestingGroup1" not in board.groups_by_name


def test_setup_cue():
    # Ensure that if a setup cue exists, we go there first
    # then go to default
    from kaithem.src.chandler import core

    with TempGroup() as grp:
        # Make code coverage happy about __repr__
        assert repr(grp)
        assert repr(grp.cue)

        core.wait_frame()
        assert grp in board.active_groups
        assert grp.cue.name == "default"

        grp.add_cue("__setup__")

        grp.stop()
        grp.go()

        assert grp.cueHistory[-2][0] == "__setup__"
        assert grp.cue.name == "default"


def test_checkpoint():
    # Ensure that if a a checkpoint cue exists, we go there

    with TempGroup() as grp:
        assert grp in board.active_groups
        assert grp.cue.name == "default"

        grp.add_cue("checkpoint", checkpoint=True)

        grp.stop()
        grp.go()

        assert grp.cue.name == "default"

        grp.goto_cue("checkpoint")

        grp.stop()
        grp.go()

        assert grp.cue.name == "checkpoint"


def test_shuffle():
    with TempGroup() as grp:
        grp.add_cue("cue2", next_cue="shuffle:x_*")

        for i in range(250):
            grp.add_cue(f"x_{i}")

        grp.goto_cue("cue2")

        grp.next_cue()
        assert grp.cue.name != "cue2"

        x = grp.cue.name
        grp.goto_cue("cue2")

        grp.next_cue()
        assert grp.cue.name != x


def test_shuffle_2():
    from kaithem.src.chandler import core

    with TempGroup() as grp:
        grp.add_cue("cue2")
        grp.add_cue("cue3")
        grp.add_cue("cue4")
        grp.add_cue("__rules__")

        used = ["default"]

        grp.goto_cue("__shuffle__")
        core.wait_frame()
        core.wait_frame()
        assert grp.cue.name not in used
        assert grp.cue.name != "__rules__"
        used.append(grp.cue.name)

        grp.goto_cue("__shuffle__")
        core.wait_frame()
        core.wait_frame()
        assert grp.cue.name not in used
        assert grp.cue.name != "__rules__"
        used.append(grp.cue.name)

        # After shuffling through all we repeat
        prev = grp.cue.name
        grp.goto_cue("__shuffle__")
        core.wait_frame()
        core.wait_frame()
        assert grp.cue.name != prev
        assert grp.cue.name != "__rules__"


def test_pipe():
    from kaithem.src.chandler import core

    with TempGroup() as grp:
        grp.add_cue("cue2")
        grp.add_cue("cue3")
        grp.add_cue("cue4")

        grp.goto_cue("cue2|cue3")
        core.wait_frame()
        core.wait_frame()
        assert grp.cue.name in ["cue2", "cue3"]


def test_next_specia():
    from kaithem.src.chandler import core

    with TempGroup() as grp:
        grp.add_cue("cue2")
        grp.add_cue("cue3")

        grp.goto_cue("__next__")
        core.wait_frame()
        core.wait_frame()
        assert grp.cue.name == "cue2"


def test_random():
    from kaithem.src.chandler import core

    with TempGroup() as grp:
        grp.add_cue("cue2")
        grp.add_cue("cue3")
        grp.add_cue("cue4")

        grp.goto_cue("__random__")
        core.wait_frame()
        core.wait_frame()
        assert grp.cue.name in ["cue2", "cue3", "cue4"]


def test_sched_end():
    with TempGroup() as grp:
        grp.cue.next_cue = "__schedule__"

        t = datetime.datetime.now() - datetime.timedelta(hours=2)

        # Make a looping schedule.  Before_b ends before the current time,
        # we want to be in
        # after_a

        grp.add_cue("before_a", length=f"@{t.strftime('%l%P')}")

        t += datetime.timedelta(hours=1)
        grp.add_cue("before_b", length=f"@{t.strftime('%l%P')}")

        t += datetime.timedelta(hours=2)
        grp.add_cue("after_a", length=f"@{t.strftime('%l%P')}")

        t += datetime.timedelta(hours=2)
        grp.add_cue(
            "after_b", length=f"@{t.strftime('%l%P')}", next_cue="before_a"
        )

        grp.next_cue()

        assert grp.cue.name == "after_a"


def test_sched_end_invalid():
    "Presence of an invalid schedule must not crash everything"
    with TempGroup() as grp:
        grp.cue.next_cue = "__schedule__"

        t = datetime.datetime.now() - datetime.timedelta(hours=2)

        grp.add_cue("a", length=f"@{t.strftime('%l%P')}")

        grp.add_cue("b", length="@invalidtime")

        grp.add_cue("c")

        grp.next_cue()
        time.sleep(1)
        # TODO not sure if we want to skip invalid or
        # stick on it.
        assert grp.cue.name in ("b", "c")


def test_sched_end_recalc_all():
    """Ensure recalc does't break anything"""
    with TempGroup() as grp:
        grp.cue.next_cue = "__schedule__"

        t = datetime.datetime.now() - datetime.timedelta(hours=2)

        # Make a looping schedule.  Before_b ends before the current time,
        # we want to be in
        # after_a

        grp.add_cue("before_a", length=f"@{t.strftime('%l%P')}")

        t += datetime.timedelta(hours=1)
        grp.add_cue("before_b", length=f"@{t.strftime('%l%P')}")
        cue.recalc_all_cue_schedules()

        t += datetime.timedelta(hours=2)
        grp.add_cue("after_a", length=f"@{t.strftime('%l%P')}")

        cue.recalc_all_cue_schedules()

        t += datetime.timedelta(hours=2)
        grp.add_cue(
            "after_b", length=f"@{t.strftime('%l%P')}", next_cue="before_a"
        )
        cue.recalc_all_cue_schedules()

        grp.next_cue()

        assert grp.cue.name == "after_a"


def test_basic_cue_len_end():
    with TempGroup() as grp:
        # Make a looping schedule.  Before_b ends before the current time,
        # we want to be in
        # after_a

        grp.add_cue("c2")
        grp.cue.length = 0.1
        grp.goto_cue("default")
        time.sleep(0.5)
        assert grp.cue.name == "c2"


def test_timing_disabled():
    with TempGroup() as grp:
        # Make a looping schedule.
        # Before_b ends before the current time, we want to be in
        # after_a

        grp.add_cue("c2")
        grp.enable_timing = False

        # With timing off it will not advance
        # until we re-enable
        grp.cue.length = 0.1
        grp.goto_cue("default")

        time.sleep(0.5)
        assert grp.cue.name == "default"

        grp.enable_timing = True
        time.sleep(0.5)
        assert grp.cue.name == "c2"


def test_timer_group():
    with TempGroup() as grp:
        grp.add_cue("cue2", length="@8pm")
        grp.goto_cue("cue2")
        assert grp.cue.name == "cue2"
        assert isinstance(grp.cuelen, float)
        assert grp.cuelen


def test_play_sound():
    from kaithem.src.sound import play_logs

    with TempGroup() as grp:
        grp.add_cue("cue2", sound="alert.ogg")
        grp.goto_cue("cue2")

        # Asyc from the frames can't just frame wait
        time.sleep(1)
        time.sleep(1)

        # Dummy test sounds end right away
        assert play_logs[-1][0] == "play"
        assert play_logs[-1][1] == grp.id
        # Resolver should have found an opus file
        assert play_logs[-1][2].endswith(".opus")


def test_sound_ratelimit():
    from kaithem.src.chandler import core
    from kaithem.src.sound import play_logs

    with TempGroup() as grp:
        grp.add_cue("cue2", sound="alert.ogg")

        # Call it just to set the timestamp and make the amount
        # of credits gained predictable
        core.ratelimit.limit()

        x = core.ratelimit.current_limit
        loglen = len([i for i in play_logs if i[0] == "play"])

        grp.goto_cue("cue2")
        core.wait_frame()
        core.wait_frame()
        loglen2 = len([i for i in play_logs if i[0] == "play"])

        # sanity check the test method
        assert loglen2 > loglen
        assert core.ratelimit.current_limit < x

        core.ratelimit.current_limit = 0
        core.ratelimit.timestamp = time.monotonic()
        grp.goto_cue("cue2")

        core.wait_frame()
        core.wait_frame()

        # no new sounds because of the rate limit
        loglen3 = len([i for i in play_logs if i[0] == "play"])
        assert loglen3 == loglen2

        core.ratelimit.current_limit = x


def test_transition_ratelimit():
    from kaithem.src.chandler import core, groups

    with TempGroup() as grp:
        grp.add_cue("cue2")
        core.wait_frame()
        core.wait_frame()

        # Call the limiter now to set it;s horizon and make the amount
        # of credits gained predictable
        groups.cue_transition_rate_limiter.limit()

        # Ensure the level goes down
        # I don't think we need to test this again in the sound rate limit
        # as lng as they both use the same rate limiter object
        x = groups.cue_transition_rate_limiter.current_limit
        t = time.monotonic()
        grp.goto_cue("cue2")
        taken = time.monotonic() - t
        gained_credits = groups.cue_transition_rate_limiter.rate * taken
        # The value should be one minus the prior value plus whatever
        # credits we calculate it should
        # have gained in that time.
        assert (
            abs(
                (x + gained_credits - 1)
                - groups.cue_transition_rate_limiter.current_limit
            )
            < 0.1
        )

        # Sanity check that it's changing at all
        assert groups.cue_transition_rate_limiter.current_limit != x

        # This should use up one credit but the delay should give us two.
        # I don't think we need to test this again in the sound rate limit
        # as lng as they both use the same rate limiter object
        groups.cue_transition_rate_limiter.current_limit = 0
        groups.cue_transition_rate_limiter.timestamp = time.monotonic()

        time.sleep(2 * (1 / groups.cue_transition_rate_limiter.rate))
        grp.goto_cue("cue2")

        # We should have gained about two and used one
        assert groups.cue_transition_rate_limiter.current_limit > 1
        assert groups.cue_transition_rate_limiter.current_limit < 2

        groups.cue_transition_rate_limiter.current_limit = 0
        groups.cue_transition_rate_limiter.timestamp = time.monotonic()

        with pytest.raises(RuntimeError):
            grp.goto_cue("cue2")

        # Set it back to unbreak future tests
        groups.cue_transition_rate_limiter.current_limit = x

        core.wait_frame()
        core.wait_frame()


def test_renaming():
    from kaithem.src.chandler import core

    with TempGroup() as grp:
        cue2 = grp.add_cue("cue2")
        old_name = grp.name

        grp.setName("TestRenameCues2")
        core.wait_frame()
        core.wait_frame()

        assert grp.name == "TestRenameCues2"
        assert old_name not in board.groups_by_name
        assert "TestRenameCues2" in board.groups_by_name

        # No rename default
        with pytest.raises(RuntimeError):
            grp.rename_cue("default", "default2")

        # No rename to already existing
        with pytest.raises(RuntimeError):
            grp.rename_cue("cue2", "default")

        with pytest.raises(ValueError):
            grp.rename_cue("cue2", "?<>,")

        with pytest.raises(ValueError):
            grp.rename_cue("cue2", " ")

        grp.go()
        grp.goto_cue("cue2")

        core.wait_frame()
        core.wait_frame()
        core.wait_frame()

        assert grp.cue.name == "cue2"
        # No rename active cue
        with pytest.raises(RuntimeError):
            grp.rename_cue("cue2", "foo")

        grp.goto_cue("default")

        # wait to let gui push actions pointing at old cue finish
        core.wait_frame()
        core.wait_frame()
        grp.rename_cue("cue2", "cue3")
        core.wait_frame()
        core.wait_frame()

        assert "cue3" in grp.cues
        assert "cue2" not in grp.cues
        assert cue2.name == "cue3"


def test_add_cue_fail():
    with TempGroup() as grp:
        grp.add_cue("cue2")
        # No duplicate
        with pytest.raises(RuntimeError):
            grp.add_cue("cue2")
        with pytest.raises(RuntimeError):
            grp.add_cue("default")

        with pytest.raises(ValueError):
            grp.add_cue(
                "#!$&()&^",
            )

        with pytest.raises(ValueError):
            grp.add_cue("")

        with pytest.raises(ValueError):
            grp.add_cue(" ")

        # Trailing space
        with pytest.raises(ValueError):
            grp.add_cue("steamedhams ")


def test_trigger_shortcuts():
    from kaithem.src.chandler import core

    with TempGroup() as s:
        with TempGroup() as s2:
            s.add_cue("cue2", trigger_shortcut="foo")

            s2.add_cue("cue2", shortcut="foo")

            s.goto_cue("cue2")

            core.wait_frame()
            core.wait_frame()

            # Cue2 in s should trigger the shortcut code foo,
            # which triggers Cue2 in s2
            assert s2.cue.name == "cue2"


def test_shortcuts():
    from kaithem.src.chandler import core, global_actions

    with TempGroup() as grp:
        assert grp.active
        core.wait_frame()

        assert grp in board.active_groups
        assert grp.cue.name == "default"

        grp.add_cue("cue2_blah", shortcut="__generate__from__number__")

        cue2 = grp.cues["cue2_blah"]

        # Test setting to same value
        cue2.shortcut = cue2.shortcut

        # Try to stop a nuisance KeyError,
        # if the rename takes effect before
        # the sending of the data to the UI
        # it wuld try to send data that was renamed away.
        core.wait_frame()
        core.wait_frame()
        time.sleep(1)

        # Make sure renaming cues doesn't break shortcuts
        grp.rename_cue("cue2_blah", "cue2")
        assert cue2.name == "cue2"

        core.wait_frame()
        core.wait_frame()

        assert cue2.shortcut in global_actions.get_sc_codes()

        # Todo maybe we shouldn't store numbers as ints with a multiplier
        global_actions.cl_trigger_shortcut_code(str(int(cue2.number / 1000)))

        # Setting the shortcut is not expected to be instant
        core.wait_frame()
        core.wait_frame()

        assert grp.cue.name == "cue2"

        grp.goto_cue("default")
        core.wait_frame()
        core.wait_frame()
        assert grp.cue.name == "default"

        old_shortcut = cue2.shortcut
        cue2.shortcut = "shortcut2"

        core.wait_frame()
        core.wait_frame()

        # Ensure the old shortcut does not still work
        global_actions.cl_trigger_shortcut_code(old_shortcut)
        core.wait_frame()
        core.wait_frame()
        assert grp.cue.name == "default"

        # Ensure the shortcut group exclude works
        global_actions.cl_trigger_shortcut_code(
            "shortcut2", {"exclude": grp.name}
        )
        core.wait_frame()
        core.wait_frame()
        assert grp.cue.name == "default"

        # Ensure the new shortcut works
        global_actions.cl_trigger_shortcut_code("shortcut2")
        core.wait_frame()
        core.wait_frame()
        assert grp.cue.name == "cue2"

    # Make sure the shortcut was removed
    assert "shortcut2" not in global_actions.get_sc_codes()


def test_cue_logic():
    from kaithem.src.chandler import core

    with TempGroup() as s:
        with TempGroup() as s2:
            s.add_cue(
                "cue2",
                rules=[
                    {
                        "event": "cue.enter",
                        "commands": [
                            {"command": "goto", "group": s2.name, "cue": "cue2"}
                        ],
                    },
                    {
                        "event": "cue.enter",
                        "commands": [
                            {
                                "command": "set_alpha",
                                "group": "=GROUP",
                                "alpha": "0.76",
                            }
                        ],
                    },
                ],
            )

            s2.add_cue("cue2")
            s.goto_cue("cue2")

            # Events are sometimes delayed a frame
            core.wait_frame()
            core.wait_frame()

            assert s2.cue.name == "cue2"
            assert s.alpha == 0.76

            # Test variable based rules
            s2.script_context.setVar("test_var", 1)
            s2.cue.rules = [
                {
                    "event": "=^test_var",
                    "commands": [
                        {"command": "goto", "group": s2.name, "cue": "default"}
                    ],
                },
            ]
            assert s2.cue.name == "cue2"

            core.wait_frame()
            core.wait_frame()
            assert s2.cue.name == "default"

            # Test var change rules
            s2.cues["cue2"].rules = [
                {
                    "event": "=test_var",
                    "commands": [
                        {"command": "on_change", "input": "=_"},
                        {
                            "command": "goto",
                            "group": s2.name,
                            "cue": "default",
                        },
                    ],
                },
            ]
            s2.goto_cue("cue2")
            core.wait_frame()
            core.wait_frame()
            assert s2.cue.name == "cue2"

            s2.script_context.setVar("test_var", 0)
            core.wait_frame()
            core.wait_frame()
            assert s2.cue.name == "default"

            # Test rising edge rules
            s2.script_context.setVar("test_var", 1)
            s2.cues["cue2"].rules = [
                {
                    "event": "=test_var",
                    "commands": [
                        {"command": "on_rising_edge", "input": "=_"},
                        {
                            "command": "goto",
                            "group": s2.name,
                            "cue": "default",
                        },
                    ],
                },
            ]
            s2.goto_cue("cue2")
            s2.script_context.setVar("test_var", 1)
            core.wait_frame()
            core.wait_frame()
            assert s2.cue.name == "cue2"

            s2.script_context.setVar("test_var", 0)
            s2.script_context.setVar("test_var", 1)
            core.wait_frame()
            core.wait_frame()
            assert s2.cue.name == "default"

            # Test change-to-nonzero rules
            s2.script_context.setVar("test_var", 1)
            s2.cues["cue2"].rules = [
                {
                    "event": "=test_var",
                    "commands": [
                        {"command": "on_count", "input": "=_"},
                        {
                            "command": "goto",
                            "group": s2.name,
                            "cue": "default",
                        },
                    ],
                },
            ]
            s2.goto_cue("cue2")

            # Going to zero should do nothing
            s2.script_context.setVar("test_var", 0)
            core.wait_frame()
            core.wait_frame()
            assert s2.cue.name == "cue2"

            s2.script_context.setVar("test_var", 1)
            core.wait_frame()
            core.wait_frame()
            assert s2.cue.name == "default"


def test_cue_logic_function_blocks():
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    with TempGroup("sending_group") as sending_group:
        assert sending_group.active
        core.wait_frame()

        assert sending_group in board.active_groups
        assert sending_group.cue.name == "default"

        logic_test_tag = tagpoints.Tag("/logic_test_tag")
        logic_test_tag_o = tagpoints.Tag("/logic_test_tag_o")

        # This should set a tag, and also, when a different tag gets set,
        # trigger a transition in the receiving group
        sending_group.add_cue(
            "cue2",
            rules=[
                {
                    "event": "script.poll",
                    "commands": [
                        {"command": "return", "v": "=tv('/logic_test_tag')"},
                        {"command": "lowpass", "input": "=_", "tc": "1"},
                        {
                            "command": "set_tag",
                            "tag": "/logic_test_tag_o",
                            "value": "=_",
                        },
                    ],
                },
            ],
        )

        sending_group.goto_cue("cue2")
        core.wait_frame()
        core.wait_frame()

        logic_test_tag.value = 1
        time.sleep(1)
        assert abs(logic_test_tag_o.value - 0.63) < 0.05


def test_cue_logic_function_blocks_speed():
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    with TempGroup("sending_group") as sending_group:
        assert sending_group.active
        core.wait_frame()

        assert sending_group in board.active_groups
        assert sending_group.cue.name == "default"

        _logic_test_tag = tagpoints.Tag("/logic_test_tag")
        logic_test_tag_o = tagpoints.Tag("/logic_test_tag_o")

        # This should set a tag, and also, when a different tag gets set,
        # trigger a transition in the receiving group
        sending_group.add_cue(
            "cue2",
            rules=[
                {
                    "event": "=tv('/logic_test_tag')",
                    "commands": [
                        {"command": "lowpass", "input": "=_", "tc": "1"},
                        {
                            "command": "set_tag",
                            "tag": "/logic_test_tag_o",
                            "value": "=_",
                        },
                    ],
                },
            ],
            rules_poll_rate=100,
        )

        sending_group.goto_cue("cue2")
        core.wait_frame()
        core.wait_frame()
        time.sleep(0.5)
        assert abs(logic_test_tag_o.value - 1.0) < 0.005


def test_cue_logic_function_block_cooldown():
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    with TempGroup("sending_group") as sending_group:
        assert sending_group.active
        core.wait_frame()

        assert sending_group in board.active_groups
        assert sending_group.cue.name == "default"

        logic_test_tag = tagpoints.Tag("/logic_test_tag")
        logic_test_tag.value = 0

        # Make sure the action only triggers three times
        sending_group.add_cue(
            "cue2",
            rules=[
                {
                    "event": "test",
                    "commands": [
                        {"command": "cooldown", "limit": "3", "window": "1"},
                        {
                            "command": "set_tag",
                            "tag": "/logic_test_tag",
                            "value": "=tv('/logic_test_tag') + 1",
                        },
                    ],
                },
            ],
        )

        sending_group.goto_cue("cue2")
        core.wait_frame()
        core.wait_frame()

        time.sleep(1)
        sending_group.event("test")
        sending_group.event("test")
        sending_group.event("test")
        sending_group.event("test")
        sending_group.event("test")

        core.wait_frame()
        core.wait_frame()

        assert logic_test_tag.value == 3
        # Make sure there aren't some other events queued up
        core.wait_frame()
        core.wait_frame()
        assert logic_test_tag.value == 3


def test_cue_logic_rejects_legacy_rules():
    """Legacy nested-list rules have been removed."""
    with TempGroup("legacy_rules") as grp:
        cue = grp.add_cue(
            "cue2",
            rules=[["cue.enter", [["goto", "sending_group", "cue2"]]]],
        )
        assert cue.error_lockout
        assert cue.rules == []

        with pytest.raises(TypeError):
            grp.cues["default"].rules = [
                ["=+test_var", [["goto", "sending_group", "cue2"]]]
            ]

        rules = [
            {
                "event": "cue.enter",
                "commands": [
                    {
                        "command": "goto",
                        "group": "sending_group",
                        "cue": "cue2",
                    },
                ],
            }
        ]
        grp.cues["default"].rules = rules
        assert grp.cues["default"].rules == rules


def test_cue_logic_tags():
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    with TempGroup("sending_group") as sending_group:
        with TempGroup("recv_group") as recv_group:
            assert sending_group.active
            core.wait_frame()

            assert sending_group in board.active_groups
            assert sending_group.cue.name == "default"

            test_set_tag = tagpoints.Tag("/test_set_tag")
            logic_test_tag = tagpoints.Tag("/logic_test_tag")

            test_set_tag_initial_subscribers = len(test_set_tag._subscribers)
            logic_test_tag_initial_subscribers = len(
                logic_test_tag._subscribers
            )

            assert test_set_tag_initial_subscribers == 0
            assert logic_test_tag_initial_subscribers == 0

            # This should set a tag, and also, when a different tag gets set,
            # trigger a transition in the receiving group
            sending_group.add_cue(
                "cue2",
                rules=[
                    {
                        "event": "=^tv('/logic_test_tag')",
                        "commands": [
                            {
                                "command": "goto",
                                "group": "recv_group",
                                "cue": "cue2",
                            }
                        ],
                    },
                    {
                        "event": "cue.enter",
                        "commands": [
                            {
                                "command": "set_tag",
                                "tag": "/test_set_tag",
                                "value": "5",
                            }
                        ],
                    },
                ],
            )

            recv_group.add_cue("cue2")

            sending_group.goto_cue("cue2")

            # Events are sometimes delayed a frame
            core.wait_frame()
            core.wait_frame()
            core.wait_frame()
            core.wait_frame()
            assert test_set_tag.value == 5

            # Now set the tag and test the transition
            logic_test_tag.value = 1

            core.wait_frame()
            core.wait_frame()
            assert recv_group.cue.name == "cue2"

    assert "TestingGroup5" not in board.groups_by_name
    assert "TestingGroup6" not in board.groups_by_name

    gc.collect()

    # Ensure that any subscribers cleaned up.
    assert len(test_set_tag._subscribers) == test_set_tag_initial_subscribers
    assert (
        len(logic_test_tag._subscribers) == logic_test_tag_initial_subscribers
    )


def test_commands():
    from kaithem.src.chandler import core

    with TempGroup() as s:
        with TempGroup() as s2:
            s.add_cue(
                "cue2",
                rules=[
                    {
                        "event": "cue.enter",
                        "commands": [
                            {
                                "command": "goto",
                                "group": s2.name,
                                "cue": "cue2",
                            }
                        ],
                    },
                    {
                        "event": "cue.enter",
                        "commands": [
                            {
                                "command": "set_alpha",
                                "group": "=GROUP",
                                "alpha": "0.76",
                            }
                        ],
                    },
                ],
            )

            s2.add_cue("cue2")

            s.goto_cue("cue2")

            core.wait_frame()
            core.wait_frame()

            assert s2.cue.name == "cue2"
            assert s.alpha == 0.76


def test_exit_cue_action():
    with TempGroup() as s:
        s.add_cue(
            "cue2",
            rules=[
                {
                    "event": "cue.exit",
                    "commands": [
                        {
                            "command": "set_alpha",
                            "group": "=GROUP",
                            "alpha": "0.65",
                        }
                    ],
                },
            ],
        )

        s.goto_cue("cue2")

        core.wait_frame()
        core.wait_frame()

        # Nothing happens, it's an exit action
        assert s.cue.name == "cue2"

        s.goto_cue("cue2")

        core.wait_frame()
        core.wait_frame()

        assert s.alpha == 1.0

        s.goto_cue("default")

        core.wait_frame()
        core.wait_frame()

        assert s.alpha == 0.65


def test_tag_backtrack_feature():
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    with TempGroup() as s:
        s.cues["default"].set_value_immediate("default", "/test_bt", "value", 1)

        # Set values and check that tags change
        # First time allow two frames because it creates
        # a new universe for the tag

        core.wait_frame()
        core.wait_frame()
        assert "/test_bt" in s.lighting_manager.on_demand_universes
        for attempt in stamina.retry_context(on=AssertionError, attempts=30):
            with attempt:
                assert tagpoints.Tag("/test_bt").value == 1

        s.cues["default"].set_value_immediate("default", "/test_bt", "value", 2)
        core.wait_frame()

        for attempt in stamina.retry_context(on=AssertionError):
            with attempt:
                assert tagpoints.Tag("/test_bt").value == 2

        c2 = s.add_cue("c2")
        c2.set_value_immediate("default", "/test_bt", "value", 5)

        s.add_cue("c3")

        # c3 has no lighting values, however as c2 is
        #  between default and c3 in sequence,
        # Skipping should backtrack.
        s.goto_cue("c3")
        core.wait_frame()

        assert tagpoints.Tag("/test_bt").value == 5


def test_priorities():
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    with TempGroup() as s:
        with TempGroup() as s2:
            # Set values and check that tags change
            s.cues["default"].set_value_immediate(
                "default", "/test_p", "value", 1
            )
            s2.cues["default"].set_value_immediate(
                "default", "/test_p", "value", 2
            )

            core.wait_frame()

            for attempt in stamina.retry_context(on=AssertionError):
                with attempt:
                    assert tagpoints.Tag("/test_p").value == 2

            # Change priority and confirm stacking order changes
            s.priority = 51

            core.wait_frame()
            core.wait_frame()

            assert tagpoints.Tag("/test_p").value == 1


def test_lighting_value_gradient():
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    with TempGroup() as s:
        s.cues["default"].set_value_immediate("default", "/test1", "value", 50)
        s.cues["default"].set_value_immediate(
            "default", "/test2", "value", -1000001
        )
        s.cues["default"].set_value_immediate("default", "/test3", "value", 60)
        x = s.cues["default"].get_effect_by_id("default")
        assert x
        x["type"] = "kaithem.builtin.lighting-generator-fx:gradient-generator"

        s.lighting_manager.refresh()

        core.wait_frame()
        core.wait_frame()

        assert tagpoints.Tag("/test1").value == 50
        assert abs(tagpoints.Tag("/test2").value - 55) < 0.01
        assert tagpoints.Tag("/test3").value == 60


def test_lighting_value_gradient_with_nonexistent_value():
    """Mostly just interested in it not crashing"""
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    with TempGroup() as s:
        s.cues["default"].set_value_immediate(
            "default", "nonexistent_u", "nonexistant_c", 50
        )

        s.cues["default"].set_value_immediate("default", "/test1", "value", 50)
        s.cues["default"].set_value_immediate(
            "default", "/test2", "value", -1000001
        )
        s.cues["default"].set_value_immediate("default", "/test3", "value", 60)
        x = s.cues["default"].get_effect_by_id("default")
        assert x
        x["type"] = "kaithem.builtin.lighting-generator-fx:gradient-generator"

        s.lighting_manager.refresh()

        core.wait_frame()
        core.wait_frame()

        assert tagpoints.Tag("/test1").value == 50
        assert abs(tagpoints.Tag("/test2").value - 55) < 0.01
        assert tagpoints.Tag("/test3").value == 60


def test_lighting_generator_typed_parameters():
    import wasm_kegs.packages
    from kaithem.src.chandler import generator_plugins
    from kaithem.src.kegs import package_store

    flicker = "kaithem.builtin.lighting-generator-fx:flicker-generator"
    parameters = package_store.get_plugin_parameters(flicker)
    by_name = {p["name"]: p for p in parameters}

    # No channel-count "group" parameter: flicker groups are
    # derived from fixture IDs only.
    assert set(by_name) == {
        "amount",
        "gustiness",
        "lowpass",
        "topple_chance",
        "agility",
    }
    assert all(p["type"] == "number" for p in parameters)
    assert by_name["amount"]["default"] == 1.0
    assert by_name["gustiness"]["default"] == 0.17
    assert by_name["lowpass"]["default"] == 0.19
    assert by_name["topple_chance"]["default"] == 0.07
    assert by_name["agility"]["default"] == 0.02

    function_eval = (
        "kaithem.builtin.lighting-generator-fx:function-eval"
    )
    eval_parameters = package_store.get_plugin_parameters(function_eval)
    assert eval_parameters
    assert all(p["type"] == "string" for p in eval_parameters)
    assert all(p["default"] == "" for p in eval_parameters)
    assert "green" in {p["name"] for p in eval_parameters}
    assert "neutral_white" in {p["name"] for p in eval_parameters}

    # The schema served to config editors is generated from the
    # declared parameters.
    schema = package_store.get_plugin_schema(flicker)
    amount = schema["properties"]["amount"]
    assert amount["type"] == "number"
    assert amount["default"] == 1.0
    assert amount["title"] == "Flicker Amount"

    listed = {
        g["full_name"]: g for g in generator_plugins.lighting_generators
    }
    assert (
        listed[flicker]["schema"]["properties"]["amount"]["type"]
        == "number"
    )
    assert (
        listed[function_eval]["schema"]["properties"]["green"]["type"]
        == "string"
    )

    normalize = wasm_kegs.packages.normalize_plugin_config

    # Defaults are filled in, numeric strings coerced, unknown
    # legacy keys preserved.
    assert normalize({}, parameters)["amount"] == 1.0
    assert normalize({"amount": "0.25"}, parameters)["amount"] == 0.25
    coerced = normalize({"amount": 2}, parameters)["amount"]
    assert coerced == 2.0
    assert isinstance(coerced, float)
    assert normalize({"obsolete": 1}, parameters)["obsolete"] == 1

    for bad in (
        {"amount": True},
        {"amount": "loud"},
        {"amount": float("inf")},
        {"amount": None},
    ):
        with pytest.raises(ValueError):
            normalize(bad, parameters)

    with pytest.raises(ValueError):
        normalize({"green": 120}, eval_parameters)

    validate = wasm_kegs.packages.validate_parameter_definitions
    with pytest.raises(ValueError):
        validate([{"name": "x", "type": "boolean", "default": True}])
    with pytest.raises(ValueError):
        validate([{"name": "x", "type": "number"}])
    with pytest.raises(ValueError):
        validate(
            [
                {"name": "x", "type": "number", "default": 1},
                {"name": "x", "type": "string", "default": ""},
            ]
        )
    with pytest.raises(ValueError):
        validate([{"name": "x", "type": "number", "default": True}])
    with pytest.raises(ValueError):
        validate([{"name": "x", "type": "string", "default": 1}])


def test_lighting_value_flicker_generator():
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    flicker = "kaithem.builtin.lighting-generator-fx:flicker-generator"

    with TempGroup() as s:
        with TempGroup() as s2:
            s.priority = 10
            s2.priority = 65

            # Lower layer: steady values.
            s.cues["default"].set_value_immediate(
                "default", "/test1", "value", 50
            )
            s.cues["default"].set_value_immediate(
                "default", "/test2", "value", 60
            )
            s.cues["default"].set_value_immediate(
                "default", "/test3", "value", 70
            )

            # Upper flicker layer. /test2 is missing (auto), so it
            # must stay transparent and let the lower layer show.
            s2.cues["default"].set_value_immediate(
                "default", "/test1", "value", 200
            )
            s2.cues["default"].set_value_immediate(
                "default", "/test2", "value", -1000001
            )
            s2.cues["default"].set_value_immediate(
                "default", "/test3", "value", 200
            )
            x = s2.cues["default"].get_effect_by_id("default")
            assert x
            x["type"] = flicker
            # Amount 0: perfectly steady, fully opaque constants.
            x["config"] = {"amount": 0}

            s2.lighting_manager.refresh()

            core.wait_frame()
            core.wait_frame()

            assert tagpoints.Tag("/test1").value == 200
            assert tagpoints.Tag("/test2").value == 60
            assert tagpoints.Tag("/test3").value == 200

            # Amount 1 with eager toppling: present channels dip
            # below their constant value as alpha flickers, while
            # the missing channel never stops showing the layer
            # below.
            x["config"] = {
                "amount": 1.0,
                "topple_chance": 0.5,
                "gustiness": 0.5,
            }
            s2.lighting_manager.refresh()

            core.wait_frame()
            core.wait_frame()

            saw_dip = False
            deadline = time.time() + 10
            while time.time() < deadline:
                core.wait_frame()
                assert tagpoints.Tag("/test2").value == 60
                if (
                    tagpoints.Tag("/test1").value != 200
                    or tagpoints.Tag("/test3").value != 200
                ):
                    saw_dip = True
                    break

            assert saw_dip


async def test_lighting_value_gradient_fixtures():
    from kaithem.src.chandler import (
        core,
        universes,
    )

    u = {
        "dmx": {
            "channels": 512,
            "framerate": 44,
            "number": 1,
            "type": "enttecopen",
        }
    }
    fixtypes = {
        "TestFixtureType": {
            "channels": [
                {"name": "red", "type": "red"},
                {"name": "green", "type": "green"},
                {"name": "blue", "type": "blue"},
            ]
        }
    }

    # fixps = {"tst": {"blue": 42, "dim": 0, "green": 0, "red": 0}}
    fixture_assignments = {
        "testFixture": {
            "addr": 1,
            "name": "testFixture",
            "type": "TestFixtureType",
            "universe": "dmx",
        },
        "testFixture2": {
            "addr": 4,
            "name": "testFixture2",
            "type": "TestFixtureType",
            "universe": "dmx",
        },
        "testFixture3": {
            "addr": 8,
            "name": "testFixture3",
            "type": "TestFixtureType",
            "universe": "dmx",
        },
    }

    board._onmsg("__admin__", ["setconfuniverses", u], "test")

    tc = await helpers.make_client()

    await tc.put(
        f"/chandler/api/set-fixture-class/{board.name}/TestFixtureType",
        json=fixtypes["TestFixtureType"],
    )

    for i in fixture_assignments:
        board._onmsg(
            "__admin__",
            [
                "setFixtureAssignment",
                i,
                fixture_assignments[i],
            ],
            "test",
        )

    core.wait_frame()
    core.wait_frame()

    with TempGroup() as s:
        s.cues["default"].set_value_immediate(
            "default", "@testFixture", "red", 50
        )
        s.cues["default"].set_value_immediate(
            "default", "@testFixture2", "red", -1000001
        )
        s.cues["default"].set_value_immediate(
            "default", "@testFixture3", "red", 60
        )

        s.cues["default"].set_value_immediate(
            "default", "@testFixture", "green", 10
        )
        s.cues["default"].set_value_immediate(
            "default", "@testFixture2", "green", -1000001
        )
        s.cues["default"].set_value_immediate(
            "default", "@testFixture3", "green", 20
        )

        x = s.cues["default"].get_effect_by_id("default")
        assert x
        x["type"] = "kaithem.builtin.lighting-generator-fx:gradient-generator"

        s.lighting_manager.refresh()

        core.wait_frame()
        core.wait_frame()

        # Reds
        assert int(universes.universes["dmx"]().values[1]) == 50
        assert int(universes.universes["dmx"]().values[4]) == 55.0
        assert int(universes.universes["dmx"]().values[8]) == 60

        # Greens
        assert int(universes.universes["dmx"]().values[2]) == 10
        assert int(universes.universes["dmx"]().values[5]) == 15.0
        assert int(universes.universes["dmx"]().values[9]) == 20


def test_blend_args_start():
    with TempGroup(blend_args={"gustiness": 0.212}, blend="flicker") as s:
        s.go()

        assert s.blend_args["gustiness"] == 0.212
        assert s.lighting_manager.blend_args["gustiness"] == 0.212
        assert s.lighting_manager._blend.blend_args["gustiness"] == 0.212

        assert "gustiness" in s.lighting_manager._blend.parameters
        # Defaults must be there
        assert len(s.lighting_manager._blend.blend_args) > 1


def test_lighting_value_set_tag_flicker():
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    with TempGroup() as s:
        with TempGroup() as s2:
            # Set values and check that tags change
            s.cues["default"].set_value_immediate(
                "default", "/test1", "value", 50
            )
            s.cues["default"].set_value_immediate(
                "default", "/test2", "value", 60
            )

            core.wait_frame()
            # I think one should be enough if not overloaded TODO
            core.wait_frame()

            assert tagpoints.Tag("/test1").value == 50
            assert tagpoints.Tag("/test2").value == 60

            # Half the alpha should have half the resulting values
            s.setAlpha(0.50)
            core.wait_frame()

            assert tagpoints.Tag("/test1").value == 25
            assert tagpoints.Tag("/test2").value == 30

            s.stop()
            core.wait_frame()

            assert tagpoints.Tag("/test1").value == 0
            assert tagpoints.Tag("/test2").value == 0

            s.default_alpha = 0.5
            s.go()
            core.wait_frame()

            assert tagpoints.Tag("/test1").value == 25
            assert tagpoints.Tag("/test2").value == 30

            # Move it up and set it as a flicker layer
            s2.blend = "flicker"
            s2.blend_args["gustiness"] = 0.45
            s2.blend_args = s2.blend_args
            s2.priority = 65

            # Assert that it follows
            assert s2.lighting_manager.blend_args["gustiness"] == 0.45
            assert s2.lighting_manager._blend.blend_args["gustiness"] == 0.45

            # Set values and check that tags change
            s2.cues["default"].set_value_immediate(
                "default", "/test1", "value", 255
            )
            s2.cues["default"].set_value_immediate(
                "default", "/test2", "value", 255
            )

            # Ensure the values are changing
            t1 = tagpoints.Tag("/test1").value
            t2 = tagpoints.Tag("/test2").value
            core.wait_frame()

            for attempt in stamina.retry_context(on=AssertionError):
                with attempt:
                    assert t1 != tagpoints.Tag("/test1").value
                    assert t2 != tagpoints.Tag("/test2").value

            # Ensure the frame rate is not slowed
            # to the idle, which was a real bug
            last_change = 0.0
            fast_count = 0

            for i in range(5000):
                if t1 != tagpoints.Tag("/test1").value:
                    # Supposed to be 48fps but
                    # have some slack for cpu load
                    if (-last_change) < 1 / 30:
                        fast_count += 1
                    last_change = time.time()

                if fast_count > 10:
                    break

                time.sleep(0.001)

            assert fast_count > 10

            # Stop flickering, should be back to normal
            s2.stop()
            core.wait_frame()

            for attempt in stamina.retry_context(on=AssertionError):
                with attempt:
                    assert t1 == tagpoints.Tag("/test1").value
                    assert t2 == tagpoints.Tag("/test2").value

            s2.go()
            core.wait_frame()

            for attempt in stamina.retry_context(on=AssertionError):
                with attempt:
                    # Flicker starts again
                    assert t1 != tagpoints.Tag("/test1").value
                    assert t2 != tagpoints.Tag("/test2").value

            t1 = tagpoints.Tag("/test1").value
            t2 = tagpoints.Tag("/test2").value
            core.wait_frame()

            for attempt in stamina.retry_context(on=AssertionError):
                with attempt:
                    assert t1 != tagpoints.Tag("/test1").value
                    assert t2 != tagpoints.Tag("/test2").value


def test_cue_logic_plugin():
    # foo_command is from conftest.py written into dev shm plugins
    # folder
    from kaithem.src.chandler import core

    with TempGroup() as s:
        with TempGroup() as s2:
            assert s.active
            core.wait_frame()

            assert s in board.active_groups
            assert s.cue.name == "default"

            # Foo command just triggers it's arg
            # as both an event and shortcut code
            s.add_cue(
                "cue2",
                rules=[
                    {
                        "event": "cue.enter",
                        "commands": [
                            {"command": "foo_command", "x": "test_val"}
                        ],
                    },
                ],
            )

            s2.add_cue("cue2", shortcut="test_val")
            # Registering a new cue with a shortcut listener is not instant
            core.wait_frame()
            core.wait_frame()

            s.goto_cue("cue2")

            core.wait_frame()

            # not frame synced yet?
            for attempt in stamina.retry_context(
                on=AssertionError, attempts=10
            ):
                with attempt:
                    assert s2.cue.name == "cue2"

            s2.stop()
            s.stop()
            core.wait_frame()

            assert s2.cue.name == "default"
            assert s2.entered_cue == 0

            s.cues["default"].rules = [
                {
                    "event": "cue.enter",
                    "commands": [{"command": "foo_command", "x": "test_val"}],
                },
            ]

            core.wait_frame()
            core.wait_frame()

            assert s2.cue.name == "default"
            assert s2.entered_cue == 0

            s2.go()
            core.wait_frame()
            core.wait_frame()
            assert s2.cue.name == "default"

            s.go()

            core.wait_frame()
            core.wait_frame()

            # Script events are not currently frame synced
            for i in range(10):
                if not s2.cue.name == "cue2":
                    time.sleep(0.25)

            assert s2.cue.name == "cue2"


def test_cue_logic_rules_cue_set_alpha_legacy_rejected():
    with TempGroup() as grp:
        cue = grp.add_cue(
            "__rules__",
            rules=[
                ["cue.enter", [["set_alpha", "=GROUP", "0.7"]]],
            ],
        )

        assert cue.error_lockout
        assert cue.rules == []
        assert "__rules__" in grp.cues


def test_cue_logic_rules_cue_set_alpha_new():
    from kaithem.src.chandler import core

    with TempGroup() as grp:
        grp.add_cue(
            "__rules__",
            rules=[
                {
                    "event": "cue.enter",
                    "commands": [
                        {
                            "command": "set_alpha",
                            "group": "=GROUP",
                            "alpha": "0.7",
                        }
                    ],
                }
            ],
        )

        grp.goto_cue("default")

        core.wait_frame()
        core.wait_frame()

        assert grp.alpha == 0.7


def test_cue_logic_inherit():
    from kaithem.src.chandler import core

    with TempGroup() as s:
        s.add_cue(
            "cue2",
            rules=[
                {
                    "event": "cue.enter",
                    "commands": [
                        {
                            "command": "set_alpha",
                            "group": "=GROUP",
                            "alpha": "0.7",
                        }
                    ],
                },
            ],
        )

        s.cues["default"].inherit_rules = "cue2"

        s.goto_cue("default")

        core.wait_frame()
        core.wait_frame()

        assert s.alpha == 0.7


def test_cue_logic_inherit_loop():
    from kaithem.src.chandler import core

    with TempGroup() as s:
        s.add_cue(
            "cue2",
            rules=[
                {
                    "event": "cue.enter",
                    "commands": [
                        {
                            "command": "set_alpha",
                            "group": "=GROUP",
                            "alpha": "0.7",
                        }
                    ],
                },
            ],
            inherit_rules="default",
        )

        s.cues["default"].inherit_rules = "cue2"

        s.goto_cue("default")

        core.wait_frame()
        core.wait_frame()

        assert s.alpha == 0.7


def test_fade_in():
    from kaithem.src import tagpoints
    from kaithem.src.chandler import core

    with TempGroup() as s:
        s.add_cue("cue2", fade_in=5)
        tagpoints.Tag("/foo").value = 0
        s.cues["cue2"].set_value_immediate("default", "/foo", "value", 5)

        s.goto_cue("cue2")
        core.wait_frame()

        for attempt in stamina.retry_context(on=AssertionError, attempts=50):
            with attempt:
                assert tagpoints.Tag("/foo").value > 0
                assert tagpoints.Tag("/foo").value < 5

        s.stop()
        core.wait_frame()

    # Test the remote fading feature used for LED bulbs and the like
    # This mode immediately jumps to the end of a fade, and
    # tells the remote device to
    # do the fading
    with TempGroup() as s:
        s.add_cue("cue2", fade_in=5)
        t = time.time()
        s.cues["default"].set_value_immediate("default", "/foo", "value", 0)
        s.cues["cue2"].set_value_immediate("default", "/foo", "value", 5)

        s.lighting_manager.on_demand_universes["/foo"].local_fading = False

        s.goto_cue("cue2")
        core.wait_frame()
        core.wait_frame()
        core.wait_frame()

        assert tagpoints.Tag("/foo").value == 5
        assert (
            abs(
                (t + 5)
                - s.lighting_manager.on_demand_universes["/foo"].fadeEndTime
            )
            < 0.1
        )


# def test_group_loaded_from_yaml():
#     # Conftest.py writes this group as YAML
#     # to the dev/shm

#     # It has 2 cues.  It should go to the second
#     # then stop there because there's no next

#     s = board.groups_by_name["unit_testing"]

#     assert s.active
#     core.wait_frame()

#     assert s in board.active_groups

#     if not s.cue.name == "c1":
#         time.sleep(1)

#     assert s.cue.name == "c1"

#     # This was set in default. But c1 is not a tracking group so it should
#     # not carry over
#     assert tagpoints.Tag("/unit_testing/t1").value == 0

#     # But c1 does set this tag so that should be working.
#     assert tagpoints.Tag("/unit_testing/t2").value == 183.0


class _FakeMqttConnection:
    def __init__(self):
        self.subscribed = set()
        self.unsubscribed = set()
        self.published = []
        self.is_connected = True

    def subscribe(self, topic):
        self.subscribed.add(topic)

    def unsubscribe(self, topic):
        self.subscribed.discard(topic)
        self.unsubscribed.add(topic)

    def publish(self, topic, message):
        self.published.append((topic, message))

    def disconnect(self):
        pass


def test_mqtt_rule_subscriptions():
    from kaithem.src.chandler import core

    with TempGroup() as grp:
        connection = _FakeMqttConnection()
        grp.mqttConnection = connection
        grp.mqttSubscribed = {}
        grp.unusedMqttTopics = {}

        grp.add_cue(
            "cue2",
            rules=[
                {
                    "event": "$mqtt:test/topic",
                    "commands": [{"command": "pass"}],
                }
            ],
        )

        grp.goto_cue("cue2")
        core.wait_frame()
        core.wait_frame()

        assert "test/topic" in connection.subscribed

        grp.cues["cue2"].rules = []
        grp.refresh_rules()
        grp.doMqttSubscriptions(keepUnused=0)

        assert "test/topic" in connection.unsubscribed
        assert "test/topic" not in connection.subscribed

        grp.mqttConnection = None


def test_send_mqtt_command():
    from kaithem.src.chandler import core

    with TempGroup() as grp:
        connection = _FakeMqttConnection()
        grp.mqttConnection = connection

        grp.add_cue(
            "cue2",
            rules=[
                {
                    "event": "cue.enter",
                    "commands": [
                        {
                            "command": "send_mqtt",
                            "topic": "test/out",
                            "message": "hello",
                        }
                    ],
                }
            ],
        )

        grp.goto_cue("cue2")
        core.wait_frame()
        core.wait_frame()

        assert connection.published == [("test/out", json.dumps("hello"))]

        grp.mqttConnection = None


def test_chandler_api_event_provider_exports():
    from kaithem.api import chandler as chandler_api
    from kaithem.src import scriptbindings

    assert chandler_api.Observable is scriptbindings.Observable
    assert chandler_api.EventProvider is scriptbindings.EventProvider
    assert (
        chandler_api.register_event_provider
        is scriptbindings.register_event_provider
    )


def test_environment_description_includes_commands():
    sent = []
    original = board.linkSend

    def capture(msg):
        sent.append(msg)

    board.linkSend = capture  # type: ignore
    try:
        board._send_environment_description()
    finally:
        board.linkSend = original  # type: ignore

    assert sent[0][0] == "environmentDescription"
    commands = sent[0][1]["commands"]
    assert "set_tag" in commands
    assert "goto" in commands
    assert "send_mqtt" in commands
    assert "sendMQTT" in commands


def test_builtin_events_metadata():
    from kaithem.src.chandler import core

    names = {i["name"] for i in core.BUILTIN_EVENTS}
    assert "=^expression" in names
    assert "=expression" in names
    assert "=/expression" not in names
    assert "=~expression" not in names
    assert "=+expression" not in names


def test_cue_schema_rules_use_commands():
    from kaithem.src import schemas

    cue_schema = schemas.get_schema("chandler/cue")
    rule_props = cue_schema["properties"]["rules"]["items"]["properties"]
    assert "commands" in rule_props
    assert "actions" not in rule_props
