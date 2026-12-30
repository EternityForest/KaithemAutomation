# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the Rust mixer engine supervisor (no JACK needed).

Covers: TLV parsing, UDS REST client against a fake engine socket,
legacy view transforms, and channel-id mapping.
"""

import json
import os
import socket
import tempfile
import threading

from kaithem.src.plugins.CorePluginJackMixer.engine_supervisor import (
    DEFAULT_TEST_DING,
    RustMixingBoard,
    UdsRestClient,
    parse_tlv_stream,
)


def test_parse_tlv_stream():
    def frame(t, payload):
        return bytes([t]) + len(payload).to_bytes(2, "little") + payload

    buf = frame(1, b"abcd") + frame(2, b"xy") + b"\x03\x05"  # partial tail
    frames, rest = parse_tlv_stream(buf)
    assert frames == [(1, b"abcd"), (2, b"xy")]
    assert rest == b"\x03\x05"
    frames2, rest2 = parse_tlv_stream(rest + b"\x00hello")
    assert frames2 == [(3, b"hello")]
    assert rest2 == b""


def test_uds_rest_client_roundtrip():
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "rest.sock")
    seen = {}

    # Bind/listen in the main thread so the client never races startup.
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(5)
    srv.settimeout(10)

    def serve():
        try:
            while True:
                conn, _ = srv.accept()
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                head, _, body = data.partition(b"\r\n\r\n")
                clen = 0
                for line in head.decode().splitlines():
                    if line.lower().startswith("content-length:"):
                        clen = int(line.split(":")[1])
                while len(body) < clen:
                    body += conn.recv(4096)
                seen["req"] = head.decode().splitlines()[0]
                seen["body"] = body.decode()
                payload = json.dumps({"ok": True}).encode()
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: "
                    + str(len(payload)).encode()
                    + b"\r\n\r\n"
                    + payload
                )
                conn.close()
        except OSError:
            pass
        finally:
            srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    client = UdsRestClient(path)
    code, body = client.post("/preset", {"channels": {}})
    assert code == 200
    assert body == {"ok": True}
    assert seen["req"].startswith("POST /preset")
    assert json.loads(seen["body"]) == {"channels": {}}


def test_legacy_views():
    # Build methods without a live engine: construct bare object.
    board = object.__new__(RustMixingBoard)
    ch = {
        "channels": 2,
        "input": "jack/System:capture_1",
        "outputs": ["jack/System:playback_1"],
        "fader_db": -6.0,
        "soundFuse": 3,
        "effects": [
            {
                "id": "f1",
                "uri": "builtin:fader",
                "inputs": [],
                "params": {"level_db": -6.0, "mix": 1.0},
            },
            {
                "id": "s1",
                "uri": "builtin:send",
                "inputs": [],
                "params": {"level_db": -12.0},
                "destination": "System:playback_3",
            },
            {
                "id": "v1",
                "uri": "builtin:volume",
                "inputs": [],
                "params": {"level_db": -6.02, "mix": 1.0},
            },
            {
                "id": "e1",
                "uri": "https://kaithem.invalid/audio-graph/eq3parametric",
                "inputs": [],
                "params": {"mid_gain": 3.0, "mix": 1.0},
            },
        ],
    }
    view = board._legacy_channel_view("vox", ch)
    assert view["input"] == "System:capture_1"
    assert view["output"] == "System:playback_1"
    types = [e["type"] for e in view["effects"]]
    assert types[0] == "fader"
    assert types[1] == "send"
    assert (
        view["effects"][1]["params"]["*destination"]["value"]
        == "System:playback_3"
    )
    assert types[2] == "volume"
    assert abs(view["effects"][2]["params"]["volume"]["value"] - 0.5) < 0.01
    assert types[3].endswith("eq3parametric")
    assert view["effects"][3]["params"]["mid_gain"]["value"] == 3.0


def test_channel_ids_sorted():
    board = object.__new__(RustMixingBoard)
    board.channels = {"zeta": {}, "alpha": {}, "mid": {}}
    ids = board._channel_ids()
    assert ids == {0: "alpha", 1: "mid", 2: "zeta"}


def test_looks_legacy():
    assert RustMixingBoard._looks_legacy(
        {"vox": {"type": "audio", "effects": [], "fader": -6}}
    )
    assert not RustMixingBoard._looks_legacy(
        {"channels": {"vox": {"channels": 2, "fader_db": -6, "effects": []}}}
    )


def test_resolve_test_ding_default_is_bundled():
    import pytest

    pytest.importorskip("kaithem.src.config")
    path = RustMixingBoard._resolve_test_ding()
    assert path.endswith(DEFAULT_TEST_DING)
    assert os.path.isfile(path)


def test_resolve_test_ding_config_override_and_missing(tmp_path):
    import pytest

    from kaithem.src import config, settings_overrides

    ding = tmp_path / "my-ding.opus"
    ding.write_bytes(b"fake")
    old_paths = config.config.get("audio_paths")
    try:
        config.config["audio_paths"] = [str(tmp_path)]
        settings_overrides.add_val(
            "core/sounds/test_ding", "my-ding.opus", "<test>", 99
        )
        assert RustMixingBoard._resolve_test_ding() == str(ding)

        settings_overrides.add_val(
            "core/sounds/test_ding", str(tmp_path / "nope.opus"), "<test>", 99
        )
        with pytest.raises(RuntimeError, match="not found"):
            RustMixingBoard._resolve_test_ding()

        settings_overrides.add_val(
            "core/sounds/test_ding", "missing-ding.opus", "<test>", 99
        )
        with pytest.raises(RuntimeError, match="not found"):
            RustMixingBoard._resolve_test_ding()
    finally:
        settings_overrides.add_val("core/sounds/test_ding", "", "<test>", 99)
        if old_paths is None:
            config.config.pop("audio_paths", None)
        else:
            config.config["audio_paths"] = old_paths


def test_recorder_name_validation_and_target_dir():
    import pytest

    from kaithem.src import modules_state

    board = object.__new__(RustMixingBoard)
    board.module = "boardmod"
    board.channels = {"vox": {}}
    board.recorders = {"main": {}}

    assert board._check_recorder_name(" lead vox ") == "lead vox"
    with pytest.raises(RuntimeError, match="already exists"):
        board._check_recorder_name("vox")
    with pytest.raises(RuntimeError, match="already exists"):
        board._check_recorder_name("main")
    with pytest.raises(RuntimeError):
        board._check_recorder_name("bad/name")
    with pytest.raises(RuntimeError, match="empty"):
        board._check_recorder_name("  ")

    own = board._recorder_target_dir("main", "")
    assert own.endswith(os.path.join("__filedata__", "media", "recordings", "main"))

    with pytest.raises(RuntimeError, match="unknown target module"):
        board._recorder_target_dir("main", "nosuchmod")

    modules_state.ActiveModules["othermod"] = {}
    try:
        other = board._recorder_target_dir("main", "othermod")
        assert other.endswith(os.path.join("othermod", "__filedata__", "media", "recordings", "main"))
        assert board.recorder_modules() == sorted(
            set(modules_state.ActiveModules) | {"boardmod"}
        )
    finally:
        del modules_state.ActiveModules["othermod"]


def test_recorder_start_stop_paths_and_status(tmp_path):
    import re

    import pytest

    from kaithem.src import modules_state

    posts = []

    class FakeApi:
        def __init__(self):
            self.sent = []

        def send(self, msg):
            self.sent.append(msg)

    class FakeClient:
        def post(self, path, body=None):
            posts.append((path, body))
            if body and body.get("action") == "start":
                return 200, {"ok": True, "recording": True}
            return 200, {"ok": True, "recording": False}

        def get(self, path):
            posts.append((path, None))
            return 200, {"ok": True, "recording": True, "framesWritten": 4800}

    board = object.__new__(RustMixingBoard)
    board.module = "boardmod"
    board.channels = {"vox": {}}
    board.recorders = {
        "Main Mix": {
            "channels": 2,
            "individual_ports": False,
            "inputs": ["channel/vox/output"],
            "input_routes": {},
            "format": "opus_mp4",
            "bitrate_kbps": 128,
            "vbr": True,
            "split_minutes": 0,
            "target_module": "",
        }
    }
    board._recorder_starts = {}
    board.lock = threading.Lock()
    board.api = FakeApi()
    board.client = FakeClient()

    modules_state.external_module_locations["boardmod"] = str(
        tmp_path / "moddir"
    )
    try:
        result = board.recorder_start("Main Mix")
        path = result["path"]
        assert result["startedWall"] > 0
        assert "Main%20Mix" in posts[0][0]
        assert posts[0][1]["action"] == "start"
        assert posts[0][1]["path"] == path
        # recordings/<name>/YYYY/MM/YYYYMMDD-HHMMSS.mp4
        suffix = os.path.join(
            "__filedata__", "media", "recordings", "Main Mix"
        )
        assert suffix in path
        assert re.search(
            r"recordings/Main Mix/\d{4}/\d{2}/\d{8}-\d{6}\.mp4$", path
        )
        assert os.path.isdir(os.path.dirname(path))
        assert "Main Mix" in board._recorder_starts

        with pytest.raises(RuntimeError, match="already recording"):
            board.recorder_start("Main Mix")

        status = board.recorder_status("Main Mix")
        assert status["startedWall"] == result["startedWall"]
        assert "/recorders/Main%20Mix/status" in posts[-1][0]

        stopped = board.recorder_stop("Main Mix")
        assert stopped["ok"] is True
        assert posts[-1][1] == {"action": "stop"}
        assert "Main Mix" not in board._recorder_starts
    finally:
        modules_state.external_module_locations.pop("boardmod", None)
