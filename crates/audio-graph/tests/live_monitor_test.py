"""Live monitor test: Opus frames over telemetry UDS, lease expiry.

Flow: sine -> Faust-free native chain (volume) -> monitor the
channel output. Asserts:
- /monitor returns messageType >= 128, renewing returns same type
- TLV frames of that type arrive with seq + Opus payloads
- Opus decodes to a 440 Hz sine at plausible level
- After lease lapse (~11 s without renewal), frames stop
"""

import ctypes
import json
import math
import os
import socket
import subprocess
import sys
import threading
import time

REST = "/tmp/agmon-rest.sock"
TLM = "/tmp/agmon-tlm.sock"
BIN = "crates/audio-graph/target/debug/audio-graph-engine"
BOARD = "agmonboard"
frames = []  # (type, payload, monotonic_ts)
stop = threading.Event()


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
            frames.append((buf[0], buf[3 : 3 + ln], time.monotonic()))
            buf = buf[3 + ln :]


def decode_opus(packets, channels=2, rate=48000):
    lib = ctypes.CDLL("libopus.so.0")
    lib.opus_decoder_create.restype = ctypes.c_void_p
    lib.opus_decoder_create.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.opus_decode_float.restype = ctypes.c_int
    lib.opus_decode_float.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_int,
        ctypes.c_int,
    ]
    err = ctypes.c_int(0)
    dec = lib.opus_decoder_create(rate, channels, ctypes.byref(err))
    assert dec, f"decoder create failed {err.value}"
    out = []
    pcm = (ctypes.c_float * (960 * 2))()
    for pkt in packets:
        n = lib.opus_decode_float(dec, pkt, len(pkt), pcm, 960, 0)
        assert n > 0, f"decode failed {n}"
        out.extend(pcm[: n * channels])
    lib.opus_decoder_destroy(dec)
    return out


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
        for _ in range(100):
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

        client = jack.Client("montest")
        src_l = client.outports.register("src_l")
        src_r = client.outports.register("src_r")
        phase = [0.0]

        def process(nframes):
            step = 2 * math.pi * 440.0 / client.samplerate
            for buf in (src_l.get_array(), src_r.get_array()):
                n = min(nframes, len(buf))
                t = phase[0] + np.arange(n) * step
                buf[:n] = (0.5 * np.sin(t)).astype(np.float32)
            phase[0] += nframes * step

        client.set_process_callback(process)
        client.activate()
        for a, b in [
            ("montest:src_l", f"{BOARD}:vox_in:0"),
            ("montest:src_r", f"{BOARD}:vox_in:1"),
        ]:
            for _ in range(20):
                try:
                    client.connect(a, b)
                    break
                except jack.JackError:
                    time.sleep(0.25)

        # Monitor leases.
        code, body = req(
            "POST",
            "/monitor",
            json.dumps(
                {"port": "channel/vox/output", "enabled": True}
            ).encode(),
        )
        print("monitor:", code, body)
        assert code == 200
        mtype = json.loads(body)["messageType"]
        assert 128 <= mtype <= 254
        code, body = req(
            "POST",
            "/monitor",
            json.dumps(
                {"port": "channel/vox/output", "enabled": True}
            ).encode(),
        )
        assert json.loads(body)["messageType"] == mtype, (
            "renewal must return same type"
        )

        time.sleep(3.0)
        mon = [(p, ts) for (t, p, ts) in frames if t == mtype]
        print(f"monitor frames: {len(mon)}")
        assert len(mon) >= 20, "expected >=20 opus frames in 3s"
        seqs = [int.from_bytes(p[:4], "little") for p, _ in mon]
        assert seqs == sorted(seqs) and seqs[0] <= 2, f"seq start {seqs[:3]}"
        packets = [p[4:] for p, _ in mon]
        decoded = decode_opus(packets)
        left = decoded[0::2]
        rms = math.sqrt(sum(x * x for x in left) / len(left)) if left else 0.0
        crossings = sum(1 for a, b in zip(left, left[1:]) if (a < 0) != (b < 0))
        est = crossings / 2.0 / (len(left) / 48000)
        print(f"decoded rms={rms:.4f} est_freq={est:.0f}Hz")
        assert rms > 0.1, f"decoded level {rms}"
        assert 350 < est < 550, f"freq {est}"

        # Lease expiry: stop renewing, wait ~12 s, frames must cease.
        last_before = mon[-1][1]
        print("waiting for lease expiry (12 s)...")
        time.sleep(12.0)
        mon_after = [(p, ts) for (t, p, ts) in frames if t == mtype]
        tail = [ts for _, ts in mon_after if ts > last_before + 10.5]
        print(
            f"frames after expiry window: {len(tail)} (total {len(mon_after)})"
        )
        assert not tail, "monitor frames continued after lease expiry!"

        client.deactivate()
        client.close()
        print("MONITOR_TEST_PASS")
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
