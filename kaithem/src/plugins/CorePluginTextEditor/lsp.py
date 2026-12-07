# SPDX-License-Identifier: GPL-3.0-or-later
"""Deprecated shim: the language server implementation moved.

The reusable, pooled language server now lives in
``kaithem.src.plugins.CorePluginLanguageServers``.  This module only
re-exports the names the text editor used to keep around so any stray
import keeps working; it contains no protocol code of its own.
"""

from __future__ import annotations

import threading
from typing import Any

from kaithem.src.plugins.CorePluginLanguageServers import pool
from kaithem.src.plugins.CorePluginLanguageServers.lsp import (
    LANGUAGE_BY_EXTENSION,
    LANGUAGE_IMAGES,
    MARKER_FILES,
    MAX_TEXT_BYTES,
    LanguageServer,
    LspError,
    detect_workspace,
    language_for_path,
)

__all__ = [
    "LANGUAGE_BY_EXTENSION",
    "LANGUAGE_IMAGES",
    "MARKER_FILES",
    "MAX_TEXT_BYTES",
    "LanguageServer",
    "LspError",
    "detect_workspace",
    "language_for_path",
    "start_language_server",
    "stop_language_server",
    "shutdown_all",
    "shutdown_all_containers",
]

_owners: dict[int, tuple[str, str, Any]] = {}
_owners_lock = threading.Lock()


def start_language_server(language: str, workspace_root: str) -> LanguageServer:
    """Lease a pooled server on behalf of a throwaway owner."""
    owner = object()
    server = pool.acquire(language, workspace_root, owner)
    with _owners_lock:
        _owners[id(server)] = (language, workspace_root, owner)
    return server


def stop_language_server(server: LanguageServer) -> None:
    with _owners_lock:
        item = _owners.pop(id(server), None)
    if item is not None:
        pool.release(*item)


def shutdown_all() -> None:
    pool.shutdown_all()


#: Older name for ``shutdown_all``.
shutdown_all_containers = shutdown_all
