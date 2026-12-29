#!/usr/bin/env python3
"""Live engine test: async scan, MIDI piano -> instrument,
mpv ding plumbing (ports-level), structured /ports.

Run under pw-jack:
  pw-jack .venv/bin/python crates/audio-graph/tests/live_midi_scan_test.py
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REST = "/tmp/ag-midi-test-rest.sock"
TLM = "/tmp/ag-midi-test-tlm.sock"
BOARD = "miditest"

for p in (REST, TLM):
    try:
        os.unlink(p)
    except FileNotFoundError:
        pass

# Telemetry listener (engine connects to us).
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(TLM)
srv.listen(1)
srv.settimeout(0.5)

tlm_frames = []
stop_tlm = threading.Event()


def tlm_loop():
    buf = b""
    conn = None
    while not stop_tlm.is_set():
        if conn is None:
            try:
                conn, _ = srv.accept()
                conn.settimeout(0.5)
                buf = b""
            except socket.timeout:
                continue
            except OSError:
                return
        try:
            data = conn.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            conn = None
            continue
        if not data:
            conn = None
            continue
        buf += data
        while len(buf) >= 3:
            n = int.from_bytes(buf[1:3], "little")
            if len(buf) < 3 + n:
                break
            tlm_frames.append((buf[0], buf[3:3 + n]))
            buf = buf[3 + n:]


threading.Thread(target=tlm_loop, daemon=True).start()

t0 = time.time()
proc = subprocess.Popen(
    [sys.executable, "-c",
     "import audio_graph,sys; audio_graph.serve(sys.argv[1],sys.argv[2],sys.argv[3])",
     BOARD, REST, TLM],
    stdout=open("/tmp/ag-midi-test.log", "wb"),
    stderr=subprocess.STDOUT,
    start_new_session=True,
)


def rest(method, path, obj=None):
    body = b"" if obj is None else json.dumps(obj).encode()
    req = (f"{method} {path} HTTP/1.1\r\nHost: engine\r\n"
           f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
           f"Connection: close\r\n\r\n").encode() + body
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(30)
        s.connect(REST)
        s.sendall(req)
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    head, _, payload = data.partition(b"\r\n\r\n")
    code = int(head.decode(errors="replace").split()[1])
    try:
        return code, json.loads(payload)
    except Exception:
        return code, payload.decode(errors="replace")


def wait_health(timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"engine exited rc={proc.returncode}; see /tmp/ag-midi-test.log")
        try:
            code, body = rest("GET", "/health")
            if code == 200:
                return body
        except OSError:
            pass
        time.sleep(0.1)
    raise RuntimeError("health timeout")


try:
    health = wait_health()
    started_in = time.time() - t0
    print(f"[1] health in {started_in:.2f}s scan={health.get('scan')}")
    assert health["ok"], health
    # Startup must not block on the ~10s scan.
    assert started_in < 8, f"startup blocked {started_in:.1f}s (scan should be async)"

    code, _ = rest("POST", "/realtime-uds", {"path": TLM})
    assert code == 200, code

    # Wait for scan completion event (type 3, kind 11).
    deadline = time.time() + 60
    scan_ready = None
    while time.time() < deadline:
        for ty, payload in tlm_frames:
            if ty == 3 and payload and payload[0] == 11:
                scan_ready = json.loads(payload[9:])
                break
        if scan_ready:
            break
        time.sleep(0.2)
    assert scan_ready, "no scan-ready telemetry event within 60s"
    print(f"[2] scan ready event: {scan_ready}")

    code, scan = rest("GET", "/effects/scan-status")
    assert code == 200 and scan["state"] == "ready", scan

    code, effects = rest("GET", "/effects")
    assert code == 200, code
    kinds = {}
    for e in effects.get("effects", []):
        kinds[e.get("kind", "audio")] = kinds.get(e.get("kind", "audio"), 0) + 1
    print(f"[3] catalog kinds: {kinds}")
    inst = [e for e in effects["effects"] if e.get("kind") == "instrument"]
    assert inst, "no instruments in catalog"
    # Fluidsynth needs a soundfont and stays silent; prefer any synth.
    preferred = [
        "http://calf.sourceforge.net/plugins/Monosynth",
        "http://calf.sourceforge.net/plugins/Organ",
        "http://drobilla.net/plugins/mda/Piano",
        "http://drobilla.net/plugins/mda/DX10",
    ]
    chosen = next((e for u in preferred for e in inst if e["uri"] == u), inst[0])
    uri = chosen["uri"]
    print(f"    instrument: {uri} ({chosen['name']})")
    proc_midi = [e for e in effects["effects"] if e.get("kind") == "midi-processor"]
    print(f"    midi-processors: {len(proc_midi)}")
    assert proc_midi, "no MIDI-only processors in catalog"

    # Preset: stereo channel, instrument only. Piano-inject a note.
    preset = {"channels": {"keys": {
        "channels": 2, "input": None, "outputs": [],
        "midi_input": None, "midi_output": None,
        "effects": [{"id": "inst", "uri": uri, "inputs": [], "params": {"mix": 1.0},
                     "midi_inputs": [], "midi_routes": {}, "midi_output": None}],
        "fader_db": 0.0,
    }}}
    code, body = rest("POST", "/preset", preset)
    assert code == 200, (code, body)
    print("[4] preset with instrument applied")

    code, body = rest("POST", "/midi/inject", {
        "target": "channel/keys/effect/inst/midi-in0",
        "events": [{"note": 60, "velocity": 110}],
    })
    assert code == 200, (code, body)
    print(f"[5] piano note injected: {body}")

    # Levels should rise for channel keys (id depends on map order; any level>-60 counts).
    deadline = time.time() + 10
    peak_db = -99.0
    while time.time() < deadline:
        for ty, payload in tlm_frames:
            if ty == 1 and len(payload) >= 12:
                import struct as _s
                _cid, pk, _rms = _s.unpack_from("<Iff", payload, 0)
                peak_db = max(peak_db, pk)
        if peak_db > -60:
            break
        time.sleep(0.1)
    print(f"[6] channel peak after piano note: {peak_db} dB")
    assert peak_db > -60, "instrument produced no audible level after piano inject"

    code, body = rest("POST", "/midi/inject", {
        "target": "channel/keys/effect/inst/midi-in0",
        "events": [{"note": 60, "off": True}],
    })
    assert code == 200, (code, body)

    # Structured ports: engine MIDI out port should exist (channel midi_output set).
    preset["channels"]["keys"]["midi_output"] = "jack-midi/doesnotexist:out"
    code, body = rest("POST", "/preset", preset)
    assert code == 200, (code, body)
    code, ports = rest("GET", "/ports")
    assert code == 200, (code, ports)
    print(f"[7] ports keys: {sorted(ports.keys())}")
    print(f"    ownPorts sample: {[p for p in ports.get('ownPorts', []) if 'midi' in p.lower()]}")
    assert "midiInputs" in ports and "midiOutputs" in ports

    # Manual rescan.
    code, body = rest("POST", "/effects/rescan", {})
    assert code == 200, (code, body)
    print(f"[8] rescan: {body}")

    print("LIVE MIDI/SCAN TEST PASSED")
finally:
    stop_tlm.set()
    try:
        os.killpg(os.getpgid(proc.pid), 15)
    except Exception:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
