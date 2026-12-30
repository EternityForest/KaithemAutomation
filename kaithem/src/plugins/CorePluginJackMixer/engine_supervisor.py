# SPDX-License-Identifier: GPL-3.0-or-later
"""Rust engine supervisor: one audio-graph subprocess per mixing board.

The engine (crates/audio-graph) exposes REST over a Unix socket and
pushes realtime telemetry (levels/meters/monitor Opus) as TLV frames
over a second Unix socket. This module owns the subprocess lifecycle,
proxies legacy board commands to engine REST calls, mirrors levels
into TagPoints (with the legacy beat detector), and presents the
same surface the old GStreamer MixingBoard had (api sends, channels
dict, resourcedata presets) so routes and the legacy UI keep working
during migration.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Any

import structlog
from scullery import workers

from kaithem.src import (
    apps_page,
    directories,
    modules_state,
    settings_overrides,
    tagpoints,
    widgets,
)
from kaithem.src.plugins.CorePluginJackMixer import legacy_translate

log = structlog.get_logger("system.mixer.engine")

DEFAULT_TEST_DING = "72127__kizilsungur__sweetalertsound3.opus"

settings_overrides.set_description(
    "core/sounds/test_ding",
    "Sound played by the mixer test-ding buttons "
    "(absolute path, or relative to the audio_paths entries)",
)

TLV_LEVEL = 1
TLV_METER = 2
TLV_EVENT = 3

# Telemetry EVENT kinds (engine -> supervisor -> browser pushes).
EVENT_SCAN_STARTED = 10
EVENT_SCAN_READY = 11
EVENT_SCAN_FAILED = 12


class UdsRestClient:
    """Minimal HTTP/1.1 client over a Unix domain socket."""

    def __init__(self, path: str, timeout: float = 30.0):
        self.path = path
        self.timeout = timeout

    def request(
        self, method: str, path: str, obj: Any = None
    ) -> tuple[int, Any]:
        body = b"" if obj is None else json.dumps(obj).encode()
        req = (
            f"{method} {path} HTTP/1.1\r\nHost: engine\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode() + body
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(self.timeout)
            s.connect(self.path)
            s.sendall(req)
            data = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        head, _, payload = data.partition(b"\r\n\r\n")
        status = int(head.decode(errors="replace").split()[1])
        if not payload:
            return status, None
        try:
            return status, json.loads(payload)
        except json.JSONDecodeError:
            return status, payload.decode(errors="replace")

    def get(self, path: str) -> tuple[int, Any]:
        return self.request("GET", path)

    def post(self, path: str, obj: Any = None) -> tuple[int, Any]:
        return self.request("POST", path, obj)

    def delete(self, path: str) -> tuple[int, Any]:
        return self.request("DELETE", path)


def parse_tlv_stream(buf: bytes) -> tuple[list[tuple[int, bytes]], bytes]:
    """Parse complete TLV frames ([type:u8][len:u16le][payload]).

    Returns (frames, remainder)."""
    frames: list[tuple[int, bytes]] = []
    while len(buf) >= 3:
        ln = int.from_bytes(buf[1:3], "little")
        if len(buf) < 3 + ln:
            break
        frames.append((buf[0], buf[3 : 3 + ln]))
        buf = buf[3 + ln :]
    return frames, buf


class BeatDetector:
    """Legacy beat detector (rms dB -> beats tag), behavior-compatible."""

    def __init__(self, name: str):
        self.last_beat = time.time()
        self.peaks: float = 0
        self.avg: float = 0
        self.tc = 1 / 20
        self.sens = 0.75
        self.sens_fast = 0.83
        self.tag = tagpoints.Tag(f"/jackmixer/channels/{name}.beats")

    def update(self, db: float):
        now = time.time()
        x = now - self.last_beat
        if x > 0.05:
            self.peaks = max(db, self.peaks * (1 - (x * self.tc)))
            self.avg = db * (1 - (x * self.tc)) + self.avg * (x * self.tc)
            if (
                db > (self.avg + (self.peaks - self.avg) * self.sens)
                and x > 0.16
            ):
                self.last_beat = now
                self.tag.value = now


class ChannelTags:
    """TagPoints for one channel (level mirror, writable fader, beats)."""

    def __init__(self, board: RustMixingBoard, name: str):
        self.board = board
        self.name = name
        safe = name
        self.level = tagpoints.Tag(f"/jackmixer/channels/{safe}.level")
        self.level.min = -90
        self.level.max = 3
        self.level.hi = -3
        self.level.unit = "dB"
        self.level.writable = False
        self.level.expose("view_status")
        self.level.value = -90

        self.fader = tagpoints.Tag(f"/jackmixer/channels/{safe}.fader")
        self.fader.max = 20
        self.fader.min = -60
        self.fader.lo = -59
        self.fader.hi = 3
        self.fader.unit = "dB"
        self.fader.expose("view_status")
        self.fader.subscribe(self._on_fader)

        self.beats = BeatDetector(safe)
        self._subscribed = True

    def _on_fader(self, level, t, a):
        try:
            self.board.set_fader_db(self.name, float(level))
        except Exception:
            log.exception("fader tag handler failed")

    def close(self):
        try:
            self.fader.unsubscribe(self._on_fader)
        except Exception:
            pass


class RustMixingBoard:
    """Supervisor + legacy-compatible board facade over one engine."""

    def __init__(self, module: str, resource: str, data=None, **kwargs):
        self.module = module
        self.resource = resource
        self.key = f"{module}:{resource}"
        self.resourcedata: modules_state.ResourceDictType = data or {
            "presets": {}
        }
        modules_state.mutable_copy_resource(self.resourcedata)
        if "presets" not in self.resourcedata:
            self.resourcedata["presets"] = {}

        self.api = widgets.APIWidget()
        self.api.require("system_admin")

        # Apps-page entry (legacy parity: boards appear under Apps).
        # Construction can fail for modules not (yet) in ActiveModules
        # (e.g. unit-test harnesses); the board must still come up.
        self.app = None
        try:
            self.app = apps_page.App(
                f"{module}:{resource}",
                f"{resource}",
                f"/settings/mixer/{module}:{resource}",
                module=module,
                resource=resource,
            )
            self.app.footer = "Mixing Board"
            apps_page.add_app(self.app)
        except Exception:
            log.exception("failed to register mixer app page")

        # Legacy-visible channel dicts (new-format preset channels plus
        # Python-only side keys: soundFuse, label_image).
        self.channels: dict[str, dict[str, Any]] = {}
        # Mirror of preset["recorders"] (engine is source of truth).
        self.recorders: dict[str, dict[str, Any]] = {}
        # name -> {"wall": epoch float, "path": first segment path}
        # for recorders currently recording (Python-side clock).
        self._recorder_starts: dict[str, dict[str, Any]] = {}
        self.channel_tags: dict[str, ChannelTags] = {}
        self.channel_status: dict[str, str] = {}
        self.loaded_preset = "default"
        self.running = True
        self.lock = threading.RLock()

        digest = hashlib.sha256(self.key.encode()).hexdigest()[:12]
        from kaithem.src import directories

        sock_dir = os.path.join(directories.vardir, "mixer-engines")
        os.makedirs(sock_dir, exist_ok=True)
        self.rest_path = os.path.join(sock_dir, f"{digest}-rest.sock")
        self.tlm_path = os.path.join(sock_dir, f"{digest}-tlm.sock")
        self.client = UdsRestClient(self.rest_path)

        self.proc: subprocess.Popen | None = None
        self.tlm_server: socket.socket | None = None
        self.tlm_thread: threading.Thread | None = None
        self.restart_count = 0
        self._monitor_latest: dict[int, bytes] = {}
        self._monitor_lock = threading.Lock()
        # Last known LV2 scan status from the engine (dict shape
        # mirrors the engine's ScanStatus JSON).
        self._scan_status: dict[str, Any] = {"state": "idle"}
        # Active mpv ding processes: channel -> (proc, connections).
        self._dings: dict[
            str, tuple[subprocess.Popen, list[tuple[str, str]]]
        ] = {}
        self._ding_lock = threading.Lock()
        self._ding_counter = 0

        self.api.attach(self.f)

        workers.do(self._start_async)

    # -- lifecycle -----------------------------------------------------

    def _engine_cmd(self) -> list[str]:
        board_jack_name = (
            "".join(
                c if (c.isalnum() or c in "_-") else "_" for c in self.resource
            )
            or "mixer"
        )
        inner = [
            sys.executable,
            "-c",
            "import audio_graph,sys; audio_graph.serve(sys.argv[1],sys.argv[2],sys.argv[3])",
            board_jack_name,
            self.rest_path,
            self.tlm_path,
        ]
        if (
            os.environ.get("KAITHEM_AUDIO_API", "pipewire").lower()
            == "pipewire"
        ):
            return ["pw-jack", *inner]
        return inner

    def _start_async(self):
        with self.lock:
            if not self.running:
                return
            try:
                self._start_locked()
            except Exception as e:
                log.exception("mixer engine start failed")
                self._push_status_all(
                    f"engine failed to start: {e} (log: {self.rest_path}.log)"
                )
                self._schedule_restart()

    def _start_locked(self, preset: dict | None = None):
        if getattr(self, "_starting", False):
            return
        if self.proc is not None and self.proc.poll() is None:
            return
        self._starting = True
        try:
            self._start_locked_inner(preset)
        finally:
            self._starting = False

    def _start_locked_inner(self, preset: dict | None = None):
        self._effect_types_cache = None
        # Telemetry listener (engine connects to us).
        try:
            os.unlink(self.tlm_path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.tlm_path)
        srv.listen(1)
        srv.settimeout(0.5)
        self.tlm_server = srv

        try:
            os.unlink(self.rest_path)
        except FileNotFoundError:
            pass
        # Engine output goes to a per-board log file: an undrained
        # PIPE deadlocks the engine once JACK/lilv warnings fill it.
        log_path = self.rest_path + ".log"
        log_file = open(log_path, "ab", buffering=0)  # noqa: SIM115 - deliberately long-lived
        self._engine_log_file = log_file
        self.proc = subprocess.Popen(
            self._engine_cmd(),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        # Wait for health (catalog load can take seconds).
        deadline = time.time() + 60
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"engine exited early rc={self.proc.returncode} (see {log_path})"
                )
            try:
                code, _ = self.client.get("/health")
                if code == 200:
                    break
            except OSError:
                time.sleep(0.25)
        else:
            raise RuntimeError("engine health timeout")

        code, _ = self.client.post("/realtime-uds", {"path": self.tlm_path})
        if code != 200:
            log.warning("telemetry connect failed", code=code)

        self.tlm_thread = threading.Thread(
            target=self._tlm_loop,
            name=f"mixer-tlm-{self.resource}",
            daemon=True,
        )
        self.tlm_thread.start()

        # Apply the desired preset (explicit or the stored initial one).
        if preset is None:
            preset = self._desired_preset()
        self._apply_preset(preset)
        self.restart_count = 0
        # Any in-flight recording died with the old engine process.
        self._recorder_starts.clear()
        for name in self.channels:
            self._push_status(name, "running")
        self.send_state()
        log.info("mixer engine started", board=self.key)

    def _desired_preset(self) -> dict:
        """The preset the engine should run: last applied/intended
        preset if we have one, else the stored initial preset."""
        existing = getattr(self, "_desired", None)
        if existing is not None:
            return existing
        return self._initial_preset()

    def _schedule_restart(self):
        if not self.running:
            return
        self.restart_count += 1
        delay = min(30, 2 ** min(self.restart_count, 5))
        log.warning("mixer engine restarting", board=self.key, delay=delay)

        def later():
            time.sleep(delay)
            with self.lock:
                if self.running:
                    try:
                        self._start_locked()
                    except Exception as e:
                        log.exception("mixer engine restart failed")
                        self._push_status_all(
                            f"engine restart failed: {e} (log: {self.rest_path}.log)"
                        )
                        self._schedule_restart()

        threading.Thread(target=later, daemon=True).start()

    def _initial_preset(self) -> dict:
        """Preset from resourcedata: new-format stored presets pass
        through; legacy channel dicts are translated."""
        presets = self.resourcedata.get("presets", {})
        raw = presets.get("default") if isinstance(presets, dict) else None
        if raw and self._looks_legacy(raw):
            new, report = legacy_translate.translate_preset(raw)
            if report:
                log.warning(
                    "legacy preset translation dropped effects", report=report
                )
            self._absorb_side_data(raw)
            return new
        if raw and isinstance(raw, dict) and "channels" in raw:
            return raw
        return {"channels": {}}

    @staticmethod
    def _looks_legacy(raw: dict) -> bool:
        chans = raw.get("channels", raw)
        if not isinstance(chans, dict):
            return False
        for ch in chans.values():
            if isinstance(ch, dict) and ("type" in ch or "fader" in ch):
                return True
            if isinstance(ch, dict) and "fader_db" not in ch:
                return True
        return False

    # -- preset / channel state ----------------------------------------

    def _absorb_side_data(self, legacy_channels: dict):
        for name, ch in (legacy_channels or {}).items():
            self._side.setdefault(name, {})
            if isinstance(ch, dict):
                if "soundFuse" in ch:
                    self._side[name]["soundFuse"] = ch["soundFuse"]
                if "label_image" in ch:
                    self._side[name]["label_image"] = ch["label_image"]

    @property
    def _side(self) -> dict[str, dict[str, Any]]:
        if not hasattr(self, "_side_data"):
            self._side_data: dict[str, dict[str, Any]] = {}
        return self._side_data

    def _apply_preset(self, preset: dict):
        code, body = self.client.post("/preset", preset)
        if code != 200:
            raise RuntimeError(f"engine rejected preset: {code} {body}")
        self._desired = preset
        self._sync_channel_dicts(preset)
        for name in self.channels:
            self._push_status(name, "running")

    def _sync_channel_dicts(self, preset: dict):
        new_channels = preset.get("channels", {})
        for name in list(self.channels):
            if name not in new_channels:
                self._drop_tags(name)
                del self.channels[name]
        for name, ch in new_channels.items():
            merged = dict(ch)
            side = self._side.get(name, {})
            merged.setdefault("soundFuse", float(side.get("soundFuse", 3)))
            if "label_image" in side:
                merged["label_image"] = side["label_image"]
            self.channels[name] = merged
            if name not in self.channel_tags:
                self.channel_tags[name] = ChannelTags(self, name)
            # Fader tag initial value from preset (without firing handler loops:
            # handler only writes to engine, which is idempotent).
            try:
                self.channel_tags[name].fader.value = float(
                    max(ch.get("fader_db", -60), -60)
                )
            except Exception:
                pass
        self.recorders = {
            n: dict(r) for n, r in (preset.get("recorders") or {}).items()
        }
        for name in list(self._recorder_starts):
            if name not in self.recorders:
                del self._recorder_starts[name]

    def _drop_tags(self, name: str):
        tags = self.channel_tags.pop(name, None)
        if tags:
            tags.close()

    def _channel_ids(self) -> dict[int, str]:
        # Engine assigns ids by sorted channel-name order (BTreeMap).
        return {i: name for i, name in enumerate(sorted(self.channels))}

    def set_fader_db(self, channel: str, db: float):
        if not self.running or channel not in self.channels:
            return
        with self.lock:
            code, _ = self.client.post(
                "/params", {f"channel/{channel}/output": db}
            )
            if code == 200 and channel in self.channels:
                self.channels[channel]["fader_db"] = db

    # -- telemetry -------------------------------------------------------

    def _tlm_loop(self):
        srv = self.tlm_server
        if srv is None:
            return
        buf = b""
        while self.running:
            # Accept (initial connect or engine reconnect after a
            # dropped telemetry socket; the engine reconnects its
            # sender transparently).
            conn = None
            while self.running:
                try:
                    conn, _ = srv.accept()
                    break
                except socket.timeout:
                    if self.proc is not None and self.proc.poll() is not None:
                        break
                    continue
                except OSError:
                    return
            if conn is None:
                break
            conn.settimeout(0.5)
            buf = b""
            disconnected = False
            while self.running and not disconnected:
                try:
                    data = conn.recv(65536)
                except socket.timeout:
                    if self.proc is not None and self.proc.poll() is not None:
                        disconnected = True
                    continue
                except OSError:
                    disconnected = True
                    continue
                if not data:
                    disconnected = True
                    continue
                buf += data
                frames, buf = parse_tlv_stream(buf)
                for ftype, payload in frames:
                    self._handle_tlv(ftype, payload)
            try:
                conn.close()
            except OSError:
                pass
            if self.proc is not None and self.proc.poll() is not None:
                # Engine process died: respawn path owns recovery.
                if self.running:
                    log.warning(
                        "mixer engine died",
                        board=self.key,
                        rc=self.proc.returncode,
                    )
                    with self.lock:
                        self._schedule_restart()
                return
            # Engine alive but telemetry dropped: loop to accept its
            # reconnect (sender reconnects on next frame).

    def _handle_tlv(self, ftype: int, payload: bytes):
        if ftype == TLV_LEVEL and len(payload) >= 12:
            cid = int.from_bytes(payload[0:4], "little")
            peak_db, rms_db = struct.unpack_from("<ff", payload, 4)
            name = self._channel_ids().get(cid)
            if name is None:
                return
            tags = self.channel_tags.get(name)
            if tags is not None:
                tags.level.value = max(round(peak_db, 2), -99)
                tags.beats.update(rms_db)
            self.api.send(["lv", name, max(round(peak_db, 2), -99)])
        elif ftype == TLV_METER and len(payload) >= 10:
            eff_hash = int.from_bytes(payload[0:4], "little")
            slot = int.from_bytes(payload[4:6], "little")
            (value,) = struct.unpack_from("<f", payload, 6)
            self.api.send(["meter", eff_hash, slot, value])
        elif ftype == TLV_EVENT and len(payload) >= 9:
            kind = payload[0]
            generation = int.from_bytes(payload[1:9], "little")
            try:
                status = json.loads(payload[9:].decode())
            except (ValueError, UnicodeDecodeError):
                status = {}
            if kind in (
                EVENT_SCAN_STARTED,
                EVENT_SCAN_READY,
                EVENT_SCAN_FAILED,
            ):
                if not isinstance(status, dict) or not status:
                    status = {
                        "state": {
                            EVENT_SCAN_STARTED: "running",
                            EVENT_SCAN_READY: "ready",
                            EVENT_SCAN_FAILED: "failed",
                        }[kind],
                        "generation": generation,
                    }
                self._scan_status = status
                # Catalog changed: legacy templates must rebuild.
                self._effect_types_cache = None
                self.api.send(["effectScanStatus", status])
                if kind == EVENT_SCAN_READY:
                    self.api.send(["effectTypes", self._legacy_effect_types()])
        elif ftype >= 128:
            with self._monitor_lock:
                self._monitor_latest[ftype] = payload
            self.api.send(
                ["monitor", ftype, base64.b64encode(payload).decode()]
            )

    # -- state pushes (legacy APIWidget shapes) --------------------------

    def _push_status(self, cn: str, s: str | None = None):
        if s:
            self.channel_status[cn] = s
        else:
            s = self.channel_status.get(cn, "not running")
        self.api.send(["status", cn, s])

    def _push_status_all(self, s: str):
        for name in list(self.channels):
            self._push_status(name, s)

    def send_channels(self):
        view = {
            name: self._legacy_channel_view(name, ch)
            for name, ch in self.channels.items()
        }
        self.api.send(["channels", view])

    def _legacy_channel_view(self, name: str, ch: dict) -> dict:
        """New-format channel -> legacy-shaped dict for the old UI."""
        effects = []
        for fx in ch.get("effects", []):
            effects.append(self._legacy_effect_view(fx))
        out = {
            "type": "audio",
            "channels": ch.get("channels", 2),
            "effects": effects,
            "input": (ch.get("input") or "").removeprefix("jack/"),
            "output": ",".join(
                o.removeprefix("jack/") for o in ch.get("outputs", [])
            ),
            "fader": ch.get("fader_db", -60),
            "soundFuse": ch.get("soundFuse", 3),
            "level": -99,
        }
        if "label_image" in ch:
            out["label_image"] = ch["label_image"]
        return out

    def _legacy_effect_view(self, fx: dict) -> dict:
        uri = fx.get("uri", "")
        params = fx.get("params", {})
        if uri == "builtin:fader":
            return {"id": fx["id"], "type": "fader", "params": {}}
        if uri == "builtin:send":
            return {
                "id": fx["id"],
                "type": "send",
                "params": {
                    "*db_volume": {"value": params.get("level_db", -60)},
                    "*destination": {"value": fx.get("destination", "")},
                },
            }
        if uri == "builtin:volume":
            lin = 10 ** (params.get("level_db", 0.0) / 20)
            return {
                "id": fx["id"],
                "type": "volume",
                "params": {"volume": {"value": lin}},
            }
        return {
            "id": fx["id"],
            "type": uri,
            "params": {k: {"value": v} for k, v in params.items()},
        }

    def send_presets(self):
        self.api.send(
            ["presets", list(self.resourcedata.get("presets", {}).keys())]
        )

    def send_state(self):
        if not self.running:
            return
        try:
            code, ports = self.client.get("/ports")
        except OSError:
            ports = {"inputs": [], "outputs": []}
        if code != 200 or not isinstance(ports, dict):
            ports = {"inputs": [], "outputs": []}
        inports = [p for p in ports.get("inputs", []) if self._is_audio_port(p)]
        outports = [
            p for p in ports.get("outputs", []) if self._is_audio_port(p)
        ]
        self.api.send(["inports", {p: {} for p in inports}])
        self.api.send(["outports", {p: {} for p in outports}])
        midiin = ports.get("midiInputs") or []
        midiout = ports.get("midiOutputs") or []
        self.api.send(["midiinports", {p: {} for p in midiin}])
        self.api.send(["midioutports", {p: {} for p in midiout}])
        self.api.send(["effectScanStatus", self._scan_status])
        # While the LV2 scan runs, /effects only holds natives;
        # pushing partial legacy templates would freeze a partial
        # catalog into the old UI. The scan-ready event re-pushes.
        if self._scan_status.get("state") != "running":
            self.api.send(["effectTypes", self._legacy_effect_types()])
        self.send_channels()
        for name in self.channels:
            self._push_status(name)
        self.api.send(["loadedPreset", self.loaded_preset])
        self.send_presets()
        self.api.send(
            ["recordingStatus", "recording" if self._recorder_starts else "off"]
        )
        self.api.send(["ui_ready"])

    @staticmethod
    def _is_audio_port(name: str) -> bool:
        low = name.lower()
        return "midi" not in low and "alsa" not in low

    def _legacy_effect_types(self) -> dict:
        """Manifest-derived templates in the legacy shape for the old UI."""
        # Catalog is static per engine process/scan generation;
        # transform once, but never cache a partial (pre-scan)
        # result as final.
        cached = getattr(self, "_effect_types_cache", None)
        if cached is not None:
            return cached
        templates: dict[str, Any] = {
            "fader": {
                "type": "fader",
                "displayType": "Fader",
                "help": "The main fader for the channel",
                "params": {},
            },
            "send": {
                "type": "send",
                "displayType": "Send",
                "help": "mono/stereo send",
                "params": {
                    "*db_volume": {
                        "type": "float",
                        "displayName": "Level",
                        "sort": 0,
                        "min": -60,
                        "max": 10,
                        "value": -60,
                        "step": 0.25,
                    },
                    "*destination": {
                        "type": "JackInput",
                        "displayName": "Dest",
                        "value": "",
                        "sort": 1,
                    },
                },
            },
            "volume": {
                "type": "volume",
                "displayType": "Volume",
                "help": "",
                "params": {
                    "volume": {
                        "type": "float",
                        "displayName": "Volume",
                        "sort": 0,
                        "min": 0,
                        "max": 2,
                        "value": 1,
                        "step": 0.05,
                    }
                },
            },
        }
        scan_ready = self._scan_status.get("state") == "ready"
        try:
            code, body = self.client.get("/effects")
        except OSError:
            if scan_ready:
                self._effect_types_cache = templates
            return templates
        if code != 200 or not isinstance(body, dict):
            if scan_ready:
                self._effect_types_cache = templates
            return templates
        scan = body.get("scan")
        if isinstance(scan, dict):
            self._scan_status = scan
            scan_ready = scan.get("state") == "ready"
        for eff in body.get("effects", []):
            uri = eff.get("uri", "")
            if uri in ("builtin:fader", "builtin:send", "builtin:volume"):
                continue
            params = {}
            for i, c in enumerate(eff.get("controls", [])):
                sym = c.get("symbol", "")
                if sym == "mix":
                    continue
                entry: dict[str, Any] = {
                    "type": "float",
                    "displayName": c.get("label", sym),
                    "value": c.get("default", 0.0),
                    "sort": i,
                }
                if "min" in c:
                    entry["min"] = c["min"]
                if "max" in c:
                    entry["max"] = c["max"]
                if c.get("widget") == "select" and c.get("options"):
                    entry["type"] = "enum"
                    entry["options"] = [
                        [o.get("label", ""), o.get("value", 0)]
                        for o in c["options"]
                    ]
                params[sym] = entry
            templates[uri] = {
                "type": uri,
                "displayType": eff.get("name", uri),
                "help": "",
                "params": params,
            }
        if scan_ready:
            self._effect_types_cache = templates
        return templates

    # -- legacy APIWidget commands ---------------------------------------

    def f(self, user, data):
        def f2():
            try:
                self._dispatch(data)
            except Exception:
                log.exception("mixer command failed", data=data)

        workers.do(f2)

    def _dispatch(self, data):
        cmd = data[0] if data else None
        with self.lock:
            if cmd == "refresh":
                self.send_state()

            elif cmd == "addChannel":
                name, channels_n = data[1], int(data[2])
                if not name or name in self.channels:
                    return
                from kaithem.src import util as _util

                _util.disallowSpecialChars(name)
                self._structural_change(
                    lambda p: self._add_channel(p, name, channels_n)
                )

            elif cmd == "rmChannel":
                name = data[1]

                def mutate(p):
                    p.get("channels", {}).pop(name, None)

                self._structural_change(mutate)

            elif cmd == "setEffects":
                # Old UI sets whole effects array (legacy shape).
                name = data[1]
                legacy_fxs = data[2]
                ch = self.channels.get(name)
                if ch is None:
                    return
                preset = self._current_preset()
                new_fxs = []
                for fx in legacy_fxs:
                    t = legacy_translate.translate_effect(
                        fx, float(ch.get("fader_db", -60))
                    )
                    if t is not None:
                        new_fxs.append(t)
                preset["channels"][name]["effects"] = new_fxs
                self._apply_preset(preset)
                self.send_channels()

            elif cmd == "setFader":
                self.set_fader_db(data[1], float(data[2]))

            elif cmd == "setParam":
                _, chan, fx_id, pname, value = data
                code, body = self.client.post(
                    "/params",
                    {f"channel/{chan}/effect/{fx_id}/{pname}": float(value)},
                )
                if code == 200:
                    ch = self.channels.get(chan)
                    if ch:
                        for fx in ch.get("effects", []):
                            if fx.get("id") == fx_id:
                                fx.setdefault("params", {})[pname] = float(
                                    value
                                )
                    self.api.send(["param", chan, fx_id, pname, value])

            elif cmd == "addEffect":
                # Legacy: addEffect(channel, type)
                chan, ftype = data[1], data[2]
                uri = self._typed_uri(ftype)
                code, body = self.client.post(
                    f"/channels/{chan}/effects", {"uri": uri}
                )
                if code == 200:
                    self._refresh_from_engine()
                    self.send_channels()
                else:
                    log.warning(
                        "addEffect failed", chan=chan, uri=uri, body=body
                    )

            elif cmd == "setInput":
                chan, val = data[1], data[2]
                self._preset_mutation(
                    lambda p: p["channels"][chan].update(
                        {"input": f"jack/{val}" if val else None}
                    )
                )

            elif cmd == "setOutput":
                chan, val = data[1], data[2]
                outs = [
                    f"jack/{p.strip()}"
                    for p in str(val).split(",")
                    if p.strip()
                ]
                self._preset_mutation(
                    lambda p: p["channels"][chan].update({"outputs": outs})
                )

            elif cmd == "setMute":
                chan, muted = data[1], bool(data[2])
                if muted:
                    cur = float(
                        self.channels.get(chan, {}).get("fader_db", -60)
                    )
                    if cur > -60:
                        self._side.setdefault(chan, {})["unmuted_fader_db"] = (
                            cur
                        )
                    self.set_fader_db(chan, -999.0)
                else:
                    restore = float(
                        self._side.get(chan, {}).get(
                            "unmuted_fader_db",
                            self.channels.get(chan, {}).get("fader_db", -60),
                        )
                    )
                    self.set_fader_db(chan, restore)

            elif cmd == "setFuse":
                chan, val = data[1], float(data[2])
                self._side.setdefault(chan, {})["soundFuse"] = val
                if chan in self.channels:
                    self.channels[chan]["soundFuse"] = val

            elif cmd == "refreshChannel":
                self._refresh_from_engine()

            elif cmd == "savePreset":
                self.save_preset(data[1])

            elif cmd == "loadPreset":
                self.load_preset(data[1])

            elif cmd == "deletePreset":
                self.delete_preset(data[1])

            elif cmd == "record":
                self._legacy_record_start(data[1], int(data[2]))

            elif cmd == "stopRecord":
                self._legacy_record_stop()

            elif cmd == "set_label_image":
                chan, fn = data[1], data[2]
                self._side.setdefault(chan, {})["label_image"] = fn
                if chan in self.channels:
                    self.channels[chan]["label_image"] = fn
                self.send_channels()

            elif cmd == "test":
                # Legacy ding: channel as data[1] if given, else
                # the first channel. Runs mpv in a thread.
                chan = data[1] if len(data) > 1 else None
                if chan is None and self.channels:
                    chan = sorted(self.channels)[0]
                if chan is not None:

                    def _ding_now(c=chan):
                        try:
                            self.ding(c)
                        except Exception as e:
                            log.exception("ding failed")
                            self.api.send(["dingStatus", c, f"error: {e}"])

                    threading.Thread(target=_ding_now, daemon=True).start()

            else:
                raise ValueError(f"Unknown command: {cmd}")

    def _typed_uri(self, ftype: str) -> str:
        mapping = {
            "fader": "builtin:fader",
            "send": "builtin:send",
            "volume": "builtin:volume",
        }
        return mapping.get(ftype, ftype)

    def _add_channel(self, preset: dict, name: str, channels_n: int):
        preset.setdefault("channels", {})[name] = {
            "channels": channels_n,
            "input": None,
            "outputs": [],
            "effects": [
                {
                    "id": "fader",
                    "uri": "builtin:fader",
                    "inputs": [],
                    "params": {"level_db": -60.0, "mix": 1.0},
                }
            ],
            "fader_db": -60.0,
        }

    def _preset_mutation(self, mutate):
        preset = self._current_preset()
        mutate(preset)
        self._apply_preset(preset)
        self.send_channels()

    def _structural_change(self, mutate):
        """Channel add/remove: engine syncs JACK ports and republishes
        in-process (fast). Falls back to restart only if the engine
        rejects the preset outright."""
        preset = self._current_preset()
        mutate(preset)
        self._desired = preset
        self._sync_channel_dicts(preset)
        self.send_channels()
        try:
            self._apply_preset(preset)
        except Exception as e:
            log.exception(
                "in-process structural change failed; restarting engine"
            )
            for name in self.channels:
                self._push_status(name, f"applying failed: {e}")
            self._restart_with_preset(preset)
            return
        self.send_state()

    def _restart_with_preset(self, preset: dict):
        with self.lock:
            self._desired = preset
            try:
                self._stop_process()
                self._start_locked(preset)
            except Exception:
                log.exception("engine restart failed")
                for name in self.channels:
                    self._push_status(name, "restart failed (retrying)")
                self._schedule_restart()

    def _current_preset(self) -> dict:
        try:
            code, body = self.client.get("/preset")
            if code == 200 and isinstance(body, dict):
                return body
        except OSError:
            pass
        return {
            "channels": {
                n: self._strip_side(c) for n, c in self.channels.items()
            },
            "recorders": {n: dict(r) for n, r in self.recorders.items()},
        }

    @staticmethod
    def _strip_side(ch: dict) -> dict:
        return {
            k: v
            for k, v in ch.items()
            if k not in ("soundFuse", "label_image", "level")
        }

    def _refresh_from_engine(self):
        preset = self._current_preset()
        self._sync_channel_dicts(preset)
        self.send_channels()
        for name in self.channels:
            self._push_status(name)

    # -- recorders (top-level preset objects) + legacy BC shim -----------

    _FORMAT_EXTENSIONS = {
        "opus_mp4": "mp4",
        "ogg_opus": "opus",
        "mp3": "mp3",
        "wav_bwf": "wav",
    }

    def _default_recorder(
        self, channels_n: int, inputs: list[str] | None = None
    ) -> dict[str, Any]:
        return {
            "channels": max(1, min(16, int(channels_n))),
            "individual_ports": False,
            "inputs": list(inputs or []),
            "input_routes": {},
            "format": "opus_mp4",
            "bitrate_kbps": 128,
            "vbr": True,
            "split_minutes": 0,
            "target_module": self.module,
        }

    def _check_recorder_name(self, name: str) -> str:
        name = name.strip()
        if not name:
            raise RuntimeError("recorder name is empty")
        from kaithem.src import util as _util

        try:
            _util.disallowSpecialChars(name)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if name in self.channels or name in self.recorders:
            raise RuntimeError(f"name {name!r} already exists")
        return name

    def add_recorder(
        self, name: str, channels_n: int = 2, individual_ports: bool = False
    ) -> dict[str, Any]:
        name = self._check_recorder_name(name)

        def mutate(p):
            rec = self._default_recorder(channels_n)
            rec["individual_ports"] = bool(individual_ports)
            p.setdefault("recorders", {})[name] = rec

        with self.lock:
            self._structural_change(mutate)
        return {"ok": True, "name": name}

    def delete_recorder(self, name: str) -> dict[str, Any]:
        with self.lock:
            if name in self._recorder_starts:
                raise RuntimeError(
                    f"recorder {name!r} is recording; stop it first"
                )

            def mutate(p):
                p.get("recorders", {}).pop(name, None)

            self._structural_change(mutate)
        return {"ok": True, "name": name}

    def recorder_modules(self) -> list[str]:
        return sorted(set(modules_state.ActiveModules) | {self.module})

    def _recorder_target_dir(self, name: str, target_module: str) -> str:
        module = (target_module or "").strip() or self.module
        if module != self.module and module not in modules_state.ActiveModules:
            raise RuntimeError(f"unknown target module {module!r}")
        # Recorder names are validated at creation; the name is a
        # single path segment under recordings/.
        return os.path.join(
            modules_state.getModuleDir(module),
            "__filedata__",
            "media",
            "recordings",
            name,
        )

    def recorder_start(self, name: str) -> dict[str, Any]:
        with self.lock:
            rec = self.recorders.get(name)
            if rec is None:
                raise RuntimeError(f"unknown recorder {name!r}")
            if name in self._recorder_starts:
                raise RuntimeError(f"recorder {name!r} is already recording")
            fmt = str(rec.get("format") or "opus_mp4")
            ext = self._FORMAT_EXTENSIONS.get(fmt)
            if ext is None:
                raise RuntimeError(f"unknown recorder format {fmt!r}")
            from datetime import datetime

            now = datetime.now()
            subdir = os.path.join(
                self._recorder_target_dir(
                    name, str(rec.get("target_module") or "")
                ),
                now.strftime("%Y"),
                now.strftime("%m"),
            )
            os.makedirs(subdir, exist_ok=True)
            stem = now.strftime("%Y%m%d-%H%M%S")
            path = os.path.join(subdir, f"{stem}.{ext}")
            n = 1
            while os.path.exists(path):
                path = os.path.join(subdir, f"{stem}-{n:03}.{ext}")
                n += 1
            quoted = urllib.parse.quote(name, safe="")
            code, body = self.client.post(
                f"/recorders/{quoted}/action",
                {"action": "start", "path": path},
            )
            if code != 200:
                raise RuntimeError(str(body))
            started_wall = time.time()
            self._recorder_starts[name] = {"wall": started_wall, "path": path}
            self.api.send(["recordingStatus", "recording"])
            self.api.send(["recorderStatus", name, "recording"])
            result: dict[str, Any] = {
                "ok": True,
                "name": name,
                "path": path,
                "startedWall": started_wall,
            }
            if isinstance(body, dict):
                for key, value in body.items():
                    result.setdefault(key, value)
            return result

    def recorder_stop(self, name: str) -> dict[str, Any]:
        with self.lock:
            if name not in self.recorders:
                raise RuntimeError(f"unknown recorder {name!r}")
            quoted = urllib.parse.quote(name, safe="")
            code, body = self.client.post(
                f"/recorders/{quoted}/action", {"action": "stop"}
            )
            if code != 200:
                raise RuntimeError(str(body))
            self._recorder_starts.pop(name, None)
            self.api.send(["recorderStatus", name, "off"])
            if not self._recorder_starts:
                self.api.send(["recordingStatus", "off"])
            if isinstance(body, dict):
                return body
            return {"ok": True, "name": name, "raw": body}

    def recorder_status(self, name: str) -> dict[str, Any]:
        quoted = urllib.parse.quote(name, safe="")
        code, body = self.client.get(f"/recorders/{quoted}/status")
        if code != 200 or not isinstance(body, dict):
            raise RuntimeError(str(body))
        start = self._recorder_starts.get(name)
        if start:
            body["startedWall"] = start["wall"]
        return body

    def _legacy_record_start(self, pattern: str, channels_n: int):
        # Legacy UI: record(pattern, channels) against the first
        # channel. Mapped onto a top-level recorder named after the
        # pattern (falling back to "legacy").
        name = (pattern or "").strip() or "legacy"
        try:
            self._check_recorder_name(name)
        except Exception:
            name = "legacy"
        if name in self.channels:
            name = "legacy"
        if name not in self.recorders:
            if not self.channels:
                self.api.send(["recordingStatus", "no channels"])
                return
            first = sorted(self.channels)[0]

            def mutate(p):
                p.setdefault("recorders", {})[name] = self._default_recorder(
                    channels_n, [f"channel/{first}/output"]
                )

            self._structural_change(mutate)
        try:
            self.recorder_start(name)
        except Exception as e:
            log.exception("legacy record start failed")
            self.api.send(["recordingStatus", f"error: {e}"])

    def _legacy_record_stop(self):
        names = list(self._recorder_starts)
        if not names and "legacy" in self.recorders:
            names = ["legacy"]
        for name in names:
            try:
                self.recorder_stop(name)
            except Exception:
                log.exception("legacy record stop failed", name=name)
        self.api.send(["recordingStatus", "off"])

    # -- mpv ding (external end-to-end test tone) ---------------------------

    @staticmethod
    def _resolve_test_ding() -> str:
        """Resolve the configured test-ding sound (core/sounds/test_ding).

        Absolute paths are used as-is; relative names are searched in
        the configured audio_paths entries (``__default__`` expands to
        Kaithem's bundled sounds directory, matching sound.py).
        """
        from kaithem.src import config, util

        name = (
            settings_overrides.get_val("core/sounds/test_ding").strip()
            or DEFAULT_TEST_DING
        )
        if os.path.isabs(name):
            if os.path.isfile(name):
                return name
            raise RuntimeError(f"test ding sound not found: {name}")
        bundled = os.path.join(directories.datadir, "static", "sounds")
        bases: list[str] = []
        for entry in config.config.get("audio_paths", []) or []:
            bases.append(bundled if entry == "__default__" else str(entry))
        bases.append(bundled)
        bases.append(os.path.join(directories.vardir, "static"))
        found = util.search_paths(name, bases)
        if not found:
            raise RuntimeError(
                f"test ding sound not found: {name} "
                "(set core/sounds/test_ding or add it to audio_paths)"
            )
        return found

    def _engine_ports(self) -> dict[str, Any]:
        try:
            code, body = self.client.get("/ports")
        except OSError:
            return {}
        if code == 200 and isinstance(body, dict):
            return body
        return {}

    def _channel_engine_in_ports(
        self, channel: str, own_ports: list[str]
    ) -> list[str]:
        ports = []
        for full in own_ports:
            short = full.split(":", 1)[1] if ":" in full else full
            if short.startswith(f"{channel}_in:"):
                ports.append(full)
        ports.sort()
        return ports

    def ding(self, channel: str) -> dict[str, Any]:
        """Play a test tone through mpv (external JACK client)
        into the channel's engine input. Returns a status dict;
        raises RuntimeError with a user-visible message on failure.
        """
        if channel not in self.channels:
            raise RuntimeError(f"unknown channel {channel}")
        mpv = shutil.which("mpv")
        if mpv is None:
            raise RuntimeError("mpv not found on PATH")
        with self._ding_lock:
            self._ding_counter += 1
            n = self._ding_counter
        client_name = f"mixer-ding-{n}"
        sound_path = self._resolve_test_ding()
        cmd = [
            mpv,
            "--ao=jack",
            "--jack-connect=no",
            f"--jack-name={client_name}",
            "--no-video",
            "--really-quiet",
            sound_path,
        ]
        env = dict(os.environ)
        if (
            os.environ.get("KAITHEM_AUDIO_API", "pipewire").lower()
            == "pipewire"
        ):
            cmd = ["pw-jack", mpv, *cmd[1:]]
        log.debug("mixer ding", channel=channel, cmd=" ".join(cmd))
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        connections: list[tuple[str, str]] = []
        try:
            # Wait for mpv's JACK output ports to appear.
            deadline = time.time() + 8
            mpv_ports: list[str] = []
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(
                        f"mpv exited early with code {proc.returncode}"
                    )
                ports = self._engine_ports()
                outs = ports.get("audioOutputs") or ports.get("outputs") or []
                mpv_ports = sorted(
                    p for p in outs if p.startswith(f"{client_name}:")
                )
                if mpv_ports:
                    break
                time.sleep(0.15)
            if not mpv_ports:
                proc.terminate()
                raise RuntimeError("mpv JACK ports never appeared")
            ports = self._engine_ports()
            own = ports.get("ownPorts") or []
            targets = self._channel_engine_in_ports(channel, own)
            if not targets:
                proc.terminate()
                raise RuntimeError(
                    f"engine has no input ports for channel {channel}"
                )
            for i, dst in enumerate(targets):
                src = mpv_ports[min(i, len(mpv_ports) - 1)]
                code, _body = self.client.post(
                    "/jack/connect", {"src": src, "dst": dst}
                )
                if code == 200:
                    connections.append((src, dst))
            if not connections:
                proc.terminate()
                raise RuntimeError("failed to connect mpv into channel input")
        except Exception:
            self._teardown_ding_connections(connections)
            try:
                proc.poll() is None and proc.terminate()
            except Exception:
                pass
            raise
        with self._ding_lock:
            self._dings[channel] = (proc, connections)
        self.api.send(["dingStatus", channel, "playing"])
        threading.Thread(
            target=self._watch_ding,
            args=(channel, proc, connections),
            daemon=True,
            name=f"mixer-ding-watch-{channel}",
        ).start()
        return {"ok": True, "channel": channel, "client": client_name}

    def _teardown_ding_connections(self, connections: list[tuple[str, str]]):
        for src, dst in connections:
            try:
                self.client.post("/jack/disconnect", {"src": src, "dst": dst})
            except OSError:
                pass

    def _watch_ding(self, channel, proc, connections):
        # The ding sound plays once; wait for mpv to finish on its
        # own and only kill it if it hangs.
        try:
            rc = proc.wait(timeout=15)
            status = "done" if rc == 0 else f"mpv exited {rc}"
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            status = "done"
        self._teardown_ding_connections(connections)
        with self._ding_lock:
            current = self._dings.get(channel)
            if current is not None and current[0] is proc:
                del self._dings[channel]
        self.api.send(["dingStatus", channel, status])

    def _stop_all_dings(self):
        with self._ding_lock:
            dings = list(self._dings.values())
            self._dings.clear()
        for proc, connections in dings:
            try:
                proc.terminate()
            except Exception:
                pass
            self._teardown_ding_connections(connections)

    # -- presets -----------------------------------------------------------

    def save_preset(self, name: str):
        if not name:
            raise ValueError("Empty preset name")
        from kaithem.src import util as _util

        _util.disallowSpecialChars(name)
        with modules_state.modulesLock:
            with self.lock:
                self.resourcedata["presets"][name] = self._current_preset()
                modules_state.raw_insert_resource(
                    self.module, self.resource, self.resourcedata
                )
                self.loaded_preset = name
                self.api.send(["loadedPreset", name])
                self.send_presets()

    def delete_preset(self, name: str):
        if name not in self.resourcedata.get("presets", {}):
            raise ValueError("No such preset")
        with modules_state.modulesLock:
            with self.lock:
                del self.resourcedata["presets"][name]
                modules_state.raw_insert_resource(
                    self.module, self.resource, self.resourcedata
                )
                self.send_presets()

    def load_preset(self, name: str):
        with self.lock:
            raw = self.resourcedata.get("presets", {}).get(name)
            if raw is None:
                log.error(f"No such preset {name}")
                return
            if self._looks_legacy(raw):
                preset, report = legacy_translate.translate_preset(raw)
                self._absorb_side_data(raw)
                if report:
                    log.warning(
                        "preset translation dropped effects",
                        preset=name,
                        report=report,
                    )
            else:
                preset = raw
            # Channel-count changes need an engine restart to re-register
            # JACK ports; effect-only changes apply in-process.
            if self._channel_shape(preset) != self._channel_shape(
                self._current_preset()
            ):
                self._restart_with_preset(preset)
            else:
                self._apply_preset(preset)
            self.loaded_preset = name
            self.api.send(["loadedPreset", name])
            self.send_state()

    @staticmethod
    def _channel_shape(preset: dict) -> dict[str, int]:
        return {
            n: int(c.get("channels", 2))
            for n, c in (preset.get("channels") or {}).items()
        }

    # -- shutdown -----------------------------------------------------------

    def _stop_process(self):
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), 15)  # SIGTERM group
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    os.killpg(os.getpgid(self.proc.pid), 9)  # SIGKILL group
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
        self.proc = None
        log_file = getattr(self, "_engine_log_file", None)
        if log_file is not None:
            try:
                log_file.close()
            except Exception:
                pass
            self._engine_log_file = None
        if self.tlm_server is not None:
            try:
                self.tlm_server.close()
            except Exception:
                pass
            self.tlm_server = None

    def stop(self):
        with self.lock:
            self.running = False
            for tags in list(self.channel_tags.values()):
                tags.close()
            self.channel_tags.clear()
            self._stop_all_dings()
            self._stop_process()
            if self.app is not None:
                try:
                    apps_page.remove_app(self.app)
                except Exception:
                    pass
