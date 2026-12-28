"""Audio-flow test: sine source -> engine channel -> capture, measure RMS.

Uses the venv's JACK-Client. Engine must already be running with the
preset loaded (vox channel, volume+fader effects), REST at
/tmp/agtest-rest.sock, telemetry listener not required here.
"""

import math
import socket
import subprocess
import sys
import threading
import time

REST = "/tmp/agtest-rest.sock"
BIN = "crates/audio-graph/target/debug/audio-graph-engine"
BOARD = "agflowboard"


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


def main():
    proc = subprocess.Popen(
        ["pw-jack", BIN, BOARD, REST, "/tmp/agflow-tlm-never.sock"],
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
        else:
            print("FAIL engine never up")
            return 1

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
                            "params": {"level_db": 0.0, "mix": 1.0},
                        },
                    ],
                    "fader_db": 0.0,
                }
            }
        }
        import json

        code, body = req("POST", "/preset", json.dumps(preset).encode())
        assert code == 200, body
        time.sleep(0.5)

        import jack

        client = jack.Client("flowtest")
        src_l = client.outports.register("src_l")
        src_r = client.outports.register("src_r")
        sink_l = client.inports.register("sink_l")
        sink_r = client.inports.register("sink_r")
        samples = {"n": 0, "sumsq": 0.0, "blocks": 0}
        lock = threading.Lock()
        phase = [0.0]

        def cb(nframes):
            step = 2 * math.pi * 440.0 / client.samplerate
            out_l = src_l.get_buffer(nframes % 100000) if False else None
            # jack.py callback style: no args; use buffers via callback
            return

        # Use callback with explicit API (jack.py: process callback gets nframes)
        def process(nframes):
            import numpy as np

            buf_l = src_l.get_array()
            buf_r = src_r.get_array()
            n = min(nframes, len(buf_l))
            t = phase[0] + np.arange(n) * (
                2 * math.pi * 440.0 / client.samplerate
            )
            phase[0] += n * (2 * math.pi * 440.0 / client.samplerate)
            v = (0.5 * np.sin(t)).astype(np.float32)
            buf_l[:nframes] = v
            buf_r[:nframes] = v
            in_l = sink_l.get_array()
            in_r = sink_r.get_array()
            with lock:
                for i in range(nframes):
                    samples["sumsq"] += in_l[i] * in_l[i] + in_r[i] * in_r[i]
                    samples["n"] += 1
                samples["blocks"] += 1

        client.set_process_callback(process)
        client.activate()

        # Connect src -> engine vox_in, engine vox_out -> sink.
        def connect(a, b):
            for attempt in range(20):
                try:
                    client.connect(a, b)
                    return True
                except jack.JackError:
                    time.sleep(0.25)
            return False

        ok1 = connect("flowtest:src_l", f"{BOARD}:vox_in:0")
        ok2 = connect("flowtest:src_r", f"{BOARD}:vox_in:1")
        ok3 = connect(f"{BOARD}:vox_out:0", "flowtest:sink_l")
        ok4 = connect(f"{BOARD}:vox_out:1", "flowtest:sink_r")
        print("connects:", ok1, ok2, ok3, ok4)
        assert all([ok1, ok2, ok3, ok4]), "jack connect failed"

        def measure(seconds):
            with lock:
                samples["n"] = 0
                samples["sumsq"] = 0.0
            time.sleep(seconds)
            with lock:
                n = samples["n"]
                ss = samples["sumsq"]
            if n == 0:
                return 0.0
            return math.sqrt(ss / n)

        time.sleep(1.0)  # settle
        rms0 = measure(2.0)  # fader 0 dB, input sine RMS ~0.354/stereo-pair avg
        print(f"rms @0dB: {rms0:.4f}")

        code, body = req(
            "POST",
            "/params",
            json.dumps({"channel/vox/effect/e2/level_db": -20.0}).encode(),
        )
        assert code == 200, body
        time.sleep(0.5)
        rms20 = measure(2.0)
        print(f"rms @-20dB: {rms20:.4f}")

        client.deactivate()
        client.close()
        # sine 0.5 amplitude stereo: per-sample mean square avg over L+R
        # samples counted = 2 per frame; expected rms ~= 0.354 at 0dB.
        if rms0 < 0.15:
            print("FAIL: signal did not flow at 0dB")
            return 1
        if not (rms20 < rms0 * 0.2):
            print(
                f"FAIL: -20dB did not attenuate (0dB={rms0:.4f} -20dB={rms20:.4f})"
            )
            return 1
        print("FLOW_TEST_PASS")
        return 0
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=5)
            if out:
                print("--- engine tail ---")
                print("\n".join(out.splitlines()[-10:]))
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
