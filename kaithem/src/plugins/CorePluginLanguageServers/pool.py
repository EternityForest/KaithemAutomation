# SPDX-License-Identifier: GPL-3.0-or-later
"""Reusable pool of language servers, keyed by workspace and language.

One server is shared by every consumer for a ``(workspace, language)``
pair: browser editor sessions, and the AI tools.  Consumers lease a server
and release it when they are done.  A server with no users for
``IDLE_TIMEOUT`` seconds is shut down by a reaper registered with
``scullery.scheduling.every`` (no dedicated thread).

The pool also exposes small blocking helpers (``definition``,
``diagnostics``, ``project_diagnostics``) that open a file, drive the
language server, and return plain Python data.  Those are meant to be
called from ``asyncio.to_thread``.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any
from urllib.parse import quote, unquote

import psutil
import structlog
from scullery import scheduling

from . import lsp

logger = structlog.get_logger(__name__)

#: Close a server after it has had no users for this long.
IDLE_TIMEOUT = 180.0

#: How often the reaper runs.
REAP_INTERVAL = 30.0

#: Minimum available RAM required to start a *new* language server
#: container.  Opening the editor must never OOM the host; reusing an
#: already-running pooled server is always allowed.
MIN_FREE_MEMORY_BYTES = 512 * 1024 * 1024


class InsufficientMemoryError(RuntimeError):
    """Not enough available RAM to start a new language server."""

    def __init__(self, available_bytes: int, required_bytes: int) -> None:
        super().__init__(
            f"Need {required_bytes} bytes free RAM to start a language "
            f"server, only {available_bytes} available"
        )
        self.available_bytes = available_bytes
        self.required_bytes = required_bytes


def available_memory_bytes() -> int | None:
    """Available system RAM in bytes, or None if it cannot be determined."""
    try:
        return int(psutil.virtual_memory().available)
    except Exception:
        logger.exception("Could not read available memory")
        return None


def ensure_memory_available() -> None:
    """Raise InsufficientMemoryError unless a new server may start.

    Unknown memory is treated as available: the gate exists to avoid a
    predictable OOM on a known-starved host, not to fail closed when the
    platform cannot report memory.  Callers that already hold a live
    pooled server never reach this (see ``_get_or_create``).
    """
    available = available_memory_bytes()
    if available is not None and available < MIN_FREE_MEMORY_BYTES:
        raise InsufficientMemoryError(available, MIN_FREE_MEMORY_BYTES)

_URI_PREFIX = "file:///workspace"


class _Entry:
    """A pooled server plus its current owners."""

    __slots__ = ("server", "users", "idle_since")

    def __init__(self, server: lsp.LanguageServer) -> None:
        self.server = server
        self.users: set[Any] = set()
        self.idle_since: float | None = None


_lock = threading.RLock()
_entries: dict[tuple[str, str], _Entry] = {}
_creating: dict[tuple[str, str], threading.Event] = {}
_reaper = None


def _key(language: str, workspace: str) -> tuple[str, str]:
    return os.path.realpath(workspace), language


def _ensure_reaper() -> None:
    global _reaper
    if _reaper is None:
        _reaper = scheduling.every(_reap, REAP_INTERVAL)


def _forget(key: tuple[str, str], server: lsp.LanguageServer) -> None:
    with _lock:
        entry = _entries.get(key)
        if entry is not None and entry.server is server:
            _entries.pop(key, None)


def _get_or_create(key: tuple[str, str], language: str) -> _Entry:
    while True:
        with _lock:
            entry = _entries.get(key)
            if entry is not None:
                if entry.server.is_alive():
                    return entry
                _entries.pop(key, None)
            event = _creating.get(key)
            if event is None:
                event = threading.Event()
                _creating[key] = event
                break
        # Another thread is starting this server; wait for it and retry.
        event.wait()

    server: lsp.LanguageServer | None = None
    try:
        # A live pooled server was returned above, so reaching here
        # always means starting a new container: gate it on free RAM.
        ensure_memory_available()
        server = lsp.LanguageServer(
            language,
            key[0],
            on_exit=lambda: _forget(key, server),  # type: ignore[arg-type]
        )
    except Exception:
        with _lock:
            _creating.pop(key, None)
        event.set()
        raise

    with _lock:
        entry = _Entry(server)
        _entries[key] = entry
        _creating.pop(key, None)
    event.set()
    return entry


def acquire(language: str, workspace: str, owner: Any) -> lsp.LanguageServer:
    """Lease the pooled server for a workspace/language pair."""
    _ensure_reaper()
    key = _key(language, workspace)
    entry = _get_or_create(key, language)
    with _lock:
        entry.users.add(owner)
        entry.idle_since = None
    return entry.server


def release(language: str, workspace: str, owner: Any) -> None:
    """Drop a lease; the idle timer starts when the last user leaves."""
    key = _key(language, workspace)
    with _lock:
        entry = _entries.get(key)
        if entry is None:
            return
        entry.users.discard(owner)
        if not entry.users:
            entry.idle_since = time.time()


def _reap() -> None:
    """Close servers that have had no users for long enough."""
    now = time.time()
    closing: list[lsp.LanguageServer] = []
    with _lock:
        for key, entry in list(_entries.items()):
            if not entry.server.is_alive():
                _entries.pop(key, None)
                closing.append(entry.server)
                continue
            if entry.users:
                continue
            if entry.idle_since is None:
                entry.idle_since = now
                continue
            if (
                now - entry.idle_since >= IDLE_TIMEOUT
                and not entry.server.has_documents()
            ):
                _entries.pop(key, None)
                closing.append(entry.server)
    for server in closing:
        try:
            server.close()
        except Exception:
            logger.exception("Error closing idle language server")


def shutdown_all() -> None:
    with _lock:
        servers = [entry.server for entry in _entries.values()]
        _entries.clear()
    for server in servers:
        try:
            server.close()
        except Exception:
            logger.exception("Error closing language server")


# -- file helpers -----------------------------------------------------------


def uri_for_rel(rel: str) -> str:
    rel = rel.replace(os.sep, "/").lstrip("/")
    if not rel:
        return _URI_PREFIX
    return (
        _URI_PREFIX
        + "/"
        + "/".join(quote(part, safe="") for part in rel.split("/"))
    )


def rel_for_uri(uri: str) -> str:
    if not uri.startswith(_URI_PREFIX):
        return uri
    rest = uri[len(_URI_PREFIX) :].lstrip("/")
    return unquote(rest)


def _workspace_path(workspace: str, rel: str) -> tuple[str, str]:
    """Resolve a workspace-relative path, rejecting escapes."""
    root = os.path.realpath(workspace)
    fn = os.path.realpath(os.path.join(root, rel))
    if fn != root and not fn.startswith(root + os.sep):
        raise ValueError("Path outside workspace")
    if not os.path.isfile(fn):
        raise ValueError(f"No such file: {rel}")
    return root, fn


def _read_text(fn: str) -> str:
    if os.path.getsize(fn) > lsp.MAX_TEXT_BYTES:
        raise ValueError("File is too large for the language server")
    with open(fn, encoding="utf-8") as f:
        return f.read()


def detect_project_language(workspace: str) -> str:
    """Best guess at the language server for a project folder."""
    root = os.path.realpath(workspace)
    if any(
        os.path.isfile(os.path.join(root, name))
        for name in ("pyproject.toml", "setup.py", "requirements.txt")
    ):
        return "python"
    if any(
        os.path.isfile(os.path.join(root, name))
        for name in ("tsconfig.json", "package.json")
    ):
        return "typescript"
    if os.path.isfile(os.path.join(root, "index.html")):
        return "html"
    # Fall back to the first supported source file at the top level.
    try:
        for name in os.listdir(root):
            language = lsp.language_for_path(name)
            if language:
                return language
    except OSError:
        pass
    return ""


# -- high level operations --------------------------------------------------


def definition(
    workspace: str,
    rel: str,
    line: int,
    character: int,
    timeout: float = 30.0,
) -> Any:
    """Ask the pooled server for the definition at a 0-based position."""
    root, fn = _workspace_path(workspace, rel)
    language = lsp.language_for_path(fn)
    if not language:
        raise ValueError(f"No language server for {os.path.basename(fn)}")
    owner = object()
    server = acquire(language, root, owner)
    uri = uri_for_rel(rel)
    try:
        server.open_document(owner, uri, language, _read_text(fn))
        return server.request(
            "textDocument/definition",
            {
                "textDocument": {"uri": uri},
                "position": {"line": line, "character": character},
            },
            timeout=timeout,
        )
    finally:
        server.close_document(owner, uri)
        release(language, root, owner)


def diagnostics(
    workspace: str, rel: str, timeout: float = 10.0
) -> list[dict[str, Any]]:
    """Published diagnostics for one file, opening it if needed."""
    root, fn = _workspace_path(workspace, rel)
    language = lsp.language_for_path(fn)
    if not language:
        raise ValueError(f"No language server for {os.path.basename(fn)}")
    owner = object()
    server = acquire(language, root, owner)
    uri = uri_for_rel(rel)
    try:
        after = server.open_document(owner, uri, language, _read_text(fn))
        published, items = server.wait_for_diagnostics(uri, after, timeout)
        if not published:
            pulled = server.pull_document_diagnostics(uri, timeout)
            if pulled is not None:
                return pulled
        return items
    finally:
        server.close_document(owner, uri)
        release(language, root, owner)


def project_diagnostics(
    workspace: str, language: str, timeout: float = 60.0
) -> dict[str, list[dict[str, Any]]]:
    """Diagnostics for a whole project.

    Uses the pull model (``workspace/diagnostic``) when the server
    supports it, otherwise falls back to diagnostics the server has
    already published for open files.
    """
    root = os.path.realpath(workspace)
    owner = object()
    server = acquire(language, root, owner)
    try:
        if server.supports_workspace_diagnostics():
            result = server.request(
                "workspace/diagnostic",
                {"previousResultIds": []},
                timeout=timeout,
            )
            return _parse_workspace_diagnostics(result)
        return {
            rel_for_uri(uri): items
            for uri, items in server.cached_diagnostics().items()
        }
    finally:
        release(language, root, owner)


def _parse_workspace_diagnostics(
    result: Any,
) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(result, dict):
        return out
    for item in result.get("items") or []:
        if not isinstance(item, dict):
            continue
        uri = item.get("uri")
        if not isinstance(uri, str):
            continue
        if item.get("kind") == "unchanged":
            continue
        out[rel_for_uri(uri)] = item.get("items") or []
    return out
