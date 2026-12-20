# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import socket

from kaithem.src import journald_logging


def _record(message="hello", level=logging.INFO, name="test.logger"):
    return logging.LogRecord(name, level, __file__, 1, message, (), None)


def _parse_fields(payload: bytes) -> dict[str, str]:
    """Parse native journal protocol payload into a field dict."""
    fields: dict[str, str] = {}
    i = 0
    while i < len(payload):
        nl = payload.index(b"\n", i)
        head = payload[i:nl].decode("ascii")
        if "=" in head:
            fields[head.split("=", 1)[0]] = head.split("=", 1)[1]
            i = nl + 1
        else:
            length = int.from_bytes(payload[nl + 1 : nl + 9], "little")
            raw = payload[nl + 9 : nl + 9 + length]
            fields[head] = raw.decode("utf-8")
            i = nl + 9 + length + 1
    return fields


def test_priority_for_level():
    assert journald_logging.priority_for_level(logging.DEBUG) == 7
    assert journald_logging.priority_for_level(logging.INFO) == 6
    assert journald_logging.priority_for_level(logging.WARNING) == 4
    assert journald_logging.priority_for_level(logging.ERROR) == 3
    assert journald_logging.priority_for_level(logging.CRITICAL) == 2
    assert journald_logging.priority_for_level(logging.INFO - 1) == 7
    assert journald_logging.priority_for_level(logging.CRITICAL + 10) == 2


def test_sanitize_field_name():
    assert journald_logging.sanitize_field_name("answer") == "ANSWER"
    assert journald_logging.sanitize_field_name("user-id") == "USER_ID"
    assert journald_logging.sanitize_field_name("user id") == "USER_ID"
    assert journald_logging.sanitize_field_name("9lives") == "X9LIVES"
    assert journald_logging.sanitize_field_name("event") is None


def test_build_payload_simple():
    payload = journald_logging.build_payload(_record(), "hello world")
    fields = _parse_fields(payload)
    assert fields["PRIORITY"] == "6"
    assert fields["SYSLOG_IDENTIFIER"] == "kaithem"
    assert fields["KAITHEM_LOGGER"] == "test.logger"
    assert fields["MESSAGE"] == "hello world"


def test_build_payload_multiline_uses_binary_form():
    payload = journald_logging.build_payload(
        _record(level=logging.ERROR), "line one\nline two"
    )
    fields = _parse_fields(payload)
    assert fields["MESSAGE"] == "line one\nline two"
    assert fields["PRIORITY"] == "3"


def test_build_payload_structured_fields():
    payload = journald_logging.build_payload(
        _record(),
        "with fields",
        {"answer": 42, "user-id": "bob", "event": "ignored"},
    )
    fields = _parse_fields(payload)
    assert fields["ANSWER"] == "42"
    assert fields["USER_ID"] == "bob"
    assert "EVENT" not in fields


def test_handler_sends_datagram(tmp_path):
    sock_path = str(tmp_path / "journal.socket")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    srv.bind(sock_path)
    srv.settimeout(5)
    try:
        handler = journald_logging.JournaldHandler(sock_path)
        handler.handle(_record("integration hello", logging.WARNING))
        handler.close()
        data, _ = srv.recvfrom(65536)
    finally:
        srv.close()

    fields = _parse_fields(data)
    assert fields["MESSAGE"] == "integration hello"
    assert fields["PRIORITY"] == "4"
    assert fields["KAITHEM_LOGGER"] == "test.logger"


def test_handler_fails_safe_on_missing_socket(tmp_path):
    handler = journald_logging.JournaldHandler(str(tmp_path / "missing.sock"))
    handler.handle(_record("never delivered"))  # must not raise
    assert handler._disabled is True
    handler.close()


def test_env_disabled_by_default(monkeypatch):
    monkeypatch.delenv(journald_logging.ENV_VAR, raising=False)
    assert journald_logging.journald_socket_from_env() is None
    assert journald_logging.make_journald_handler() is None


def test_env_enables_handler(monkeypatch, tmp_path):
    monkeypatch.setenv(journald_logging.ENV_VAR, str(tmp_path / "s.sock"))
    handler = journald_logging.make_journald_handler()
    assert handler is not None
    handler.close()


def test_format_message_traceback_once():
    try:
        raise ValueError("boom")
    except Exception:
        exc_info = __import__("sys").exc_info()
    record = logging.LogRecord(
        "t", logging.ERROR, __file__, 1, "broke", (), exc_info
    )
    text = journald_logging.format_message(record, None)
    assert text.count("ValueError: boom") == 1
    assert "Traceback" in text
