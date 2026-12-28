# SPDX-License-Identifier: GPL-3.0-or-later
"""Live supervisor test (opt-in): real engine subprocess via pw-jack.

Run with: KAITHEM_MIXER_LIVE_TEST=1 .venv/bin/python -m pytest \
    kaithem/src/tests/test_mixer_supervisor_live.py -s

Verifies: RustMixingBoard starts the engine, applies a translated
legacy preset, JACK ports appear, a sine through the channel moves
the level TagPoint, fader tag writes reach the engine, stop() cleans
up the subprocess.
"""

import os
import time

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("KAITHEM_MIXER_LIVE_TEST") != "1",
    reason="set KAITHEM_MIXER_LIVE_TEST=1 with pw-jack available",
)


def test_supervisor_live_board():
    import jack as jack_mod
    import numpy as np

    from kaithem.src.plugins.CorePluginJackMixer.engine_supervisor import (
        RustMixingBoard,
    )

    legacy_channels = {
        "vox": {
            "type": "audio",
            "channels": 2,
            "input": "",
            "output": "",
            "fader": 0.0,
            "soundFuse": 3,
            "effects": [
                {"id": "f1", "type": "fader", "params": {}},
            ],
        }
    }
    data = {"presets": {"default": legacy_channels}}
    board = RustMixingBoard("testmod", "livetestboard", data)
    try:
        # Wait for engine start (async) + preset apply.
        deadline = time.time() + 60
        while time.time() < deadline and "vox" not in board.channels:
            time.sleep(0.25)
        assert "vox" in board.channels, "channel never appeared"
        time.sleep(1.0)

        code, health = board.client.get("/health")
        assert code == 200 and health["jack"], health

        # Ports registered?
        client = jack_mod.Client("suptest")
        names = [p.name for p in client.get_ports()]
        assert any("vox_in" in n for n in names), names

        # Wire a sine into vox input; watch level tag.
        src_l = client.outports.register("src_l")
        src_r = client.outports.register("src_r")
        phase = [0.0]
        import math

        def process(nframes):
            step = 2 * math.pi * 440.0 / client.samplerate
            for buf in (src_l.get_array(), src_r.get_array()):
                n = min(nframes, len(buf))
                t = phase[0] + np.arange(n) * step
                buf[:n] = (0.5 * np.sin(t)).astype(np.float32)
            phase[0] += nframes * step

        client.set_process_callback(process)
        client.activate()
        board_name = health["board"]
        for a in ("suptest:src_l", "suptest:src_r"):
            dest = f"{board_name}:vox_in:{0 if a.endswith('src_l') else 1}"
            for _ in range(20):
                try:
                    client.connect(a, dest)
                    break
                except jack_mod.JackError:
                    time.sleep(0.25)

        tags = board.channel_tags["vox"]
        deadline = time.time() + 15
        level = -90
        while time.time() < deadline:
            level = float(tags.level.value or -90)
            if level > -20:
                break
            time.sleep(0.25)
        assert level > -20, f"level tag never rose: {level}"

        # Fader tag write reaches engine preset.
        tags.fader.value = -12.0
        time.sleep(0.5)
        code, preset = board.client.get("/preset")
        assert code == 200
        assert preset["channels"]["vox"]["fader_db"] == -12.0

        # Structural change: add a channel via the supervisor path
        # (engine restart with the new preset as desired state).
        board._dispatch(["addChannel", "keys2", 2])

        def wait_running(name):
            end = time.time() + 60
            while time.time() < end:
                if board.channel_status.get(name) == "running":
                    return True
                time.sleep(0.25)
            return False

        assert wait_running("keys2"), f"keys2 never ran: {board.channel_status}"
        assert "keys2_in" in " ".join(p.name for p in client.get_ports())
        # Original channel survived the restart with its fader.
        assert wait_running("vox")
        code, preset = board.client.get("/preset")
        assert preset["channels"]["vox"]["fader_db"] == -12.0
        assert "keys2" in preset["channels"]

        client.deactivate()
        client.close()
    finally:
        board.stop()
        assert board.proc is None or board.proc.poll() is not None
