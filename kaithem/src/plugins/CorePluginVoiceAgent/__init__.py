# SPDX-License-Identifier: GPL-3.0-or-later
"""VoiceAgent plugin: Cactus Compute speech-to-text integration.

A ``voice_agent`` resource turns a microphone into a stream of utterances
and routes them through a small state machine:

- A wake phrase opens a short command session.  The phrase is stripped
  from the utterance that carries it, and the session stays open for
  ``wake_timeout`` seconds after the last utterance.
- While a session is open, an utterance containing a configured keyword
  fires that keyword's Chandler shortcut.  Any other utterance is handed
  to an ephemeral AI agent session.
- With no wake phrase the session is always open, so every utterance is
  processed.

Audio is captured with PortAudio (through ``sounddevice``), opened at the
device's native sample rate and resampled to the 16 kHz mono float samples
Cactus wants.  By default a Silero VAD model (via sherpa-onnx) detects
utterance boundaries; each complete utterance is then transcribed in one
shot by ``cactus.transcribe()``, avoiding the slow incremental-overlap
approach.  The legacy ``cactus.stream`` backend is also available.  This
module is the web layer: a REST API for devices and settings, one
WebSocket per open console, the redirect to the Vite page, and the runtime
registry keyed by ``(module, resource)``.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, override
from urllib.parse import quote

import quart
import structlog
from quart import Blueprint

from kaithem.api import resource_types, web
from kaithem.api.lifespan import at_shutdown
from kaithem.api.web import dialogs, quart_app
from kaithem.src import modules_state

logger = structlog.get_logger(__name__)

RESOURCE_TYPE = "voice_agent"

#: Silero VAD model URL for utterance boundary detection.
_SILERO_VAD_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/"
    "download/asr-models/silero_vad.onnx"
)

#: Pinned Cactus Whistle model snapshot, cached through the web resource
#: cache into the module's ``hf_models`` directory.
_CACTUS_WHISTLE_MODEL_URL = (
    "hf://Cactus-Compute/whistle@88cb00eeb8928ddbcd410b491584f938ba030b07"
)
_CACTUS_WHISTLE_WEIGHTS_NAME = "whistle.cact"

#: Recognition backends offered in the UI.
BACKENDS: tuple[str, ...] = ("cactus-vad",)

DEFAULT_WAKE_TIMEOUT = 3.0
DEFAULT_OUTPUT_TOKENS = 240
MIN_WAKE_TIMEOUT = 1.0
MAX_WAKE_TIMEOUT = 60.0
MIN_OUTPUT_TOKENS = 16
MAX_OUTPUT_TOKENS = 4096

#: Cactus transcribes 16 kHz mono audio; chunks are accumulated to roughly
#: one second before they are handed to ``cactus.stream``.
SAMPLE_RATE = 16000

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


def _coerce_backend(value: Any) -> str:
    """A valid backend name, or the default when none is given."""
    backend = str(value or "").strip()
    if not backend:
        return BACKENDS[0]
    if backend not in BACKENDS:
        raise ValueError(f"Unknown recognition backend: {backend!r}")
    return backend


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
    device_name: str = ""
    backend: str = "cactus-vad"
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
            device_name=str(raw.get("device_name") or "").strip(),
            backend=_coerce_backend(raw.get("backend")),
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
        """Wake phrase plus keyword phrases, for Cactus recognition hints."""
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
    if "device_name" in partial:
        data["device_name"] = str(partial["device_name"] or "").strip()
    if "backend" in partial:
        data["backend"] = _coerce_backend(partial["backend"])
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
    """Whether a config change must rebuild the recognition stream."""
    return (
        old.device_name != new.device_name
        or old.backend != new.backend
        or old.wake_phrase != new.wake_phrase
        or old.keywords != new.keywords
    )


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


def list_portaudio_devices() -> list[dict[str, str]]:
    """PortAudio input devices as ``[{"index", "name", "default_samplerate"}]``.

    ``name`` is the stable identifier the console stores and looks up, so
    the settings survive PortAudio renumbering devices between reboots.
    """
    return _list_portaudio_devices("max_input_channels")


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


def _find_input_device(device_name: str) -> int | None:
    """Resolve a stored device name to a PortAudio input device index.

    Matching is exact first, then case-insensitive substring, so a device
    keeps working when PortAudio appends an index to its name.  An empty
    ``device_name`` means the system default and yields ``None``.  Raises
    ``RuntimeError`` when a non-empty name matches no input device, rather
    than silently falling back to the wrong microphone.
    """
    name = device_name.strip()
    if not name:
        return None
    try:
        import sounddevice as sd
    except Exception as error:
        raise RuntimeError(
            "sounddevice is not installed; cannot open an audio device"
        ) from error
    devices = list(sd.query_devices())
    inputs = [
        (index, str(device.get("name", "")))
        for index, device in enumerate(devices)
        if device.get("max_input_channels", 0) > 0
    ]
    for index, candidate in inputs:
        if candidate == name:
            return index
    lowered = name.lower()
    for index, candidate in inputs:
        if lowered in candidate.lower():
            return index
    raise RuntimeError(f"no audio input device matches {name!r}")


# -- Silero VAD model download ----------------------------------------------

_silero_model_path: str | None = None
_silero_model_lock = threading.Lock()


def _ensure_silero_model() -> str:
    """Download (once) the Silero VAD ONNX model into the module's filedata.

    Returns the absolute path to ``silero_vad.onnx``.
    """
    global _silero_model_path
    with _silero_model_lock:
        if _silero_model_path is not None:
            return _silero_model_path
        from kaithem.api import web_resources

        try:
            # Run the download on a private loop in this thread.  The web
            # resource cache holds no loop-bound state, so this works even
            # at boot, before the server's event loop exists.
            _silero_model_path = asyncio.run(
                web_resources.get_web_resource(
                    _SILERO_VAD_MODEL_URL,
                    name="sherpa-onnx/silero_vad.onnx",
                    module="CorePluginVoiceAgent",
                )
            )
        except Exception:
            logger.exception("Failed to download Silero VAD model")
            raise
        return _silero_model_path


# -- Cactus Whistle model download ------------------------------------------

_cactus_model_path: str | None = None
_cactus_model_lock = threading.Lock()


def _ensure_cactus_model() -> str:
    """Download (once) the pinned Cactus Whistle snapshot into filedata.

    Returns the absolute path to ``whistle.cact``.
    """
    global _cactus_model_path
    with _cactus_model_lock:
        if _cactus_model_path is not None:
            return _cactus_model_path
        from kaithem.api import web_resources

        try:
            # Fetch on a private loop so this works even at boot, before
            # the server's event loop exists.
            snapshot_dir = asyncio.run(
                web_resources.get_web_resource(
                    _CACTUS_WHISTLE_MODEL_URL,
                    module="CorePluginVoiceAgent",
                    ensure_also_at_global=True,
                )
            )
            weights = os.path.join(snapshot_dir, _CACTUS_WHISTLE_WEIGHTS_NAME)
            if not os.path.isfile(weights):
                raise FileNotFoundError(
                    f"Cactus Whistle weights missing: {weights}"
                )
            _cactus_model_path = weights
        except Exception:
            logger.exception("Failed to download Cactus Whistle model")
            raise
        return _cactus_model_path


# -- VAD-based utterance accumulation ---------------------------------------


class CactusSTTVAD:
    """VAD-aware transcription using sherpa-onnx + cactus.transcribe().

    A daemon thread opens a PortAudio input stream, resamples to 16 kHz,
    feeds 32 ms windows to a Silero VAD detector, accumulates speech
    segments, and calls ``cactus.transcribe()`` on each complete utterance.
    This avoids the slow incremental-overlap approach of
    :class:`CactusSTT`.
    """

    #: Window size for the VAD model (Silero VAD uses 512 samples at 16 kHz).
    _VAD_WINDOW_SIZE = 512

    def __init__(
        self,
        config: VoiceConfig,
        on_utterance: Callable[[str], None],
        on_error: Callable[[str], None],
    ) -> None:
        self._config = config
        self._on_utterance = on_utterance
        self._on_error = on_error
        self._running = False
        self._muted = False
        self._thread: threading.Thread | None = None
        self._vad: Any = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, name="cactus-stt-vad", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    def update_config(self, config: VoiceConfig) -> None:
        self._config = config

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    def _run(self) -> None:
        try:
            vad_model_path = _ensure_silero_model()
            whistle_weights = _ensure_cactus_model()
            self._setup_sherpa(vad_model_path)
            self._stream_loop(whistle_weights)
        except Exception as exc:
            logger.exception("Cactus VAD speech recognition failed")
            self._on_error(str(exc))

    def _setup_sherpa(self, vad_model_path: str) -> None:
        """Create the VAD detector with Silero model."""
        import sherpa_onnx

        vad_cfg = sherpa_onnx.VadModelConfig()
        vad_cfg.silero_vad.model = vad_model_path
        vad_cfg.silero_vad.min_silence_duration = 0.25
        vad_cfg.sample_rate = SAMPLE_RATE
        vad_cfg.num_threads = 1
        vad_cfg.debug = False
        self._vad = sherpa_onnx.VoiceActivityDetector(
            vad_cfg, buffer_size_in_seconds=60
        )

    def _stream_loop(self, whistle_weights: str) -> None:
        """Open PortAudio, feed VAD, transcribe completed utterances."""
        import cactus
        import numpy as np
        import sounddevice as sd

        device = self._resolve_device()
        native_rate = self._native_rate(sd, device)
        resample = self._resample(native_rate)

        # VAD window size in samples (Silero VAD uses 512 at 16 kHz).
        window_size = self._VAD_WINDOW_SIZE

        # Buffer for leftover samples < window_size between callbacks.
        pending: list[np.ndarray] = []
        pending_lock = threading.Lock()

        def callback(indata: Any, frames: int, time_info: Any, status: Any):
            if status:
                logger.warning("PortAudio status: %s", status)
            samples = indata[:, 0]
            try:
                resampled = resample(samples)
                with pending_lock:
                    # Prepend leftover from previous callback
                    if pending:
                        resampled = np.concatenate(
                            [np.concatenate(pending), resampled]
                        )
                        pending.clear()
                    # Feed complete windows to VAD
                    offset = 0
                    while offset + window_size <= len(resampled):
                        chunk = resampled[offset : offset + window_size]
                        self._vad.accept_waveform(chunk.tolist())
                        offset += window_size
                    # Keep remainder for next callback
                    if offset < len(resampled):
                        pending.append(resampled[offset:])
            except Exception:
                logger.exception("VAD accept_waveform failed")

        with sd.InputStream(
            device=device,
            channels=1,
            samplerate=native_rate,
            dtype="float32",
            callback=callback,
        ):
            while self._running:
                # VAD only queues complete utterances; wait for one.
                if self._vad.empty():
                    time.sleep(0.02)
                    continue
                segment = self._vad.front
                # ``segment.samples`` is the entire detected utterance.  The
                # ``pending`` buffer is only for window alignment, not content.
                utterance_samples = np.asarray(
                    segment.samples, dtype=np.float32
                )
                self._vad.pop()
                if len(utterance_samples) == 0:
                    continue
                try:
                    result = cactus.transcribe(
                        utterance_samples,
                        keywords=self._config.recognition_keywords(),
                        weights=whistle_weights,
                    )
                    text = str(result.get("text") or "").strip()
                    if text:
                        self._on_utterance(text)
                except Exception:
                    logger.exception("Utterance transcription failed")

            # Drain any segment the VAD was holding when we stopped.
            self._vad.flush()

    def _resolve_device(self) -> int | None:
        """The configured PortAudio input device index, or the default."""
        return _find_input_device(self._config.device_name)

    @staticmethod
    def _native_rate(sd: Any, device: int | None) -> int:
        """The device's default sample rate, in Hz."""
        info = (
            sd.query_devices(device, kind="input")
            if device is not None
            else sd.query_devices(kind="input")
        )
        return int(info["default_samplerate"])

    @staticmethod
    def _resample(native_rate: int) -> Callable[[Any], Any]:
        """A stream resampler from ``native_rate`` to 16 kHz, or identity."""
        if native_rate == SAMPLE_RATE:
            return lambda samples: samples
        import soxr

        stream = soxr.ResampleStream(
            native_rate, SAMPLE_RATE, 1, dtype="float32", quality="HQ"
        )
        return stream.resample_chunk

    @staticmethod
    def _join(blocks: list[Any]) -> Any:
        import numpy

        return numpy.concatenate(blocks)

    @staticmethod
    def _silence(count: int) -> Any:
        import numpy

        return numpy.zeros(count, numpy.float32)


class CactusSTT:
    """Streams microphone audio through Cactus Compute for transcription.

    A daemon thread opens a PortAudio input stream at the device's native
    sample rate -- the one thing Cactus cannot compensate for -- and
    resamples it to the 16 kHz mono float samples ``cactus.stream`` wants,
    using the same streaming soxr resampler Cactus's own microphone code
    uses.  Committed text is handed to ``on_utterance``.  While muted,
    silence is fed instead so the model stays warm but produces nothing.
    """

    def __init__(
        self,
        config: VoiceConfig,
        on_utterance: Callable[[str], None],
        on_error: Callable[[str], None],
    ) -> None:
        self._config = config
        self._on_utterance = on_utterance
        self._on_error = on_error
        self._running = False
        self._muted = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, name="cactus-stt", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    def update_config(self, config: VoiceConfig) -> None:
        self._config = config

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    def _run(self) -> None:
        try:
            import cactus

            weights = _ensure_cactus_model()
            for result in cactus.stream(
                self._chunks(),
                keywords=self._config.recognition_keywords(),
                weights=weights,
            ):
                text = str(result.get("text") or "").strip()
                if text:
                    self._on_utterance(text)
        except Exception as exc:
            logger.exception("Cactus speech recognition failed")
            self._on_error(str(exc))

    def _chunks(self) -> Iterator[Any]:
        """Yield ~1s of 16 kHz mono samples until stopped.

        Audio arrives from PortAudio at whatever rate the device natively
        runs at; ``_resample`` converts it to the 16 kHz Cactus expects,
        accumulating roughly one second per yielded chunk.
        """
        import sounddevice as sd

        device = self._resolve_device()
        native_rate = self._native_rate(sd, device)
        resample = self._resample(native_rate)
        audio: queue.Queue[Any] = queue.Queue(maxsize=64)

        def callback(indata: Any, frames: int, time_info: Any, status: Any):
            if status:
                logger.warning("PortAudio status: %s", status)
            samples = indata[:, 0]
            try:
                audio.put_nowait(resample(samples))
            except queue.Full:
                # Drop the block rather than grow latency without bound.
                pass

        pending: list[Any] = []
        held = 0
        with sd.InputStream(
            device=device,
            channels=1,
            samplerate=native_rate,
            dtype="float32",
            callback=callback,
        ):
            while self._running:
                try:
                    block = audio.get(timeout=0.5)
                except queue.Empty:
                    continue
                pending.append(block)
                held += len(block)
                if held < SAMPLE_RATE:
                    continue
                if self._muted:
                    yield self._silence(held)
                else:
                    yield self._join(pending)
                pending, held = [], 0

    def _resolve_device(self) -> int | None:
        """The configured PortAudio input device index, or the default."""
        return _find_input_device(self._config.device_name)

    @staticmethod
    def _native_rate(sd: Any, device: int | None) -> int:
        """The device's default sample rate, in Hz."""
        info = (
            sd.query_devices(device, kind="input")
            if device is not None
            else sd.query_devices(kind="input")
        )
        return int(info["default_samplerate"])

    @staticmethod
    def _resample(native_rate: int) -> Callable[[Any], Any]:
        """A stream resampler from ``native_rate`` to 16 kHz, or identity."""
        if native_rate == SAMPLE_RATE:
            return lambda samples: samples
        import soxr

        stream = soxr.ResampleStream(
            native_rate, SAMPLE_RATE, 1, dtype="float32", quality="HQ"
        )
        return stream.resample_chunk

    @staticmethod
    def _join(blocks: list[Any]) -> Any:
        import numpy

        return numpy.concatenate(blocks)

    @staticmethod
    def _silence(count: int) -> Any:
        import numpy

        return numpy.zeros(count, numpy.float32)


# -- runtime ----------------------------------------------------------------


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

        self._stt: CactusSTT | CactusSTTVAD | None = None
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
            if self.config.backend == "cactus":
                self._stt = CactusSTT(
                    config=self.config,
                    on_utterance=self._on_utterance,
                    on_error=self._on_error,
                )
            else:
                # Default: VAD accumulation via sherpa-onnx +
                # cactus.transcribe()
                self._stt = CactusSTTVAD(
                    config=self.config,
                    on_utterance=self._on_utterance,
                    on_error=self._on_error,
                )
            assert self._stt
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
            "device_name": self.config.device_name,
            "backend": self.config.backend,
            "wake_phrase": self.config.wake_phrase,
            "wake_timeout": self.config.wake_timeout,
            "agent_id": self.config.agent_id,
            "output_tokens": self.config.output_tokens,
            "tts_model": self.config.tts_model,
            "tts_device": self.config.tts_device,
            "keywords": [dict(mapping) for mapping in self.config.keywords],
            "muted": self._muted,
            "session_active": self._router.session_active,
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
        "device_name": {
            "type": "string",
            "title": "Audio Input Device",
            "description": "PortAudio device name; matched by name so "
            "it survives device renumbering",
        },
        "backend": {
            "type": "string",
            "title": "Recognition Backend",
            "enum": list(BACKENDS),
            "default": BACKENDS[0],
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
    "backend": BACKENDS[0],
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
    raw["device_name"] = str(submitted("device_name") or "").strip()
    raw["backend"] = _coerce_backend(submitted("backend"))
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
            f"Backend: {raw.get('backend', BACKENDS[0])}",
        ]
        if raw.get("device_name"):
            parts.append(f" | Device: {raw['device_name']}")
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
        devices = list_portaudio_devices()
        suggestions = [(device["name"], device["name"]) for device in devices]
        suggestions.insert(0, ("", "system default"))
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
            "device_name",
            title="Audio Input Device",
            suggestions=self._device_suggestions(),
        )
        d.selection("backend", options=list(BACKENDS), default=BACKENDS[0])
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
            "device_name",
            title="Audio Input Device",
            default=str(raw.get("device_name") or ""),
            suggestions=self._device_suggestions(),
        )
        d.selection(
            "backend",
            options=list(BACKENDS),
            default=str(raw.get("backend") or BACKENDS[0]),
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


def _check_admin() -> tuple[quart.Response, int] | None:
    """A 403 response for non-admin API callers, else None."""
    if web.has_permission("system_admin"):
        return None
    return quart.jsonify({"error": "forbidden"}), 403


@api_bp.route("/devices", methods=["GET"])
async def list_devices():
    """Every PortAudio input device, for the console's datalist."""
    error = _check_admin()
    if error is not None:
        return error
    devices = await asyncio.to_thread(list_portaudio_devices)
    return quart.jsonify({"status": "ok", "devices": devices})


@api_bp.route("/output-devices", methods=["GET"])
async def list_output_devices():
    """Every PortAudio output device, for the console's datalist."""
    error = _check_admin()
    if error is not None:
        return error
    devices = await asyncio.to_thread(list_portaudio_output_devices)
    return quart.jsonify({"status": "ok", "devices": devices})


@api_bp.route("/shortcuts", methods=["GET"])
async def list_shortcuts():
    """Every Chandler shortcut code that currently has a listener."""
    error = _check_admin()
    if error is not None:
        return error
    from kaithem.src.chandler.global_actions import get_sc_codes

    return quart.jsonify({"status": "ok", "shortcuts": get_sc_codes()})


@api_bp.route("/meta", methods=["GET"])
async def api_meta():
    """Backends, limits, and TTS models, so the console has one source."""
    error = _check_admin()
    if error is not None:
        return error
    tts_models = await asyncio.to_thread(list_tts_models)
    return quart.jsonify(
        {
            "status": "ok",
            "backends": list(BACKENDS),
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
async def get_state(module: str, resource: str):
    """The current settings and live flags of one voice agent."""
    error = _check_admin()
    if error is not None:
        return error
    runtime = _get_runtime(module, resource)
    if runtime is None:
        return quart.jsonify({"error": "not_found"}), 404
    return quart.jsonify({"status": "ok", "state": runtime.snapshot()})


@api_bp.route("/<module>/<resource>/config", methods=["POST"])
async def set_config(module: str, resource: str):
    """Patch persisted settings and apply them to the live runtime."""
    error = _check_admin()
    if error is not None:
        return error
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
async def set_mute(module: str, resource: str):
    """Turn transcription on or off for the running resource."""
    error = _check_admin()
    if error is not None:
        return error
    runtime = _get_runtime(module, resource)
    if runtime is None:
        return quart.jsonify({"error": "not_found"}), 404
    body = await quart.request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict) or not isinstance(body.get("muted"), bool):
        return quart.jsonify({"error": "invalid_request"}), 400
    runtime.set_muted(body["muted"])
    return quart.jsonify({"status": "ok", "state": runtime.snapshot()})


@api_bp.route("/<module>/<resource>/transcript", methods=["POST"])
async def send_transcript(module: str, resource: str):
    """Process typed text as though the model had spoken it."""
    error = _check_admin()
    if error is not None:
        return error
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
