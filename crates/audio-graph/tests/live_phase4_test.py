"""Live Phase 4 test: Faust chain + Bungee pitch + recorder actions.

Preset: vox -> eq3p (Faust) -> pitch-bungee -> recorder -> fader.
- 440 Hz sine in; RMS out with pitch 0 (sanity)
- pitch +12 semitones via /params: zero-crossing estimate ~880 Hz at sink
- recorder: record-start, 1.5 s of audio, record-stop; WAV exists with
  plausible size/frames
"""

import json
import math
import os
import socket
import subprocess
import sys
import threading
import time

REST = "/tmp/agp4-rest.sock"
BIN = "crates/audio-graph/target/debug/audio-graph-engine"
BOARD = "agp4board"
WAV = "/tmp/agp4-rec.wav"
FAUST_EQ3P = "https://kaithem.invalid/audio-graph/eq3parametric"
PITCH = "https://kaithem.invalid/audio-graph/pitch-bungee"
RECORDER = "builtin:recorder"


def req(method, path, body=b""):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(30)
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


def main():
    proc = subprocess.Popen(
        ["pw-jack", BIN, BOARD, REST, "/tmp/agp4-tlm.sock"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        for _ in range(100):
            try:
                code, _ = req("GET", "/health")
                if code == 200:
                    break
            except OSError:
                time.sleep(0.2)
        else:
            print("FAIL engine never up")
            return 1

        # Faust URIs present in catalog?
        code, body = req("GET", "/effects")
        effects = json.loads(body)["effects"]
        faust = [e for e in effects if e.get("source") == "faust"]
        print(f"faust effects in catalog: {len(faust)}")
        assert len(faust) >= 10, faust
        assert any(e["uri"] == PITCH for e in effects), "pitch missing"

        preset = {
            "channels": {
                "vox": {
                    "channels": 2,
                    "input": None,
                    "outputs": [],
                    "effects": [
                        {
                            "id": "e1",
                            "uri": FAUST_EQ3P,
                            "inputs": [],
                            "params": {"mid_gain": 6.0, "mix": 1.0},
                        },
                        {
                            "id": "e2",
                            "uri": PITCH,
                            "inputs": [],
                            "params": {"semitones": 0.0, "mix": 1.0},
                        },
                        {
                            "id": "e3",
                            "uri": RECORDER,
                            "inputs": [],
                            "params": {"mix": 1.0},
                        },
                        {
                            "id": "e4",
                            "uri": "builtin:fader",
                            "inputs": [],
                            "params": {"level_db": 0.0, "mix": 1.0},
                        },
                    ],
                    "fader_db": 0.0,
                }
            }
        }
        code, body = req("POST", "/preset", json.dumps(preset).encode())
        print("post preset:", code, body[:200])
        assert code == 200, body
        time.sleep(0.7)

        import jack
        import numpy as np

        client = jack.Client("p4test")
        src_l = client.outports.register("src_l")
        src_r = client.outports.register("src_r")
        sink_l = client.inports.register("sink_l")
        sink_r = client.inports.register("sink_r")
        samples = {"n": 0, "sumsq": 0.0}
        stream = {"buf": []}
        lock = threading.Lock()
        phase = [0.0]

        def process(nframes):
            step = 2 * math.pi * 440.0 / client.samplerate
            for buf in (src_l.get_array(), src_r.get_array()):
                n = min(nframes, len(buf))
                t = phase[0] + np.arange(n) * step
                buf[:n] = (0.5 * np.sin(t)).astype(np.float32)
            phase[0] += nframes * step
            in_l = sink_l.get_array()
            in_r = sink_r.get_array()
            with lock:
                for i in range(min(nframes, len(in_l), len(in_r))):
                    samples["sumsq"] += (
                        float(in_l[i]) ** 2 + float(in_r[i]) ** 2
                    )
                    samples["n"] += 1
                stream["buf"].append(
                    np.array(in_l[:nframes], dtype=np.float32).copy()
                )

        client.set_process_callback(process)
        client.activate()

        def connect(a, b):
            for _ in range(20):
                try:
                    client.connect(a, b)
                    return True
                except jack.JackError:
                    time.sleep(0.25)
            return False

        assert connect("p4test:src_l", f"{BOARD}:vox_in:0")
        assert connect("p4test:src_r", f"{BOARD}:vox_in:1")
        assert connect(f"{BOARD}:vox_out:0", "p4test:sink_l")
        assert connect(f"{BOARD}:vox_out:1", "p4test:sink_r")

        def measure(seconds):
            with lock:
                samples["n"] = 0
                samples["sumsq"] = 0.0
                stream["buf"] = []
            time.sleep(seconds)
            with lock:
                n, ss = samples["n"], samples["sumsq"]
                buf = (
                    np.concatenate(stream["buf"])
                    if stream["buf"]
                    else np.array([])
                )
            rms = math.sqrt(ss / n) if n else 0.0
            # zero-crossing freq estimate on last 0.5 s
            sr = client.samplerate
            seg = buf[-sr // 2 :] if len(buf) > sr // 2 else buf
            crossings = int(np.sum(np.diff(np.signbit(seg.astype(np.float64)))))
            est = crossings / 2.0 / (len(seg) / sr) if len(seg) else 0.0
            return rms, est

        time.sleep(1.5)  # Bungee latency prime + settle
        rms0, f0 = measure(2.0)
        print(f"pitch 0st: rms={rms0:.4f} est={f0:.0f}Hz")
        assert rms0 > 0.05

        code, body = req(
            "POST",
            "/params",
            json.dumps({"channel/vox/effect/e2/semitones": 12.0}).encode(),
        )
        assert code == 200, body
        time.sleep(2.5)  # allow Bungee latency flush
        rms12, f12 = measure(2.0)
        print(f"pitch +12st: rms={rms12:.4f} est={f12:.0f}Hz")
        if not (700.0 < f12 < 1100.0):
            print(f"FAIL: pitched freq estimate {f12}")
            return 1

        # Recorder actions.
        try:
            os.unlink(WAV)
        except FileNotFoundError:
            pass
        code, body = req(
            "POST",
            "/channels/vox/effects/e3/action",
            json.dumps({"action": "record-start", "path": WAV}).encode(),
        )
        print("record-start:", code, body[:200])
        assert code == 200, body
        time.sleep(1.5)
        code, body = req(
            "POST",
            "/channels/vox/effects/e3/action",
            json.dumps({"action": "record-stop"}).encode(),
        )
        print("record-stop:", code, body[:300])
        assert code == 200, body
        stats = json.loads(body)
        assert stats["frames"] > 20_000, stats
        assert os.path.isfile(WAV)
        size = os.path.getsize(WAV)
        exp = 44 + stats["frames"] * 2 * 2
        print(f"wav size={size} expected~{exp} frames={stats['frames']}")
        assert size >= exp - 4096

        client.deactivate()
        client.close()
        print("PHASE4_LIVE_TEST_PASS")
        return 0
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=5)
            if out:
                print("--- engine tail ---")
                print("\n".join(out.splitlines()[-8:]))
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
