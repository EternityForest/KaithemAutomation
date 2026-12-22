# SPDX-License-Identifier: GPL-3.0-or-later
"""Core data types for the direct-constant-file-write checker."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import override


@dataclass(frozen=True)
class Site:
    path: Path
    line: int
    col: int

    @override
    def __str__(self) -> str:
        return f"{self.path}:{self.line}:{self.col}"


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str  # error | warning | info
    message: str
    site: Site
    detail: str = ""

    def render(self, source_lines: dict[Path, list[str]]) -> str:
        lines = [f"{self.site}: {self.code} [{self.severity}] {self.message}"]
        if self.detail:
            lines.append(f"  {self.detail}")
        src = source_lines.get(self.site.path)
        if src is not None and 1 <= self.site.line <= len(src):
            text = src[self.site.line - 1].strip()
            if text:
                lines.append(f"  {text}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "path": str(self.site.path),
            "line": self.site.line,
            "col": self.site.col,
            "detail": self.detail,
        }
