"""Telemetry test: level frames arrive while audio flows, at sane dB."""

import json
import math
import os
import socket
import struct
import subprocess
import sys
import threading
import time

REST = "/tmp/agtlm-rest.sock"
TLM = "/tmp/agtlm-tlm.sock"
BIN = "crates/audio-graph/target/debug/audio-graph-engine"
BOARD = "agtlmboard"
frames = []
stop = threading.Event()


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
    return int(head.decode().split()[1]), payload.decode()


def reader(srv):
    srv.settimeout(0.5)
    conn = None
    while not stop.is_set():
        try:
            conn, _ = srv.accept()
            break
        except TimeoutError:
            continue
    if conn is None:
        return
    conn.settimeout(0.5)
    buf = b""
    while not stop.is_set():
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
            frames.append((buf[0], buf[3 : 3 + ln]))
            buf = buf[3 + ln :]


def main():
    try:
        os.unlink(TLM)
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(TLM)
    srv.listen(1)
    threading.Thread(target=reader, args=(srv,), daemon=True).start()

    proc = subprocess.Popen(
        ["pw-jack", BIN, BOARD, REST, TLM],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        for _ in range(50):
            try:
                code, _ = req("GET", "/health")
                if code == 200:
                    break
            except OSError:
                time.sleep(0.2)
        code, body = req(
            "POST", "/realtime-uds", json.dumps({"path": TLM}).encode()
        )
        assert code == 200, body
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
                        }
                    ],
                    "fader_db": 0.0,
                }
            }
        }
        code, body = req("POST", "/preset", json.dumps(preset).encode())
        assert code == 200, body
        time.sleep(0.5)

        import jack
        import numpy as np

        client = jack.Client("tlmtest")
        src = client.outports.register("src")
        phase = [0.0]

        def process(nframes):
            buf = src.get_array()
            n = min(nframes, len(buf))
            t = phase[0] + np.arange(n) * (
                2 * math.pi * 440.0 / client.samplerate
            )
            phase[0] += n * (2 * math.pi * 440.0 / client.samplerate)
            buf[:n] = (0.5 * np.sin(t)).astype(np.float32)

        client.set_process_callback(process)
        client.activate()
        for attempt in range(20):
            try:
                client.connect("tlmtest:src", f"{BOARD}:vox_in:0")
                break
            except jack.JackError:
                time.sleep(0.25)
        for attempt in range(20):
            try:
                client.connect("tlmtest:src", f"{BOARD}:vox_in:1")
                break
            except jack.JackError:
                time.sleep(0.25)

        time.sleep(3.0)
        client.deactivate()
        client.close()
        levels = [
            (struct.unpack_from("<Iff", p, 0))
            for (t, p) in frames
            if t == 1 and len(p) >= 12
        ]
        print(f"level frames received: {len(levels)}")
        for cid, peak_db, rms_db in levels[-5:]:
            print(f"  ch={cid} peak={peak_db:.1f}dB rms={rms_db:.1f}dB")
        if not levels:
            print("FAIL: no level frames")
            return 1
        peaks = [p for _, p, _ in levels]
        # sine 0.5 amplitude -> peak -6 dB; allow wide tolerance
        if not any(-12.0 < p < -2.0 for p in peaks):
            print(f"FAIL: peaks not near -6dB: {peaks[:5]}")
            return 1
        print("TELEMETRY_TEST_PASS")
        return 0
    finally:
        stop.set()
        proc.terminate()
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
