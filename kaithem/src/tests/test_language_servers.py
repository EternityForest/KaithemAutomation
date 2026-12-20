# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the CorePluginLanguageServers pool and browser session.

A tiny fake language server runs as a real subprocess (via a monkeypatched
``podman_util.run_container``) so the framing, JSON-RPC routing, shared
document refcounting, diagnostics cache, and idle reaping are exercised
without any container.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest

from kaithem.src import podman_util
from kaithem.src.plugins.CorePluginLanguageServers import lsp, pool, session

# A minimal LSP server: replies to initialize/shutdown, publishes one
# diagnostic when a document opens, and echoes definition positions.  It
# reads and writes real Content-Length frames so the client framing is
# tested, not bypassed.
_FAKE_SERVER = r"""
import json
import sys


def read_msg():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        text = line.decode().strip()
        if not text:
            break
        key, _, value = text.partition(":")
        headers[key.strip().lower()] = value.strip()
    length = int(headers.get("content-length", "0"))
    if length <= 0:
        return None
    return json.loads(sys.stdin.buffer.read(length).decode())


def send(msg):
    body = json.dumps(msg).encode()
    sys.stdout.buffer.write(
        f"Content-Length: {len(body)}\r\n\r\n".encode() + body
    )
    sys.stdout.buffer.flush()


while True:
    message = read_msg()
    if message is None:
        break
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "capabilities": {
                    "definitionProvider": True,
                    "diagnosticProvider": {
                        "interFileDependencies": True,
                        "workspaceDiagnostics": False,
                    },
                },
                "serverInfo": {"name": "fake"},
            },
        })
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": msg_id, "result": None})
    elif method == "exit":
        break
    elif method == "textDocument/didOpen":
        uri = (params.get("textDocument") or {}).get("uri")
        send({
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {
                "uri": uri,
                "diagnostics": [{
                    "range": {
                        "start": {"line": 0, "character": 0},
                        "end": {"line": 0, "character": 1},
                    },
                    "severity": 1,
                    "message": "fake error",
                    "source": "fake",
                }],
            },
        })
    elif method == "textDocument/definition":
        uri = (params.get("textDocument") or {}).get("uri")
        pos = params.get("position") or {"line": 0, "character": 0}
        send({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": [{"uri": uri, "range": {"start": pos, "end": pos}}],
        })
    elif msg_id is not None:
        send({"jsonrpc": "2.0", "id": msg_id, "result": None})
"""


@pytest.fixture
def fake_podman(monkeypatch):
    """Start the fake server instead of a container; reset the pool."""
    procs: list[subprocess.Popen[bytes]] = []

    def fake_run(image, name, **kwargs):
        proc = subprocess.Popen(
            [sys.executable, "-c", _FAKE_SERVER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        procs.append(proc)
        return proc

    monkeypatch.setattr(podman_util, "run_container", fake_run)
    monkeypatch.setattr(podman_util, "_podman_quick_run", lambda *a, **k: "")
    monkeypatch.setattr(podman_util, "stop_container", lambda name: None)

    pool.shutdown_all()
    try:
        yield procs
    finally:
        pool.shutdown_all()
        for proc in procs:
            if proc.poll() is None:
                proc.kill()


def _wait_for(predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


# -- the language server itself -------------------------------------------


def test_handshake_sets_capabilities(fake_podman, tmp_path):
    server = lsp.LanguageServer("python", str(tmp_path))
    try:
        assert server.capabilities.get("definitionProvider") is True
        assert server.server_info == {"name": "fake"}
        assert server.is_alive()
    finally:
        server.close()


def test_document_refcount_shares_the_open_document(fake_podman, tmp_path):
    server = lsp.LanguageServer("python", str(tmp_path))
    uri = "file:///workspace/a.py"
    try:
        server.open_document("owner-a", uri, "python", "x = 1")
        assert server.has_documents()
        server.open_document("owner-b", uri, "python", "x = 1")

        server.close_document("owner-a", uri)
        # One owner is still attached, so the document stays open.
        assert server.has_documents()

        server.close_document("owner-b", uri)
        assert not server.has_documents()
    finally:
        server.close()


def test_diagnostics_are_cached_and_waitable(fake_podman, tmp_path):
    server = lsp.LanguageServer("python", str(tmp_path))
    uri = "file:///workspace/a.py"
    try:
        after = server.open_document("owner", uri, "python", "x = 1")
        published, items = server.wait_for_diagnostics(uri, after, 5.0)
        assert published
        assert items[0]["message"] == "fake error"
        assert server.diagnostics(uri) == items
    finally:
        server.close()


# -- the pool -------------------------------------------------------------


def test_pool_shares_one_server_per_workspace_and_language(
    fake_podman, tmp_path
):
    workspace = str(tmp_path)
    first = pool.acquire("python", workspace, "a")
    second = pool.acquire("python", workspace, "b")
    assert first is second
    pool.release("python", workspace, "a")
    pool.release("python", workspace, "b")


def test_pool_reaps_an_idle_server(fake_podman, tmp_path, monkeypatch):
    workspace = str(tmp_path)
    monkeypatch.setattr(pool, "IDLE_TIMEOUT", 0.0)
    server = pool.acquire("python", workspace, "a")
    pool.release("python", workspace, "a")

    pool._reap()

    assert not server.is_alive()
    with pool._lock:
        assert not pool._entries


def test_pool_definition_and_diagnostics(fake_podman, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    workspace = str(tmp_path)

    found = pool.definition(workspace, "a.py", 0, 0)
    assert found[0]["uri"] == "file:///workspace/a.py"

    items = pool.diagnostics(workspace, "a.py")
    assert items[0]["message"] == "fake error"


# -- the browser session --------------------------------------------------


def test_session_answers_initialize_and_rewrites_ids(fake_podman, tmp_path):
    workspace = str(tmp_path)
    messages: list[dict] = []
    job = session.BrowserSession("python", workspace)
    job.add_listener(lambda text: messages.append(json.loads(text)))
    try:
        job.feed(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {},
                }
            )
        )
        assert _wait_for(lambda: any(m.get("id") == 1 for m in messages))
        init = next(m for m in messages if m.get("id") == 1)
        assert init["result"]["capabilities"]["definitionProvider"] is True

        uri = "file:///workspace/a.py"
        job.feed(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": uri,
                            "languageId": "python",
                            "version": 1,
                            "text": "x = 1",
                        }
                    },
                }
            )
        )
        job.feed(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "textDocument/definition",
                    "params": {
                        "textDocument": {"uri": uri},
                        "position": {"line": 0, "character": 0},
                    },
                }
            )
        )
        assert _wait_for(
            lambda: any(m.get("id") == 2 and "result" in m for m in messages)
        )
        # The browser's own id is restored, not the internal route id.
        reply = next(m for m in messages if m.get("id") == 2)
        assert reply["result"][0]["uri"] == uri
    finally:
        job.close()


def test_session_close_releases_the_pool_lease(fake_podman, tmp_path):
    workspace = str(tmp_path)
    job = session.BrowserSession("python", workspace)
    job.close()
    with pool._lock:
        entry = next(iter(pool._entries.values()))
        assert not entry.users


# -- the RAM gate -----------------------------------------------------------
#
# Starting a new language server container is refused below the free
# memory floor, but reusing one that is already running is always
# allowed; the fake server makes both paths cheap to exercise.


def test_pool_refuses_new_server_below_memory_floor(
    fake_podman, tmp_path, monkeypatch
):
    monkeypatch.setattr(pool, "available_memory_bytes", lambda: 1024)
    with pytest.raises(pool.InsufficientMemoryError) as excinfo:
        pool.acquire("python", str(tmp_path), "owner")
    assert excinfo.value.available_bytes == 1024
    assert excinfo.value.required_bytes == pool.MIN_FREE_MEMORY_BYTES
    # Nothing was started or pooled.
    assert not fake_podman
    with pool._lock:
        assert not pool._entries
        assert not pool._creating


def test_pool_allows_new_server_with_unknown_memory(
    fake_podman, tmp_path, monkeypatch
):
    monkeypatch.setattr(pool, "available_memory_bytes", lambda: None)
    server = pool.acquire("python", str(tmp_path), "owner")
    try:
        assert server.is_alive()
    finally:
        pool.release("python", str(tmp_path), "owner")


def test_pool_reuses_live_server_below_memory_floor(
    fake_podman, tmp_path, monkeypatch
):
    workspace = str(tmp_path)
    monkeypatch.setattr(
        pool, "available_memory_bytes", lambda: pool.MIN_FREE_MEMORY_BYTES
    )
    first = pool.acquire("python", workspace, "a")
    try:
        # Memory vanishes after the first start: leasing the already
        # running server again must not be gated.
        monkeypatch.setattr(pool, "available_memory_bytes", lambda: 1024)
        second = pool.acquire("python", workspace, "b")
        assert second is first
    finally:
        pool.release("python", workspace, "a")
        pool.release("python", workspace, "b")
