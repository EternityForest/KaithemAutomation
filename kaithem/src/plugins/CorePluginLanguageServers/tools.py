# SPDX-License-Identifier: GPL-3.0-or-later
"""Pydantic-AI tools backed by the language server pool.

These are registered into ``CorePluginPydanticConversation``'s tool
registry so a conversation can enable them by name.  They are opt-in: they
are not in that plugin's default tool set, because starting a language
server container is comparatively expensive.

Both tools operate on the conversation's workspace folder and return plain
text, which is what an agent can most easily read.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import structlog
from pydantic_ai import Tool
from pydantic_ai.exceptions import ModelRetry

from . import pool

logger = structlog.get_logger(__name__)

_DIAGNOSTIC_SEVERITY = {
    1: "error",
    2: "warning",
    3: "info",
    4: "hint",
}


def _workspace(context: Any) -> str:
    workspace = getattr(context, "workspace", "")
    if not workspace:
        raise ModelRetry(
            "This conversation has no workspace folder, so the language "
            "server tools are unavailable."
        )
    return workspace


def _relative(workspace: str, file: str) -> tuple[str, str]:
    root = os.path.realpath(workspace)
    fn = os.path.realpath(os.path.join(root, file))
    if fn != root and not fn.startswith(root + os.sep):
        raise ModelRetry("Path is outside the conversation workspace.")
    if not os.path.isfile(fn):
        raise ModelRetry(f"No such file: {file}")
    return fn, os.path.relpath(fn, root).replace(os.sep, "/")


def _location_line(location: dict[str, Any]) -> str:
    uri = location.get("uri") or location.get("targetUri") or ""
    span = (
        location.get("targetSelectionRange")
        or location.get("range")
        or location.get("targetRange")
        or {}
    )
    start = span.get("start") or {}
    line = int(start.get("line", 0)) + 1
    character = int(start.get("character", 0)) + 1
    return f"{pool.rel_for_uri(uri)}:{line}:{character}"


def _format_locations(result: Any) -> str:
    if not result:
        return "No definition found."
    locations = result if isinstance(result, list) else [result]
    lines = [
        _location_line(location)
        for location in locations
        if isinstance(location, dict)
    ]
    return "\n".join(lines) if lines else "No definition found."


def _format_diagnostics(diagnostics: dict[str, list[dict[str, Any]]]) -> str:
    lines: list[str] = []
    for path, items in diagnostics.items():
        for item in items:
            if not isinstance(item, dict):
                continue
            span = item.get("range") or {}
            start = span.get("start") or {}
            line = int(start.get("line", 0)) + 1
            character = int(start.get("character", 0)) + 1
            severity = _DIAGNOSTIC_SEVERITY.get(
                item.get("severity") or 1, "error"
            )
            message = str(item.get("message") or "").strip()
            message = message.splitlines()[0] if message else ""
            source = item.get("source")
            suffix = f" ({source})" if source else ""
            lines.append(
                f"{path}:{line}:{character}: {severity}: {message}{suffix}"
            )
    return "\n".join(lines) if lines else "No diagnostics."


def _build_lsp_definition(context: Any) -> Tool:
    async def find_definition(file: str, line: int, column: int = 1) -> str:
        """Find where the symbol at a position is defined.

        Args:
            file: Path to a file, relative to the workspace folder.
            line: 1-based line number.
            column: 1-based column number.
        """
        workspace = _workspace(context)
        try:
            result = await asyncio.to_thread(
                pool.definition,
                workspace,
                file,
                line - 1,
                column - 1,
            )
        except ValueError as e:
            raise ModelRetry(str(e)) from e
        return _format_locations(result)

    return Tool(
        find_definition,
        name="lsp_definition",
        description=(
            "Find the definition of a symbol using the language server. "
            "Give a workspace-relative file and 1-based line and column."
        ),
    )


def _build_lsp_diagnostics(context: Any) -> Tool:
    async def get_diagnostics(file: str = "", language: str = "") -> str:
        """List diagnostics reported by the language server.

        Args:
            file: A workspace-relative file to check.  Leave empty to ask
                for whole-project diagnostics.
            language: The language server to use for project diagnostics
                (for example ``python`` or ``typescript``).  Detected from
                the project when omitted.
        """
        workspace = _workspace(context)
        try:
            if file:
                _, rel = _relative(workspace, file)
                items = await asyncio.to_thread(
                    pool.diagnostics, workspace, rel
                )
                return _format_diagnostics({rel: items})

            selected = language or await asyncio.to_thread(
                pool.detect_project_language, workspace
            )
            if not selected:
                raise ModelRetry(
                    "Could not determine which language server to use. "
                    "Pass a language explicitly."
                )
            found = await asyncio.to_thread(
                pool.project_diagnostics, workspace, selected
            )
            return _format_diagnostics(found)
        except ValueError as e:
            raise ModelRetry(str(e)) from e

    return Tool(
        get_diagnostics,
        name="lsp_diagnostics",
        description=(
            "List errors and warnings from the language server for one "
            "file or for the whole project."
        ),
    )


def register_lsp_tools() -> None:
    """Add the language server tools to the conversation tool registry."""
    try:
        from kaithem.src.plugins.CorePluginPydanticConversation import (
            tools as conversation_tools,
        )
    except Exception:
        logger.exception("Could not register language server tools")
        return

    conversation_tools.register_tool(
        conversation_tools.ToolSpec(
            name="lsp_definition",
            label="LSP: go to definition",
            description=(
                "Find where a symbol is defined using the language server."
            ),
            factory=_build_lsp_definition,
        )
    )
    conversation_tools.register_tool(
        conversation_tools.ToolSpec(
            name="lsp_diagnostics",
            label="LSP: diagnostics",
            description=(
                "List language server errors and warnings for a file or "
                "the whole project."
            ),
            factory=_build_lsp_diagnostics,
        )
    )
