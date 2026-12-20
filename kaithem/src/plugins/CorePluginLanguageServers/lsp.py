# SPDX-License-Identifier: GPL-3.0-or-later
"""One reusable language server process, speaking the LSP protocol.

Runs a language server in an lspcontainers image via rootless podman and
speaks LSP to it over the container's stdio.  Unlike a transparent proxy,
this class owns the ``initialize`` handshake, routes request ids to the
right caller, answers server-to-client requests itself, and keeps a shared
document registry so several browser sessions (and the AI tools) can reuse
the same server.

The workspace is always mounted at ``/workspace`` inside the container,
so files are addressed with ``file:///workspace/<path>`` URIs.

Threading model: state is protected by one ``RLock`` and the stdout reader
thread is the only thread that dispatches incoming messages.  Sinks are
callbacks invoked *from the reader thread*; a sink that touches an event
loop must hop onto it itself (``loop.call_soon_threadsafe``).
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

import structlog

from kaithem.src import podman_util

logger = structlog.get_logger(__name__)

# Language -> (image, extra container args).  The ty image's default
# command is its type checker (`ty check`); the LSP server is its
# `server` subcommand, so python needs that argument or the container
# prints usage and exits before answering `initialize`.
LANGUAGE_IMAGES: dict[str, tuple[str, tuple[str, ...]]] = {
    "python": ("ghcr.io/astral-sh/ty:1.3.0", ("server",)),
    "typescript": ("lspcontainers/typescript-language-server:4.3.4", ()),
    "javascript": ("lspcontainers/typescript-language-server:4.3.4", ()),
    "html": ("lspcontainers/html-language-server:1.4.0", ()),
}

# File extension -> language server id.  This is what the AI tools use to
# decide which pooled server a file belongs to; it mirrors what the editor
# advertises to the browser.
LANGUAGE_BY_EXTENSION: dict[str, str] = {
    "py": "python",
    "pyi": "python",
    "js": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
    "jsx": "javascript",
    "ts": "typescript",
    "tsx": "typescript",
    "html": "html",
    "htm": "html",
}

#: Files above this size are not sent to a language server.
MAX_TEXT_BYTES = 5 * 1024 * 1024

# Marker files that signal a project root.  ``lsp-workspace.json`` is
# Kaithem's own marker for a folder that is not a project of its own kind,
# so it counts like any of the others.
MARKER_FILES = [
    "lsp-workspace.json",
    "package.json",
    "pyproject.toml",
    "setup.py",
    "Cargo.toml",
    "go.mod",
    "requirements.txt",
    "tsconfig.json",
]


def detect_workspace(path: str) -> str:
    """Find the innermost directory that holds a project marker file.

    Walks from ``path`` (or its directory, when it names a file) outward
    and stops at the first directory containing any marker file, so
    nested projects each get their own workspace.  When nothing is found
    the starting directory is returned, which for a single opened file is
    the folder containing it.
    """
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        path = os.path.dirname(path)

    # Git repos take precedence over anything else
    cur = path
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    cur = path
    while True:
        for marker in MARKER_FILES:
            if os.path.isfile(os.path.join(cur, marker)):
                return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    return path


def language_for_path(path: str) -> str | None:
    """The language server id for a file path, if one is configured."""
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    return LANGUAGE_BY_EXTENSION.get(ext)


class LspError(Exception):
    """An error response from the language server, or a protocol timeout."""

    def __init__(
        self, message: str, code: int | None = None, data: Any = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class _Pending:
    """A request awaiting a response, or a routed response callback."""

    __slots__ = ("event", "box", "callback")

    def __init__(
        self,
        event: threading.Event | None = None,
        box: dict[str, Any] | None = None,
        callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.event = event
        self.box = box
        self.callback = callback


class _Document:
    """A document the server has open, shared by any number of owners."""

    __slots__ = ("uri", "language_id", "text", "version", "owners")

    def __init__(
        self, uri: str, language_id: str, text: str, version: int
    ) -> None:
        self.uri = uri
        self.language_id = language_id
        self.text = text
        self.version = version
        self.owners: set[Any] = set()


class LanguageServer:
    """One LSP server process for one language, one workspace."""

    def __init__(
        self,
        language: str,
        workspace_root: str,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        if language not in LANGUAGE_IMAGES:
            raise ValueError(f"No language server for {language!r}")

        self.language = language
        self.workspace_root = os.path.realpath(workspace_root)
        self.container_name = _find_container_name(language)

        self._lock = threading.RLock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._closed = False
        self._on_exit = on_exit

        self._sinks: set[Callable[[dict[str, Any]], None]] = set()
        self._next_id = 1
        self._pending: dict[Any, _Pending] = {}

        self._capabilities: dict[str, Any] = {}
        self._server_info: dict[str, Any] | None = None
        self._initialized = False

        self._docs: dict[str, _Document] = {}
        self._diag: dict[str, list[dict[str, Any]]] = {}
        self._diag_gen: dict[str, int] = {}
        self._diag_cond = threading.Condition(self._lock)

        self._start()

    # -- startup / shutdown -------------------------------------------------

    def _start(self) -> None:
        image, extra_args = LANGUAGE_IMAGES[self.language]
        proc = podman_util.run_container(
            image,
            name=self.container_name,
            bindings={self.workspace_root: "/workspace"},
            workdir="/workspace",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            args=list(extra_args) or None,
        )
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise RuntimeError("Could not start the language server container")

        self._proc = proc
        self._reader = threading.Thread(
            target=self._read_loop,
            daemon=True,
            name=f"lsp-{self.language}",
        )
        self._reader.start()

        try:
            self._initialize()
        except Exception:
            self.close()
            raise

    def _initialize(self) -> None:
        params = {
            "processId": os.getpid(),
            "clientInfo": {"name": "kaithem"},
            "rootUri": "file:///workspace",
            "rootPath": "/workspace",
            "workspaceFolders": [
                {"uri": "file:///workspace", "name": "workspace"}
            ],
            "capabilities": {
                "workspace": {
                    "workspaceFolders": True,
                    "configuration": True,
                    "didChangeConfiguration": {"dynamicRegistration": False},
                },
                "textDocument": {
                    "synchronization": {
                        "dynamicRegistration": False,
                        "willSave": False,
                        "didSave": True,
                    },
                    "publishDiagnostics": {
                        "relatedInformation": True,
                        "versionSupport": True,
                    },
                    # NOTE: do not advertise ``diagnostic`` here.  Servers
                    # like ty read it as pull-diagnostics support and stop
                    # publishing; the pooled pull helpers retry with
                    # ``textDocument/diagnostic`` on demand instead.
                    "definition": {"linkSupport": True},
                    "completion": {
                        "completionItem": {
                            "snippetSupport": True,
                            "documentationFormat": ["markdown", "plaintext"],
                        }
                    },
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                },
            },
            "initializationOptions": {},
        }
        result = self.request("initialize", params, timeout=180.0)
        with self._lock:
            self._capabilities = result.get("capabilities") or {}
            self._server_info = result.get("serverInfo")
            self._initialized = True
        self.notify("initialized", {})

    def close(self) -> None:
        """Stop the server.  Safe to call more than once."""
        with self._lock:
            if self._closed:
                return
        # Give the server a chance to shut down cleanly.  Failures are
        # expected when the process already died.
        try:
            self.request("shutdown", None, timeout=2.0)
        except Exception:  # pragma: no-cover - server already exited
            pass
        try:
            self.notify("exit", None)
        except Exception:
            pass
        with self._lock:
            self._closed = True
            self._pending.clear()
        self._on_exit = None
        try:
            podman_util.stop_container(self.container_name)
        except Exception:
            logger.exception("Error stopping language server")

    def _reader_exit(self) -> None:
        with self._lock:
            self._closed = True
            pending = list(self._pending.values())
            self._pending.clear()
        callback = self._on_exit
        self._on_exit = None
        # Wake anyone waiting for a response so they do not hang until the
        # timeout; the eventual request call will see the error.
        for item in pending:
            if item.event is not None:
                if item.box is not None:
                    item.box["response"] = {
                        "error": {"code": -32000, "message": "closed"}
                    }
                item.event.set()
        if callback is not None:
            try:
                callback()
            except Exception:
                logger.exception("Error in language server exit callback")

    # -- properties ---------------------------------------------------------

    def is_alive(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            proc = self._proc
        return bool(proc is not None and proc.poll() is None)

    @property
    def capabilities(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._capabilities)

    @property
    def server_info(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._server_info) if self._server_info else None

    def supports_workspace_diagnostics(self) -> bool:
        with self._lock:
            provider = self._capabilities.get("diagnosticProvider") or {}
        return bool(provider.get("workspaceDiagnostics"))

    def supports_document_diagnostics(self) -> bool:
        with self._lock:
            return bool(self._capabilities.get("diagnosticProvider"))

    def has_documents(self) -> bool:
        with self._lock:
            return bool(self._docs)

    # -- sinks --------------------------------------------------------------

    def add_sink(self, sink: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            self._sinks.add(sink)

    def remove_sink(self, sink: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            self._sinks.discard(sink)

    # -- sending ------------------------------------------------------------

    def _send_locked(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if self._closed or proc is None or proc.stdin is None:
            return
        body = json.dumps(message).encode("utf-8")
        try:
            proc.stdin.write(
                f"Content-Length: {len(body)}\r\n\r\n".encode() + body
            )
            proc.stdin.flush()
        except Exception:
            logger.exception("Error writing LSP message")

    def notify(self, method: str, params: Any = None) -> None:
        with self._lock:
            self._send_locked(
                {"jsonrpc": "2.0", "method": method, "params": params}
            )

    def request(
        self, method: str, params: Any = None, timeout: float = 30.0
    ) -> Any:
        """Send a request and block for the result.

        Called from worker threads; the event loop should wrap this in
        ``asyncio.to_thread``.
        """
        event = threading.Event()
        box: dict[str, Any] = {}
        with self._lock:
            if self._closed:
                raise LspError("Language server is closed")
            request_id = self._next_id
            self._next_id += 1
            self._pending[request_id] = _Pending(event=event, box=box)
            self._send_locked(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
        if not event.wait(timeout):
            with self._lock:
                self._pending.pop(request_id, None)
            raise LspError(f"Timed out waiting for {method}")
        return _result(box.get("response") or {})

    def route_request(
        self,
        route_id: Any,
        method: str,
        params: Any,
        callback: Callable[[dict[str, Any]], None],
    ) -> None:
        """Forward a caller's request and hand the raw response to callback.

        The caller owns ``route_id``; it must be unique among all requests
        in flight on this server.
        """
        with self._lock:
            if self._closed:
                callback(
                    {
                        "jsonrpc": "2.0",
                        "id": route_id,
                        "error": {
                            "code": -32000,
                            "message": "Language server is closed",
                        },
                    }
                )
                return
            self._pending[route_id] = _Pending(callback=callback)
            self._send_locked(
                {
                    "jsonrpc": "2.0",
                    "id": route_id,
                    "method": method,
                    "params": params,
                }
            )

    # -- receiving ----------------------------------------------------------

    def _read_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        stream = proc.stdout
        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                headers: dict[str, str] = {}
                while True:
                    line = stream.readline()
                    if not line:
                        return self._reader_exit()
                    text = line.decode("utf-8", "replace").strip()
                    if not text:
                        break
                    key, _, value = text.partition(":")
                    headers[key.strip().lower()] = value.strip()

                length = int(headers.get("content-length", "0"))
                if length <= 0:
                    continue
                body = stream.read(length)
                if len(body) < length:
                    return self._reader_exit()
                message = json.loads(body.decode("utf-8"))
            except Exception:
                logger.exception("Error reading LSP message")
                return self._reader_exit()

            try:
                self._dispatch(message)
            except Exception:
                logger.exception("Error handling LSP message")

    def _dispatch(self, message: Any) -> None:
        if not isinstance(message, dict):
            return
        if "id" in message and "method" in message:
            self._dispatch_server_request(message)
        elif "id" in message:
            self._dispatch_response(message)
        elif "method" in message:
            self._handle_notification(message)

    def _dispatch_response(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        with self._lock:
            pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        if pending.callback is not None:
            try:
                pending.callback(message)
            except Exception:
                logger.exception("Error in routed LSP response callback")
        elif pending.event is not None:
            if pending.box is not None:
                pending.box["response"] = message
            pending.event.set()

    def _dispatch_server_request(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params") or {}
        result: Any = None
        if method == "workspace/configuration":
            result = [{} for _ in params.get("items", [])]
        elif method == "workspace/workspaceFolders":
            result = [{"uri": "file:///workspace", "name": "workspace"}]
        elif method == "workspace/applyEdit":
            result = {"applied": False}
        # client/registerCapability, window/workDoneProgress/create,
        # window/showMessageRequest and friends all accept a null result.
        with self._lock:
            self._send_locked(
                {"jsonrpc": "2.0", "id": request_id, "result": result}
            )

    def _handle_notification(self, message: dict[str, Any]) -> None:
        if message.get("method") == "textDocument/publishDiagnostics":
            params = message.get("params") or {}
            uri = params.get("uri")
            if isinstance(uri, str):
                diagnostics = params.get("diagnostics") or []
                with self._diag_cond:
                    self._diag[uri] = diagnostics
                    self._diag_gen[uri] = self._diag_gen.get(uri, 0) + 1
                    self._diag_cond.notify_all()

        with self._lock:
            sinks = list(self._sinks)
        for sink in sinks:
            try:
                sink(message)
            except Exception:
                logger.exception("Error in language server sink")

    # -- shared documents ---------------------------------------------------

    def open_document(
        self,
        owner: Any,
        uri: str,
        language_id: str,
        text: str,
        version: int | None = None,
    ) -> int:
        """Open a document, sharing it when another owner already has it.

        Returns the current diagnostics generation for the URI so a caller
        can wait for a publish after this call (see
        ``wait_for_diagnostics``).
        """
        with self._lock:
            doc = self._docs.get(uri)
            if doc is None:
                # LSP document versions are opaque to the server but the
                # publishing client compares them against its own counter
                # (``@codemirror/lsp-client`` drops diagnostics whose
                # version differs from the one it sent in didOpen).
                # Honour the caller's version when given; backend-owned
                # documents (AI tools) keep the internal 1-based counter.
                doc = _Document(
                    uri, language_id, text, version if version is not None else 1
                )
                self._docs[uri] = doc
                self._send_locked(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didOpen",
                        "params": {
                            "textDocument": {
                                "uri": uri,
                                "languageId": language_id,
                                "version": doc.version,
                                "text": text,
                            }
                        },
                    }
                )
            else:
                if doc.text != text:
                    doc.text = text
                    doc.version += 1
                    self._send_locked(
                        {
                            "jsonrpc": "2.0",
                            "method": "textDocument/didChange",
                            "params": {
                                "textDocument": {
                                    "uri": uri,
                                    "version": doc.version,
                                },
                                "contentChanges": [{"text": text}],
                            },
                        }
                    )
            doc.owners.add(owner)
            return self._diag_gen.get(uri, 0)

    def change_document(self, owner: Any, uri: str, text: str) -> None:
        with self._lock:
            doc = self._docs.get(uri)
            if doc is None or doc.text == text:
                return
            doc.text = text
            doc.version += 1
            self._send_locked(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": uri, "version": doc.version},
                        "contentChanges": [{"text": text}],
                    },
                }
            )

    def close_document(self, owner: Any, uri: str) -> None:
        with self._lock:
            doc = self._docs.get(uri)
            if doc is None:
                return
            doc.owners.discard(owner)
            if doc.owners:
                return
            self._docs.pop(uri, None)
            self._send_locked(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didClose",
                    "params": {"textDocument": {"uri": uri}},
                }
            )

    # -- diagnostics --------------------------------------------------------

    def diagnostics(self, uri: str) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._diag.get(uri, []))

    def cached_diagnostics(self) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            return {uri: list(items) for uri, items in self._diag.items()}

    def wait_for_diagnostics(
        self, uri: str, after: int, timeout: float
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Wait for a publish after generation ``after``.

        Returns ``(published, diagnostics)``.  ``published`` is False when
        the server never published within the timeout.
        """
        deadline = time.monotonic() + timeout
        with self._diag_cond:
            while self._diag_gen.get(uri, 0) <= after:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False, list(self._diag.get(uri, []))
                self._diag_cond.wait(remaining)
            return True, list(self._diag.get(uri, []))

    def pull_document_diagnostics(
        self, uri: str, timeout: float = 30.0
    ) -> list[dict[str, Any]] | None:
        """Ask for diagnostics with the pull model, when supported."""
        if not self.supports_document_diagnostics():
            return None
        result = self.request(
            "textDocument/diagnostic",
            {"textDocument": {"uri": uri}},
            timeout=timeout,
        )
        if not isinstance(result, dict):
            return None
        return result.get("items") or []


def _result(response: dict[str, Any]) -> Any:
    error = response.get("error")
    if error:
        if isinstance(error, dict):
            raise LspError(
                str(error.get("message") or "Language server error"),
                error.get("code"),
                error.get("data"),
            )
        raise LspError("Language server error")
    return response.get("result")


def _find_container_name(language: str) -> str:
    """Find the smallest unused number for lsp-LANG-N."""
    prefix = f"lsp-{language}-"
    # ``run_container`` prefixes every container name with CONTAINER_PREFIX,
    # so the name we look for on disk is prefixed too.
    full_prefix = podman_util.CONTAINER_PREFIX + prefix
    try:
        out = podman_util._podman_quick_run(
            "ps", "-a", "--format", "{{.Names}}"
        )
    except Exception:
        return f"{prefix}1"
    used = set()
    for line in out.splitlines():
        line = line.strip()
        if line.startswith(full_prefix):
            try:
                used.add(int(line[len(full_prefix) :]))
            except ValueError:
                pass
    i = 1
    while i in used:
        i += 1
    return f"{prefix}{i}"
