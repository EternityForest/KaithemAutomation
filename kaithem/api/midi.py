"""
Public MIDI API.

Lists the JACK MIDI output ports (sources) visible to the system.
To actually receive MIDI events, use
:class:`kaithem.src.midilistener.MidiListener`, which connects one
of these ports to a ``jack_midi_dump`` subprocess owned by the
caller.  MIDI events are not fanned out globally: there are no
``/midi/...`` messagebus topics or tag points.
"""

import time

import structlog
from scullery import jacktools

from kaithem.src.midilistener import CLIENT_NAME_PREFIX

logger = structlog.get_logger(__name__)

_inputs_cache: tuple[float, list[str]] = (0.0, [])


def _list_midi_inputs() -> list[str]:
    """Return raw full JACK MIDI output port names currently visible
    to JACK, excluding Kaithem's own listener clients.
    """
    try:
        ports = jacktools.get_ports(is_midi=True, is_output=True)
        return [
            port.name
            for port in ports
            if not port.name.split(":", 1)[0].startswith(
                CLIENT_NAME_PREFIX + "_"
            )
        ]
    except Exception:  # pragma: no cover
        logger.exception("Error listing MIDI inputs via JACK")
        return []


def list_midi_inputs(force_update: bool = False) -> list[str]:
    """Raw JACK MIDI output port names, e.g. ``"My Keyboard:midi_out"``.

    These are the names a :class:`~kaithem.src.midilistener.MidiListener`
    source is configured with.
    """
    global _inputs_cache
    if force_update or (time.monotonic() - _inputs_cache[0] > 1):
        _inputs_cache = (time.monotonic(), _list_midi_inputs())

    return _inputs_cache[1]
