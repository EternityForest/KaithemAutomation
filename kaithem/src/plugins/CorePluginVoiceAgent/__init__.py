# SPDX-License-Identifier: GPL-3.0-or-later
"""VoiceAgent plugin: Moonshine v2 streaming speech recognition.

A ``voice_agent`` resource turns a JACK audio source into a stream of
utterances and routes them through a small state machine:

- A wake phrase opens a short command session.  The phrase is stripped
  from the utterance that carries it, and the session stays open for
  ``wake_timeout`` seconds after the last utterance.
- While a session is open, an utterance containing a configured keyword
  fires that keyword's Chandler shortcut.  Any other utterance is handed
  to an ephemeral AI agent session.
- With no wake phrase the session is always open, so every utterance is
  processed.

Recognition runs in a supervised subprocess (``moonshine-stt``, a maturin
wheel in ``crates/`` wrapping moonshine-rs) that exposes a JACK input
port, optionally auto-connecting to a configured source port with
reconnect, and speaks JSON lines over stdio.  Model files are fetched
through the web resource cache and handed to the engine by path; the
wake phrase and keyword phrases are passed as Moonshine keyterm bias.
This module is the web layer: a REST API for JACK ports and settings,
one WebSocket per open console, the redirect to the Vite page, and the
runtime registry keyed by ``(module, resource)``.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, override
from urllib.parse import quote

import quart
import structlog
from quart import Blueprint

from kaithem.api import resource_types, web
from kaithem.api.lifespan import at_shutdown
from kaithem.api.web import dialogs, quart_app
from kaithem.src import alerts, modules_state

logger = structlog.get_logger(__name__)

RESOURCE_TYPE = "voice_agent"

#: Moonshine streaming architectures offered in the UI.  Keys are the
#: engine CLI slugs; values are the display labels.  Must match the
#: ``ARCHES`` table in crates/moonshine-stt/src/lib.rs (the engine
#: rejects unknown names).  "base-streaming" exists upstream but is not
#: published in the English catalog, so it is not offered.
MOONSHINE_MODELS: dict[str, str] = {
    "tiny-streaming": "Tiny Streaming (fastest)",
    "small-streaming": "Small Streaming (balanced)",
    "medium-streaming": "Medium Streaming (most accurate)",
}

#: Default Moonshine architecture when a resource names none.
DEFAULT_MOONSHINE_MODEL = "small-streaming"

#: Keyterm bias strength handed to the engine (upstream default 2.0;
#: keep at or below 4.0).
KEYTERM_BOOST = 2.5

#: Longest wait between attempts to restart a failed engine, in seconds.
MAX_RESTART_DELAY = 30.0

#: How long an engine must run before it counts as recovered.  Clears the
#: alarm and resets the restart delay, so a crash loop does neither.
ENGINE_STABLE_SECONDS = 30.0

DEFAULT_WAKE_TIMEOUT = 3.0
DEFAULT_OUTPUT_TOKENS = 240
MIN_WAKE_TIMEOUT = 1.0
MAX_WAKE_TIMEOUT = 60.0
MIN_OUTPUT_TOKENS = 16
MAX_OUTPUT_TOKENS = 4096

_API_PREFIX = "/voice-agent/api"
_VITE_PAGE = "/static/vite/kaithem/src/plugins/CorePluginVoiceAgent/index.html"

#: Sentinel pushed to an agent worker to make it drop its session.
_RESET_SESSION = object()

api_bp = Blueprint("voice_agent_api", __name__, url_prefix=_API_PREFIX)

#: Live runtimes, one per loaded ``voice_agent`` resource.
_active_agents: dict[tuple[str, str], VoiceAgentRuntime] = {}
_active_agents_lock = threading.RLock()


def _get_runtime(module: str, resource: str) -> VoiceAgentRuntime | None:
    """The runtime for a voice agent resource, or None if not loaded."""
    with _active_agents_lock:
        return _active_agents.get((module, resource))


# -- small coercion helpers -------------------------------------------------


def _coerce_float(value: Any, low: float, high: float, default: float) -> float:
    """A float from ``value``, clamped to ``[low, high]``."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected a number, got {value!r}") from exc
    return min(max(number, low), high)


def _coerce_int(value: Any, low: int, high: int, default: int) -> int:
    """An int from ``value``, clamped to ``[low, high]``."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected an integer, got {value!r}") from exc
    return min(max(number, low), high)


def _coerce_moonshine_model(value: Any) -> str:
    """A valid Moonshine model slug, or the default when none is given."""
    model = str(value or "").strip()
    if not model:
        return DEFAULT_MOONSHINE_MODEL
    if model not in MOONSHINE_MODELS:
        raise ValueError(f"Unknown Moonshine model: {model!r}")
    return model


def _parse_keywords(value: Any) -> list[dict[str, str]]:
    """Coerce a keywords field into ``[{"keyword", "shortcut"}]``.

    Accepts the JSON string the schema editor submits as well as an
    already-decoded list.  Blank entries are dropped.
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise ValueError("Keywords must be valid JSON") from exc
    if not isinstance(value, list):
        raise TypeError("Keywords must be a list")
    result: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            raise TypeError("Each keyword must be an object")
        keyword = str(item.get("keyword") or "").strip()
        shortcut = str(item.get("shortcut") or "").strip()
        if not keyword and not shortcut:
            continue
        result.append({"keyword": keyword, "shortcut": shortcut})
    return result


# -- configuration ----------------------------------------------------------


@dataclass
class VoiceConfig:
    """The persisted, typed settings of one voice agent resource."""

    title: str = ""
    jack_input: str = ""
    moonshine_model: str = DEFAULT_MOONSHINE_MODEL
    wake_phrase: str = ""
    wake_timeout: float = DEFAULT_WAKE_TIMEOUT
    agent_id: str = ""
    output_tokens: int = DEFAULT_OUTPUT_TOKENS
    tts_model: str = ""
    tts_device: str = ""
    keywords: list[dict[str, str]] = field(default_factory=list)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> VoiceConfig:
        """Build a validated config from a resource ``data`` dict."""
        return cls(
            title=str(raw.get("title") or "").strip(),
            jack_input=str(raw.get("jack_input") or "").strip(),
            moonshine_model=_coerce_moonshine_model(
                raw.get("moonshine_model")
            ),
            wake_phrase=str(raw.get("wake_phrase") or "").strip(),
            wake_timeout=_coerce_float(
                raw.get("wake_timeout"),
                MIN_WAKE_TIMEOUT,
                MAX_WAKE_TIMEOUT,
                DEFAULT_WAKE_TIMEOUT,
            ),
            agent_id=str(raw.get("agent_id") or "").strip(),
            output_tokens=_coerce_int(
                raw.get("output_tokens"),
                MIN_OUTPUT_TOKENS,
                MAX_OUTPUT_TOKENS,
                DEFAULT_OUTPUT_TOKENS,
            ),
            tts_model=str(raw.get("tts_model") or "").strip(),
            tts_device=str(raw.get("tts_device") or "").strip(),
            keywords=_parse_keywords(raw.get("keywords")),
        )

    def recognition_keywords(self) -> list[str]:
        """Wake phrase plus keyword phrases, for Moonshine keyterm bias."""
        hints = [self.wake_phrase]
        hints.extend(mapping["keyword"] for mapping in self.keywords)
        return [hint.strip() for hint in hints if hint.strip()]


def _apply_partial(
    raw: dict[str, Any], partial: dict[str, Any]
) -> dict[str, Any]:
    """Merge validated updates into a resource ``data`` dict.

    Only the keys present in ``partial`` are touched, so the live console
    can patch one setting without resending the rest.  Bad values raise
    ``ValueError`` so the caller can report a 400.
    """
    data = dict(raw)
    if "title" in partial:
        data["title"] = str(partial["title"] or "").strip()
    if "jack_input" in partial:
        data["jack_input"] = str(partial["jack_input"] or "").strip()
    if "moonshine_model" in partial:
        data["moonshine_model"] = _coerce_moonshine_model(
            partial["moonshine_model"]
        )
    if "wake_phrase" in partial:
        data["wake_phrase"] = str(partial["wake_phrase"] or "").strip()
    if "wake_timeout" in partial:
        data["wake_timeout"] = _coerce_float(
            partial["wake_timeout"],
            MIN_WAKE_TIMEOUT,
            MAX_WAKE_TIMEOUT,
            DEFAULT_WAKE_TIMEOUT,
        )
    if "agent_id" in partial:
        data["agent_id"] = str(partial["agent_id"] or "").strip()
    if "output_tokens" in partial:
        data["output_tokens"] = _coerce_int(
            partial["output_tokens"],
            MIN_OUTPUT_TOKENS,
            MAX_OUTPUT_TOKENS,
            DEFAULT_OUTPUT_TOKENS,
        )
    if "tts_model" in partial:
        data["tts_model"] = str(partial["tts_model"] or "").strip()
    if "tts_device" in partial:
        data["tts_device"] = str(partial["tts_device"] or "").strip()
    if "keywords" in partial:
        data["keywords"] = _parse_keywords(partial["keywords"])
    return data


def _stt_restart_needed(old: VoiceConfig, new: VoiceConfig) -> bool:
    """Whether a config change must rebuild the recognition engine.

    Only the Moonshine model requires a restart: the JACK connection and
    the keyterm bias (wake phrase, keywords) are pushed to the running
    engine over stdin.
    """
    return old.moonshine_model != new.moonshine_model


# -- utterance routing ------------------------------------------------------


class UtteranceRouter:
    """Wake-word aware routing of utterances to keywords and the agent.

    Kept free of audio and web concerns so the rules -- wake phrase
    stripping, session expiry, keyword precedence -- can be exercised on
    their own.  ``clock`` is injectable for tests.
    """

    def __init__(
        self,
        get_config: Callable[[], VoiceConfig],
        trigger_shortcut: Callable[[str], None],
        ask_agent: Callable[[str], None],
        reset_agent: Callable[[], None],
        emit: Callable[[dict[str, Any]], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._get_config = get_config
        self._trigger_shortcut = trigger_shortcut
        self._ask_agent = ask_agent
        self._reset_agent = reset_agent
        self._emit = emit
        self._clock = clock
        self._lock = threading.Lock()
        self._session_active = False
        self._last_utterance = 0.0

    @property
    def session_active(self) -> bool:
        return self._session_active

    def process(self, text: str, source: str) -> None:
        """Handle one utterance, as if spoken by ``source``."""
        text = text.strip()
        if not text:
            return
        with self._lock:
            config = self._get_config()
            self._emit({"type": "transcript", "text": text, "source": source})
            now = self._clock()
            timeout = config.wake_timeout
            expired = (
                self._session_active
                and self._last_utterance
                and (now - self._last_utterance) > timeout
            )
            if expired:
                self._session_active = False
                self._reset_agent()
                self._emit({"type": "session", "active": False})
            self._handle(text, config, now)

    def _handle(self, text: str, config: VoiceConfig, now: float) -> None:
        lower = text.lower()
        wake = config.wake_phrase.strip()
        if not wake:
            self._session_active = True
        elif lower.startswith(wake.lower()):
            self._activate()
            remainder = text[len(wake) :].strip()
            if not remainder:
                self._last_utterance = now
                return
            text = remainder
            lower = text.lower()
        self._last_utterance = now
        if not self._session_active:
            return
        for mapping in config.keywords:
            keyword = mapping["keyword"].strip().lower()
            if keyword and keyword in lower:
                self._emit(
                    {
                        "type": "keyword",
                        "keyword": mapping["keyword"],
                        "shortcut": mapping["shortcut"],
                    }
                )
                if mapping["shortcut"]:
                    self._trigger_shortcut(mapping["shortcut"])
                return
        if config.agent_id:
            self._ask_agent(text)

    def _activate(self) -> None:
        if not self._session_active:
            self._session_active = True
            self._emit({"type": "session", "active": True})


# -- audio capture and recognition ------------------------------------------


def _list_portaudio_devices(channel_key: str) -> list[dict[str, str]]:
    """PortAudio devices with a positive ``channel_key`` channel count.

    Returns an empty list, with a warning, when PortAudio is unavailable
    so the console still loads on a machine with no sound card.
    """
    try:
        import sounddevice as sd
    except Exception:
        logger.warning("sounddevice is unavailable; no audio devices listed")
        return []
    devices: list[dict[str, str]] = []
    for index, device in enumerate(sd.query_devices()):
        if device.get(channel_key, 0) > 0:
            devices.append(
                {
                    "index": str(index),
                    "name": str(device.get("name", "")),
                    "default_samplerate": str(
                        int(device.get("default_samplerate", 0))
                    ),
                }
            )
    return devices


def list_portaudio_output_devices() -> list[dict[str, str]]:
    """PortAudio output devices as
    ``[{"index", "name", "default_samplerate"}]``.

    ``name`` is the stable identifier stored in the settings and resolved
    at playback time, so the settings survive device renumbering.
    """
    return _list_portaudio_devices("max_output_channels")


def list_tts_models() -> list[dict[str, Any]]:
    """TTS models offered by the core TTS plugin, if installed."""
    try:
        from kaithem.src.plugins.CorePluginTTS import list_available_models

        return list(list_available_models())
    except Exception:
        logger.exception("Could not list TTS models")
        return []


def list_jack_input_ports() -> list[dict[str, str]]:
    """JACK source (output) audio ports as ``[{"name"}]``.

    These are the full ``client:port`` names the engine's auto-reconnect
    matches against.  Returns a warning and an empty list when JACK is
    unavailable so the console still loads with no audio server.
    """
    try:
        from kaithem.src import jackmanager

        ports = jackmanager.get_ports(is_audio=True, is_output=True)
    except Exception:
        logger.warning("Could not list JACK ports; no audio sources listed")
        return []
    return [{"name": str(port.name)} for port in ports]


# -- Moonshine STT supervisor -----------------------------------------------


def _moonshine_engine_cmd(
    model_dir: str,
    arch: str,
    jack_client_name: str,
    jack_connect: str,
    keyterms_csv: str,
) -> list[str]:
    """Command to run the Moonshine engine subprocess (pyo3 ``serve()``).

    Mirrors the mixer supervisor: the engine runs in-process via pyo3
    under ``pw-jack`` when PipeWire provides JACK.
    """
    inner = [
        sys.executable,
        "-c",
        "import moonshine_stt,sys; "
        "moonshine_stt.serve(sys.argv[1],sys.argv[2],sys.argv[3],"
        "sys.argv[4],sys.argv[5],float(sys.argv[6]))",
        model_dir,
        arch,
        jack_client_name,
        jack_connect,
        keyterms_csv,
        repr(KEYTERM_BOOST),
    ]
    if os.environ.get("KAITHEM_AUDIO_API", "pipewire").lower() == "pipewire":
        return ["pw-jack", *inner]
    return inner


_moonshine_model_paths: dict[str, str] = {}
_moonshine_model_lock = threading.Lock()


def _ensure_moonshine_model(arch: str) -> str:
    """Fetch the model files for ``arch``; return their directory.

    The file list and URLs come from the engine's own manifest
    (``moonshine_stt.manifest_for_arch``); each file is downloaded once
    through the web resource cache under
    ``moonshine/<arch>/<file>`` in this plugin's module storage.
    Downloads run on a private event loop so this is safe before the
    server loop exists and from any thread.
    """
    with _moonshine_model_lock:
        cached = _moonshine_model_paths.get(arch)
    if cached is not None:
        return cached

    import moonshine_stt

    manifest = json.loads(moonshine_stt.manifest_for_arch(arch))
    groups = manifest.get("groups") or []
    files = [file for group in groups for file in (group.get("files") or [])]
    if not files:
        raise ValueError(f"Moonshine manifest for {arch!r} lists no files")

    from kaithem.api import web_resources

    async def fetch_all() -> dict[str, str]:
        paths: dict[str, str] = {}
        for file in files:
            filename = str(file["name"])
            paths[filename] = await web_resources.get_web_resource(
                str(file["url"]),
                name=f"moonshine/{arch}/{filename}",
                module="CorePluginVoiceAgent",
            )
        return paths

    paths = asyncio.run(fetch_all())
    model_dir = os.path.dirname(next(iter(paths.values())))
    for filename, path in paths.items():
        if not os.path.isfile(path):
            raise FileNotFoundError(
                f"Moonshine model file missing after fetch: {path}"
            )
        expected = os.path.join(model_dir, filename)
        if os.path.abspath(path) != os.path.abspath(expected):
            raise ValueError(
                f"Moonshine manifest files are not in one directory: "
                f"{filename} at {path}"
            )
    with _moonshine_model_lock:
        _moonshine_model_paths[arch] = model_dir
    return model_dir


def _handle_engine_event(
    event: dict[str, Any],
    on_utterance: Callable[[str], None],
    on_error: Callable[[str], None],
) -> None:
    """Dispatch one engine stdout JSON line to the supervisor callbacks.

    Partials are dropped for now; they exist so a future UI can show
    live captions without an engine change.
    """
    kind = event.get("type")
    if kind == "final":
        text = str(event.get("text") or "").strip()
        if text:
            on_utterance(text)
    elif kind == "error":
        message = str(
            event.get("message") or event.get("text") or "engine error"
        )
        on_error(message)


def _read_engine_output(
    proc: subprocess.Popen[str],
    on_utterance: Callable[[str], None],
    on_error: Callable[[str], None],
    on_ready: Callable[[], None],
) -> str:
    """Forward engine JSON lines until the engine stops.

    Returns the engine's own explanation for stopping, or ``""``.
    """
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            logger.debug("moonshine-stt (non-JSON): %s", line)
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "ready":
            logger.info(
                "moonshine-stt ready jack_client=%s port=%s rate=%s",
                event.get("jack_client"),
                event.get("jack_port"),
                event.get("sample_rate"),
            )
            on_ready()
            continue
        if event.get("type") == "fatal":
            return str(event.get("message") or "engine error")
        try:
            _handle_engine_event(event, on_utterance, on_error)
        except Exception:
            # A bad shortcut or agent must not take recognition down.
            logger.exception("Could not handle moonshine-stt event")
    return ""


class MoonshineSTT:
    """Supervises the Moonshine engine subprocess for one voice agent.

    The engine is a JACK client; it auto-connects (with reconnect) to
    ``config.jack_input`` when set.  Mute, keyterm bias, and the JACK
    connection are pushed live over the engine's stdin JSON lines; the
    Moonshine model is fixed at launch, so a model change restarts the
    engine (see :func:`_stt_restart_needed`).

    If the engine stops or fails to start for any reason, it is started
    again with a growing delay until :meth:`stop` is called.

    Callbacks: ``on_utterance(text)`` for each final transcript,
    ``on_error(message)`` for engine errors, and ``on_status(status,
    message)`` where status is one of:

    - ``starting``: loading the model and connecting to JACK
    - ``running``: listening
    - ``stable``: has been running long enough to call it recovered
    - ``failed``: stopped, and will be restarted after a delay
    """

    def __init__(
        self,
        config: VoiceConfig,
        on_utterance: Callable[[str], None],
        on_error: Callable[[str], None],
        on_status: Callable[[str, str], None] = lambda status, message: None,
    ) -> None:
        self._config = config
        self._on_utterance = on_utterance
        self._on_error = on_error
        self._on_status = on_status
        self._proc: subprocess.Popen[str] | None = None
        #: Guards _proc, _config and _muted together with writes to the
        #: engine, so a change made during a restart is never lost or stale.
        self._lock = threading.Lock()
        self._muted = False
        self._recovered = False
        self._stop_event = threading.Event()

    # -- lifecycle --------------------------------------------------------

    def start(self) -> None:
        """Fetch the model and run the engine from a background thread."""
        threading.Thread(
            target=self._supervise, daemon=True, name="moonshine-stt"
        ).start()

    def _status(self, status: str, message: str = "") -> None:
        if self._stop_event.is_set():
            return
        try:
            self._on_status(status, message)
        except Exception:
            logger.exception("Voice agent status callback failed")

    def _supervise(self) -> None:
        delay = 1.0
        while not self._stop_event.is_set():
            self._status("starting")
            self._recovered = False
            try:
                reason = self._run_engine()
            except Exception as exc:
                logger.exception("moonshine-stt engine failed")
                reason = str(exc) or type(exc).__name__
            if self._stop_event.is_set():
                return
            if self._recovered:
                delay = 1.0
            logger.error(
                "moonshine-stt stopped: %s. Restarting in %d s", reason, delay
            )
            self._status("failed", f"{reason}. Restarting in {delay:.0f} s")
            self._stop_event.wait(delay)
            delay = min(delay * 2, MAX_RESTART_DELAY)

    def _run_engine(self) -> str:
        """Run the engine once, and return why it stopped."""
        config = self._config
        try:
            model_dir = _ensure_moonshine_model(config.moonshine_model)
        except Exception as exc:
            raise RuntimeError(
                f"Moonshine model download failed: {exc}"
            ) from exc
        if self._stop_event.is_set():
            return ""
        config = self._config
        proc = subprocess.Popen(
            _moonshine_engine_cmd(
                model_dir,
                config.moonshine_model,
                "kaithem-voice",
                config.jack_input,
                ",".join(config.recognition_keywords()),
            ),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

        def on_stable() -> None:
            self._recovered = True
            self._status("stable")

        stable_timer = threading.Timer(ENGINE_STABLE_SECONDS, on_stable)
        stable_timer.daemon = True

        def on_ready() -> None:
            self._status("running")
            stable_timer.start()

        try:
            with self._lock:
                if self._stop_event.is_set():
                    return ""
                self._proc = proc
                self._send_to(proc, {"type": "set_muted", "muted": self._muted})
                if self._config is not config:
                    self._send_config(proc, self._config)
            reason = _read_engine_output(
                proc, self._on_utterance, self._on_error, on_ready
            )
        finally:
            stable_timer.cancel()
            with self._lock:
                if self._proc is proc:
                    self._proc = None
            self._terminate(proc)
        return reason or f"Engine exited with code {proc.returncode}"

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            proc = self._proc
            self._proc = None
            if proc is not None:
                self._send_to(proc, {"type": "shutdown"})
        if proc is not None:
            self._terminate(proc)

    def _terminate(self, proc: subprocess.Popen[str]) -> None:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                logger.warning("moonshine-stt engine did not exit; killing")
                proc.kill()
                proc.wait()

    # -- live updates -------------------------------------------------------

    def set_muted(self, muted: bool) -> None:
        with self._lock:
            self._muted = bool(muted)
            if self._proc is not None:
                self._send_to(
                    self._proc, {"type": "set_muted", "muted": self._muted}
                )

    def update_config(self, config: VoiceConfig) -> None:
        """Push keyterm bias and the JACK connection to the running engine."""
        with self._lock:
            self._config = config
            if self._proc is not None:
                self._send_config(self._proc, config)

    def _send_config(
        self, proc: subprocess.Popen[str], config: VoiceConfig
    ) -> None:
        self._send_to(
            proc,
            {"type": "set_keyterms", "keyterms": config.recognition_keywords()},
        )
        self._send_to(
            proc, {"type": "set_jack_connect", "port": config.jack_input}
        )

    @staticmethod
    def _send_to(proc: subprocess.Popen[str], payload: dict[str, Any]) -> None:
        if proc.stdin is None:
            return
        try:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            logger.warning("moonshine-stt engine stdin closed", exc_info=True)


class VoiceAgentRuntime(resource_types.ResourceTypeRuntimeObject):
    """Runtime state for one ``voice_agent`` resource."""

    def __init__(self, module: str, resource: str, data: dict[str, Any]):
        self.module = module
        self.resource = resource
        self.config = VoiceConfig.from_raw(data.get("data", {}))
        self._closed = False
        self._muted = False

        self._listeners: set[Callable[[dict[str, Any]], None]] = set()
        self._listeners_lock = threading.Lock()

        self._stt: MoonshineSTT | None = None
        self._stt_status = "starting"
        self._stt_message = ""
        self._stt_failures = 0
        self._stt_was_running = False
        self._stt_alert = alerts.Alert(
            f"Voice agent {module}/{resource} speech recognition",
            priority="error",
            description="Speech recognition stopped working",
        )
        self._agent_session: Any = None
        self._agent_queue: queue.Queue[Any] = queue.Queue()
        self._tts_engine: Any = None
        self._tts_warm_model: str | None = None
        self._tts_lock = threading.Lock()

        self._router = UtteranceRouter(
            get_config=lambda: self.config,
            trigger_shortcut=self._trigger_shortcut,
            ask_agent=self._ask_agent,
            reset_agent=self._reset_agent,
            emit=self._emit,
        )

        with _active_agents_lock:
            _active_agents[(module, resource)] = self

        self._start_stt()
        self._agent_thread = threading.Thread(
            target=self._agent_loop, name="voice-agent-ai", daemon=True
        )
        self._agent_thread.start()
        self._prewarm_tts(self.config.tts_model)

    # -- listeners --------------------------------------------------------

    def add_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        with self._listeners_lock:
            self._listeners.add(listener)

    def remove_listener(
        self, listener: Callable[[dict[str, Any]], None]
    ) -> None:
        with self._listeners_lock:
            self._listeners.discard(listener)

    def _emit(self, event: dict[str, Any]) -> None:
        event = dict(event)
        event.setdefault("time", time.time())
        with self._listeners_lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                logger.exception("Voice agent listener failed")

    # -- config -----------------------------------------------------------

    def apply_config(self, raw: dict[str, Any]) -> None:
        """Apply a new resource ``data`` dict to the running runtime."""
        new = VoiceConfig.from_raw(raw)
        old = self.config
        self.config = new
        if self._stt is not None:
            if _stt_restart_needed(old, new):
                self._restart_stt()
            else:
                self._stt.update_config(new)
        if old.tts_model != new.tts_model:
            self._prewarm_tts(new.tts_model)
        self._emit({"type": "config", "state": self.snapshot()})

    def _start_stt(self) -> None:
        try:
            self._stt = MoonshineSTT(
                config=self.config,
                on_utterance=self._on_utterance,
                on_error=self._on_error,
                on_status=self._on_stt_status,
            )
            self._stt.set_muted(self._muted)
            self._stt.start()
        except Exception:
            logger.exception(
                "Failed to start speech recognition for %s/%s",
                self.module,
                self.resource,
            )

    def _restart_stt(self) -> None:
        if self._stt is not None:
            self._stt.stop()
            self._stt = None
        self._start_stt()

    # -- utterance pipeline ----------------------------------------------

    def _on_utterance(self, text: str) -> None:
        self._router.process(text, "stt")

    def submit_manual(self, text: str) -> None:
        """Process typed text exactly as if it came from the model."""
        self._router.process(text, "manual")

    def _on_error(self, message: str) -> None:
        self._emit({"type": "error", "text": message})

    def _on_stt_status(self, status: str, message: str) -> None:
        if status == "stable":
            self._stt_failures = 0
            self._stt_alert.release()
            return
        if status == "running":
            self._stt_was_running = True
        elif status == "failed":
            self._stt_failures += 1
            self._emit({"type": "error", "text": message})
            # JACK or the network may still be coming up when Kaithem does,
            # so only a repeated failure is an alarm if it never worked.
            if self._stt_was_running or self._stt_failures >= 3:
                self._stt_alert.trip(message)
        self._stt_status = status
        self._stt_message = message
        self._emit({"type": "stt_status", "status": status, "text": message})

    def _trigger_shortcut(self, code: str) -> None:
        try:
            from kaithem.api import chandler

            chandler.shortcut(code)
        except Exception:
            logger.exception("Failed to trigger shortcut %s", code)

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self._stt is not None:
            self._stt.set_muted(self._muted)
        self._emit({"type": "mute", "muted": self._muted})

    # -- agent session ----------------------------------------------------

    def _ask_agent(self, text: str) -> None:
        self._agent_queue.put(text)

    def _reset_agent(self) -> None:
        self._agent_queue.put(_RESET_SESSION)

    def _agent_loop(self) -> None:
        while True:
            item = self._agent_queue.get()
            if item is None:
                return
            if item is _RESET_SESSION:
                self._agent_session = None
                continue
            self._run_agent(str(item))

    def _run_agent(self, text: str) -> None:
        try:
            from kaithem.api import ai

            if self._agent_session is None:
                self._agent_session = ai.agent_session(
                    self.config.agent_id,
                    output_tokens=self.config.output_tokens,
                )
            output = self._agent_session.ask(text)
        except Exception as exc:
            logger.exception("Voice agent AI query failed")
            self._emit({"type": "error", "text": str(exc)})
            return
        if output is None:
            return
        response = str(output)
        self._emit({"type": "agent_response", "text": response})
        self._speak(response)

    # -- text to speech ---------------------------------------------------

    def _prewarm_tts(self, model: str) -> None:
        """Load ``model`` from the core TTS plugin in the background.

        The engine is held on the runtime so the TTS plugin's weak model
        cache keeps it alive; :meth:`_get_tts_engine` then finds it
        instantly.  A model already loading is not started twice.
        """
        if not model or self._closed:
            return
        with self._tts_lock:
            if self._tts_warm_model == model:
                return
            if self._tts_engine is not None and self._tts_engine.name == model:
                return
            self._tts_warm_model = model

        def worker() -> None:
            from kaithem.src.plugins.CorePluginTTS import get_model

            try:
                engine = get_model(model, timeout=600)
            except Exception:
                logger.exception("Failed to prewarm TTS model %s", model)
                engine = None
            with self._tts_lock:
                self._tts_warm_model = None
                if engine is not None and not self._closed:
                    self._tts_engine = engine

        threading.Thread(
            target=worker, daemon=True, name="voice-agent-tts-prewarm"
        ).start()

    def _get_tts_engine(self, model: str) -> Any:
        """The loaded TTS engine for ``model``, or None if not ready yet.

        The engine comes from the core TTS plugin's global model cache.  A
        missing engine starts a background prewarm so a later response can
        speak.
        """
        with self._tts_lock:
            engine = self._tts_engine
        if engine is not None and engine.name == model:
            return engine
        self._prewarm_tts(model)
        return None

    def _speak(self, text: str) -> None:
        """Speak an agent response through the configured TTS engine."""
        model = self.config.tts_model
        if not model or not text:
            return
        try:
            engine = self._get_tts_engine(model)
            if engine is None:
                return
            engine.speak(text, device=self.config.tts_device, sid=0)
        except Exception:
            logger.exception("Voice agent text to speech failed")
            self._emit({"type": "error", "text": "Text to speech failed"})

    # -- state ------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return {
            "title": self.config.title or self.resource,
            "jack_input": self.config.jack_input,
            "moonshine_model": self.config.moonshine_model,
            "wake_phrase": self.config.wake_phrase,
            "wake_timeout": self.config.wake_timeout,
            "agent_id": self.config.agent_id,
            "output_tokens": self.config.output_tokens,
            "tts_model": self.config.tts_model,
            "tts_device": self.config.tts_device,
            "keywords": [dict(mapping) for mapping in self.config.keywords],
            "muted": self._muted,
            "session_active": self._router.session_active,
            "stt_status": self._stt_status,
            "stt_message": self._stt_message,
        }

    @override
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        with _active_agents_lock:
            _active_agents.pop((self.module, self.resource), None)

        self._agent_queue.put(None)
        if self._stt is not None:
            self._stt.stop()
            self._stt = None
        if self._stt_alert.sm.state != "normal":
            self._stt_alert.release()
            self._stt_alert.acknowledge()


# -- resource type ----------------------------------------------------------


#: One keyword trigger: a spoken phrase and the shortcut it fires.
KEYWORD_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "keyword": {"type": "string"},
        "shortcut": {"type": "string"},
    },
}

#: The list of keyword triggers, shared by the schema editor and the page.
KEYWORD_ARRAY_SCHEMA: dict[str, Any] = {
    "type": "array",
    "title": "Keyword Triggers",
    "items": KEYWORD_ITEM_SCHEMA,
    "default": [],
}


VOICE_AGENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "title": "Display Name"},
        "jack_input": {
            "type": "string",
            "title": "JACK Audio Source",
            "description": "Full JACK source port name (client:port) the "
            "engine auto-connects to; empty leaves it unconnected",
        },
        "moonshine_model": {
            "type": "string",
            "title": "Moonshine Model",
            "enum": list(MOONSHINE_MODELS),
            "default": DEFAULT_MOONSHINE_MODEL,
        },
        "wake_phrase": {
            "type": "string",
            "title": "Wake Phrase",
            "description": "Opens a command session; removed from the "
            "start of the utterance that carries it",
        },
        "wake_timeout": {
            "type": "number",
            "title": "Session Timeout (seconds)",
            "default": DEFAULT_WAKE_TIMEOUT,
            "minimum": MIN_WAKE_TIMEOUT,
            "maximum": MAX_WAKE_TIMEOUT,
        },
        "agent_id": {
            "type": "string",
            "title": "AI Agent ID",
            "description": "Conversation resource that non-keyword "
            "utterances are sent to",
        },
        "output_tokens": {
            "type": "integer",
            "title": "Max Output Tokens",
            "default": DEFAULT_OUTPUT_TOKENS,
            "minimum": MIN_OUTPUT_TOKENS,
            "maximum": MAX_OUTPUT_TOKENS,
        },
        "tts_model": {
            "type": "string",
            "title": "TTS Model",
            "description": "Text to speech model used to speak agent "
            "responses; empty disables speech",
        },
        "tts_device": {
            "type": "string",
            "title": "TTS Output Device",
            "description": "PortAudio output device for speech; empty uses "
            "the system default",
        },
        "keywords": KEYWORD_ARRAY_SCHEMA,
    },
}

VOICE_AGENT_DEFAULT: dict[str, Any] = {
    "moonshine_model": DEFAULT_MOONSHINE_MODEL,
    "wake_timeout": DEFAULT_WAKE_TIMEOUT,
    "output_tokens": DEFAULT_OUTPUT_TOKENS,
    "tts_model": "",
    "tts_device": "",
    "keywords": [],
}


def _data_from_kwargs(
    existing: dict[str, Any], kwargs: dict[str, Any]
) -> dict[str, Any]:
    """Build a resource ``data`` dict from submitted form values.

    A field that the form submitted wins even when it is empty, so the
    edit dialog can clear a value.  Only fields the form did not send fall
    back to the existing data.
    """
    raw = dict(existing)

    def submitted(key: str) -> Any:
        if key in kwargs:
            return kwargs.get(key)
        return raw.get(key)

    title = submitted("title")
    if not title:
        # On create the display name defaults to the resource name.
        title = kwargs.get("name")
    raw["title"] = str(title or "").strip()
    raw["jack_input"] = str(submitted("jack_input") or "").strip()
    raw["moonshine_model"] = _coerce_moonshine_model(
        submitted("moonshine_model")
    )
    raw["wake_phrase"] = str(submitted("wake_phrase") or "").strip()
    raw["wake_timeout"] = _coerce_float(
        submitted("wake_timeout"),
        MIN_WAKE_TIMEOUT,
        MAX_WAKE_TIMEOUT,
        DEFAULT_WAKE_TIMEOUT,
    )
    raw["agent_id"] = str(submitted("agent_id") or "").strip()
    raw["output_tokens"] = _coerce_int(
        submitted("output_tokens"),
        MIN_OUTPUT_TOKENS,
        MAX_OUTPUT_TOKENS,
        DEFAULT_OUTPUT_TOKENS,
    )
    raw["tts_model"] = str(submitted("tts_model") or "").strip()
    raw["tts_device"] = str(submitted("tts_device") or "").strip()
    raw["keywords"] = _parse_keywords(submitted("keywords"))
    return raw


class VoiceAgentType(resource_types.ResourceType):
    """The ``voice_agent`` resource type."""

    def __init__(self) -> None:
        super().__init__(
            RESOURCE_TYPE, mdi_icon="microphone-message", priority=55.0
        )

    # -- lifecycle --------------------------------------------------------
    @override
    def on_load(self, module, resource, data):
        VoiceAgentRuntime(module, resource, data)

    @override
    def on_update(self, module, resource, data):
        runtime = _get_runtime(module, resource)
        if runtime is None:
            VoiceAgentRuntime(module, resource, data)
        else:
            runtime.apply_config(data.get("data", {}))

    @override
    def on_unload(self, module, resource, data):
        runtime = _get_runtime(module, resource)
        if runtime is not None:
            runtime.close()

    @override
    def on_delete(self, module, resource, data):
        self.on_unload(module, resource, data)

    @override
    def on_delete_module(self, module):
        with _active_agents_lock:
            keys = [key for key in _active_agents if key[0] == module]
        for _module, resource in keys:
            runtime = _get_runtime(module, resource)
            if runtime is not None:
                runtime.close()

    # -- editor -----------------------------------------------------------
    @override
    def blurb(self, module, resource, data):
        raw = dict(data.get("data") or {})
        parts = [
            '<div class="va-blurb">',
            '<span class="mdi mdi-microphone-message"></span> ',
            f"Moonshine: {raw.get('moonshine_model', DEFAULT_MOONSHINE_MODEL)}",
        ]
        if raw.get("jack_input"):
            parts.append(f" | Source: {raw['jack_input']}")
        if raw.get("agent_id"):
            parts.append(f" | Agent: {raw['agent_id']}")
        if raw.get("keywords"):
            parts.append(f" | Keywords: {len(raw['keywords'])}")
        parts.append(
            f' | <a href="/voice-agent/{quote(module)}/'
            f'{quote(resource)}">Open Console</a>'
        )
        parts.append("</div>")
        return "".join(parts)

    def _device_suggestions(self) -> list[tuple[str, str]]:
        ports = list_jack_input_ports()
        suggestions = [(port["name"], port["name"]) for port in ports]
        suggestions.insert(0, ("", "none (unconnected)"))
        return suggestions

    def _output_device_suggestions(self) -> list[tuple[str, str]]:
        devices = list_portaudio_output_devices()
        suggestions = [(device["name"], device["name"]) for device in devices]
        suggestions.insert(0, ("", "system default"))
        return suggestions

    def _tts_model_suggestions(self) -> list[tuple[str, str]]:
        suggestions = [("", "none")]
        for model in list_tts_models():
            name = str(model.get("name") or "")
            if not name:
                continue
            size = model.get("size")
            label = f"{name} {size}MB" if size else name
            suggestions.append((name, label))
        return suggestions

    @override
    def create_page(self, module, path):
        d = dialogs.SimpleDialog("New Voice Agent")
        d.text_input("name", title="Resource Name")
        d.text_input("title", title="Display Name")
        d.text_input(
            "jack_input",
            title="JACK Audio Source",
            suggestions=self._device_suggestions(),
        )
        d.selection(
            "moonshine_model",
            options=list(MOONSHINE_MODELS),
            default=DEFAULT_MOONSHINE_MODEL,
            title="Moonshine Model",
        )
        d.text_input("wake_phrase", title="Wake Phrase")
        d.text_input(
            "wake_timeout",
            title="Session Timeout (seconds)",
            default=str(DEFAULT_WAKE_TIMEOUT),
        )
        d.text_input("agent_id", title="AI Agent ID")
        d.text_input(
            "output_tokens",
            title="Max Output Tokens",
            default=str(DEFAULT_OUTPUT_TOKENS),
        )
        d.text_input(
            "tts_model",
            title="TTS Model",
            suggestions=self._tts_model_suggestions(),
        )
        d.text_input(
            "tts_device",
            title="TTS Output Device",
            suggestions=self._output_device_suggestions(),
        )
        d.json_editor(
            "keywords",
            KEYWORD_ARRAY_SCHEMA,
            default=[],
        )
        d.submit_button("Save")
        return d.render(self.get_create_target(module, path))

    @override
    def edit_page(self, module, resource, data):
        raw = dict(data.get("data") or {})
        d = dialogs.SimpleDialog("Editing Voice Agent")
        d.text_input(
            "title",
            title="Display Name",
            default=str(raw.get("title") or ""),
        )
        d.text_input(
            "jack_input",
            title="JACK Audio Source",
            default=str(raw.get("jack_input") or ""),
            suggestions=self._device_suggestions(),
        )
        d.selection(
            "moonshine_model",
            options=list(MOONSHINE_MODELS),
            default=str(raw.get("moonshine_model") or DEFAULT_MOONSHINE_MODEL),
            title="Moonshine Model",
        )
        d.text_input(
            "wake_phrase",
            title="Wake Phrase",
            default=str(raw.get("wake_phrase") or ""),
        )
        d.text_input(
            "wake_timeout",
            title="Session Timeout (seconds)",
            default=str(raw.get("wake_timeout") or DEFAULT_WAKE_TIMEOUT),
        )
        d.text_input(
            "agent_id",
            title="AI Agent ID",
            default=str(raw.get("agent_id") or ""),
        )
        d.text_input(
            "output_tokens",
            title="Max Output Tokens",
            default=str(raw.get("output_tokens") or DEFAULT_OUTPUT_TOKENS),
        )
        d.text_input(
            "tts_model",
            title="TTS Model",
            default=str(raw.get("tts_model") or ""),
            suggestions=self._tts_model_suggestions(),
        )
        d.text_input(
            "tts_device",
            title="TTS Output Device",
            default=str(raw.get("tts_device") or ""),
            suggestions=self._output_device_suggestions(),
        )
        d.json_editor(
            "keywords",
            KEYWORD_ARRAY_SCHEMA,
            default=raw.get("keywords") or [],
        )
        d.link(
            "Open Console",
            f"/voice-agent/{quote(module)}/{quote(resource)}",
        )
        d.submit_button("Save")
        return d.render(self.get_update_target(module, resource))

    @override
    def on_create_request(self, module, resource, kwargs):
        return {
            "resource": {"type": RESOURCE_TYPE},
            "name": kwargs.get("name") or "",
            "data": _data_from_kwargs({}, kwargs),
        }

    @override
    def on_update_request(self, module, resource, data, kwargs):
        new_data = resource_types.mutable_copy_resource(data)
        new_data["data"] = _data_from_kwargs(
            dict(data.get("data") or {}), kwargs
        )
        return new_data


resource_types.register_resource_type(VoiceAgentType())


# -- resource helpers -------------------------------------------------------


def _resource_data(module: str, resource: str) -> dict[str, Any] | None:
    """Return a shallow copy of a resource's full data dict."""
    try:
        return dict(modules_state.ActiveModules[module][resource])
    except (KeyError, TypeError):
        return None


def _persist_settings(
    module: str, resource: str, partial: dict[str, Any]
) -> dict[str, Any]:
    """Validate, persist, and apply a settings patch.  Blocking."""
    data = _resource_data(module, resource)
    if data is None:
        raise KeyError(resource)
    result = modules_state.mutable_copy_resource(data)
    result["data"] = _apply_partial(dict(result.get("data") or {}), partial)
    modules_state.raw_insert_resource(module, resource, result)
    runtime = _get_runtime(module, resource)
    if runtime is not None:
        runtime.apply_config(result["data"])
    return result["data"]


# -- REST API ---------------------------------------------------------------


@api_bp.route("/devices", methods=["GET"])
@web.admin_only_api()
async def list_devices():
    """Every JACK source audio port, for the console's datalist."""
    devices = await asyncio.to_thread(list_jack_input_ports)
    return quart.jsonify({"status": "ok", "devices": devices})


@api_bp.route("/output-devices", methods=["GET"])
@web.admin_only_api()
async def list_output_devices():
    """Every PortAudio output device, for the console's datalist."""
    devices = await asyncio.to_thread(list_portaudio_output_devices)
    return quart.jsonify({"status": "ok", "devices": devices})


@api_bp.route("/shortcuts", methods=["GET"])
@web.admin_only_api()
def list_shortcuts():
    """Every Chandler shortcut code that currently has a listener."""
    from kaithem.src.chandler.global_actions import get_sc_codes

    return quart.jsonify({"status": "ok", "shortcuts": get_sc_codes()})


@api_bp.route("/meta", methods=["GET"])
@web.admin_only_api()
async def api_meta():
    """Moonshine models, limits, and TTS models, so the console has one source."""
    tts_models = await asyncio.to_thread(list_tts_models)
    return quart.jsonify(
        {
            "status": "ok",
            "moonshine_models": [
                {"slug": slug, "label": label}
                for slug, label in MOONSHINE_MODELS.items()
            ],
            "wake_timeout": {
                "min": MIN_WAKE_TIMEOUT,
                "max": MAX_WAKE_TIMEOUT,
                "default": DEFAULT_WAKE_TIMEOUT,
            },
            "output_tokens": {
                "min": MIN_OUTPUT_TOKENS,
                "max": MAX_OUTPUT_TOKENS,
                "default": DEFAULT_OUTPUT_TOKENS,
            },
            "tts_models": tts_models,
        }
    )


@api_bp.route("/<module>/<resource>/state", methods=["GET"])
@web.admin_only_api()
async def get_state(module: str, resource: str):
    """The current settings and live flags of one voice agent."""
    runtime = _get_runtime(module, resource)
    if runtime is None:
        return quart.jsonify({"error": "not_found"}), 404
    return quart.jsonify({"status": "ok", "state": runtime.snapshot()})


@api_bp.route("/<module>/<resource>/config", methods=["POST"])
@web.admin_only_api()
async def set_config(module: str, resource: str):
    """Patch persisted settings and apply them to the live runtime."""
    runtime = _get_runtime(module, resource)
    if runtime is None:
        return quart.jsonify({"error": "not_found"}), 404
    body = await quart.request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict) or not body:
        return quart.jsonify({"error": "invalid_request"}), 400
    try:
        await asyncio.to_thread(_persist_settings, module, resource, body)
    except (TypeError, ValueError) as exc:
        return quart.jsonify(
            {"error": "invalid_request", "message": str(exc)}
        ), 400
    return quart.jsonify({"status": "ok", "state": runtime.snapshot()})


@api_bp.route("/<module>/<resource>/mute", methods=["POST"])
@web.admin_only_api()
async def set_mute(module: str, resource: str):
    """Turn transcription on or off for the running resource."""
    runtime = _get_runtime(module, resource)
    if runtime is None:
        return quart.jsonify({"error": "not_found"}), 404
    body = await quart.request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict) or not isinstance(body.get("muted"), bool):
        return quart.jsonify({"error": "invalid_request"}), 400
    runtime.set_muted(body["muted"])
    return quart.jsonify({"status": "ok", "state": runtime.snapshot()})


@api_bp.route("/<module>/<resource>/transcript", methods=["POST"])
@web.admin_only_api()
async def send_transcript(module: str, resource: str):
    """Process typed text as though the model had spoken it."""
    runtime = _get_runtime(module, resource)
    if runtime is None:
        return quart.jsonify({"error": "not_found"}), 404
    body = await quart.request.get_json(force=True, silent=True) or {}
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip():
        return quart.jsonify({"error": "invalid_request"}), 400
    runtime.submit_manual(text)
    return quart.jsonify({"status": "ok"})


quart_app.register_blueprint(api_bp)


# -- page and WebSocket -----------------------------------------------------


@quart_app.route("/voice-agent/<module>/<resource>")
async def voice_agent_page(module: str, resource: str):
    """Redirect to the Vite console for one voice agent."""
    web.require("system_admin")
    target = f"{_VITE_PAGE}?module={quote(module)}&resource={quote(resource)}"
    return quart.redirect(target)


def _ws_admin() -> bool:
    return web.has_permission("system_admin", asgi=quart.websocket.scope)


async def _ws_send_loop(websocket: Any, send_queue: asyncio.Queue[str]) -> None:
    while True:
        payload = await send_queue.get()
        await websocket.send(payload)


async def _ws_receive_loop(websocket: Any, runtime: VoiceAgentRuntime) -> None:
    while True:
        raw = await websocket.receive()
        if raw is None:
            break
        if not isinstance(raw, str):
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        kind = message.get("type")
        if kind == "transcript":
            text = message.get("text")
            if isinstance(text, str) and text.strip():
                runtime.submit_manual(text)


@quart_app.websocket("/voice-agent/ws/<module>/<resource>")
async def voice_agent_websocket(module: str, resource: str):
    """Stream live utterances and agent output to the console."""
    if not _ws_admin():
        await quart.websocket.close(1008)
        return
    runtime = _get_runtime(module, resource)
    if runtime is None:
        await quart.websocket.close(1008)
        return

    websocket = quart.websocket
    loop = asyncio.get_running_loop()
    send_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=1000)

    def put_event(event: dict[str, Any]) -> None:
        try:
            send_queue.put_nowait(json.dumps(event))
        except asyncio.QueueFull:
            logger.warning("Voice agent WebSocket queue full")

    def listener(event: dict[str, Any]) -> None:
        try:
            loop.call_soon_threadsafe(put_event, event)
        except RuntimeError:
            pass

    runtime.add_listener(listener)
    try:
        await websocket.send(
            json.dumps({"type": "state", "state": runtime.snapshot()})
        )
        send_task = asyncio.create_task(_ws_send_loop(websocket, send_queue))
        receive_task = asyncio.create_task(_ws_receive_loop(websocket, runtime))
        try:
            await asyncio.wait(
                {send_task, receive_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (send_task, receive_task):
                task.cancel()
            await asyncio.gather(
                send_task, receive_task, return_exceptions=True
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Voice agent WebSocket failed")
    finally:
        runtime.remove_listener(listener)


# -- shutdown ---------------------------------------------------------------


def _shutdown() -> None:
    with _active_agents_lock:
        runtimes = list(_active_agents.values())
    for runtime in runtimes:
        runtime.close()


at_shutdown(_shutdown)
