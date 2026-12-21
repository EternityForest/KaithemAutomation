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

# Public callable builtins: a bare call to one of these names binds
# to the builtin unless the caller's file defines it at module level.
_BUILTIN_NAMES: frozenset[str] = frozenset(
    {
        "abs",
        "aiter",
        "all",
        "anext",
        "any",
        "ascii",
        "bin",
        "bool",
        "breakpoint",
        "bytearray",
        "bytes",
        "callable",
        "chr",
        "classmethod",
        "compile",
        "complex",
        "delattr",
        "dict",
        "dir",
        "divmod",
        "enumerate",
        "eval",
        "exec",
        "float",
        "format",
        "frozenset",
        "getattr",
        "globals",
        "hasattr",
        "hash",
        "help",
        "hex",
        "id",
        "input",
        "int",
        "isinstance",
        "issubclass",
        "iter",
        "len",
        "list",
        "locals",
        "max",
        "memoryview",
        "min",
        "next",
        "object",
        "oct",
        "open",
        "ord",
        "pow",
        "print",
        "property",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "setattr",
        "slice",
        "sorted",
        "staticmethod",
        "str",
        "sum",
        "super",
        "tuple",
        "type",
        "vars",
        "zip",
    }
)


def _union(sets: set[frozenset[str]]) -> frozenset[str]:
    result: frozenset[str] = frozenset()
    for item in sets:
        result = result | item
    return result


_SEVERITY_ERROR = "error"
_SEVERITY_WARNING = "warning"
_SEVERITY_INFO = "info"

# Output ordering: errors first, then warnings, then info.
_SEVERITY_RANK = {
    _SEVERITY_ERROR: 0,
    _SEVERITY_WARNING: 1,
    _SEVERITY_INFO: 2,
}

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

    def _resolve(
        self,
        names: tuple[str, ...],
        caller: FunctionInfo | None = None,
    ) -> list[FunctionInfo]:
        resolved: dict[str, FunctionInfo] = {}
        for name in names:
            for info in self._by_name.get(name, ()):
                resolved[info.qname] = info
        results = [resolved[key] for key in sorted(resolved)]
        # Cap explosion from ubiquitous names (__init__, get, close):
        # beyond this fan-out the name carries no information.
        return results if len(results) <= _MAX_RESOLVE_FANOUT else []

    def _resolve_for(
        self,
        names: tuple[str, ...],
        caller: FunctionInfo,
    ) -> list[FunctionInfo]:
        """Resolve a call site, preferring the caller's own file.

        A bare call (``_run(job)``) in Python binds to the name in
        the caller's module namespace.  When the caller's file
        defines a module-level function with that name, that
        definition is the overwhelmingly likely target; merging
        every same-named function in the tree reports cross-module
        edges that do not exist (e.g. an async ``_run`` wrapper
        resolved to an unrelated sync ``_run`` method).  Preference
        order for bare names:

        1. module-level functions in the caller's file (no ``.``
           in the qualified name past the path);
        2. nested functions in the caller's file that are not
           methods (no class segment);
        3. any definition in the caller's file (including methods,
           reached via closure/class scopes the walker flattened);
        4. the global pool.

        Dotted names already encode the path and their buckets are
        direct lookups, so they are not narrowed.

        The fan-out cap still applies, to the narrowed pool.
        """

        def is_dotted(name: str) -> bool:
            return "." in name

        def qual_of(info: FunctionInfo) -> str:
            return info.qname.split(":", 1)[-1]

        bare_names = [name for name in names if not is_dotted(name)]
        # Builtin shadowing: a bare call to a Python builtin name
        # (``next(...)``, ``set(...)``, ``id(...)``) binds to the
        # builtin unless the caller's own file defines that name
        # at module level.  Resolving it to same-named methods in
        # unrelated files (``GroupLightingManager.next`` for the
        # iterator builtin) manufactures cross-module edges.
        # Module-level same-file definitions still win; anything
        # else falls through to dotted-only resolution.
        non_builtin_bare = [
            name for name in bare_names if name not in _BUILTIN_NAMES
        ]
        builtin_bare = [name for name in bare_names if name in _BUILTIN_NAMES]
        local_all: dict[str, FunctionInfo] = {}
        for name in bare_names:
            for info in self._by_name.get(name, ()):
                if info.path == caller.path:
                    local_all[info.qname] = info
        if builtin_bare and not any(
            "." not in qual_of(info) for info in local_all.values()
        ):
            # No module-level definition shadows the builtin in
            # this file: drop builtin bare names entirely.  Any
            # remaining dotted names still resolve below.
            bare_names = non_builtin_bare
            local_all = {
                qname: info
                for qname, info in local_all.items()
                if info.name not in _BUILTIN_NAMES
            }
        local: dict[str, FunctionInfo] = {}
        if local_all:
            # Tier 1: module-level functions (qual has no dot).
            local = {
                qname: info
                for qname, info in local_all.items()
                if "." not in qual_of(info)
            }
            if not local:
                # Tier 2/3: no module-level definition in this file.
                # Same-file preference still beats the global pool,
                # even when the only locals are methods/nested defs.
                local = dict(local_all)
        if local:
            for name in names:
                if not is_dotted(name):
                    continue
                for info in self._by_name.get(name, ()):
                    if info.qname not in local:
                        local[info.qname] = info
            merged = [local[key] for key in sorted(local)]
            return merged if len(merged) <= _MAX_RESOLVE_FANOUT else []
        dotted_names = tuple(name for name in names if is_dotted(name)) + tuple(
            bare_names
        )
        return self._resolve(dotted_names)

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
        self._fill_transitive_ensures(collected)
        self._fill_lock_hold_classes(collected)
        (
            entry_sets,
            order_edges,
            thread_edges,
            direct_sync_calls,
            live_entry_qnames,
        ) = self._run_state_graph(collected)
        self._check_lock_order(collected, order_edges, live_entry_qnames)
        self._check_async_sync_calls(collected, direct_sync_calls)
        self._check_async_slow_ops(collected)
        self._check_blocking(
            collected, entry_lock_sets(entry_sets), thread_edges
        )
        self._check_async_lock_reentry(
            collected, entry_lock_sets(entry_sets), order_edges
        )

        findings = [
            finding
            for finding in self._findings
            if not _has_pragma(
                sources.get(finding.site.path, ""), finding.site.line
            )
        ]
        findings.sort(
            key=lambda f: (
                _SEVERITY_RANK.get(f.severity, 3),
                str(f.site.path),
                f.site.line,
                f.site.col,
                f.code,
            )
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

    def _fill_transitive_ensures(self, collected: Collected) -> None:
        """Propagate Event ensures through unconditional calls.

        A function's ``ensures_facts`` grows with the ensures of
        callees it calls unconditionally (not nested under a guard
        and not guarded-absent), until fixpoint.  This lets
        ``_podman_env -> _wait_ready`` style chains carry the
        ``_setup_done::set`` fact to arbitrary callers.
        """
        functions = list(collected.functions.values())
        for _ in range(len(functions) + 1):
            changed = False
            for info in functions:
                gained: set[str] = set(info.ensures_facts)
                for event in info.events:
                    if event.kind != "call":
                        continue
                    if event.requires_absent:
                        continue
                    for callee in self._direct_resolve(event.callee_names):
                        gained.update(callee.ensures_facts)
                merged = frozenset(gained)
                if merged != info.ensures_facts:
                    info.ensures_facts = merged
                    changed = True
            if not changed:
                break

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
                    if known is not None and known.kind == model.KIND_SEMAPHORE:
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
        dict[str, set[tuple[frozenset[str], frozenset[str]]]],
        dict[tuple[str, str], LockOrderWitness],
        list[tuple[str, str]],
        list[tuple[FunctionInfo, FunctionInfo, Event]],
        set[str],
    ]:
        """Worklist over ``(locks, facts)`` entry states.

        Every function is seeded with an empty-lockset summary state
        (used for direct summaries) plus, for live-root functions,
        a thread-root state.  Lock-order edges and reacquires are
        only *reported* from live-root states: a seed is infeasible
        as a program entry whenever the function is only ever called
        under guards (e.g. a heal that runs only after setup), and
        reporting from it manufactures order cycles that no real
        execution can produce.  Guard facts (see walker) prune
        propagation along infeasible paths.
        """
        functions = collected.functions
        locks = collected.locks
        config = self.config

        roots = self._live_roots(collected)
        entry_sets: dict[str, set[tuple[frozenset[str], frozenset[str]]]] = {
            qname: set() for qname in functions
        }
        widened: set[str] = set()
        order_edges: dict[tuple[str, str], LockOrderWitness] = {}
        # (src_function, dst_function) thread-start edges
        thread_edges: list[tuple[str, str]] = []
        direct_sync_calls: list[tuple[FunctionInfo, FunctionInfo, Event]] = []

        StateT = tuple[frozenset[str], frozenset[str]]

        def seed(info: FunctionInfo, state: StateT) -> bool:
            current = entry_sets[info.qname]
            if state in current:
                return False
            # Entry guards: a caller that knows a guard fact held
            # never enters the guarded prefix; do not fabricate a
            # state for it.
            if state[1] & info.entry_guards:
                return False
            # A state covered lockset-wise by the union of known
            # states with subset facts adds no new may-information.
            if current and state[0]:
                for existing_locks, existing_facts in current:
                    if state[0] <= existing_locks and (
                        existing_facts <= state[1]
                    ):
                        return False
            if len(current) >= config.max_states_per_function:
                merged_locks = (
                    _union({locks_ for locks_, _ in current}) | state[0]
                )
                merged_facts = frozenset().union(
                    *(facts for _, facts in current), state[1]
                )
                merged = (merged_locks, merged_facts)
                if current == {merged}:
                    return False
                widened.add(info.qname)
                entry_sets[info.qname] = {merged}
                return True
            current.add(state)
            return True

        # Queue of (function, entry state, chain-from-seed, live)
        queue: deque[tuple[FunctionInfo, StateT, tuple[str, ...], bool]] = (
            deque()
        )
        # (qname, state) pairs already queued live: liveness is not
        # part of state identity, so a state first seeded as a
        # summary must still be queued when a live caller reaches
        # it (otherwise live propagation dies at the first callee).
        live_queued: set[tuple[str, StateT]] = set()

        def seed_live(
            info: FunctionInfo, state: StateT, chain: tuple[str, ...]
        ) -> None:
            if (info.qname, state) in live_queued:
                return
            key = (info.qname, state)
            if seed(info, state):
                live_queued.add(key)
                queue.append((info, state, chain, True))
            elif state in entry_sets[info.qname] and not (
                state[1] & info.entry_guards
            ):
                live_queued.add(key)
                queue.append((info, state, chain, True))

        empty_state: StateT = (frozenset(), frozenset())
        # Live roots first: their empty state must be walked live
        # even though the identical summary state is also seeded.
        for info in functions.values():
            if info.qname in roots:
                seed_live(info, empty_state, (info.qname,))
        processed_live_roots: set[str] = {item[0].qname for item in queue}
        for info in functions.values():
            base_locks = frozenset(lock.key for lock in info.entry_locks)
            base_state: StateT = (base_locks, frozenset())
            if seed(info, base_state):
                queue.append((info, base_state, (info.qname,), False))
            elif info.qname in processed_live_roots:
                # Summary state coincides with the live root state
                # already queued; also walk it as a summary so
                # summaries stay complete.
                queue.append((info, base_state, (info.qname,), False))

        processed: set[tuple[str, StateT, bool]] = set()
        live_entry_qnames: set[str] = set()

        while queue:
            info, entry_state, chain, live = queue.popleft()
            state_key = (info.qname, entry_state, live)
            if state_key in processed:
                continue
            processed.add(state_key)
            if live:
                live_entry_qnames.add(info.qname)
            self._walk_function_state(
                info=info,
                entry_state=entry_state,
                chain=chain,
                live=live,
                collected=collected,
                locks=locks,
                seed=seed,
                seed_live=seed_live,
                queue=queue,
                order_edges=order_edges,
                thread_edges=thread_edges,
                direct_sync_calls=direct_sync_calls,
            )

        return (
            entry_sets,
            order_edges,
            thread_edges,
            direct_sync_calls,
            live_entry_qnames,
        )

    def _live_roots(self, collected: Collected) -> set[str]:
        """Functions that can be thread roots: never called, entry
        decorated, or thread targets."""
        called: set[str] = set()
        thread_targets: set[str] = set()
        for info in collected.functions.values():
            for event in info.events:
                if event.kind == "call":
                    for callee in self._direct_resolve(event.callee_names):
                        called.add(callee.qname)
                elif event.kind == "thread_start":
                    for callee in self._direct_resolve(event.callee_names):
                        thread_targets.add(callee.qname)
        return {
            info.qname
            for info in collected.functions.values()
            if info.qname not in called
            or info.entry_locks
            or info.qname in thread_targets
        }

    def _walk_function_state(
        self,
        *,
        info: FunctionInfo,
        entry_state: tuple[frozenset[str], frozenset[str]],
        chain: tuple[str, ...],
        live: bool,
        collected: Collected,
        locks: dict[str, LockId],
        seed,
        seed_live,
        queue,
        order_edges: dict[tuple[str, str], LockOrderWitness],
        thread_edges: list[tuple[str, str]],
        direct_sync_calls: list[tuple[FunctionInfo, FunctionInfo, Event]],
    ) -> None:
        held: set[str] = set(entry_state[0])
        facts: set[str] = set(entry_state[1])
        # Locks acquired inside this function (as opposed to inherited
        # from a caller).  Local-hazard checks (await/blocking under
        # lock) only report locally-held locks: inherited locksets
        # arriving through same-name call resolution are too noisy
        # to attribute.  Lock-order edges and re-acquire checks use
        # the full held set, since those are exactly the cross-
        # function cases (helper/mutual-recursion deadlocks).
        local_held: set[str] = set()
        for event in info.events:
            if event.kind == "fact" and event.fact:
                if event.fact_value:
                    facts.add(event.fact)
                else:
                    facts.discard(event.fact)
            elif event.kind == "acquire" and event.lock is not None:
                held_key = event.lock.key
                acquired_known = locks.get(held_key, event.lock)
                # Semaphore permits have no owner and no lock order:
                # they neither form order edges nor self-deadlock.
                is_semaphore = acquired_known.kind == model.KIND_SEMAPHORE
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
                        existing_witness = order_edges.get(edge)
                        if existing_witness is None or (
                            live and not existing_witness.live
                        ):
                            order_edges[edge] = LockOrderWitness(
                                site=event.site, chain=chain, live=live
                            )
                # Re-acquire of a non-reentrant lock already held.
                if live and held_key in held and not is_semaphore:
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
                # Guarded dispatch: when a fact that must be absent
                # is known held here, this call cannot execute on
                # this path (heal setup-thread bypass etc.).
                if event.requires_absent & facts:
                    continue
                callees = self._resolve_for(event.callee_names, info)
                for callee in callees:
                    if (
                        info.is_async
                        and not callee.is_async
                        and not event.awaited
                    ):
                        direct_sync_calls.append((info, callee, event))
                    # Entry guards of the callee also consult the
                    # call-site live-facts snapshot (walker-side
                    # conditions that the in-function walk does not
                    # re-derive here, e.g. ``if ev.is_set():`` bodies).
                    skip_facts = facts | set(event.live_facts)
                    if _entry_guards_blocked(callee, skip_facts):
                        continue
                    if (
                        event.requires_absent & callee.entry_guards
                    ) and callee.entry_guards <= set(
                        event.requires_absent
                    ) | facts:
                        continue
                    callee_state = (
                        frozenset(held),
                        frozenset(facts),
                    )
                    new_chain = (*chain, callee.qname)
                    if live:
                        seed_live(callee, callee_state, new_chain)
                    elif seed(callee, callee_state):
                        queue.append((callee, callee_state, new_chain, False))
                    # Ensures: facts the callee guarantees afterwards
                    # (direct + transitive Event sets) hold for the
                    # remainder of this walk.
                    facts.update(callee.ensures_facts)
            elif event.kind == "thread_start":
                callees = self._resolve_for(event.callee_names, info)
                for callee in callees:
                    thread_edges.append((info.qname, callee.qname))
                    empty_state = (frozenset(), frozenset())
                    seed_live(callee, empty_state, (info.qname, callee.qname))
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
        live_entry_qnames: set[str] | None = None,
    ) -> None:
        if not order_edges:
            return
        live_entry_qnames = live_entry_qnames or set()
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
            # Phantom-cycle suppression: a cycle whose edges were
            # only witnessed from infeasible summary seeds (a
            # function that is live-reachable, but whose runtime
            # guards prune the summary path — e.g. podman heal,
            # which only runs after setup-done) is not reported.
            # A cycle with a live witness is reported; a cycle with
            # no live member at all (mutually recursive dead code)
            # is still reported with the reachability caveat below.
            cycle_witnesses = [
                witness
                for (src, dst), witness in order_edges.items()
                if src in members and dst in members
            ]
            cycle_all_live = all(witness.live for witness in cycle_witnesses)
            cycle_live_member = any(
                witness.chain and witness.chain[-1] in live_entry_qnames
                for witness in cycle_witnesses
            )
            if cycle_live_member and not cycle_all_live:
                # Some member is live-entered, yet part of the cycle
                # was witnessed only from summary seeds: those edges
                # come from infeasible entries (runtime guards prune
                # them live), so the cycle cannot occur as drawn.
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
            # per candidate and drowns real findings.  _resolve_for
            # returns [] above the cap, so re-resolving here (for this
            # caller) and comparing against the uncapped resolution
            # detects it.
            if not self._resolve_for(event.callee_names, caller) and (
                self._direct_resolve(event.callee_names)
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
            # Ambiguous bare-name resolution: only trust the worst
            # class when every candidate reaching this lock agrees.
            # Mixed candidates (``await _run(job)`` vs every ``_run``
            # in the tree) downgrade to info.
            all_candidates = self._resolve_for(event.callee_names, caller)
            worst = "fast"
            for lock_key in sync_locks:
                lock_class = callee.lock_hold_class.get(lock_key, "fast")
                if lock_class == "unsafe":
                    worst = "unsafe"
                    break
                if lock_class == "slow":
                    worst = "slow"
            if len(all_candidates) > 1 and worst != "fast":
                worst = "fast"
            if worst == "unsafe":
                code = "ASYNC_CALLS_UNSAFE_SYNC_LOCK"
                severity = _SEVERITY_ERROR
                detail = (
                    "The callee can await, bridge, or block on an async "
                    "operation while holding a synchronous lock: on the "
                    "event-loop thread this can deadlock the loop. "
                    "Hold the lock only around fast state mutation, or "
                    "move the work to asyncio.to_thread()."
                )
            elif worst == "slow":
                code = "ASYNC_CALLS_SLOW_SYNC_LOCK"
                severity = _SEVERITY_WARNING
                detail = (
                    "The callee does slow/blocking work (subprocess, "
                    "network, sleep, import, IO, or a nested lock) while "
                    "holding a synchronous lock: every other task stalls "
                    "for its duration. Consider asyncio.to_thread() or "
                    "loop.run_in_executor(), or narrow the critical "
                    "section."
                )
            else:
                code = "ASYNC_CALLS_SYNC_LOCK"
                severity = _SEVERITY_INFO
                detail = (
                    "A blocking acquire on the event-loop thread stalls "
                    "every other task while contended (hold time here "
                    "looks fast). Consider asyncio.to_thread() or "
                    "loop.run_in_executor() if contention is possible."
                )
            self._emit(
                code,
                severity,
                f"async {caller.name}() calls sync {callee.name}() "
                f"which acquires synchronous lock(s): "
                f"{', '.join(sync_locks)}",
                event.site,
                detail=detail,
                chain=(caller.qname, callee.qname),
            )

    def _check_async_slow_ops(self, collected: Collected) -> None:
        """Slow/blocking ops in async functions, lock or no lock.

        Direct ``slowop`` events in an ``async def`` body report
        ``ASYNC_SLOW_OP``; a call from an async function to a sync
        callee whose (transitive) ``has_slow_op`` is set reports
        ``ASYNC_CALLS_SLOW_OP`` at the call site — unless that call
        was already reported as ``ASYNC_CALLS_*_SYNC_LOCK`` (same
        caller/callee/site), where the lock finding is the more
        specific diagnosis.  Both are warnings: they stall the
        event loop but do not by themselves deadlock it.  The
        fast-lock case (``ASYNC_CALLS_SYNC_LOCK``) stays info.

        Awaited calls (``await send(...)``) are skipped for the
        transitive check: an awaited callable is async by
        construction (often a parameter, e.g. an ASGI send
        callable), and resolving its bare name to a sync function
        elsewhere in the tree manufactures edges that cannot run.
        The direct check is unaffected (slow ops are not awaited).
        """
        lock_sites = {
            (finding.chain[0], finding.chain[1], finding.site.line)
            for finding in self._findings
            if finding.code.startswith("ASYNC_CALLS_")
            and finding.code.endswith("_SYNC_LOCK")
            and len(finding.chain) >= 2
        }
        seen: set[tuple[str, str, int]] = set()
        for info in collected.functions.values():
            if not info.is_async:
                continue
            for event in info.events:
                if event.kind == "slowop":
                    self._emit(
                        "ASYNC_SLOW_OP",
                        _SEVERITY_WARNING,
                        f"async {info.name}() performs blocking "
                        f"suspected-slow operation: "
                        f"{event.callee_label or 'slow op'}",
                        event.site,
                        detail=(
                            "This runs on the event-loop thread and "
                            "stalls every other task for its duration. "
                            "Use an async API, or move the work to "
                            "asyncio.to_thread() / loop.run_in_executor()."
                        ),
                        chain=(info.qname,),
                    )
                elif event.kind == "call" and not event.awaited:
                    for callee in self._resolve_for(event.callee_names, info):
                        if callee.is_async or not callee.has_slow_op:
                            continue
                        key = (info.qname, callee.qname, event.site.line)
                        if key in seen:
                            continue
                        seen.add(key)
                        if key in lock_sites:
                            continue
                        self._emit(
                            "ASYNC_CALLS_SLOW_OP",
                            _SEVERITY_WARNING,
                            f"async {info.name}() calls sync "
                            f"{callee.name}() which performs suspected-"
                            f"slow/blocking operations",
                            event.site,
                            detail=(
                                "The callee runs on the event-loop "
                                "thread and stalls every other task "
                                "for its duration. Use an async API, "
                                "or move the call to "
                                "asyncio.to_thread() / "
                                "loop.run_in_executor()."
                            ),
                            chain=(info.qname, callee.qname),
                        )

    def _fill_lock_hold_classes(self, collected: Collected) -> None:
        """Classify, per lock, what runs under it (transitive fixpoint).

        Walks each function's events from an empty held set.  While
        a lock is locally held: an ``await``/bridge/join/wait or a
        call to an async function marks the held locks ``unsafe``;
        a ``slowop`` event, a nested acquire of another lock, or a
        call to a callee classified ``slow``/``unsafe`` under its
        own locks marks them ``slow`` (unsafe callees that merely
        acquire-and-release without awaiting stay ``slow`` here —
        ``unsafe`` requires the async hazard under *this* lock).
        Classes only ever upgrade (fast → slow → unsafe).
        """
        rank = {"fast": 0, "slow": 1, "unsafe": 2}
        functions = list(collected.functions.values())
        for info in functions:
            info.lock_hold_class = {}
            # Non-import slow ops only: a callee whose sole slow
            # work is a lazy ``import`` must not taint transitive
            # ASYNC_CALLS_SLOW_OP / lock-slow upgrades.  Direct
            # import slowops in async bodies still report via
            # ASYNC_SLOW_OP (imports can take seconds).
            info.has_slow_op = any(
                event.kind == "slowop" and event.callee_label != "import"
                for event in info.events
            )
            info.has_async_hazard = any(
                event.kind in {"await", "bridge"} for event in info.events
            )
        for _ in range(len(functions) + 1):
            changed = False
            for info in functions:
                held: set[str] = set()
                for event in info.events:
                    if event.kind == "acquire" and event.lock is not None:
                        key = event.lock.key
                        if held:
                            # Nested acquire under a held lock: slow
                            # for everything currently held.
                            for held_key in held:
                                if self._upgrade_hold_class(
                                    info, held_key, "slow", rank
                                ):
                                    changed = True
                        held.add(key)
                        info.lock_hold_class.setdefault(key, "fast")
                    elif event.kind == "release" and event.lock is not None:
                        held.discard(event.lock.key)
                    elif event.kind in {"await", "bridge", "join", "wait"}:
                        if held:
                            for held_key in held:
                                if self._upgrade_hold_class(
                                    info, held_key, "unsafe", rank
                                ):
                                    changed = True
                    elif event.kind == "slowop":
                        if held:
                            for held_key in held:
                                if self._upgrade_hold_class(
                                    info, held_key, "slow", rank
                                ):
                                    changed = True
                    elif event.kind == "call":
                        callees = self._direct_resolve(event.callee_names)
                        for callee in callees:
                            if held and callee.is_async:
                                # Only trust async-ness of a uniquely
                                # resolved callee: bare-name fan-out
                                # (``await _run(job)`` matching every
                                # ``_run`` in the tree) must not upgrade.
                                if len(callees) == 1:
                                    for held_key in held:
                                        if self._upgrade_hold_class(
                                            info, held_key, "unsafe", rank
                                        ):
                                            changed = True
                            if held and len(callees) == 1:
                                # Transitive upgrades via calls require
                                # unique resolution; body-level hazard
                                # markers propagate from the callee.
                                if callee.has_async_hazard:
                                    for held_key in held:
                                        if self._upgrade_hold_class(
                                            info, held_key, "unsafe", rank
                                        ):
                                            changed = True
                                if callee.has_slow_op:
                                    for held_key in held:
                                        if self._upgrade_hold_class(
                                            info, held_key, "slow", rank
                                        ):
                                            changed = True
                                for (
                                    callee_class
                                ) in callee.lock_hold_class.values():
                                    if callee_class in ("slow", "unsafe"):
                                        for held_key in held:
                                            if self._upgrade_hold_class(
                                                info,
                                                held_key,
                                                "slow",
                                                rank,
                                            ):
                                                changed = True
                        # Body-marker transitivity (unique resolution):
                        # a caller of a slow/hazardous callee is itself
                        # slow/hazardous for *its* callers.
                        unique_callees = self._direct_resolve(
                            event.callee_names
                        )
                        if len(unique_callees) == 1:
                            only = unique_callees[0]
                            if only.has_slow_op and not info.has_slow_op:
                                info.has_slow_op = True
                                changed = True
                            if (
                                only.has_async_hazard
                                and not info.has_async_hazard
                            ):
                                info.has_async_hazard = True
                                changed = True
            if not changed:
                break

    @staticmethod
    def _upgrade_hold_class(info, key: str, new_class: str, rank) -> bool:
        current = info.lock_hold_class.get(key, "fast")
        if rank[new_class] > rank[current]:
            info.lock_hold_class[key] = new_class
            return True
        return False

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


def _entry_guards_blocked(info, known_facts: set[str]) -> bool:
    """True when ``known_facts`` satisfies an entry-guard alternative."""
    alternatives = getattr(info, "entry_guard_alternatives", ()) or ()
    if alternatives:
        return any(
            alternative and alternative <= known_facts
            for alternative in alternatives
        )
    guards = getattr(info, "entry_guards", frozenset())
    return bool(guards and guards <= known_facts)


def entry_lock_sets(
    entry_sets: dict[str, set[tuple[frozenset[str], frozenset[str]]]],
) -> dict[str, set[frozenset[str]]]:
    """Project ``(locks, facts)`` entry states to locksets."""
    return {
        qname: {locks for locks, _ in states}
        for qname, states in entry_sets.items()
    }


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
