# SPDX-License-Identifier: GPL-3.0-or-later

"""Journald logging for Kaithem.

Writes structured entries directly to the ``systemd-journald`` socket
(``/run/systemd/journal/socket`` by default) using the native journal
protocol over ``AF_UNIX``/``SOCK_DGRAM``. This is the standard journald
input format; no ``python-systemd`` dependency is required.

Enable by setting ``KAITHEM_LOG_JOURNALD_SOCKET`` to the socket path
(typically bind-mounted into the container). When unset, or when the
socket is unreachable, journald logging is disabled and the existing
console/web handlers continue to work on their own.

Sending is best-effort: datagrams are fire-and-forget, so a slow or
missing journald can never block or crash the application. On the
first send failure the handler disables itself after writing one
diagnostic line to stderr.
"""

import logging
import os
import re
import socket
import sys
import traceback
from collections.abc import Mapping
from typing import Any, override

ENV_VAR = "KAITHEM_LOG_JOURNALD_SOCKET"
DEFAULT_SOCKET_PATH = "/run/systemd/journal/socket"
SYSLOG_IDENTIFIER = "kaithem"

# https://www.freedesktop.org/software/systemd/man/systemd.journal-fields.html
_LEVEL_TO_PRIORITY = {
    logging.DEBUG: 7,
    logging.INFO: 6,
    logging.WARNING: 4,
    logging.ERROR: 3,
    logging.CRITICAL: 2,
}

_FIELD_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
# Keys that structlog/the renderer consume; never emitted as journal fields.
_CONSUMED_KEYS = {
    "event",
    "level",
    "logger",
    "timestamp",
    "exc_info",
    "_record",
    "_from_structlog",
}


def priority_for_level(levelno: int) -> int:
    """Map a stdlib level number to a journald priority."""
    if levelno >= logging.CRITICAL:
        return 2
    if levelno >= logging.ERROR:
        return 3
    if levelno >= logging.WARNING:
        return 4
    if levelno >= logging.INFO:
        return 6
    return 7


def sanitize_field_name(key: str) -> str | None:
    """Return a journald-safe field name, or None if the key is unusable."""
    if key in _CONSUMED_KEYS:
        return None
    name = key.upper().replace("-", "_").replace(" ", "_")
    name = re.sub(r"[^A-Z0-9_]", "_", name)
    if not name or not name[0].isalpha():
        name = "X" + name
    if not _FIELD_NAME.match(name):
        return None
    return name


def encode_field(name: str, value: Any) -> bytes:
    """Encode one journal field, using the binary form for multiline values.

    Native journal protocol: short values (no newlines) are sent as
    ``NAME=value\n`` text lines. Values containing newlines must use the
    binary form ``NAME\\n<8-byte little-endian length><raw bytes>\\n``.
    """
    text = value if isinstance(value, str) else repr(value)
    raw = text.encode("utf-8", errors="replace")
    if b"\n" in raw or b"\r" in raw:
        return (
            name.encode("ascii")
            + b"\n"
            + len(raw).to_bytes(8, "little")
            + raw
            + b"\n"
        )
    return name.encode("ascii") + b"=" + raw + b"\n"


def build_payload(
    record: logging.LogRecord,
    message: str,
    fields: Mapping[str, Any] | None = None,
) -> bytes:
    """Build a complete native-protocol datagram for one log record."""
    parts: list[bytes] = [
        encode_field("PRIORITY", str(priority_for_level(record.levelno))),
        encode_field("SYSLOG_IDENTIFIER", SYSLOG_IDENTIFIER),
        encode_field("KAITHEM_LOGGER", record.name),
        encode_field("MESSAGE", message),
    ]
    if fields:
        seen: set[str] = set()
        for key, value in fields.items():
            if not isinstance(key, str):
                continue
            name = sanitize_field_name(key)
            if name is None or name in seen:
                continue
            seen.add(name)
            parts.append(encode_field(name, value))
    return b"".join(parts)


def extract_event_fields(record: logging.LogRecord) -> dict[str, Any] | None:
    """Return the structlog event dict carried by *record*, if any.

    With the shared ``ProcessorFormatter`` wiring, structlog records
    arrive at handlers with ``record.msg`` holding the live event dict
    and ``_from_structlog`` markers; plain stdlib records do not.
    """
    msg = record.msg
    if isinstance(msg, Mapping) and getattr(record, "_from_structlog", False):
        return dict(msg)
    return None


def format_message(
    record: logging.LogRecord, formatter: logging.Formatter | None
) -> str:
    """Format *record* for the MESSAGE field, traceback exactly once."""
    if formatter is not None:
        text = formatter.format(record)
    else:
        text = record.getMessage()
        if record.exc_info:
            text += "\n" + "".join(
                traceback.format_exception(*record.exc_info)
            ).rstrip("\n")
    return text.strip() or record.name


class JournaldHandler(logging.Handler):
    """Logging handler that writes structured entries to journald."""

    def __init__(self, socket_path: str = DEFAULT_SOCKET_PATH) -> None:
        super().__init__(level=logging.DEBUG)
        self.socket_path = socket_path
        self._socket: socket.socket | None = socket.socket(
            socket.AF_UNIX, socket.SOCK_DGRAM
        )
        self._disabled = False

    @override
    def emit(self, record: logging.LogRecord) -> None:
        if self._disabled:
            return
        try:
            message = format_message(record, self.formatter)
            fields = extract_event_fields(record)
            payload = build_payload(record, message, fields)
            assert self._socket is not None
            self._socket.sendto(payload, self.socket_path)
        except Exception:
            self._disabled = True
            try:
                sys.stderr.write(
                    "kaithem: journald logging disabled "
                    f"({ENV_VAR}={self.socket_path}): send failed\n"
                )
                sys.stderr.flush()
            except Exception:
                pass

    @override
    def close(self) -> None:
        try:
            if self._socket is not None:
                self._socket.close()
                self._socket = None
        finally:
            super().close()


def journald_socket_from_env() -> str | None:
    """Return the configured journald socket path, or None if disabled."""
    value = os.environ.get(ENV_VAR, "").strip()
    return value or None


def make_journald_handler(
    formatter: logging.Formatter | None = None,
) -> JournaldHandler | None:
    """Create a journald handler when enabled via the environment."""
    socket_path = journald_socket_from_env()
    if socket_path is None:
        return None
    handler = JournaldHandler(socket_path)
    if formatter is not None:
        handler.setFormatter(formatter)
    return handler
