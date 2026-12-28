"""Live LV2 test: catalog via REST, flow sine through a real LV2 plugin.

Picks the first supported stereo LV2 effect from GET /effects,
builds a preset with it, flows 440 Hz, checks output signal exists,
writes one manifest control by symbol, and checks a meter frame type
may or may not arrive (informational).
"""

import json
import math
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

REST = "/tmp/aglv2-rest.sock"
BIN = "crates/audio-graph/target/debug/audio-graph-engine"
BOARD = "aglv2board"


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
        ["pw-jack", BIN, BOARD, REST, "/tmp/aglv2-tlm.sock"],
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

        code, body = req("GET", "/effects")
        assert code == 200, body
        effects = json.loads(body)["effects"]
        lv2 = [e for e in effects if e.get("source") == "lv2"]
        print(f"catalog entries: {len(effects)} (lv2: {len(lv2)})")
        assert lv2, "no LV2 effects in catalog"

        # Prefer a stereo gain plugin so param writes audibly matter.
        chosen = None
        for e in lv2:
            if e.get("uri") == "http://calf.sourceforge.net/plugins/Compressor":
                chosen = e
                break
        if chosen is None:
            for e in lv2:
                if (
                    e.get("audioIn") == 2
                    and e.get("audioOut") == 2
                    and "gain" in e.get("name", "").lower()
                ):
                    chosen = e
                    break
        if chosen is None:
            for e in lv2:
                if e.get("audioIn") == 2 and e.get("audioOut") == 2:
                    chosen = e
                    break
        if chosen is None:
            chosen = lv2[0]
        uri = chosen["uri"]
        print(f"chosen: {uri} ({chosen.get('name')})")

        # Manifest via query route.
        q = urllib.parse.quote(uri, safe="")
        code, body = req("GET", f"/effects/manifest?uri={q}")
        assert code == 200, body
        manifest = json.loads(body)
        print(
            f"manifest controls: {[c.get('symbol') for c in manifest.get('controls', [])][:8]}"
        )
        assert manifest.get("uri") == uri

        preset = {
            "channels": {
                "vox": {
                    "channels": 2,
                    "input": None,
                    "outputs": [],
                    "effects": [
                        {
                            "id": "e1",
                            "uri": uri,
                            "inputs": [],
                            "params": {"mix": 1.0},
                        }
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

        client = jack.Client("lv2test")
        src_l = client.outports.register("src_l")
        src_r = client.outports.register("src_r")
        sink_l = client.inports.register("sink_l")
        sink_r = client.inports.register("sink_r")
        samples = {"n": 0, "sumsq": 0.0}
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

        assert connect("lv2test:src_l", f"{BOARD}:vox_in:0")
        assert connect("lv2test:src_r", f"{BOARD}:vox_in:1")
        assert connect(f"{BOARD}:vox_out:0", "lv2test:sink_l")
        assert connect(f"{BOARD}:vox_out:1", "lv2test:sink_r")

        def measure(seconds):
            with lock:
                samples["n"] = 0
                samples["sumsq"] = 0.0
            time.sleep(seconds)
            with lock:
                n, ss = samples["n"], samples["sumsq"]
            return math.sqrt(ss / n) if n else 0.0

        time.sleep(1.0)
        rms = measure(2.0)
        print(f"rms through LV2: {rms:.4f}")

        # Write a manifest slider by symbol (first non-mix slider).
        slider = next(
            (
                c
                for c in manifest.get("controls", [])
                if c.get("widget") == "slider" and c.get("symbol") != "mix"
            ),
            None,
        )
        if slider:
            mid = (slider.get("min", 0.0) + slider.get("max", 1.0)) / 2
            addr = f"channel/vox/effect/e1/{slider['symbol']}"
            code, body = req(
                "POST", "/params", json.dumps({addr: mid}).encode()
            )
            print(f"set {addr}={mid}:", code, body[:150])
            assert code == 200
            rms2 = measure(2.0)
            print(f"rms after param write: {rms2:.4f}")

        if slider and chosen and "compressor" in chosen.get("name", "").lower():
            # Target a gain-like control if present; else first slider.
            # Ensure bypass off so the wet path is fully in circuit.
            code, body = req(
                "POST",
                "/params",
                json.dumps({"channel/vox/effect/e1/bypass": 0.0}).encode(),
            )
            assert code == 200, body
            time.sleep(0.3)
            gs = next(
                (
                    c
                    for c in manifest.get("controls", [])
                    if c.get("symbol") == "level_in"
                ),
                slider,
            )
            lo = gs.get("min", 0.0)
            addr = f"channel/vox/effect/e1/{gs['symbol']}"
            code, body = req("POST", "/params", json.dumps({addr: lo}).encode())
            assert code == 200, body
            rms_min = measure(2.0)
            print(f"rms at slider min ({lo}): {rms_min:.4f} (was {rms:.4f})")
            if not (rms_min < rms * 0.5):
                print("FAIL: gain control did not attenuate")
                return 1

        client.deactivate()
        client.close()
        if rms < 1e-4:
            print("FAIL: no signal through LV2 plugin")
            return 1
        print("LV2_FLOW_TEST_PASS")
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
