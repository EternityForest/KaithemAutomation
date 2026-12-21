# SPDX-License-Identifier: GPL-3.0-or-later
"""Core data types: lock identities, events, findings."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import override

# Lock classification values stored on a LockInfo.
KIND_SYNC = "sync"
KIND_ASYNC = "async"
# Semaphores are counting permits, not ownership locks: acquire/release
# may happen on different threads, and holding a permit is not mutex
# ownership.  Exempt from LOCK_LEAK / LOCK_REACQUIRE / lock-order edges.
KIND_SEMAPHORE = "semaphore"
KIND_UNKNOWN = "unknown"


@dataclass(frozen=True)
class LockId:
    """A lock identity: where it lives, not which instance.

    ``key`` is a dotted receiver (``self._lock``, ``obj.lock``,
    ``_global_lock``), class-scoped as ``<path>:<Class>::self._lock``
    for ``self.*`` attributes, or a family key (``locks[]``) for
    container accesses.  Different instances of the same class share
    a key when receiver expressions collide (``self.lock``); that is
    a deliberate may-analysis over-approximation.
    """

    key: str
    kind: str = KIND_UNKNOWN  # sync | async | semaphore | unknown
    reentrant: bool = False

    def family(self) -> LockId:
        return LockId(self.key, self.kind, self.reentrant)

    @property
    def display(self) -> str:
        """Human-readable name: scoped keys show as ``Class.attr``."""
        if "::" in self.key:
            head, _, tail = self.key.partition("::")
            # head is ``<path>`` or ``<path>:<Class>``
            if ":" in head:
                _, _, klass = head.rpartition(":")
                return f"{klass}.{tail}" if klass else tail
            return tail
        return self.key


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

    # acquire|release|call|await|bridge|join|wait|yield|fact
    kind: str
    site: Site
    lock: LockId | None = None
    callee_names: tuple[str, ...] = ()
    callee_label: str = ""
    has_timeout: bool = False
    target_hint: str = ""  # receiver text for join/result/wait
    # Fact (guard) modelling: ``fact`` events set/clear a fact token;
    # ``call`` events carry the live fact snapshot at the call site,
    # the facts required to be absent for the call to execute, and
    # the Event facts the callee guarantees afterwards (ensures).
    fact: str = ""
    fact_value: bool = False
    # True when the call is the direct operand of an ``await``
    # (``await send(...)``): the callee is async/awaitable by
    # construction, so async-caller checks must not resolve its
    # bare name to a sync function elsewhere in the tree.
    awaited: bool = False
    live_facts: frozenset[str] = frozenset()
    requires_absent: frozenset[str] = frozenset()
    ensures_facts: frozenset[str] = frozenset()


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
    # Facts that make this function return immediately at entry
    # (``if <fact>: return`` before any lock acquire): a caller that
    # knows one of these facts held must not propagate locksets in.
    # Alternatives: blocked when any one alternative set is fully
    # known (``A or B`` gives ``{A}``, ``{B}``; ``A and B`` gives
    # ``{A, B}``).
    entry_guards: frozenset[str] = frozenset()
    entry_guard_alternatives: tuple[frozenset[str], ...] = ()
    # Event facts guaranteed set after every normal return.
    ensures_facts: frozenset[str] = frozenset()
    # Transitive hold-time classification of locks acquired from an
    # empty entry lockset (filled by the analyser): ``unsafe`` when
    # awaiting/bridging/async-calling under a locally held lock,
    # ``slow`` when a slow op / nested lock / unsafe callee occurs
    # under a locally held lock, ``fast`` otherwise (microseconds).
    lock_hold_class: dict[str, str] = field(default_factory=dict)
    # Body-level hazard markers (transitive, filled by the analyser):
    # does slow/blocking work anywhere; does async-hazard work
    # (await / bridge / call to async function) anywhere.
    # ``has_slow_op`` counts only non-import slow ops (subprocess,
    # sync network, sleep, template renders, ...): an ``import``
    # statement is a direct slow op in the body that performs it
    # (``ASYNC_SLOW_OP``), but a callee whose only slow work is lazy
    # imports must not taint every async caller transitively.
    has_slow_op: bool = False
    has_async_hazard: bool = False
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
    # True when witnessed on a live-root walk (feasible entry);
    # False for summary-seed walks (may be infeasible entries).
    live: bool = False


@dataclass
class Finding:
    code: str
    severity: str  # error | warning | info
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
