# SPDX-License-Identifier: GPL-3.0-or-later
"""Media command interpretation for one Chandler group.

A cue's ``media_commands`` is a list of JSON command objects::

    {"op": "play", "offset": 0, "channel": "music", "file": "song.mp3",
     "output": "jack:pulse", "crossfade": 2, "volume": 0.8, "start": 5,
     "speed": 1, "wind_up": 1, "wind_down": 1, "loops": 3}
    {"op": "stop", "offset": 30, "channel": "music", "fade": 2,
     "wind_down": 1, "volume": 0}
    {"op": "volume", "offset": 10, "channel": "music", "volume": 0.5,
     "fade": 3}

Every field except ``op`` is optional; an empty string means "unset"
(semantically identical to omitting the key, which is what the YAML
cleaner produces).  Numeric fields may be script expressions
(``"=..."``), evaluated exactly like other cue fields.

Commands fire at ``cue entered time + offset``.  Sounds **do not**
stop when the cue changes: a channel keeps playing until a stop
command, the end of its file, or the group stopping.  Stopping the
group stops every channel this interpreter has ever started.

Each channel tracks a *raw* volume (what the cue/command asked for).
The group's alpha is a pure multiplier: the effective volume sent to
the hardware/browser/screen is always ``raw_volume * alpha``.
Changing alpha therefore re-applies ``raw_volume * alpha`` to every
active channel without losing the raw value.

Outputs are scheme-prefixed strings:

- ``jack:<device>`` — JACK/Pulse device through icemedia (bare device
  names are accepted and treated as ``jack:``).
- ``screen:<screen_id>`` — a presentation screen (see
  CorePluginPresentationScreen).  ``screen:`` with no id means the
  group's ``default_screen``, which itself falls back to the group's
  virtual screen.
- ``web:`` — the group's virtual screen as well (legacy spelling).

For screen/web outputs the interpreter resolves a media file to a
URL (absolute URLs pass through; local files are served by the
WebMediaServer route) and asks the screen to play it.
"""

from __future__ import annotations

import os
import threading
import time
import traceback
import urllib.parse
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog
from icemedia import sound_player
from scullery import scheduling

from . import core
from .soundmanager import fadeSound, play_sound, stop_sound

if TYPE_CHECKING:
    from .cue import Cue
    from .groups import Group

logger = structlog.get_logger(__name__)

#: The channel used when a command does not name one.
DEFAULT_CHANNEL = ""

#: Channel used for migrated legacy slides.
SLIDE_CHANNEL = "slide"


def _is_set(value: Any) -> bool:
    """True if a command field carries a value ("" / None mean unset)."""
    return value is not None and value != ""


@dataclass
class ChannelState:
    """Runtime state of one media channel."""

    name: str
    handle: str
    file: str = ""
    resolved: str = ""  # local path the file resolved to, if any
    output: str = ""
    raw_volume: float = 1.0
    playing: bool = False
    started_at: float = 0.0
    end_time: float | None = None  # None = no known/planned end
    loop_forever: bool = False
    loops: int = 1
    speed: float = 1.0
    start_position: float = 0.0
    wind_up: float = 0.0
    wind_down: float = 0.0
    duration: float | None = None
    kind: str = ""  # "jack" | "screen"

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.name,
            "file": self.file,
            "output": self.output,
            "raw_volume": self.raw_volume,
            "playing": self.playing,
            "started_at": self.started_at,
            "end_time": self.end_time,
            "loop_forever": self.loop_forever,
            "loops": self.loops,
        }


@dataclass
class _Session:
    """The commands scheduled for one cue entry."""

    cue_id: str
    entered_at: float
    events: list[Any] = field(default_factory=list)


class MediaCommandInterpreter:
    """Executes one group's media commands on named channels."""

    def __init__(self, group: Group):
        self.group = group
        self._lock = threading.RLock()
        self._channels: dict[str, ChannelState] = {}
        self._session: _Session | None = None
        self._virtual_screen: Any = None

    # -- channel bookkeeping -------------------------------------------

    def _handle_for(self, channel: str) -> str:
        """Persistent icemedia handle for a channel.

        The default channel keeps the historic ``str(group.id)``
        handle so existing tooling that inspects it still works.
        """
        if channel == DEFAULT_CHANNEL:
            return str(self.group.id)
        return f"{self.group.id}:{channel}"

    def _get_channel(self, name: str) -> ChannelState:
        ch = self._channels.get(name)
        if ch is None:
            ch = ChannelState(name=name, handle=self._handle_for(name))
            self._channels[name] = ch
        return ch

    def channels_used(self) -> list[str]:
        with self._lock:
            return list(self._channels.keys())

    def channel_state(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            ch = self._channels.get(name)
            return ch.to_dict() if ch else None

    # -- expression evaluation -----------------------------------------

    def _eval(self, value: Any, default: Any = None) -> Any:
        if not _is_set(value):
            return default
        try:
            return self.group.script_context.preprocessArgument(value)
        except Exception:
            logger.exception("Error evaluating media command value %r", value)
            return default

    def _eval_float(self, value: Any, default: float = 0.0) -> float:
        result = self._eval(value, None)
        if result is None:
            return default
        try:
            return float(result)
        except (TypeError, ValueError):
            return default

    def _eval_str(self, value: Any, default: str = "") -> str:
        result = self._eval(value, None)
        if result is None:
            return default
        return str(result)

    # -- output resolution ----------------------------------------------

    def _virtual_screen_obj(self):
        """This group's virtual presentation screen (created lazily)."""
        if self._virtual_screen is None:
            from kaithem.src.plugins.CorePluginPresentationScreen import (
                get_group_virtual_screen,
            )

            self._virtual_screen = get_group_virtual_screen(
                str(self.group.id), str(self.group.name)
            )
        return self._virtual_screen

    def _resolve_screen(self, output: str):
        """Resolve a screen:/web: output to a ScreenRuntimeState."""
        from kaithem.src.plugins.CorePluginPresentationScreen import (
            find_screen_by_id,
        )

        _, _, rest = output.partition(":")
        screen_id = rest.strip()
        if not screen_id:
            configured = str(getattr(self.group, "default_screen", "") or "")
            configured = configured.strip()
            if configured:
                screen_id = configured.removeprefix("screen:")
        if screen_id:
            screen = find_screen_by_id(screen_id)
            if screen is not None:
                return screen
            logger.warning(
                "Media output %s: no screen with id %s",
                output,
                screen_id,
            )
        return self._virtual_screen_obj()

    @staticmethod
    def _split_output(output: str) -> tuple[str, str]:
        """(scheme, rest); scheme is jack/screen/web."""
        if output.startswith("screen:"):
            return "screen", output[len("screen:") :]
        if output.startswith("jack:"):
            return "jack", output[len("jack:") :]
        if output.startswith("web:"):
            return "web", output[len("web:") :]
        return "jack", output

    def _media_url(self, resolved_path: str) -> str:
        return (
            "/chandler/WebMediaServer?group="
            + urllib.parse.quote(str(self.group.id))
            + "&file="
            + urllib.parse.quote(resolved_path)
        )

    # -- duration / end-time maths ---------------------------------------

    @staticmethod
    def _played_duration(
        duration: float | None,
        start: float,
        speed: float,
        wind_up: float,
        wind_down: float,
    ) -> float | None:
        """Wall-clock seconds a file takes, accounting speed ramps."""
        if duration is None or duration <= 0:
            return None
        speed = speed or 1.0
        remaining = max(0.0, duration - start)
        if wind_up and wind_up > 0:
            covered = (0.1 + speed) / 2 * wind_up
            consumed = min(remaining, covered)
            ramp_time = consumed / ((0.1 + speed) / 2) if consumed else 0.0
            remaining -= consumed
            total = ramp_time + remaining / speed
            # Any wind-up time not spent covering media still elapses.
            total += max(0.0, wind_up - ramp_time) if remaining <= 0 else 0.0
            return total
        return remaining / speed

    def _predict_end(
        self, started_at: float, command: dict[str, Any], resolved: str
    ) -> tuple[float | None, float | None, bool, int]:
        """(end_time, duration, loop_forever, loops) for a play."""
        loop_forever = bool(self._eval(command.get("loop_forever"), False))
        loops_raw = self._eval(command.get("loops"), None)
        loops = 1
        if loops_raw is not None:
            try:
                loops = int(float(loops_raw))
            except (TypeError, ValueError):
                loops = 1
        if loops <= 0:
            loop_forever = True
            loops = 1

        duration: float | None = None
        if resolved and os.path.isfile(resolved) and not core.is_img_file(resolved):
            try:
                duration = core.get_audio_duration(resolved)
            except Exception:
                duration = None

        if loop_forever or duration is None:
            return None, duration, loop_forever, loops

        start = self._eval_float(command.get("start"), 0.0)
        speed = self._eval_float(command.get("speed"), 1.0) or 1.0
        wind_up = self._eval_float(command.get("wind_up"), 0.0)
        one_pass = self._played_duration(duration, start, speed, wind_up, 0.0)
        if one_pass is None:
            return None, duration, loop_forever, loops
        return started_at + one_pass * loops, duration, loop_forever, loops

    # -- cue entry / scheduling ------------------------------------------

    def on_cue_enter(self, cue: Cue, entered_at: float | None = None):
        """Schedule all of the cue's media commands.

        Nothing playing from earlier cues is stopped: channels keep
        playing until a stop command, natural end, or group stop.
        """
        entered_at = entered_at if entered_at is not None else time.time()
        with self._lock:
            self._cancel_session_locked()
            session = _Session(cue_id=cue.id, entered_at=entered_at)
            self._session = session
            for command in cue.media_commands or []:
                if not isinstance(command, dict):
                    continue
                offset = self._eval_float(command.get("offset"), 0.0)
                fire_at = entered_at + offset

                def run(cmd=command, sess=session):
                    with self._lock:
                        if self._session is not sess:
                            return
                    self._execute(cmd, sess)

                try:
                    if fire_at <= time.time():
                        run()
                    else:
                        session.events.append(
                            scheduling.scheduler.schedule(run, fire_at, True)
                        )
                except Exception:
                    logger.exception("Could not schedule media command %r", command)

    def _cancel_session_locked(self):
        session = self._session
        self._session = None
        if session is None:
            return
        for event in session.events:
            try:
                scheduling.scheduler.remove(event)
            except Exception:
                pass
        session.events.clear()

    def cancel_pending(self):
        with self._lock:
            self._cancel_session_locked()

    # -- command execution -------------------------------------------------

    def _execute(self, command: dict[str, Any], session: _Session | None = None):
        op = str(command.get("op") or "").strip().lower()
        try:
            if op == "play":
                self._execute_play(command, session)
            elif op == "stop":
                self._execute_stop(command)
            elif op == "volume":
                self._execute_volume(command)
            elif op:
                logger.warning("Unknown media command op %r", op)
        except Exception:
            logger.exception("Media command failed: %r", command)
            if self.group.active:
                self.group.event("error", f"Media command failed: {command}")

    def _execute_play(self, command: dict[str, Any], session: _Session | None):
        channel_name = self._eval_str(command.get("channel"), DEFAULT_CHANNEL)
        file_value = self._eval_str(command.get("file"), "")
        if not file_value:
            return
        # Expressions are only evaluated once per play
        command = {**command, "file": file_value}
        cue = self.group.cues.get(session.cue_id) if session else None

        crossfade_val = self._eval(command.get("crossfade"), None)
        if crossfade_val is None:
            if cue is not None and self._eval_float(cue.fade_in, 0.0) > 0:
                crossfade = self._eval_float(cue.fade_in, 0.0)
            else:
                crossfade = self._eval_float(self.group.crossfade, 0.0)
        else:
            try:
                crossfade = float(crossfade_val)
            except (TypeError, ValueError):
                crossfade = 0.0
        crossfade = max(0.0, crossfade)

        raw_volume = self._eval_float(command.get("volume"), 1.0)
        raw_volume = min(5.0, max(0.0, raw_volume))
        output_value = self._eval_str(command.get("output"), "")
        scheme, rest = self._split_output(output_value)
        started_at = time.time()
        effective = raw_volume * self.group.alpha

        with self._lock:
            ch = self._get_channel(channel_name)
            ch.raw_volume = raw_volume
            ch.file = file_value
            ch.resolved = ""
            ch.output = output_value
            ch.started_at = started_at
            ch.playing = True
            ch.speed = self._eval_float(command.get("speed"), 1.0) or 1.0
            ch.start_position = self._eval_float(command.get("start"), 0.0)
            ch.wind_up = self._eval_float(command.get("wind_up"), 0.0)
            ch.wind_down = self._eval_float(command.get("wind_down"), 0.0)

        try:
            if scheme == "jack":
                self._play_jack(
                    ch, command, cue, crossfade, effective, started_at
                )
            else:
                self._play_screen(
                    ch, command, output_value, crossfade, effective, started_at
                )
        except Exception:
            with self._lock:
                # Unless a newer play has taken over the channel
                if ch.started_at == started_at:
                    ch.playing = False
                    ch.resolved = ""
            raise

    def _play_jack(self, ch, command, cue, crossfade, effective, started_at):
        resolved = self.group.resolve_media(ch.file, cue)
        end_time, duration, loop_forever, loops = self._predict_end(
            started_at, command, resolved
        )
        with self._lock:
            ch.kind = "jack"
            ch.end_time = end_time
            ch.duration = duration
            ch.loop_forever = loop_forever
            ch.loops = loops
        if not os.path.isfile(resolved):
            with self._lock:
                ch.playing = False
            self.group.event("error", "Media file does not exist: " + resolved)
            return

        device = ch.output[len("jack:") :] if ch.output.startswith("jack:") else ch.output
        if not device:
            device = self.group.sound_output or ""
            if device.startswith("jack:"):
                device = device[len("jack:") :]
        if device == "groupwebplayer":
            # Legacy spelling: route through the group virtual screen.
            self._play_screen(ch, command, "screen:", crossfade, effective, started_at)
            return

        loop_param: float | int
        if loop_forever:
            loop_param = -1
        else:
            loop_param = max(1, loops)
        if crossfade > 0 or ch.wind_up > 0:
            fadeSound(
                resolved,
                length=max(crossfade, 0.1),
                handle=ch.handle,
                volume=effective,
                output=device or None,
                loop=loop_param,
                start=ch.start_position,
                windup=ch.wind_up,
                winddown=0,
                speed=ch.speed,
            )
        else:
            play_sound(
                resolved,
                handle=ch.handle,
                volume=effective,
                output=device or None,
                loop=loop_param,
                start=ch.start_position,
                speed=ch.speed,
            )

    def _play_screen(self, ch, command, output_value, crossfade, effective, started_at):
        screen = self._resolve_screen(output_value)
        # Not ch.file, a later play on this channel could have changed it
        resolved = command["file"]
        if not (
            resolved.startswith(("http://", "https://", "/presentation-screen/"))
        ):
            try:
                local = self.group.resolve_media(
                    resolved,
                    self.group.cues.get(self._session.cue_id) if self._session else None,
                )
                if os.path.isfile(local):
                    resolved = local
            except Exception:
                pass
        url = (
            resolved
            if resolved.startswith(("http://", "https://", "/"))
            else self._media_url(resolved)
        )
        # Local files reached through WebMediaServer use the absolute
        # path as the file key; the server validates containment.
        if os.path.isfile(resolved):
            url = self._media_url(resolved)
            with self._lock:
                if ch.started_at == started_at:
                    ch.resolved = resolved
        end_time, duration, loop_forever, loops = self._predict_end(
            started_at, command, resolved
        )
        with self._lock:
            ch.kind = "screen"
            ch.end_time = end_time
            ch.duration = duration
            ch.loop_forever = loop_forever
            ch.loops = loops
        screen.play_media(
            url,
            crossfade=crossfade,
            volume=effective,
            # The command's loop_forever becomes the screen's loops
            # count of 0 (forever); screens carry no separate option.
            loops=0 if loop_forever else loops,
            start=self._eval_float(command.get("start"), 0.0),
            speed=self._eval_float(command.get("speed"), 1.0) or 1.0,
        )

    def _execute_stop(self, command: dict[str, Any]):
        channel_name = self._eval_str(command.get("channel"), DEFAULT_CHANNEL)
        fade = max(0.0, self._eval_float(command.get("fade"), 0.0))
        wind_down = max(0.0, self._eval_float(command.get("wind_down"), 0.0))
        end_volume = self._eval(command.get("volume"), 0.0)
        try:
            end_raw = float(end_volume)
        except (TypeError, ValueError):
            end_raw = 0.0
        end_raw = min(5.0, max(0.0, end_raw))
        with self._lock:
            ch = self._get_channel(channel_name)
            if not ch.playing:
                return
            ch.raw_volume = end_raw
            was_screen = ch.kind == "screen"
            handle = ch.handle
            end_time = time.time() + max(fade, wind_down)
        if was_screen:
            self._virtual_screen_obj()
            screen = self._resolve_screen(ch.output) if ch.output else None
            if screen is not None:
                screen.stop_media(
                    crossfade=fade, volume=end_raw * self.group.alpha
                )
        else:
            if fade > 0 or wind_down > 0:
                fadeSound(
                    None,
                    length=fade,
                    handle=handle,
                    volume=end_raw * self.group.alpha,
                    winddown=wind_down,
                )
            else:
                stop_sound(handle)
        with self._lock:
            ch.playing = False
            ch.end_time = end_time

    def _execute_volume(self, command: dict[str, Any]):
        channel_name = self._eval_str(command.get("channel"), DEFAULT_CHANNEL)
        target_val = self._eval(command.get("volume"), None)
        if target_val is None:
            return
        try:
            target_raw = float(target_val)
        except (TypeError, ValueError):
            return
        target_raw = min(5.0, max(0.0, target_raw))
        fade = max(0.0, self._eval_float(command.get("fade"), 0.0))
        with self._lock:
            ch = self._get_channel(channel_name)
            ch.raw_volume = target_raw
            effective = target_raw * self.group.alpha
            kind_now = ch.kind
            playing_now = ch.playing
            handle = ch.handle
        # Fades are applied natively by the backends where possible:
        # JACK fade_to(None) only ramps to silence, so a volume-up or a
        # partial fade uses setvol for now (the channel record keeps
        # the authoritative raw value, so alpha changes stay correct).
        if kind_now == "screen":
            screen = self._resolve_screen(ch.output) if ch.output else None
            if screen is not None:
                screen.set_volume(effective, crossfade=fade)
        elif playing_now or kind_now == "jack":
            try:
                sound_player.setvol(effective, handle)
            except Exception:
                pass

    # -- group-level operations -------------------------------------------

    def stop_all(self):
        """Stop every channel ever started, and cancel pending commands."""
        with self._lock:
            self._cancel_session_locked()
            channels = list(self._channels.values())
        for ch in channels:
            try:
                if ch.kind == "screen":
                    screen = self._resolve_screen(ch.output) if ch.output else None
                    if screen is not None:
                        screen.stop_media(crossfade=0)
                else:
                    stop_sound(ch.handle)
            except Exception:
                logger.debug("Error stopping channel %s", ch.name, exc_info=True)
            with self._lock:
                ch.playing = False
                ch.end_time = None

    def set_alpha(self, alpha: float):
        """Re-apply raw_volume * alpha to every channel."""
        alpha = min(1.0, max(0.0, alpha))
        with self._lock:
            snapshot = [
                (ch, ch.raw_volume * alpha, ch.playing) for ch in self._channels.values()
            ]
        for ch, effective, playing in snapshot:
            try:
                if ch.kind == "screen":
                    screen = self._resolve_screen(ch.output) if ch.output else None
                    if screen is not None:
                        screen.set_volume(effective)
                elif playing:
                    sound_player.setvol(effective, ch.handle)
            except Exception:
                logger.debug("Error setting volume on %s", ch.name, exc_info=True)

    def tick(self):
        """Expire channels whose predicted end has passed.

        Also flips ``playing`` off when icemedia reports a JACK
        channel finished early.  Called from the group poll loop.
        """
        now = time.time()
        with self._lock:
            expired = [
                ch
                for ch in self._channels.values()
                if ch.playing and ch.kind == "jack" and ch.end_time is not None and ch.end_time <= now
            ]
            jack_channels = [
                ch for ch in self._channels.values() if ch.playing and ch.kind == "jack"
            ]
        for ch in expired:
            with self._lock:
                ch.playing = False
        for ch in jack_channels:
            try:
                if not sound_player.is_playing(ch.handle):
                    # Predicted end may still be in the future if the
                    # file ended early; respect the prediction only
                    # briefly, then trust the backend.
                    with self._lock:
                        if ch.end_time is None or now >= ch.end_time - 2.0:
                            ch.playing = False
            except Exception:
                pass

    # -- queries -------------------------------------------------------------

    def is_playing(self) -> bool:
        with self._lock:
            return any(ch.playing for ch in self._channels.values())

    def planned_end(self) -> dict[str, Any]:
        """Earliest time all currently playing media will have ended.

        ``{"end_time": float}`` when every playing channel has a
        known end, ``{"end_time": None}`` when something is playing
        without a planned end (looping forever, unknown duration),
        and ``{"end_time": 0.0}`` when nothing is playing.
        """
        with self._lock:
            playing = [ch for ch in self._channels.values() if ch.playing]
            if not playing:
                return {"end_time": 0.0}
            if any(ch.end_time is None for ch in playing):
                return {"end_time": None}
            return {"end_time": max(ch.end_time for ch in playing if ch.end_time is not None)}

    def cue_media_end_offset(self, cue: Cue) -> float | None:
        """Seconds from cue entry until this cue's media all ends.

        Computed from the cue's play commands (offset + predicted
        duration).  Returns None when the end is unbounded or
        unknowable from durations alone (infinite loops, unknown /
        static / URL media), and 0.0 when the cue plays nothing
        with a duration.
        """
        latest: float | None = 0.0
        for command in cue.media_commands or []:
            if not isinstance(command, dict):
                continue
            if str(command.get("op") or "").strip().lower() != "play":
                continue
            offset = self._eval_float(command.get("offset"), 0.0)
            file_value = self._eval_str(command.get("file"), "")
            if not _is_set(file_value):
                continue
            loop_forever = bool(self._eval(command.get("loop_forever"), False))
            loops_raw = self._eval(command.get("loops"), None)
            loops = 1
            if loops_raw is not None:
                try:
                    loops = int(float(loops_raw))
                except (TypeError, ValueError):
                    loops = 1
            if loops <= 0:
                loop_forever = True
            if loop_forever:
                return None
            resolved = file_value
            if not file_value.startswith(("http://", "https://")):
                try:
                    resolved = self.group.resolve_media(file_value, cue)
                except Exception:
                    return None
                if not os.path.isfile(resolved) or core.is_img_file(resolved):
                    return None
                try:
                    duration = core.get_audio_duration(resolved)
                except Exception:
                    duration = None
                if not duration:
                    return None
            else:
                return None
            one_pass = self._played_duration(
                duration,
                self._eval_float(command.get("start"), 0.0),
                self._eval_float(command.get("speed"), 1.0) or 1.0,
                self._eval_float(command.get("wind_up"), 0.0),
                0.0,
            )
            if one_pass is None:
                return None
            end = offset + one_pass * loops
            latest = end if latest is None else max(latest, end)
        return latest

    def first_play_file(self, cue: Cue) -> str:
        """Resolved path of the cue's first play command's file, or ''."""
        for command in cue.media_commands or []:
            if not isinstance(command, dict):
                continue
            if str(command.get("op") or "").strip().lower() != "play":
                continue
            file_value = self._eval_str(command.get("file"), "")
            if file_value:
                try:
                    return self.group.resolve_media(file_value, cue)
                except Exception:
                    return file_value
        return ""

    def preload_cue(self, cue: Cue):
        """Preload the cue's first local media file, if any."""
        path = self.first_play_file(cue)
        if path and os.path.isfile(path) and not core.is_img_file(path):
            try:
                sound_player.preload(path)
            except Exception:
                logger.debug("Preload failed for %s", path, exc_info=True)

    # -- manual override (iframe endpoint) -----------------------------------

    def playing_path(self, file: str) -> str | None:
        """Local path of a file some channel is playing on a screen.

        ``file`` may be the name stored in the command or the path it
        resolved to, which is what the screen's URL carries.
        """
        with self._lock:
            for ch in self._channels.values():
                if not (ch.playing and ch.resolved):
                    continue
                if file in (ch.file, ch.resolved):
                    return ch.resolved
        return None

    def list_channels(self) -> list[dict[str, Any]]:
        with self._lock:
            return [ch.to_dict() for ch in self._channels.values()]

    def override_channel(
        self,
        channel: str,
        *,
        volume: float | None = None,
        stop: bool = False,
        play_file: str | None = None,
        output: str | None = None,
    ) -> dict[str, Any]:
        """Apply a manual override; returns the channel's new state."""
        if play_file:
            self._execute(
                {"op": "play", "channel": channel, "file": play_file,
                 **({"output": output} if output else {})}
            )
        elif stop:
            self._execute({"op": "stop", "channel": channel})
        if volume is not None:
            self._execute(
                {"op": "volume", "channel": channel, "volume": volume}
            )
        state = self.channel_state(channel)
        if state is None:
            raise KeyError(f"No such media channel: {channel}")
        return state


def traceback_safe(func):  # pragma: no cover - debugging aid, unused by default
    try:
        return func()
    except Exception:
        print(traceback.format_exc())
        raise
