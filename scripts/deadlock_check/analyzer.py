# SPDX-License-Identifier: GPL-3.0-or-later
"""State-graph analysis and finding generation.

Algorithm
---------
1. Build the call graph (simple-name resolution, may-analysis).
2. Worklist fixpoint over states ``(Function, LockSet)``: entry states
   are seeded with each function's decorator locks (empty for others);
   a call propagates the caller's current lockset into the callee.
   Per-function entry locksets are widened to their union when the
   state budget is exceeded.
3. While walking states, record lock-order edges ``held -> acquired``
   with a witness chain, plus checks that only need one state:
   awaiting under a sync lock, blocking under any lock, and
   re-acquiring a non-reentrant lock already held.
4. Lock-order cycles are SCCs (rustworkx) in the lock-order graph.
5. Role-based checks use per-function summaries (locks acquired with
   an empty entry lockset) and thread-target reachability.

Suppression: ``# pragma: deadlock-ok`` on or near a finding's line.
"""

from __future__ import annotations

import re
from collections import deque
from pathlib import Path

from . import graphs, model
from .config import Config
from .index import Collected
from .model import (
    Event,
    FunctionInfo,
    LockId,
    LockOrderWitness,
    Site,
)
from .project import simple_name_index

PRAGMA = "deadlock-ok"

# Calls resolving to more than this many same-named functions are
# dropped from lockset propagation (names like __init__/get/close
# carry no identity information at that fan-out).
_MAX_RESOLVE_FANOUT = 12


def _union(sets: set[frozenset[str]]) -> frozenset[str]:
    result: frozenset[str] = frozenset()
    for item in sets:
        result = result | item
    return result


_SEVERITY_ERROR = "error"
_SEVERITY_WARNING = "warning"

_PRAGMA_RE = re.compile(re.escape(PRAGMA))


class Analyzer:
    def __init__(self, config: Config | None = None):
        self.config = config if config is not None else Config()
        self._by_name: dict[str, list[FunctionInfo]] = {}
        self._findings: list[model.Finding] = []

    # -- helpers ---------------------------------------------------------

    def _emit(
        self,
        code: str,
        severity: str,
        message: str,
        site: Site,
        detail: str = "",
        chain: tuple[str, ...] = (),
    ) -> None:
        self._findings.append(
            model.Finding(code, severity, message, site, detail, chain)
        )

    def _resolve(self, names: tuple[str, ...]) -> list[FunctionInfo]:
        resolved: dict[str, FunctionInfo] = {}
        for name in names:
            for info in self._by_name.get(name, ()):
                resolved[info.qname] = info
        results = [resolved[key] for key in sorted(resolved)]
        # Cap explosion from ubiquitous names (__init__, get, close):
        # beyond this fan-out the name carries no information.
        return results if len(results) <= _MAX_RESOLVE_FANOUT else []

    def _direct_resolve(self, names: tuple[str, ...]) -> list[FunctionInfo]:
        """Uncapped resolution for the checks that need every callee."""
        resolved: dict[str, FunctionInfo] = {}
        for name in names:
            for info in self._by_name.get(name, ()):
                resolved[info.qname] = info
        return [resolved[key] for key in sorted(resolved)]

    # -- main entry ---------------------------------------------------------

    def analyze(
        self, collected: Collected, sources: dict[Path, str]
    ) -> list[model.Finding]:
        self._by_name = simple_name_index(collected)
        functions = collected.functions
        self._findings = []

        self._check_leaks(collected, functions)
        entry_sets, order_edges, thread_edges, direct_sync_calls = (
            self._run_state_graph(collected)
        )
        self._check_lock_order(collected, order_edges)
        self._check_async_sync_calls(collected, direct_sync_calls)
        self._check_blocking(collected, entry_sets, thread_edges)
        self._check_async_lock_reentry(collected, entry_sets, order_edges)

        findings = [
            finding
            for finding in self._findings
            if not _has_pragma(
                sources.get(finding.site.path, ""), finding.site.line
            )
        ]
        findings.sort(
            key=lambda f: (str(f.site.path), f.site.line, f.site.col, f.code)
        )
        # De-duplicate identical findings (same code/site/message).
        seen: set[tuple[str, str, int, int, str]] = set()
        unique: list[model.Finding] = []
        for finding in findings:
            key = (
                finding.code,
                str(finding.site.path),
                finding.site.line,
                finding.site.col,
                finding.message,
            )
            if key not in seen:
                seen.add(key)
                unique.append(finding)
        return unique

    # -- leak check ----------------------------------------------------------

    def _check_leaks(
        self, collected: Collected, functions: dict[str, FunctionInfo]
    ) -> None:
        locks = collected.locks
        for info in functions.values():
            deltas = getattr(info, "exit_deltas", [])
            for kind, site, leaked in deltas:
                if not leaked:
                    continue
                for key in sorted(leaked):
                    known = locks.get(key)
                    # Semaphores are permits, not owned locks: exiting
                    # with a permit held has no leaked-lock semantics.
                    if (
                        known is not None
                        and known.kind == model.KIND_SEMAPHORE
                    ):
                        continue
                    self._emit(
                        "LOCK_LEAK",
                        _SEVERITY_ERROR,
                        f"{info.name}() exits via {kind} still holding "
                        f"{key} (acquired manually, not released)",
                        site,
                        detail=(
                            "Use 'with' or release in a finally block; "
                            "the lock is leaked on this path."
                        ),
                    )

    # -- state graph ----------------------------------------------------------

    def _run_state_graph(
        self, collected: Collected
    ) -> tuple[
        dict[str, set[frozenset[str]]],
        dict[tuple[str, str], LockOrderWitness],
        list[tuple[str, str]],
        list[tuple[FunctionInfo, FunctionInfo, Event]],
    ]:
        functions = collected.functions
        locks = collected.locks
        config = self.config

        entry_sets: dict[str, set[frozenset[str]]] = {
            qname: set() for qname in functions
        }
        widened: set[str] = set()
        order_edges: dict[tuple[str, str], LockOrderWitness] = {}
        # (src_function, dst_function) thread-start edges
        thread_edges: list[tuple[str, str]] = []
        direct_sync_calls: list[tuple[FunctionInfo, FunctionInfo, Event]] = []

        def seed(info: FunctionInfo, lockset: frozenset[str]) -> bool:
            current = entry_sets[info.qname]
            if lockset in current:
                return False
            # A non-empty lockset already covered by the union of
            # known entry locksets adds no new may-information.
            # The empty lockset is always kept: walking with no locks
            # held is what summaries (locks acquired from scratch)
            # are computed from.
            if current and lockset and lockset <= _union(current):
                return False
            if len(current) >= config.max_states_per_function:
                merged = _union(current) | lockset
                if current == {merged}:
                    return False
                widened.add(info.qname)
                entry_sets[info.qname] = {merged}
                return True
            current.add(lockset)
            return True

        # Queue of (function, entry lockset, chain-from-seed)
        queue: deque[tuple[FunctionInfo, frozenset[str], tuple[str, ...]]] = (
            deque()
        )
        for info in functions.values():
            base = frozenset(lock.key for lock in info.entry_locks)
            if seed(info, base):
                queue.append((info, base, (info.qname,)))

        processed: set[tuple[str, frozenset[str]]] = set()

        while queue:
            info, entry_lockset, chain = queue.popleft()
            state_key = (info.qname, entry_lockset)
            if state_key in processed:
                continue
            if entry_lockset not in entry_sets[info.qname] and (
                any(
                    not entry_lockset <= existing
                    for existing in entry_sets[info.qname]
                )
            ):
                # Superseded by a wider union (or not yet seeded):
                # reprocess once with each live entry set.
                if info.qname in widened:
                    for candidate in entry_sets[info.qname]:
                        if (info.qname, candidate) not in processed:
                            queue.append((info, candidate, chain))
                    continue
            processed.add(state_key)
            self._walk_function_state(
                info=info,
                entry_lockset=entry_lockset,
                chain=chain,
                collected=collected,
                locks=locks,
                seed=seed,
                queue=queue,
                order_edges=order_edges,
                thread_edges=thread_edges,
                direct_sync_calls=direct_sync_calls,
            )

        return entry_sets, order_edges, thread_edges, direct_sync_calls

    def _walk_function_state(
        self,
        *,
        info: FunctionInfo,
        entry_lockset: frozenset[str],
        chain: tuple[str, ...],
        collected: Collected,
        locks: dict[str, LockId],
        seed,
        queue,
        order_edges: dict[tuple[str, str], LockOrderWitness],
        thread_edges: list[tuple[str, str]],
        direct_sync_calls: list[tuple[FunctionInfo, FunctionInfo, Event]],
    ) -> None:
        held: set[str] = set(entry_lockset)
        # Locks acquired inside this function (as opposed to inherited
        # from a caller).  Local-hazard checks (await/blocking under
        # lock) only report locally-held locks: inherited locksets
        # arriving through same-name call resolution are too noisy
        # to attribute.  Lock-order edges and re-acquire checks use
        # the full held set, since those are exactly the cross-
        # function cases (helper/mutual-recursion deadlocks).
        local_held: set[str] = set()
        for event in info.events:
            if event.kind == "acquire" and event.lock is not None:
                held_key = event.lock.key
                acquired_known = locks.get(held_key, event.lock)
                # Semaphore permits have no owner and no lock order:
                # they neither form order edges nor self-deadlock.
                is_semaphore = (
                    acquired_known.kind == model.KIND_SEMAPHORE
                )
                if not is_semaphore:
                    for held_lock in sorted(held):
                        if held_lock == held_key:
                            continue
                        held_known = locks.get(
                            held_lock, model.LockId(held_lock)
                        )
                        if held_known.kind == model.KIND_SEMAPHORE:
                            continue
                        edge = (held_lock, held_key)
                        if edge not in order_edges:
                            order_edges[edge] = LockOrderWitness(
                                site=event.site, chain=chain
                            )
                # Re-acquire of a non-reentrant lock already held.
                if held_key in held and not is_semaphore:
                    known = acquired_known
                    if not known.reentrant:
                        self._emit_reacquire(info, event, known, chain)
                held.add(held_key)
                local_held.add(held_key)
            elif event.kind == "release" and event.lock is not None:
                held.discard(event.lock.key)
                local_held.discard(event.lock.key)
            elif event.kind == "await":
                # Only positively-known synchronous locks count, and
                # only in async functions (a sync function cannot
                # await at all).
                sync_held = [
                    key
                    for key in sorted(local_held)
                    if locks.get(key, model.LockId(key)).kind == model.KIND_SYNC
                ]
                if sync_held and info.is_async:
                    self._emit(
                        "ASYNC_HOLDS_SYNC_LOCK",
                        _SEVERITY_ERROR,
                        f"await in async {info.name}() while holding "
                        f"synchronous lock(s): {', '.join(sync_held)}",
                        event.site,
                        detail=(
                            "The event loop cannot make progress on "
                            "other tasks while a synchronous lock "
                            "blocks a thread; release the lock before "
                            "awaiting, or use an asyncio.Lock."
                        ),
                        chain=chain,
                    )
            elif event.kind == "call":
                callees = self._resolve(event.callee_names)
                for callee in callees:
                    if info.is_async and not callee.is_async:
                        direct_sync_calls.append((info, callee, event))
                    if seed(callee, frozenset(held)):
                        queue.append(
                            (callee, frozenset(held), (*chain, callee.qname))
                        )
            elif event.kind == "thread_start":
                callees = self._resolve(event.callee_names)
                for callee in callees:
                    thread_edges.append((info.qname, callee.qname))
                    if seed(callee, frozenset()):
                        queue.append(
                            (callee, frozenset(), (info.qname, callee.qname))
                        )
            elif event.kind in {"bridge", "join", "wait"}:
                if local_held:
                    self._emit_blocking(event, info, local_held, chain)

    def _emit_reacquire(
        self,
        info: FunctionInfo,
        event: Event,
        known: LockId,
        chain: tuple[str, ...],
    ) -> None:
        kind_note = (
            "asyncio.Lock is never reentrant"
            if known.kind == model.KIND_ASYNC
            else "non-reentrant lock"
        )
        self._emit(
            "LOCK_REACQUIRE",
            _SEVERITY_ERROR,
            f"{known.display} re-acquired in {info.name}() while already "
            f"held by this task/thread ({kind_note})",
            event.site,
            detail=(
                "This deadlocks immediately: the holder waits for "
                "itself. Release before re-acquiring, or use an RLock."
            ),
            chain=chain,
        )

    def _emit_blocking(
        self,
        event: Event,
        info: FunctionInfo,
        held: set[str],
        chain: tuple[str, ...],
    ) -> None:
        if event.kind == "bridge":
            code = "BRIDGE_UNDER_LOCK"
            what = f"synchronous bridge {event.callee_label or 'result()'}"
            if event.has_timeout:
                severity = _SEVERITY_WARNING
                timeout_note = " (has a timeout; bounded wait)"
            else:
                severity = _SEVERITY_ERROR
                timeout_note = ""
            message = (
                f"{what} called in {info.name}() while holding "
                f"lock(s): {', '.join(sorted(held))}{timeout_note}"
            )
            detail = (
                "Blocking the current thread/task here prevents the "
                "work it waits for (often scheduled back onto the same "
                "event loop) from ever running."
            )
        elif event.kind == "join":
            code = "JOIN_UNDER_LOCK"
            what = "Thread.join()"
            severity = (
                _SEVERITY_WARNING if event.has_timeout else _SEVERITY_ERROR
            )
            message = (
                f"{what} in {info.name}() while holding lock(s): "
                f"{', '.join(sorted(held))}"
                + (
                    " (has a timeout; bounded wait)"
                    if event.has_timeout
                    else ""
                )
            )
            detail = (
                "If the joined thread needs any of these locks to "
                "finish, join() waits forever."
            )
        else:  # wait
            code = "WAIT_UNDER_LOCK"
            what = f"{event.callee_label or 'wait()'}"
            severity = (
                _SEVERITY_WARNING if event.has_timeout else _SEVERITY_ERROR
            )
            message = (
                f"{what} in {info.name}() while holding lock(s): "
                f"{', '.join(sorted(held))}"
                + (
                    " (has a timeout; bounded wait)"
                    if event.has_timeout
                    else ""
                )
            )
            detail = (
                "If the producer needs one of these locks to signal "
                "or enqueue, both sides hang. Release the lock first, "
                "or pass a timeout."
            )
        severity = severity
        self._emit(code, severity, message, event.site, detail, chain)

    # -- lock-order cycles --

    def _check_lock_order(
        self,
        collected: Collected,
        order_edges: dict[tuple[str, str], LockOrderWitness],
    ) -> None:
        if not order_edges:
            return
        nodes = sorted(
            {edge[0] for edge in order_edges}
            | {edge[1] for edge in order_edges}
        )
        edge_list = sorted(order_edges)
        components = graphs.strongly_connected_components(nodes, edge_list)

        # Roots for reachability: functions never called, plus
        # entry-point decorated functions.
        called: set[str] = set()
        for info in collected.functions.values():
            for event in info.events:
                if event.kind == "call":
                    for callee in self._direct_resolve(event.callee_names):
                        called.add(callee.qname)
        roots = [
            info.qname
            for info in collected.functions.values()
            if info.qname not in called or info.entry_locks
        ]
        call_edges: list[tuple[str, str]] = []
        for info in collected.functions.values():
            for event in info.events:
                if event.kind == "call":
                    for callee in self._direct_resolve(event.callee_names):
                        call_edges.append((info.qname, callee.qname))
        reachable = graphs.reachable_from(roots, call_edges)

        for component in components:
            members = set(component)
            is_cycle = len(component) > 1 or any(
                src == dst
                for src, dst in edge_list
                if src in members and dst in members
            )
            if not is_cycle:
                continue
            start = component[0]
            cycle = graphs.find_cycle_path(nodes, edge_list, start)
            if not cycle:
                cycle = [*component, component[0]]
            site = self._cycle_site(order_edges, cycle)
            reached = any(
                witness.chain and witness.chain[-1] in reachable
                for (src, dst), witness in order_edges.items()
                if src in members and dst in members
            )
            reach_note = (
                "Lock cycle is reachable from an entry point."
                if reached
                else "Lock cycle found, but no reaching entry point "
                "was identified (functions in the cycle may be "
                "dead code, or entered only via callbacks/"
                "registration the analyser cannot see)."
            )
            cycle_display = [_lock_display(name) for name in cycle]
            lines = [
                f"lock-order cycle: {' -> '.join(cycle_display)}",
                reach_note,
            ]
            seen_pairs: set[tuple[str, str]] = set()
            for src, dst in zip(cycle, cycle[1:]):
                if (src, dst) in seen_pairs:
                    continue
                seen_pairs.add((src, dst))
                witness = order_edges.get((src, dst))
                if witness is not None:
                    lines.append(
                        f"  {_lock_display(src)} -> {_lock_display(dst)}: "
                        f"acquired at {witness.site} "
                        f"(via {' -> '.join(_short(n) for n in witness.chain)})"
                    )
            self._emit(
                "LOCK_ORDER_CYCLE",
                _SEVERITY_ERROR,
                f"inconsistent lock order: {' -> '.join(cycle_display)}",
                site,
                detail="\n".join(lines),
            )

    def _cycle_site(
        self,
        order_edges: dict[tuple[str, str], LockOrderWitness],
        cycle: list[str],
    ) -> Site:
        for src, dst in zip(cycle, cycle[1:]):
            witness = order_edges.get((src, dst))
            if witness is not None:
                return witness.site
        first = next(iter(order_edges.values()))
        return first.site

    # -- async -> sync -------------------------------------------------------

    def _check_async_sync_calls(
        self,
        collected: Collected,
        direct_sync_calls: list[tuple[FunctionInfo, FunctionInfo, Event]],
    ) -> None:
        seen: set[tuple[str, str, int]] = set()
        for caller, callee, event in direct_sync_calls:
            key = (caller.qname, callee.qname, event.site.line)
            if key in seen:
                continue
            seen.add(key)
            # Skip resolutions that carry no identity information: a
            # bare name matching many functions produces one warning
            # per candidate and drowns real findings.  _resolve
            # returns [] above the cap, so re-resolving here and
            # comparing against the uncapped resolution detects it.
            if not self._resolve(event.callee_names) and self._direct_resolve(
                event.callee_names
            ):
                continue
            acquired = _locks_acquired_with_empty_entry(callee, collected)
            sync_locks = [
                lock_key
                for lock_key in sorted(acquired)
                if collected.locks.get(lock_key, model.LockId(lock_key)).kind
                == model.KIND_SYNC
            ]
            if not sync_locks:
                continue
            self._emit(
                "ASYNC_CALLS_SYNC_LOCK",
                _SEVERITY_WARNING,
                f"async {caller.name}() calls sync {callee.name}() "
                f"which acquires synchronous lock(s): "
                f"{', '.join(sync_locks)}",
                event.site,
                detail=(
                    "A blocking acquire on the event-loop thread stalls "
                    "every other task. Consider asyncio.to_thread() or "
                    "loop.run_in_executor() if contention is possible."
                ),
                chain=(caller.qname, callee.qname),
            )

    # -- join escalation -------------------------------------------------------

    def _check_blocking(
        self,
        collected: Collected,
        entry_sets: dict[str, set[frozenset[str]]],
        thread_edges: list[tuple[str, str]],
    ) -> None:
        """Escalate JOIN_UNDER_LOCK for provable target lock needs."""
        target_locks: dict[str, set[str]] = {}
        functions = collected.functions
        for info in functions.values():
            locks = _locks_acquired_with_empty_entry(info, collected)
            target_locks[info.qname] = set(locks)
        # Thread targets reachable from a .start() call site.
        starts: dict[str, set[str]] = {}
        for src, dst in thread_edges:
            starts.setdefault(src, set()).add(dst)

        for finding in list(self._findings):
            if finding.code != "JOIN_UNDER_LOCK":
                continue
            # Parse held locks back out of the message is fragile;
            # instead recompute from the site's enclosing function.
            owner = _function_at(functions, finding.site)
            if owner is None:
                continue
            needed = starts.get(owner.qname, set())
            shared: set[str] = set()
            held = _held_at_site(owner, finding.site)
            for target_qname in needed:
                shared |= held & target_locks.get(target_qname, set())
            if shared:
                finding.detail += (
                    f" The joined thread acquires "
                    f"{', '.join(sorted(shared))} before exiting, so "
                    f"this join deadlocks."
                )
                finding.severity = _SEVERITY_ERROR
                finding.message += (
                    f" (joined thread needs {', '.join(sorted(shared))})"
                )

    # -- async lock reentry --

    def _check_async_lock_reentry(
        self,
        collected: Collected,
        entry_sets: dict[str, set[frozenset[str]]],
        order_edges: dict[tuple[str, str], LockOrderWitness],
    ) -> None:
        """Async lock re-acquired through a helper/mutual recursion.

        The state graph already propagates held locksets through
        calls, so a helper acquiring an async lock while the caller
        holds it produces a LOCK_REACQUIRE finding at the helper's
        acquire site.  Its chain names the caller.  Nothing extra to
        emit here beyond de-duplication upstream.
        """
        return


def _short(qname: str) -> str:
    return qname.split(":", 1)[-1]


def _lock_display(key: str) -> str:
    return model.LockId(key).display


def _has_pragma(source: str, line: int) -> bool:
    if not source:
        return False
    lines = source.splitlines()
    for idx in range(max(0, line - 3), min(len(lines), line + 1)):
        if _PRAGMA_RE.search(lines[idx]):
            return True
    return False


def _locks_acquired_with_empty_entry(
    info: FunctionInfo, collected: Collected
) -> set[str]:
    """Locks ``info`` acquires starting from an empty lockset (summary)."""
    held: set[str] = set()
    acquired: set[str] = set()
    for event in info.events:
        if event.kind == "acquire" and event.lock is not None:
            if not held:
                acquired.add(event.lock.key)
            held.add(event.lock.key)
        elif event.kind == "release" and event.lock is not None:
            held.discard(event.lock.key)
        elif event.kind == "call":
            # Calls may acquire locks transitively but the summary is
            # intentionally direct-only; the state graph covers the
            # transitive LOCK_REACQUIRE cases.
            continue
    return acquired


def _function_at(
    functions: dict[str, FunctionInfo], site: Site
) -> FunctionInfo | None:
    for info in functions.values():
        if info.path != site.path:
            continue
        if info.line <= site.line:
            # Cheap containment: next function in same file bounds it.
            pass
    candidates = [
        info
        for info in functions.values()
        if info.path == site.path and info.line <= site.line
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: candidate.line)


def _held_at_site(info: FunctionInfo, site: Site) -> set[str]:
    """Replay events to ``site`` from an empty lockset (best effort)."""
    held: set[str] = set()
    for event in info.events:
        if event.site == site:
            return held
        if event.kind == "acquire" and event.lock is not None:
            held.add(event.lock.key)
        elif event.kind == "release" and event.lock is not None:
            held.discard(event.lock.key)
    return held
