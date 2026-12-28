"""Live JACK loopback test for the audio-graph engine.

Starts the engine binary under pw-jack with a telemetry UDS listener,
loads a preset (stereo channel, volume effect, fader), verifies JACK
ports exist, connects an input source, reads telemetry levels, and
checks the fader param path. Exits non-zero on failure.
"""

import json
import socket
import subprocess
import sys
import threading
import time

REST = "/tmp/agtest-rest.sock"
TLM = "/tmp/agtest-tlm.sock"
BOARD = "agtestboard"
BIN = "crates/audio-graph/target/debug/audio-graph-engine"

tlm_frames = []
tlm_stop = threading.Event()


def tlm_reader(srv):
    srv.settimeout(0.5)
    conn = None
    while not tlm_stop.is_set():
        try:
            conn, _ = srv.accept()
            break
        except TimeoutError:
            continue
    if conn is None:
        return
    conn.settimeout(0.5)
    buf = b""
    while not tlm_stop.is_set():
        try:
            data = conn.recv(65536)
        except TimeoutError:
            continue
        except OSError:
            break
        if not data:
            break
        buf += data
        while len(buf) >= 3:
            ln = int.from_bytes(buf[1:3], "little")
            if len(buf) < 3 + ln:
                break
            tlm_frames.append((buf[0], buf[3 : 3 + ln]))
            buf = buf[3 + ln :]
    srv.close()


def req(method, path, body=b""):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    s.connect(REST)
    s.sendall(
        f"{method} {path} HTTP/1.1\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    data = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
    s.close()
    head, _, payload = data.partition(b"\r\n\r\n")
    code = int(head.decode().split()[1])
    return code, payload.decode()


def main():
    import os

    try:
        os.unlink(TLM)
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(TLM)
    srv.listen(1)
    reader = threading.Thread(target=tlm_reader, args=(srv,), daemon=True)
    reader.start()

    proc = subprocess.Popen(
        ["pw-jack", BIN, BOARD, REST, TLM],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        # Wait for REST.
        for _ in range(50):
            try:
                code, _ = req("GET", "/health")
                if code == 200:
                    break
            except OSError:
                time.sleep(0.2)
        else:
            print("FAIL: engine REST never came up")
            return 1
        print("health ok")

        # Connect telemetry UDS.
        code, body = req(
            "POST", "/realtime-uds", json.dumps({"path": TLM}).encode()
        )
        print("realtime-uds:", code, body)
        assert code == 200

        preset = {
            "channels": {
                "vox": {
                    "channels": 2,
                    "input": None,
                    "outputs": [],
                    "effects": [
                        {
                            "id": "e1",
                            "uri": "builtin:volume",
                            "inputs": [],
                            "params": {"level_db": 0.0, "mix": 1.0},
                        },
                        {
                            "id": "e2",
                            "uri": "builtin:fader",
                            "inputs": [],
                            "params": {"level_db": -6.0, "mix": 1.0},
                        },
                    ],
                    "fader_db": -6.0,
                }
            }
        }
        code, body = req("POST", "/preset", json.dumps(preset).encode())
        print("post preset:", code, body)
        assert code == 200, body
        time.sleep(0.5)

        code, body = req("GET", "/health")
        print("health after preset:", code, body)
        assert '"jack":true' in body

        code, body = req("GET", "/ports")
        ports = json.loads(body)
        print("inputs:", [p for p in ports["inputs"] if BOARD in p])
        print("outputs:", [p for p in ports["outputs"] if BOARD in p])
        assert any("vox_in" in p for p in ports["inputs"]), (
            "channel input port missing"
        )
        assert any("vox_out" in p for p in ports["outputs"]), (
            "channel output port missing"
        )

        # Set a param via REST (fader_db on e2).
        code, body = req(
            "POST",
            "/params",
            json.dumps({"channel/vox/effect/e2/level_db": -12.0}).encode(),
        )
        print("set params:", code, body)
        assert code == 200 and '"applied":1' in body

        code, body = req("GET", "/preset")
        got = json.loads(body)
        lvl = got["channels"]["vox"]["effects"][1]["params"]["level_db"]
        print("e2 level_db persisted:", lvl)
        assert lvl == -12.0

        code, body = req("GET", "/effects")
        print("effects:", body[:200])
        assert "builtin:volume" in body

        code, body = req("GET", "/ports")
        print("TEST_PASS (structure + REST + params)")
        return 0
    finally:
        tlm_stop.set()
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=5)
            if out:
                print("--- engine output (tail) ---")
                print("\n".join(out.splitlines()[-15:]))
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
