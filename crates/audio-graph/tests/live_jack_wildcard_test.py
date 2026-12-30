"""Live JACK wildcard test: `Client:*` channel input/output expansion.

Phase A (stereo zip): source client ports FL (440 Hz) / FR (880 Hz)
feed a stereo channel via input `jack/<src>:*`; channel outputs go to
sink client via `jack/<sink>:*`. Sink FL must carry ~440 Hz and FR
~880 Hz (canonical ordering, not enumeration order).

Phase B (mono sum + fan-out): a mono channel with the same wildcard
input sums both source ports down, and its wildcard output fans the
single channel port out to both sink ports (identical buffers, RMS
of the summed sines).
"""

import json
import math
import socket
import subprocess
import sys
import threading
import time

BIN = "crates/audio-graph/target/debug/audio-graph-engine"


def req(rest, method, path, body=b""):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(30)
    s.connect(rest)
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


def peak_freq(samples, sample_rate):
    import numpy as np

    if len(samples) < 4096:
        return 0.0
    spec = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
    freqs = np.fft.rfftfreq(len(samples), 1.0 / sample_rate)
    return float(freqs[int(np.argmax(spec[1:])) + 1])


def run_phase(board, rest, preset, src_name, sink_name):
    """Start engine + source/sink JACK clients, measure sink buffers
    for 1.5 s. Returns (sink_buffers dict FL/FR -> np array, sr)."""
    import jack
    import numpy as np

    # Clients first, so engine reconcile sees their ports at preset time
    # (the periodic ensure_connections would also get there within ~1 s).
    src = jack.Client(src_name)
    # Register FR before FL: ordering must come from the wildcard
    # expansion algorithm, not port enumeration/registration order.
    src_fr = src.outports.register("FR")
    src_fl = src.outports.register("FL")
    sink = jack.Client(sink_name)
    sink_fl = sink.inports.register("FL")
    sink_fr = sink.inports.register("FR")

    lock = threading.Lock()
    bufs = {"FL": [], "FR": []}
    phase = [0.0]

    def src_process(nframes):
        sr = src.samplerate
        step_l = 2 * math.pi * 440.0 / sr
        step_r = 2 * math.pi * 880.0 / sr
        n = min(nframes, len(src_fl.get_array()))
        t = phase[0] + np.arange(n) * step_l
        src_fl.get_array()[:n] = (0.5 * np.sin(t)).astype(np.float32)
        phase[0] += nframes * step_l
        # FR phase tracked implicitly (same block count): compute from
        # the FL phase scaled by the frequency ratio.
        t_r = phase[0] * 2.0 + np.arange(n) * step_r - nframes * step_l
        src_fr.get_array()[:n] = (0.5 * np.sin(t_r)).astype(np.float32)

    def sink_process(nframes):
        with lock:
            bufs["FL"].append(np.array(sink_fl.get_array()[:nframes], dtype=np.float64).copy())
            bufs["FR"].append(np.array(sink_fr.get_array()[:nframes], dtype=np.float64).copy())

    src.set_process_callback(src_process)
    sink.set_process_callback(sink_process)
    src.activate()
    sink.activate()

    proc = subprocess.Popen(
        ["pw-jack", BIN, board, rest, f"/tmp/{board}-tlm.sock"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        for _ in range(100):
            try:
                code, _ = req(rest, "GET", "/health")
                if code == 200:
                    break
            except OSError:
                time.sleep(0.2)
        else:
            raise AssertionError("engine never up")
        code, body = req(rest, "POST", "/preset", json.dumps(preset).encode())
        assert code == 200, body
        time.sleep(1.5)  # settle: reconcile + periodic ensure wiring
        with lock:
            bufs["FL"] = []
            bufs["FR"] = []
        time.sleep(1.5)
        with lock:
            out = {
                k: np.concatenate(v) if v else np.array([])
                for k, v in bufs.items()
            }
        return out, src.samplerate
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=5)
            if out:
                print("--- engine tail ---")
                print("\n".join(out.splitlines()[-5:]))
        except subprocess.TimeoutExpired:
            proc.kill()
        src.deactivate()
        src.close()
        sink.deactivate()
        sink.close()


def fader():
    return {"id": "f1", "uri": "builtin:fader", "inputs": [],
            "params": {"level_db": 0.0, "mix": 1.0}}


def main():
    import numpy as np

    failures = []

    def check(label, cond, extra=""):
        print(f"{'PASS' if cond else 'FAIL'}: {label} {extra}", flush=True)
        if not cond:
            failures.append(label)

    # Phase A: stereo zip via wildcards on both sides.
    preset_a = {
        "channels": {
            "vox": {
                "channels": 2,
                "input": "jack/wsrcA:*",
                "outputs": ["jack/wsnkA:*"],
                "effects": [fader()],
                "fader_db": 0.0,
            }
        }
    }
    bufs, sr = run_phase("agwildA", "/tmp/agwild-a-rest.sock", preset_a, "wsrcA", "wsnkA")
    fl_hz = peak_freq(bufs["FL"], sr)
    fr_hz = peak_freq(bufs["FR"], sr)
    print(f"phase A sink peaks: FL={fl_hz:.0f}Hz FR={fr_hz:.0f}Hz", flush=True)
    check("stereo zip FL carries 440", 400 < fl_hz < 480, f"{fl_hz:.0f}")
    check("stereo zip FR carries 880", 800 < fr_hz < 960, f"{fr_hz:.0f}")

    # Phase B: mono sum down + fan out.
    preset_b = {
        "channels": {
            "mono1": {
                "channels": 1,
                "input": "jack/wsrcB:*",
                "outputs": ["jack/wsnkB:*"],
                "effects": [fader()],
                "fader_db": 0.0,
            }
        }
    }
    bufs, sr = run_phase("agwildB", "/tmp/agwild-b-rest.sock", preset_b, "wsrcB", "wsnkB")
    n = min(len(bufs["FL"]), len(bufs["FR"]))
    fl, fr = bufs["FL"][-n:], bufs["FR"][-n:]
    rms_fl = float(np.sqrt(np.mean(fl**2))) if n else 0.0
    rms_fr = float(np.sqrt(np.mean(fr**2))) if n else 0.0
    corr = float(np.corrcoef(fl, fr)[0, 1]) if n > 4096 else 0.0
    print(
        f"phase B mono: rms FL={rms_fl:.3f} FR={rms_fr:.3f} corr={corr:.3f}",
        flush=True,
    )
    # Sum of two 0.5-amp sines has RMS 0.5 (a single one would be 0.354).
    check("mono sum RMS ~0.5", rms_fl > 0.42 and rms_fr > 0.42, f"{rms_fl:.3f}/{rms_fr:.3f}")
    check("mono fan-out identical", corr > 0.9, f"{corr:.3f}")

    print("RESULT:", "ALL_PASS" if not failures else f"FAILURES={failures}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
