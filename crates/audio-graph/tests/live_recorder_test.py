"""Live recorder test: top-level recorder objects + Split Multichannel.

Preset: vox (stereo) -> volume -> fader -> split-multichannel.
- L = 440 Hz sine, R = silence, fed via JACK.
- "split rec" (note the space, exercising percent-encoded REST paths):
  individual_ports recorder fed from split taps out1/out2 -> Opus MP4.
- "mainrec": combined recorder fed from channel/vox/output -> WAV/BWF.
- Both record ~2 s; verify via ffprobe + decoded RMS (L signal, R silent),
  MP4 creation_time metadata, BEXT chunk, split passthrough at channel out.
- Then mainrec is switched (preset POST) to Ogg/Opus (DATE tag) and MP3
  (timecode tag) for shorter recordings, verified with ffprobe.
"""

import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

REST = "/tmp/agrec-rest.sock"
BIN = "crates/audio-graph/target/debug/audio-graph-engine"
BOARD = "agrecboard"
OUTDIR = tempfile.mkdtemp(prefix="agrec-test-")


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


def ffprobe(path):
    out = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_format", "-show_streams",
            "-of", "json", path,
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, f"ffprobe {path}: {out.stderr}"
    return json.loads(out.stdout)


def all_tags(info):
    """Format + stream tags merged, lower-cased keys (Ogg Vorbis
    comments surface as stream tags; MP4 metadata as format tags)."""
    tags = {}
    for section in (info.get("format", {}), *info.get("streams", [])):
        for key, value in (section.get("tags") or {}).items():
            tags[key.lower()] = value
    return tags


def expected_timecode(epoch_ms):
    """HH:MM:SS:FF (30 fps non-drop, UTC) for an epoch-ms instant —
    the frame number the recorder's tmcd injection should write."""
    total_s, ms = divmod(int(epoch_ms), 1000)
    day_s = total_s % 86400
    return (
        f"{day_s // 3600:02d}:{(day_s // 60) % 60:02d}:{day_s % 60:02d}"
        f":{(ms * 30) // 1000:02d}"
    )


def channel_rms(path):
    import numpy as np

    raw = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", path, "-f", "s16le",
            "-ac", "2", "-ar", "48000", "-",
        ],
        capture_output=True, timeout=60,
    )
    assert raw.returncode == 0, f"ffmpeg decode {path}: {raw.stderr[:400]}"
    data = np.frombuffer(raw.stdout, dtype=np.int16)
    n = (len(data) // 2) * 2
    data = data[:n].reshape(-1, 2).astype(np.float64) / 32768.0
    assert len(data) > 4800, f"decoded too little audio from {path}: {len(data)}"
    return (
        float(np.sqrt(np.mean(data[:, 0] ** 2))),
        float(np.sqrt(np.mean(data[:, 1] ** 2))),
    )


def make_preset(main_format, main_vbr=True):
    return {
        "channels": {
            "vox": {
                "channels": 2,
                "input": None,
                "outputs": [],
                "effects": [
                    {"id": "e1", "uri": "builtin:volume", "inputs": [],
                     "params": {"level_db": 0.0, "mix": 1.0}},
                    {"id": "e2", "uri": "builtin:fader", "inputs": [],
                     "params": {"level_db": 0.0, "mix": 1.0}},
                    {"id": "sp", "uri": "builtin:split-multichannel",
                     "inputs": [], "params": {}},
                ],
                "fader_db": 0.0,
            }
        },
        "recorders": {
            "split rec": {
                "channels": 2,
                "individual_ports": True,
                "inputs": [],
                "input_routes": {
                    "0": ["channel/vox/effect/sp/out1"],
                    "1": ["channel/vox/effect/sp/out2"],
                },
                "format": "opus_mp4",
                "bitrate_kbps": 128,
                "vbr": True,
                "split_minutes": 0,
                "target_module": "",
            },
            "mainrec": {
                "channels": 2,
                "individual_ports": False,
                "inputs": ["channel/vox/output"],
                "input_routes": {},
                "format": main_format,
                "bitrate_kbps": 128,
                "vbr": main_vbr,
                "split_minutes": 0,
                "target_module": "",
            },
        },
    }


def recorder_action(quoted_name, action, path=None):
    body = {"action": action}
    if path:
        body["path"] = path
    return req("POST", f"/recorders/{quoted_name}/action",
               json.dumps(body).encode())


def main():
    proc = subprocess.Popen(
        ["pw-jack", BIN, BOARD, REST, "/tmp/agrec-tlm.sock"],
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

        code, body = req("POST", "/preset",
                         json.dumps(make_preset("wav_bwf")).encode())
        print("post preset:", code, body[:200])
        assert code == 200, body
        time.sleep(0.7)

        import jack
        import numpy as np

        client = jack.Client("rectest")
        src_l = client.outports.register("src_l")
        src_r = client.outports.register("src_r")
        sink_l = client.inports.register("sink_l")
        sink_r = client.inports.register("sink_r")
        sumsq = {"l": 0.0, "r": 0.0, "n": 0}
        lock = threading.Lock()
        phase = [0.0]

        def process(nframes):
            step = 2 * math.pi * 440.0 / client.samplerate
            buf_l = src_l.get_array()
            n = min(nframes, len(buf_l))
            t = phase[0] + np.arange(n) * step
            buf_l[:n] = (0.5 * np.sin(t)).astype(np.float32)
            src_r.get_array()[:] = 0.0
            phase[0] += nframes * step
            in_l = sink_l.get_array()
            in_r = sink_r.get_array()
            with lock:
                m = min(nframes, len(in_l), len(in_r))
                sumsq["l"] += float(np.sum(in_l[:m].astype(np.float64) ** 2))
                sumsq["r"] += float(np.sum(in_r[:m].astype(np.float64) ** 2))
                sumsq["n"] += m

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

        assert connect("rectest:src_l", f"{BOARD}:vox_in:0")
        assert connect("rectest:src_r", f"{BOARD}:vox_in:1")
        assert connect(f"{BOARD}:vox_out:0", "rectest:sink_l")
        assert connect(f"{BOARD}:vox_out:1", "rectest:sink_r")
        time.sleep(1.0)

        # Start both recorders (split rec name exercises %20 decoding).
        mp4_path = os.path.join(OUTDIR, "split.mp4")
        wav_path = os.path.join(OUTDIR, "main.wav")
        code, body = recorder_action("split%20rec", "start", mp4_path)
        print("split start:", code, body[:200])
        assert code == 200, body
        code, body = recorder_action("mainrec", "start", wav_path)
        print("main start:", code, body[:200])
        assert code == 200, body
        time.sleep(2.0)

        code, body = req("GET", "/recorders/split%20rec/status")
        assert code == 200, body
        status = json.loads(body)
        print("split status mid-record:", body[:300])
        assert status["recording"] is True, status
        assert status["framesWritten"] > 40_000, status
        assert status["startedEpochMs"] > 0, status

        code, body = recorder_action("split%20rec", "stop")
        print("split stop:", code, body[:300])
        assert code == 200, body
        split_stats = json.loads(body)
        assert split_stats["segments"][0]["path"] == mp4_path, split_stats
        assert split_stats["frames"] > 40_000, split_stats

        code, body = recorder_action("mainrec", "stop")
        print("main stop:", code, body[:300])
        assert code == 200, body
        main_stats = json.loads(body)
        assert main_stats["frames"] > 40_000, main_stats

        # Split passthrough: channel output still L signal / R silent.
        with lock:
            n_frames = sumsq["n"]
            rms_l = math.sqrt(sumsq["l"] / n_frames) if n_frames else 0.0
            rms_r = math.sqrt(sumsq["r"] / n_frames) if n_frames else 0.0
        print(f"passthrough out rms L={rms_l:.4f} R={rms_r:.4f} n={n_frames}")
        assert rms_l > 0.05 and rms_r < 0.002

        # Opus MP4 via split taps.
        info = ffprobe(mp4_path)
        stream = info["streams"][0]
        tags = all_tags(info)
        print("mp4 probe:", json.dumps(info)[:400])
        assert stream["codec_name"] == "opus", info
        assert stream["channels"] == 2, info
        assert any("mp4" in f or "mov" in f
                   for f in info["format"]["format_name"].split(",")), info
        assert "creation_time" in tags and "T" in tags["creation_time"], tags
        # Literal tmcd track injected post-mux: ffprobe derives the
        # timecode tag from its sample; it must match the segment
        # start instant reported by the engine.
        assert "timecode" in tags, tags
        expected_tc = expected_timecode(
            split_stats["segments"][0]["startEpochMs"]
        )
        print(f"mp4 tmcd timecode={tags['timecode']} expected={expected_tc}")
        assert tags["timecode"] == expected_tc, (tags["timecode"], expected_tc)
        dur = float(info["format"]["duration"])
        assert 1.0 < dur < 4.0, dur
        l_rms, r_rms = channel_rms(mp4_path)
        print(f"mp4 decoded rms L={l_rms:.4f} R={r_rms:.4f}")
        assert l_rms > 0.05 and r_rms < 0.002

        # WAV/BWF via combined recorder.
        info = ffprobe(wav_path)
        stream = info["streams"][0]
        print("wav probe:", json.dumps(info)[:300])
        assert stream["codec_name"] == "pcm_s16le", info
        data = open(wav_path, "rb").read()
        assert b"bext" in data, "BEXT chunk missing"
        assert b"Kaithem" in data, "BEXT originator missing"
        l_rms, r_rms = channel_rms(wav_path)
        print(f"wav decoded rms L={l_rms:.4f} R={r_rms:.4f}")
        assert l_rms > 0.05 and r_rms < 0.002

        # Ogg/Opus round (preset switch while idle).
        code, body = req("POST", "/preset",
                         json.dumps(make_preset("ogg_opus")).encode())
        assert code == 200, body
        time.sleep(0.7)
        ogg_path = os.path.join(OUTDIR, "main.opus")
        code, body = recorder_action("mainrec", "start", ogg_path)
        assert code == 200, body
        time.sleep(1.2)
        code, body = recorder_action("mainrec", "stop")
        assert code == 200, body
        info = ffprobe(ogg_path)
        stream = info["streams"][0]
        tags = all_tags(info)
        print("ogg probe:", json.dumps(info)[:300])
        assert stream["codec_name"] == "opus", info
        assert "ogg" in info["format"]["format_name"], info
        assert "date" in tags, tags

        # MP3 CBR round.
        code, body = req("POST", "/preset",
                         json.dumps(make_preset("mp3", main_vbr=False)).encode())
        assert code == 200, body
        time.sleep(0.7)
        mp3_path = os.path.join(OUTDIR, "main.mp3")
        code, body = recorder_action("mainrec", "start", mp3_path)
        assert code == 200, body
        time.sleep(1.2)
        code, body = recorder_action("mainrec", "stop")
        print("mp3 stop:", code, body[:200])
        assert code == 200, body
        info = ffprobe(mp3_path)
        stream = info["streams"][0]
        tags = all_tags(info)
        print("mp3 probe:", json.dumps(info)[:300])
        assert stream["codec_name"] == "mp3", info
        assert "timecode" in tags, tags

        client.deactivate()
        client.close()
        print(f"RECORDER_LIVE_TEST_PASS files in {OUTDIR}")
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
