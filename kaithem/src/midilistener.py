# SPDX-License-Identifier: GPL-3.0-or-later

"""
Reusable JACK MIDI listener.

A :class:`MidiListener` owns one ``jack_midi_dump`` subprocess (realtime
work in C, Python stays mostly idle) and optionally connects one known
JACK MIDI output port -- the source -- to that subprocess's input port.

Parsed events are delivered to a callback as tuples with no source
information, e.g. ``("noteon", channel, note, velocity)`` with a
one-based channel.  Nothing is posted to the messagebus and no tag
points are created; routing events is the callback owner's job.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable

from scullery import jacktools, messagebus, workers

_logger = logging.getLogger(__name__)

# Prefix of the JACK client names created for listeners in this
# project (e.g. "KaithemMidi_<group>").  Used to filter our own
# clients out of MIDI source listings.
CLIENT_NAME_PREFIX = "KaithemMidi"

JACK_MIDI_DUMP_WRAPPER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "jack_midi_dump_pdeathsig.py",
)

JACK_MIDI_DUMP_AVAILABLE = shutil.which("jack_midi_dump") is not None
if not JACK_MIDI_DUMP_AVAILABLE:
    _logger.warning(
        "jack_midi_dump not found on PATH; MIDI listeners disabled."
    )

# (kind, channel, first_data_byte, second_data_byte) where kind is
# "noteon", "noteoff", "cc", or "pitch" and channel is one-based.
MidiMessage = tuple[str, int, int, int]
MidiMessageCallback = Callable[[MidiMessage], None]

# Match the optional "<digits>:" timestamp prefix that jack_midi_dump
# prints at the start of each line.  Examples:
#   "  3: e0 11 46"
#   "266: b0 08 45 control change ..."
_TIME_PREFIX_RE = re.compile(r"^\s*\d+:")

_CLIENT_NAME_DISALLOWED = re.compile(r"[^A-Za-z0-9_.-]+")


def make_client_name(name: str) -> str:
    """Deterministic JACK client name for a listener named ``name``."""
    cleaned = _CLIENT_NAME_DISALLOWED.sub("_", name).strip("_")
    return f"{CLIENT_NAME_PREFIX}_{cleaned or 'group'}"


def _parse_line(line: str) -> bytes | None:
    """Extract the raw MIDI bytes from a single jack_midi_dump line.

    Returns ``None`` for blank lines or lines that don't contain any
    hex bytes.  ``jack_midi_dump`` prints one event per line::

         3: e0 11 46
        266: b0 08 45 control change (channel  0): controller   8, value  69

    We only care about the leading hex tokens; the human-readable text
    after them isn't reliable for every message type.
    """
    if not line:
        return None

    line = _TIME_PREFIX_RE.sub("", line)

    out = bytearray()
    for token in line.split():
        # A valid MIDI byte token is exactly two hex digits.
        if len(token) != 2:
            break
        try:
            out.append(int(token, 16))
        except ValueError:
            break

    return bytes(out) if out else None


def _decode_message(data: bytes) -> MidiMessage | None:
    """Decode a channel-voice message, or ``None`` to ignore it."""
    if len(data) < 3:
        return None

    status = data[0]
    code = status & 240
    channel = (status & 15) + 1
    first = data[1]
    second = data[2]

    if code == 144:
        return ("noteon", channel, first, second)
    if code == 128:
        return ("noteoff", channel, first, second)
    if code == 224:
        return ("pitch", channel, first, second)
    if code == 176:
        return ("cc", channel, first, second)
    return None


class MidiListener:
    """One ``jack_midi_dump`` subprocess listening to one JACK source.

    The subprocess registers an input port named
    ``"<client_name>:input"``.  Call :meth:`set_source` with the full
    JACK name of a MIDI output port (e.g. ``"My Keyboard:midi_out"``)
    to connect it; the connection is (re)made when the source appears,
    when the subprocess respawns, and after JACK restarts.
    """

    INITIAL_RESTART_BACKOFF = 1.0
    MAX_RESTART_BACKOFF = 30.0

    def __init__(
        self,
        client_name: str,
        on_message: MidiMessageCallback,
        source_port_name: str | None = None,
    ):
        assert client_name
        self.client_name = client_name
        self.target_port_name = f"{client_name}:input"
        self._on_message = on_message
        self._source_port_name = source_port_name or None

        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._stopped.set()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._subscribed = False

        # Bound handlers kept as single objects so subscribe and
        # unsubscribe always pass the identical callable.
        self._new_port_handler = self._on_new_port
        self._jack_start_handler = self._on_jack_start

    @property
    def source_port_name(self) -> str | None:
        return self._source_port_name

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # -- Lifecycle -----------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self.is_running:
                return
            if not JACK_MIDI_DUMP_AVAILABLE:
                _logger.warning(
                    "jack_midi_dump not found on PATH; "
                    "MIDI listener %s not started.",
                    self.client_name,
                )
                return
            self._stopped.clear()
            self._thread = threading.Thread(
                target=self._run_forever,
                daemon=True,
                name=f"MidiDump[{self.client_name}]",
            )
            thread = self._thread

        if not self._subscribed:
            messagebus.subscribe("/system/jack/newport", self._new_port_handler)
            messagebus.subscribe(
                "/system/sound/jackstart", self._jack_start_handler
            )
            self._subscribed = True

        thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._subscribed:
            messagebus.unsubscribe(
                "/system/jack/newport", self._new_port_handler
            )
            messagebus.unsubscribe(
                "/system/sound/jackstart", self._jack_start_handler
            )
            self._subscribed = False
        with self._lock:
            proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:  # pragma: no-cover - defensive teardown
                _logger.debug(
                    "Error terminating jack_midi_dump for %s",
                    self.client_name,
                    exc_info=True,
                )

    def set_source(self, source_port_name: str | None) -> None:
        """Connect to a new source port, disconnecting the old one."""
        new_source = source_port_name or None
        with self._lock:
            old_source = self._source_port_name
            if old_source == new_source:
                return
            self._source_port_name = new_source

        if old_source:
            try:
                jacktools.disconnect(old_source, self.target_port_name)
            except Exception:
                _logger.debug(
                    "Error disconnecting MIDI source %s from %s",
                    old_source,
                    self.target_port_name,
                    exc_info=True,
                )

        if new_source and self.is_running:
            workers.do(self._connect_to_source)

    # -- JACK port lifecycle -------------------------------------------------

    def _on_new_port(self, _topic: str, port_info: jacktools.PortInfo):
        if port_info.is_audio or port_info.is_input:
            return
        if port_info.name == self._source_port_name and self.is_running:
            workers.do(self._connect_to_source)

    def _on_jack_start(self, _topic: str, _message: object):
        # JACK came back up; the subprocess will respawn and reconnect
        # on its own, and this covers the case where it does not die.
        if self.is_running:
            workers.do(self._connect_to_source)

    # -- Connection ----------------------------------------------------------

    def _wait_until_ready(self, timeout: float = 5.0) -> bool:
        """Block until the subprocess has registered its port."""
        deadline = time.monotonic() + timeout
        attempts = 0
        while time.monotonic() < deadline and attempts < 200:
            attempts += 1
            try:
                ports = jacktools.get_ports(is_midi=True, is_output=False)
                for port in ports:
                    if port.name == self.target_port_name:
                        return True
            except Exception:
                _logger.debug(
                    "Error polling JACK ports for %s",
                    self.target_port_name,
                    exc_info=True,
                )
            time.sleep(0.05)
        return False

    def _source_exists(self, source_port_name: str) -> bool:
        try:
            ports = jacktools.get_ports(is_midi=True, is_output=True)
        except Exception:
            _logger.debug(
                "Error polling JACK ports for source %s",
                source_port_name,
                exc_info=True,
            )
            return False
        return any(port.name == source_port_name for port in ports)

    def _connect_to_source(self) -> None:
        source_port_name = self._source_port_name
        if not source_port_name or self._stopped.is_set():
            return
        if not self._wait_until_ready():
            _logger.warning(
                "Timed out waiting for MIDI port %s",
                self.target_port_name,
            )
            return
        if self._stopped.is_set():
            return
        if not self._source_exists(source_port_name):
            # The newport handler reconnects when the source appears.
            return

        for _attempt in range(10):
            if self._stopped.is_set():
                return
            if self._source_port_name != source_port_name:
                return
            try:
                jacktools.connect(source_port_name, self.target_port_name)
            except Exception:
                _logger.debug(
                    "Error connecting MIDI source %s to %s",
                    source_port_name,
                    self.target_port_name,
                    exc_info=True,
                )
            else:
                if jacktools.is_connected(
                    source_port_name, self.target_port_name
                ):
                    return
            time.sleep(0.2)

    # -- Subprocess ----------------------------------------------------------

    def _run_forever(self) -> None:
        backoff = self.INITIAL_RESTART_BACKOFF
        while not self._stopped.is_set():
            try:
                self._spawn_and_read()
            except Exception:
                traceback.print_exc()
            if self._stopped.is_set():
                return
            # Subprocess died unexpectedly; back off and try again.
            backoff = min(self.MAX_RESTART_BACKOFF, backoff * 2)
            time.sleep(backoff)

    def _spawn_and_read(self) -> None:
        # We run the wrapped command via JACK_MIDI_DUMP_WRAPPER, which
        # sets PR_SET_PDEATHSIG before exec'ing the real command.  That
        # guarantees the subprocess is killed if our Python process
        # dies for any reason -- not just an orderly shutdown, but
        # SIGKILL, a segfault, OOM-kill, etc.  Without this we'd leave
        # orphaned jack clients holding MIDI ports in the JACK graph.
        argv = [
            sys.executable,
            JACK_MIDI_DUMP_WRAPPER,
            "jack_midi_dump",
            self.client_name,
        ]
        try:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                bufsize=1,
                text=True,
            )
        except FileNotFoundError:
            _logger.warning(
                "jack_midi_dump not found on PATH; "
                "MIDI listener %s cannot start.",
                self.client_name,
            )
            return

        with self._lock:
            self._proc = proc

        try:
            # Connect before reading: no events can arrive until the
            # source is connected to our port, so nothing is lost.
            self._connect_to_source()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if self._stopped.is_set():
                    break
                data = _parse_line(raw_line)
                if not data:
                    continue
                message = _decode_message(data)
                if message is None:
                    continue
                try:
                    self._on_message(message)
                except Exception:
                    traceback.print_exc()
        finally:
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:  # pragma: no-cover - process already gone
                    pass
            with self._lock:
                self._proc = None
