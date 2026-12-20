# SPDX-License-Identifier: GPL-3.0-or-later
"""One browser editor's view of a shared language server.

The real server is pooled per ``(workspace, language)`` and initialized by
the backend, but ``@codemirror/lsp-client`` always sends its own
``initialize`` handshake.  This session brokers that: it answers the
browser's ``initialize`` from the server's cached capabilities, forwards
everything else, and rewrites request ids so several sessions can share
one server without seeing each other's responses.

A session is a *sink* on the server: notifications are broadcast to every
session.  Listener callbacks are invoked from the server's reader thread,
so a listener that touches an event loop must hop onto it (for example
with ``loop.call_soon_threadsafe``).
"""

from __future__ import annotations

import itertools
import json
import os
import threading
from collections.abc import Callable
from typing import Any

import structlog

from . import pool

logger = structlog.get_logger(__name__)

_session_ids = itertools.count(1)

_DOCUMENT_METHODS = {
    "textDocument/didOpen",
    "textDocument/didChange",
    "textDocument/didClose",
    "textDocument/didSave",
}


class BrowserSession:
    """Bridges one browser LSP websocket to a pooled language server."""

    def __init__(self, language: str, workspace: str) -> None:
        self.language = language
        self.workspace = os.path.realpath(workspace)
        self.uid = next(_session_ids)

        self._lock = threading.RLock()
        self._listeners: set[Callable[[str], None]] = set()
        self._orig_to_route: dict[Any, str] = {}
        # URIs this browser opened, so we can close them on disconnect.
        self._docs: set[str] = set()
        self._closed = False

        self._server = pool.acquire(language, self.workspace, self)
        self._server.add_sink(self._on_server_message)

    # -- listener plumbing --------------------------------------------------

    def add_listener(self, listener: Callable[[str], None]) -> None:
        with self._lock:
            self._listeners.add(listener)

    def remove_listener(self, listener: Callable[[str], None]) -> None:
        with self._lock:
            self._listeners.discard(listener)

    def _broadcast(self, text: str) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(text)
            except Exception:
                logger.exception("Error in LSP session listener")

    def _send(self, message: dict[str, Any]) -> None:
        self._broadcast(json.dumps(message))

    def _on_server_message(self, message: dict[str, Any]) -> None:
        self._send(message)

    # -- browser -> server --------------------------------------------------

    def feed(self, text: str) -> None:
        """Handle one raw JSON-RPC message from the browser."""
        try:
            message = json.loads(text)
        except Exception:
            return
        if not isinstance(message, dict):
            return

        method = message.get("method")
        if not isinstance(method, str):
            return
        params = message.get("params")
        has_id = "id" in message

        if method == "initialize":
            if has_id:
                self._reply_initialize(message["id"])
            return
        if method == "initialized":
            # The backend already told the real server it is initialized.
            return
        if method == "$/cancelRequest":
            self._forward_cancel(params or {})
            return
        if method in _DOCUMENT_METHODS:
            self._handle_document_notification(method, params or {})
            return

        if has_id:
            self._forward_request(method, message["id"], params)
        else:
            self._server.notify(method, params)

    def _reply_initialize(self, request_id: Any) -> None:
        result: dict[str, Any] = {"capabilities": self._server.capabilities}
        info = self._server.server_info
        if info:
            result["serverInfo"] = info
        self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _handle_document_notification(
        self, method: str, params: dict[str, Any]
    ) -> None:
        text_document = params.get("textDocument") or {}
        uri = text_document.get("uri")
        if not isinstance(uri, str):
            return

        if method == "textDocument/didOpen":
            language = text_document.get("languageId") or self.language
            text = text_document.get("text") or ""
            # Forward the browser's version: its client drops published
            # diagnostics whose version differs from the one it sent.
            version = text_document.get("version")
            if not isinstance(version, int):
                version = None
            with self._lock:
                self._docs.add(uri)
            self._server.open_document(self, uri, language, text, version)
        elif method == "textDocument/didChange":
            changes = params.get("contentChanges") or []
            if changes and isinstance(changes[-1], dict):
                text = changes[-1].get("text")
                if isinstance(text, str):
                    self._server.change_document(self, uri, text)
        elif method == "textDocument/didClose":
            with self._lock:
                self._docs.discard(uri)
            self._server.close_document(self, uri)
        else:
            # didSave and anything else with document news is passed along.
            self._server.notify(method, params)

    def _forward_request(
        self, method: str, original_id: Any, params: Any
    ) -> None:
        route_id = f"s{self.uid}:{original_id}"
        with self._lock:
            self._orig_to_route[original_id] = route_id

        def on_response(response: dict[str, Any]) -> None:
            self._on_routed_response(original_id, response)

        self._server.route_request(route_id, method, params, on_response)

    def _on_routed_response(
        self, original_id: Any, response: dict[str, Any]
    ) -> None:
        with self._lock:
            self._orig_to_route.pop(original_id, None)
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": original_id}
        if response.get("error") is not None:
            message["error"] = response["error"]
        else:
            message["result"] = response.get("result")
        self._send(message)

    def _forward_cancel(self, params: dict[str, Any]) -> None:
        original_id = params.get("id")
        with self._lock:
            route_id = self._orig_to_route.get(original_id)
        if route_id is not None:
            self._server.notify("$/cancelRequest", {"id": route_id})

    # -- teardown -----------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            docs = list(self._docs)
            self._docs.clear()
            listeners = list(self._listeners)
            self._listeners.clear()

        self._server.remove_sink(self._on_server_message)
        for uri in docs:
            try:
                self._server.close_document(self, uri)
            except Exception:
                logger.exception("Error closing language server document")
        pool.release(self.language, self.workspace, self)
        for listener in listeners:
            try:
                listener(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "$/kaithemSessionClosed",
                            "params": {},
                        }
                    )
                )
            except Exception:
                pass
