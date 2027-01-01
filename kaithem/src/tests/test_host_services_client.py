# SPDX-License-Identifier: GPL-3.0-or-later
"""End-to-end test of the host-services client via the Linux system auth plugin.

The real host-services server lives in the separate kaithem-scripts repo
(``kaithem-container-host-services``), so this file runs a tiny fake of it:
a same-process thread speaking just enough HTTP/1.1 over a Unix socket in
``/dev/shm`` (the only place tests may write) to answer ``POST
/check_password`` for one fixed credential pair.

A same-process server is important: the client refuses unless the socket
file is ``0o600``/owned by our uid *and* ``SO_PEERCRED`` reports our own
uid, which a thread in this process satisfies naturally. (The peer pid is
not checked: across PID namespaces it is reported as 0.)

Login then goes through the real path: ``auth.userLogin`` -> Linux system
auth plugin -> ``host_services_client`` -> fake server.
"""

from __future__ import annotations

import json
import os
import pwd
import socket
import struct
import sys
import threading
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kaithem.src import auth
from kaithem.src.host_services_client import client as host_services_client

FAKE_USER = "admin2"
FAKE_PASSWORD = "test-host-password"  # pragma: allowlist secret
SOCKET_DIR = Path("/dev/shm/kaithem_tests")


def _read_request(conn: socket.socket) -> tuple[str, dict[str, Any]] | None:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        data += chunk

    header_blob, _, body = data.partition(b"\r\n\r\n")
    lines = header_blob.decode("iso-8859-1").split("\r\n")
    path = lines[0].split(" ", 2)[1]

    content_length = 0
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name.strip().lower() == "content-length":
            content_length = int(value.strip())

    while len(body) < content_length:
        chunk = conn.recv(4096)
        if not chunk:
            break
        body += chunk

    payload: dict[str, Any] = {}
    if content_length:
        payload = json.loads(body[:content_length].decode("utf-8"))
    return path, payload


def _fake_pam_authenticate(
    username: str | None = None, password: str | None = None
) -> bool:
    # Mirror the shape of the real python-pam wrapper the plugin expects:
    # ``pam.authenticate()`` with no arguments raises (plugin then falls
    # back to using the module itself), and ``pam.authenticate(user, pw)``
    # is a plain bool. Always False here: the fake server is the only
    # thing allowed to say yes in this test, and a wrong password must not
    # fall through to the real system PAM (slow fail-delay + auth log).
    if username is None:
        raise TypeError("authenticate() missing username and password")
    return False


@pytest.fixture
def linux_plugin(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[auth.BaseAuthenticationPlugin]:
    """Fake host-services server so ``admin2`` logs in via the plugin."""
    assert FAKE_USER not in auth.Users, (
        "test precondition: admin2 must not be a configured user"
    )

    socket_path = SOCKET_DIR / f"kaithem-host-services-test-{os.getpid()}.sock"
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    socket_path.unlink(missing_ok=True)

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_path))
    os.chmod(socket_path, 0o600)
    listener.listen(16)
    listener.settimeout(0.1)

    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(5)
                try:
                    request = _read_request(conn)
                    if request is None:
                        continue
                    path, payload = request
                except (OSError, ValueError):
                    continue
                ok = path == "/check_password" and (
                    payload.get("user") == FAKE_USER
                    and payload.get("password") == FAKE_PASSWORD
                )
                body = json.dumps({"ok": ok}).encode("utf-8")
                status = (
                    "200 OK" if path == "/check_password" else "404 Not Found"
                )
                header = (
                    f"HTTP/1.1 {status}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: close\r\n"
                    f"\r\n"
                ).encode("ascii")
                conn.sendall(header + body)

    thread = threading.Thread(
        target=serve, name="fake-host-services", daemon=True
    )
    thread.start()

    plugin = None
    for candidate in auth.auth_plugins:
        if type(candidate).__name__ == "LinuxSystemUserAuthenticationPlugin":
            plugin = candidate
            break
    assert plugin is not None, "Linux system auth plugin is not registered"
    plugin_module = sys.modules[type(plugin).__module__]

    # The plugin only authenticates the user the process runs as, and only
    # if that name exists in /etc/passwd. admin2 is neither, so fake both.
    monkeypatch.setattr(plugin, "user", FAKE_USER)

    real_getpwnam = pwd.getpwnam

    def fake_getpwnam(username: str) -> Any:
        if username == FAKE_USER:
            return types.SimpleNamespace(pw_name=FAKE_USER)
        return real_getpwnam(username)

    monkeypatch.setattr(pwd, "getpwnam", fake_getpwnam)

    # Point both socket lookups at the fake server: the plugin checks a
    # module global frozen at import time, while the client resolves
    # default_socket_path() at call time (the plugin passes no path).
    monkeypatch.setattr(plugin_module, "host_service_socket_path", socket_path)
    monkeypatch.setattr(
        host_services_client, "default_socket_path", lambda: socket_path
    )

    fake_pam = types.ModuleType("pam")
    fake_pam.__dict__["authenticate"] = _fake_pam_authenticate
    monkeypatch.setitem(sys.modules, "pam", fake_pam)

    try:
        yield plugin
    finally:
        stop.set()
        thread.join(timeout=5)
        listener.close()
        socket_path.unlink(missing_ok=True)


def test_host_services_login_succeeds(
    linux_plugin: auth.BaseAuthenticationPlugin,
):
    token = auth.userLogin(FAKE_USER, FAKE_PASSWORD)
    other = auth.userLogin(FAKE_USER, FAKE_PASSWORD)
    assert token != "failure" and token != other
    assert token in linux_plugin.tokens

    # Logging out only ends that one session
    auth.logout(token)
    assert token not in linux_plugin.tokens
    assert other in linux_plugin.tokens
    auth.logout(other)


def test_host_services_login_fails_with_wrong_password(
    linux_plugin: auth.BaseAuthenticationPlugin,
):
    assert auth.userLogin(FAKE_USER, "wrong-password") == "failure"


def test_verify_peercred_accepts_pid_zero_when_uid_matches():
    # Across a PID-namespace boundary (host daemon seen from a container)
    # the kernel reports pid=0 in SO_PEERCRED; the uid must still pass.
    host_services_client._verify_peercred(
        (0, os.getuid(), os.getgid()), os.getuid()
    )
    host_services_client._verify_peercred(
        struct.pack("<iii", 0, os.getuid(), os.getgid()), os.getuid()
    )


def test_verify_peercred_accepts_positive_pid_when_uid_matches():
    host_services_client._verify_peercred(
        (os.getpid(), os.getuid(), os.getgid()), os.getuid()
    )


def test_verify_peercred_rejects_uid_mismatch_regardless_of_pid():
    other_uid = os.getuid() + 1
    with pytest.raises(host_services_client.InsecureConnectionError):
        host_services_client._verify_peercred(
            (0, other_uid, os.getgid()), os.getuid()
        )
    with pytest.raises(host_services_client.InsecureConnectionError):
        host_services_client._verify_peercred(
            struct.pack("<iii", os.getpid(), other_uid, os.getgid()),
            os.getuid(),
        )
