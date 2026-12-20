# SPDX-License-Identifier: GPL-3.0-or-later
"""Core data types: lock identities, events, findings."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import override

# Lock classification values stored on a LockInfo.
KIND_SYNC = "sync"
KIND_ASYNC = "async"
KIND_UNKNOWN = "unknown"


@dataclass(frozen=True)
class LockId:
    """A lock identity: where it lives, not which instance.

    ``key`` is a dotted receiver (``self._lock``, ``obj.lock``,
    ``_global_lock``) or a family key (``locks[]``) for container
    accesses.  Different instances of the same class share a key when
    receiver expressions collide (``self.lock``); that is a deliberate
    may-analysis over-approximation.
    """

    key: str
    kind: str = KIND_UNKNOWN  # sync | async | unknown
    reentrant: bool = False

    def family(self) -> LockId:
        return LockId(self.key, self.kind, self.reentrant)


@dataclass(frozen=True)
class Site:
    path: Path
    line: int
    col: int

    @override
    def __str__(self) -> str:
        return f"{self.path}:{self.line}:{self.col}"


@dataclass(frozen=True)
class Event:
    """One observable operation inside a function body."""

    kind: str  # acquire | release | call | await | bridge | join | wait | yield
    site: Site
    lock: LockId | None = None
    callee_names: tuple[str, ...] = ()
    callee_label: str = ""
    has_timeout: bool = False
    target_hint: str = ""  # receiver text for join/result/wait


@dataclass(frozen=True)
class CallEdge:
    """A call from one function to a resolved callee (by simple name)."""

    caller: str
    callee: str
    site: Site


@dataclass
class FunctionInfo:
    qname: str
    name: str
    path: Path
    line: int
    col: int
    is_async: bool
    events: list[Event] = field(default_factory=list)
    entry_locks: tuple[LockId, ...] = ()
    has_yield: bool = False
    is_context_manager: bool = False
    # exit lockset added minus entry lockset, per exit kind, for leaks
    exit_deltas: list[tuple[str, Site, frozenset[str]]] = field(
        default_factory=list
    )

    @property
    def site(self) -> Site:
        return Site(self.path, self.line, self.col)


@dataclass(frozen=True)
class LockOrderWitness:
    site: Site
    chain: tuple[str, ...]  # function qnames from entry to acquire site


@dataclass
class Finding:
    code: str
    severity: str  # error | warning
    message: str
    site: Site
    detail: str = ""
    chain: tuple[str, ...] = ()

    def render(self, source_lines: dict[Path, list[str]]) -> str:
        lines = [f"{self.site}: {self.code} [{self.severity}] {self.message}"]
        if self.detail:
            lines.append(f"  {self.detail}")
        if self.chain:
            lines.append("  call chain:")
            for label in self.chain:
                lines.append(f"    -> {label}")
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
            "chain": list(self.chain),
        }
