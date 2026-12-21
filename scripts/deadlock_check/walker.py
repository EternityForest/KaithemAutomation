# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-function event extraction.

Walks one function body and records lock acquires/releases, calls to
other functions, awaits, and blocking operations, in source order.
Nested functions are skipped (they are walked as their own functions).

The walker also computes *exit deltas*: the set of locks acquired with
a bare ``.acquire()`` (not via ``with``) that are still held at each
``return``/``raise``/fall-through.  Locks held via ``with`` are
excluded because ``with`` releases them on every exit path, as are
locks released by a surrounding ``try/finally``, locks whose
``acquire()`` was guarded (``if not lock.acquire(...):`` — the raise
inside the guard runs with nothing held), and locks acquired in
``__enter__`` and released by the paired ``__exit__`` (held across
the with-body by design).  Conditional acquires (``if lock.acquire():
``) are treated as held afterwards only on the guarded path.

Thread-local reentry guards and ``Event`` done-flags are modelled
as fact tokens: ``<tls-scope>::<attr>=True`` / ``<event-scope>::set``.
Assignments (``_tls.active = True``, ``ev.set()``) emit ``fact``
events; calls snapshot the live facts and the facts that must be
absent (enclosing ``if``/``while``/``BoolOp`` conditions with
``BoolOp``/``Not`` polarity), so the analyser can suppress lockset
propagation along paths a runtime guard makes infeasible.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .index import (
    Collected,
    _receiver_key,
    dotted_name,
    resolve_lock,
    resolve_var,
)
from .model import Event, FunctionInfo, Site

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

_CONTEXTMANAGER_DECORATORS = frozenset(
    {"contextmanager", "asynccontextmanager"}
)

_HELD_MANUAL = "manual"
_HELD_WITH = "with"
# Acquired in __enter__ and released by the paired __exit__: held
# across the with-body by design, never a leak.
_HELD_ENTER = "enter"


def _site(path: Path, node: ast.AST) -> Site:
    return Site(
        path, getattr(node, "lineno", 0), getattr(node, "col_offset", 0)
    )


@dataclass
class _Held:
    key: str
    origin: str  # manual | with


@dataclass
class _WalkState:
    events: list[Event] = field(default_factory=list)
    held: list[_Held] = field(default_factory=list)
    exits: list[tuple[str, Site, frozenset[str]]] = field(default_factory=list)
    finally_release_keys: list[frozenset[str]] = field(default_factory=list)
    # Keys the if/while guards are currently "inside" (acquire pending
    # on the guarded path only).  Raises/returns there must not count
    # the guarded lock as held.
    suppressed_keys_stack: list[frozenset[str]] = field(default_factory=list)
    # Live guard facts (TLS attrs truthy, Events set) on the current
    # path, and the enclosing conditions calls are nested under.
    facts: set[str] = field(default_factory=set)
    fact_guards_stack: list[frozenset[str]] = field(default_factory=list)
    absent_guards_stack: list[frozenset[str]] = field(default_factory=list)
    # Local aliases: name -> condition expression (dead code guard).
    aliases: dict[str, ast.expr] = field(default_factory=dict)
    has_yield: bool = False

    def acquire_keys(self) -> set[str]:
        return {entry.key for entry in self.held}

    def set_fact(self, fact: str, value: bool) -> None:
        if value:
            self.facts.add(fact)
        else:
            self.facts.discard(fact)

    def snapshot_facts(self) -> frozenset[str]:
        return frozenset(self.facts)

    def current_absent(self) -> frozenset[str]:
        result: set[str] = set()
        for keys in self.absent_guards_stack:
            result.update(keys)
        return frozenset(result)

    def is_fact_guarded(self, fact: str) -> bool:
        """Fact is provably held here: live, or true branch of a test."""
        if fact in self.facts:
            return True
        return any(fact in keys for keys in self.fact_guards_stack)

    def is_fact_absent(self, fact: str) -> bool:
        return any(fact in keys for keys in self.absent_guards_stack)

    def record_exit(self, kind: str, site: Site) -> None:
        protected: set[str] = set()
        for keys in self.finally_release_keys:
            protected.update(keys)
        suppressed: set[str] = set()
        for keys in self.suppressed_keys_stack:
            suppressed.update(keys)
        leaked = frozenset(
            entry.key
            for entry in self.held
            if entry.origin == _HELD_MANUAL
            and entry.key not in protected
            and entry.key not in suppressed
        )
        self.exits.append((kind, site, leaked))

    def push_acquire(self, key: str, origin: str) -> None:
        self.held.append(_Held(key, origin))

    def pop_release(self, key: str) -> None:
        for index in range(len(self.held) - 1, -1, -1):
            if self.held[index].key == key:
                del self.held[index]
                return

    def snapshot_held(self) -> list[_Held]:
        return list(self.held)

    def restore_held(self, snapshot: list[_Held]) -> None:
        self.held = list(snapshot)


class _Extractor:
    def __init__(
        self, info: FunctionInfo, config: Config, collected: Collected
    ):
        self.info = info
        self.path = info.path
        self.config = config
        self.collected = collected
        self.state = _WalkState()
        self.detached_calls = 0

    # -- helpers ----------------------------------------------------------

    def _lock_for_key(self, key: str | None):
        if key is None:
            return None
        found = resolve_lock(self.collected.locks, key, self.info)
        if found is not None:
            return found
        # Imported lock alias: ``from app import y_lock`` used here.
        if "." not in key:
            scoped = self.collected.var_aliases.get((self.info.path, key))
            if scoped is not None:
                return self.collected.locks.get(scoped)
        return None

    # -- fact (TLS / Event guard) helpers ----------------------------------

    def _tls_fact_for(self, expr: ast.expr) -> str | None:
        """Fact token for a TLS attribute expression, if registered."""
        if not isinstance(expr, ast.Attribute):
            return None
        base_key = _receiver_key(expr.value)
        scoped = resolve_var(self.collected.tls_vars, base_key, self.info)
        if scoped is None:
            return None
        return f"{scoped}::{expr.attr}"

    def _event_fact_for(self, expr: ast.expr) -> str | None:
        """Fact token ``<event>::set`` for an Event expression."""
        key = _receiver_key(expr)
        scoped = resolve_var(self.collected.event_vars, key, self.info)
        if scoped is None:
            return None
        return f"{scoped}::set"

    def _fact_for_test_atom(self, node: ast.expr, depth: int = 0) -> str | None:
        """Fact token a bare test atom asserts, or None.

        Handles ``<tls>.attr``, ``getattr(<tls>, "attr", ...)``,
        ``<event>.is_set()`` and simple local aliases.  Numeric
        counters (``depth == 0``) are deliberately not facts: facts
        are may-held booleans, and a ``!= 0`` retry budget is not
        "absent" for propagation purposes.
        """
        if depth > 4:
            return None
        if isinstance(node, ast.Name) and node.id in self.state.aliases:
            return self._fact_for_test_atom(
                self.state.aliases[node.id], depth + 1
            )
        if isinstance(node, ast.Attribute):
            return self._tls_fact_for(node)
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "is_set":
                return self._event_fact_for(func.value)
            if (
                isinstance(func, ast.Name)
                and func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                base = node.args[0]
                if isinstance(base, (ast.Name, ast.Attribute)):
                    scoped = resolve_var(
                        self.collected.tls_vars,
                        _receiver_key(base),
                        self.info,
                    )
                    if scoped is not None:
                        return f"{scoped}::{node.args[1].value}"
            return None
        return None

    def _facts_for_condition(self, test: ast.expr, truthy: bool) -> set[str]:
        """Facts known on the ``truthy`` branch of ``test``.

        ``A or B`` true-branch asserts at least one of A/B (not each),
        so it yields nothing; ``A and B`` true-branch asserts both.
        The false branch of a conjunction/or asserts nothing usable.
        ``not A`` flips polarity.
        """
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            return self._facts_for_condition(test.operand, not truthy)
        if isinstance(test, ast.BoolOp):
            if isinstance(test.op, ast.And) and truthy:
                result: set[str] = set()
                for value in test.values:
                    result.update(self._facts_for_condition(value, True))
                return result
            if isinstance(test.op, ast.Or) and not truthy:
                result = set()
                for value in test.values:
                    result.update(self._facts_for_condition(value, False))
                return result
            return set()
        fact = self._fact_for_test_atom(test)
        if fact is None:
            return set()
        return {fact} if truthy else set()

    def _absent_for_condition(self, test: ast.expr, truthy: bool) -> set[str]:
        """Facts known absent on the ``truthy`` branch of ``test``."""
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            return self._absent_for_condition(test.operand, not truthy)
        if isinstance(test, ast.BoolOp):
            if isinstance(test.op, ast.And) and truthy:
                result: set[str] = set()
                for value in test.values:
                    result.update(self._absent_for_condition(value, True))
                return result
            if isinstance(test.op, ast.Or) and not truthy:
                result = set()
                for value in test.values:
                    result.update(self._absent_for_condition(value, False))
                return result
            return set()
        if isinstance(test, ast.BoolOp):
            return set()
        # ``not getattr(tls, ...)`` / ``not tls.attr`` true-branch:
        # fact absent.  ``getattr(...)`` false-branch likewise.
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            fact = self._fact_for_test_atom(test.operand)
            if fact is not None and truthy:
                return {fact}
            return set()
        fact = self._fact_for_test_atom(test)
        if fact is not None and not truthy:
            return {fact}
        return set()

    def _dnf_facts(self, test: ast.expr, truthy: bool) -> list[frozenset[str]]:
        """DNF alternatives of fact sets asserted on a branch.

        ``A or B`` (true) → ``[{A}, {B}]``; ``A and B`` (true) →
        ``[{A, B}]``; ``not X`` flips polarity.  Used for entry
        guards, where either disjunct returning suffices.
        """
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            return self._dnf_facts(test.operand, not truthy)
        if isinstance(test, ast.BoolOp):
            if isinstance(test.op, ast.Or) and truthy:
                result: list[frozenset[str]] = []
                for value in test.values:
                    result.extend(self._dnf_facts(value, True))
                return result
            if isinstance(test.op, ast.And) and truthy:
                merged: set[str] = set()
                for value in test.values:
                    dnf = self._dnf_facts(value, True)
                    if len(dnf) == 1:
                        merged.update(dnf[0])
                    else:
                        merged.update(fact for alt in dnf for fact in alt)
                return [frozenset(merged)] if merged else []
            if isinstance(test.op, ast.And) and not truthy:
                result = []
                for value in test.values:
                    result.extend(self._dnf_facts(value, False))
                return result
            if isinstance(test.op, ast.Or) and not truthy:
                merged_or: set[str] = set()
                for value in test.values:
                    dnf_or = self._dnf_facts(value, False)
                    for alt in dnf_or:
                        merged_or.update(alt)
                return [frozenset(merged_or)] if merged_or else []
            return []
        fact = self._fact_for_test_atom(test)
        if fact is not None and truthy:
            return [frozenset({fact})]
        return []

    def _is_early_return_body(self, body: list[ast.stmt]) -> bool:
        return bool(body) and isinstance(body[0], ast.Return)

    def _is_unconditional_acquire(self, call: ast.Call) -> bool:
        """True when ``call`` is a bare ``.acquire()`` statement.

        Acquires used as conditions/guards (``if lock.acquire():``,
        ``if not lock.acquire(): raise``, ``while lock.acquire():``)
        are conditional: on the failure path nothing is held, so
        pushing them as unconditionally held manufactures leaks.
        Conditional acquires emit no acquire *event* either (a
        linear event stream cannot represent them, and emitting
        them unconditionally manufactures reacquires for the
        nested-retry idiom); ``_walk_if``/``_walk_while`` instead
        emit acquire/release pairs around guarded bodies.
        """
        return isinstance(getattr(call, "_parent", None), ast.Expr)

    def _emit(self, kind: str, node: ast.AST, **kwargs) -> None:
        self.state.events.append(
            Event(kind=kind, site=_site(self.path, node), **kwargs)
        )

    def _has_timeout(self, call: ast.Call) -> bool:
        for keyword in call.keywords:
            if keyword.arg != "timeout":
                continue
            value = keyword.value
            if isinstance(value, ast.Constant) and value.value is None:
                return False
            return True
        return False

    def _with_lock(self, expr: ast.expr):
        key = _receiver_key(expr)
        lock = self._lock_for_key(key)
        if lock is not None:
            return lock
        # ``with ctx:`` where ctx is a Context(exclusive=True) instance
        # or a lock alias: resolve via the constructor registry alias
        # map (``self._lock`` synthesized from ``exclusive``).
        if key is not None:
            scoped = resolve_lock(self.collected.locks, key, self.info)
            if scoped is not None:
                return scoped
        return None

    def _acquire_origin(self) -> str:
        return _HELD_ENTER if self.info.name == "__enter__" else _HELD_MANUAL

    # -- statements ---------------------------------------------------------

    def walk_body(self, body: list[ast.stmt]) -> None:
        for stmt in body:
            self.walk_stmt(stmt)

    def _last_node(self, body: list[ast.stmt]) -> ast.AST:
        return body[-1] if body else ast.parse("pass").body[0]

    def walk_stmt(self, stmt: ast.stmt) -> None:
        if isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            return
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            self._walk_with(stmt)
            return
        if isinstance(stmt, (ast.Try, ast.TryStar)):
            self._walk_try(stmt)
            return
        if isinstance(stmt, ast.If):
            self._walk_if(stmt)
            return
        if isinstance(stmt, ast.While):
            self._walk_while(stmt)
            return
        if isinstance(stmt, ast.Assign):
            self._walk_assign(stmt)
            return
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            # Imports can block (IO, module init): slow under a lock.
            self._emit("slowop", stmt, callee_label="import")
            return
        if isinstance(stmt, ast.Return):
            if stmt.value is not None:
                self.walk_expr(stmt.value)
            self.state.record_exit("return", _site(self.path, stmt))
            return
        if isinstance(stmt, ast.Raise):
            if stmt.exc is not None:
                self.walk_expr(stmt.exc)
            self.state.record_exit("raise", _site(self.path, stmt))
            return
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                self.walk_stmt(child)
            elif isinstance(child, ast.expr):
                self.walk_expr(child)
            elif isinstance(child, ast.ExceptHandler):
                self.walk_body(child.body)

    def _walk_assign(self, stmt: ast.Assign) -> None:
        # Local alias for a guard expression (``ready = ev.is_set()``):
        # remember it so later tests on the alias resolve to the fact.
        # TLS/Event assignments emit fact events for the analyser.
        for target in stmt.targets:
            if isinstance(target, ast.Name):
                self.state.aliases[target.id] = stmt.value
            fact = self._tls_fact_for(target)
            if fact is not None:
                value = stmt.value
                truthy = isinstance(value, ast.Constant) and bool(value.value)
                self._emit("fact", stmt, fact=fact, fact_value=truthy)
                self.state.set_fact(fact, truthy)
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.expr):
                self.walk_expr(child)
            elif isinstance(child, ast.stmt):
                self.walk_stmt(child)

    def _walk_if(self, stmt: ast.If) -> None:
        snapshot = self.state.snapshot_held()
        negated_keys = self._guard_acquire_keys(stmt.test, negated=True)
        positive_keys = self._guard_acquire_keys(stmt.test, negated=False)
        true_facts = self._facts_for_condition(stmt.test, True)
        false_facts = self._facts_for_condition(stmt.test, False)
        true_absent = self._absent_for_condition(stmt.test, True)
        false_absent = self._absent_for_condition(stmt.test, False)
        self.walk_expr(stmt.test)
        # Failure guard: ``if not lock.acquire(): raise`` runs with
        # nothing held — suppress the guarded lock inside the body.
        if negated_keys:
            self.state.suppressed_keys_stack.append(frozenset(negated_keys))
        if true_facts:
            self.state.fact_guards_stack.append(frozenset(true_facts))
        if true_absent:
            self.state.absent_guards_stack.append(frozenset(true_absent))
        # Positive guard: body runs with the lock held — emit an
        # acquire/release pair around it so downstream events see
        # the lock held (order edges), without leaking past the if.
        pushed_positive: list[str] = []
        for key in sorted(positive_keys):
            lock = self.collected.locks.get(key)
            if lock is not None:
                self._emit("acquire", stmt.test, lock=lock)
                self.state.push_acquire(key, _HELD_WITH)
                pushed_positive.append(key)
        self.walk_body(stmt.body)
        for key in reversed(pushed_positive):
            lock = self.collected.locks.get(key)
            if lock is not None:
                self._emit("release", stmt, lock=lock)
            self.state.pop_release(key)
        if true_absent:
            self.state.absent_guards_stack.pop()
        if true_facts:
            self.state.fact_guards_stack.pop()
        if negated_keys:
            self.state.suppressed_keys_stack.pop()
        # Negated guard with early exit (``if not lock.acquire():
        # raise/return``): code after the if holds the lock.  Emit
        # the acquire now (linear order: body events precede it,
        # matching the failure path where nothing is held).
        if (
            negated_keys
            and stmt.body
            and isinstance(stmt.body[-1], (ast.Return, ast.Raise))
        ):
            for key in sorted(negated_keys):
                lock = self.collected.locks.get(key)
                if lock is not None and key not in {h.key for h in snapshot}:
                    self._emit("acquire", stmt, lock=lock)
                    self.state.push_acquire(key, self._acquire_origin())
        # A conditional acquire held inside the body does not
        # unconditionally hold after the if (and the failure path
        # holds nothing): restore the pre-if held set — except the
        # negated-early-exit acquire just emitted, which holds on
        # the fallthrough path.
        fallthrough_held = (
            [h for h in self.state.held if h.key in negated_keys]
            if negated_keys
            and stmt.body
            and isinstance(stmt.body[-1], (ast.Return, ast.Raise))
            else []
        )
        self.state.restore_held(snapshot)
        for held_entry in fallthrough_held:
            self.state.push_acquire(held_entry.key, held_entry.origin)
        if false_facts:
            self.state.fact_guards_stack.append(frozenset(false_facts))
        if false_absent:
            self.state.absent_guards_stack.append(frozenset(false_absent))
        # Else branch of a positive guard runs with nothing acquired
        # for it; else of a negated guard runs with it held.  (With
        # no else body, the fallthrough emission above already
        # covers the negated-guard held path.)
        pushed_else: list[str] = []
        if negated_keys and stmt.orelse:
            for key in sorted(negated_keys):
                lock = self.collected.locks.get(key)
                if lock is not None:
                    self._emit("acquire", stmt.test, lock=lock)
                    self.state.push_acquire(key, _HELD_WITH)
                    pushed_else.append(key)
        self.walk_body(stmt.orelse)
        for key in reversed(pushed_else):
            lock = self.collected.locks.get(key)
            if lock is not None:
                self._emit("release", stmt, lock=lock)
            self.state.pop_release(key)
        if false_absent:
            self.state.absent_guards_stack.pop()
        if false_facts:
            self.state.fact_guards_stack.pop()
        self.state.restore_held(snapshot)
        for held_entry in fallthrough_held:
            self.state.push_acquire(held_entry.key, held_entry.origin)

    def _walk_while(self, stmt: ast.While) -> None:
        snapshot = self.state.snapshot_held()
        positive_keys = self._guard_acquire_keys(stmt.test, negated=False)
        negated_keys = self._guard_acquire_keys(stmt.test, negated=True)
        true_facts = self._facts_for_condition(stmt.test, True)
        true_absent = self._absent_for_condition(stmt.test, True)
        self.walk_expr(stmt.test)
        if positive_keys:
            # ``while lock.acquire():`` body runs with the lock held:
            # emit an acquire/release pair around it (linear-model
            # approximation; the loop re-acquires each iteration).
            pushed: list[str] = []
            for key in sorted(positive_keys):
                lock = self.collected.locks.get(key)
                if lock is not None:
                    self._emit("acquire", stmt.test, lock=lock)
                    self.state.push_acquire(key, _HELD_WITH)
                    pushed.append(key)
            self.walk_body(stmt.body)
            for key in reversed(pushed):
                lock = self.collected.locks.get(key)
                if lock is not None:
                    self._emit("release", stmt, lock=lock)
                self.state.pop_release(key)
            self.state.restore_held(snapshot)
        elif negated_keys:
            self.state.suppressed_keys_stack.append(frozenset(negated_keys))
            self.walk_body(stmt.body)
            self.state.suppressed_keys_stack.pop()
            self.state.restore_held(snapshot)
        else:
            if true_facts:
                self.state.fact_guards_stack.append(frozenset(true_facts))
            if true_absent:
                self.state.absent_guards_stack.append(frozenset(true_absent))
            self.walk_body(stmt.body)
            if true_absent:
                self.state.absent_guards_stack.pop()
            if true_facts:
                self.state.fact_guards_stack.pop()
            self.state.restore_held(snapshot)
        self.walk_body(stmt.orelse)

    def _guard_acquire_keys(self, test: ast.expr, negated: bool) -> set[str]:
        """Lock keys acquired by ``test`` under the given polarity.

        ``lock.acquire()`` is positive, ``not lock.acquire()`` /
        ``lock.acquire() == False`` are negated forms.
        """
        keys: set[str] = set()
        # Accumulated polarity starts unnegated; each ``not`` flips
        # it.  A leaf records only when the accumulated polarity
        # equals the queried one (bare ``lock.acquire()`` is positive
        # even when querying for negated acquires).
        stack: list[tuple[ast.expr, bool]] = [(test, False)]
        seen: set[int] = set()
        while stack:
            node, want_negated = stack.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                stack.append((node.operand, not want_negated))
            elif isinstance(node, ast.BoolOp):
                for value in node.values:
                    stack.append((value, want_negated))
            elif isinstance(node, ast.Compare):
                stack.append((node.left, want_negated))
                for comparator in node.comparators:
                    stack.append((comparator, want_negated))
            elif isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "acquire":
                    # Only record acquires whose accumulated polarity
                    # matches the queried one: ``not lock.acquire()``
                    # is a negated acquire, not a positive one.
                    if want_negated == negated:
                        lock = self._lock_for_key(_receiver_key(func.value))
                        if lock is not None:
                            keys.add(lock.key)
                    continue
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, ast.expr):
                        stack.append((child, want_negated))
            else:
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, ast.expr):
                        stack.append((child, want_negated))
        return keys

    def _walk_with(self, stmt: ast.With | ast.AsyncWith) -> None:
        pushed: list[str] = []
        for item in stmt.items:
            self.walk_expr(item.context_expr)
            lock = self._with_lock(item.context_expr)
            if lock is not None:
                self._emit("acquire", item.context_expr, lock=lock)
                self.state.push_acquire(lock.key, _HELD_WITH)
                pushed.append(lock.key)
            if isinstance(stmt, ast.AsyncWith):
                self._emit("await", stmt)
        self.walk_body(stmt.body)
        for key in reversed(pushed):
            # find a plausible site: the with statement itself
            self.state.events.append(
                Event(
                    kind="release",
                    site=_site(self.path, stmt),
                    lock=self.collected.locks[key],
                )
            )
            self.state.pop_release(key)

    def _walk_try(self, stmt: ast.Try | ast.TryStar) -> None:
        finally_keys = self._released_keys_in(stmt.finalbody)
        self.state.finally_release_keys.append(finally_keys)
        self.walk_body(stmt.body)
        self.state.finally_release_keys.pop()
        for handler in stmt.handlers:
            self.walk_body(handler.body)
        self.walk_body(stmt.orelse)
        self.walk_body(stmt.finalbody)

    def _released_keys_in(self, body: list[ast.stmt]) -> frozenset[str]:
        keys: set[str] = set()
        for node in ast.walk(ast.Module(body=body, type_ignores=[])):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "release"
            ):
                lock = self._lock_for_key(_receiver_key(node.func.value))
                if lock is not None:
                    keys.add(lock.key)
        return frozenset(keys)

    # -- expressions ----------------------------------------------------------

    def walk_expr(self, node: ast.expr, awaited: bool = False) -> None:
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, ast.Await):
            self._emit("await", node)
            self.walk_expr(node.value, awaited=True)
            return
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            self.state.has_yield = True
            self._emit("await", node)
            value = getattr(node, "value", None)
            if value is not None:
                self.walk_expr(value)
            return
        if isinstance(node, ast.Call):
            self._walk_call(node, awaited)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self.walk_expr(child)
            elif isinstance(child, ast.keyword):
                self.walk_expr(child.value)
            elif isinstance(child, ast.comprehension):
                self.walk_expr(child.iter)
                for condition in child.ifs:
                    self.walk_expr(condition)

    def _walk_call(self, call: ast.Call, awaited: bool) -> None:
        func = call.func
        dotted = dotted_name(func)

        # Property/method access on a value produced by a constructor
        # call in the same expression (e.g.
        # ``threading.Thread(target=f).start()``) never reaches here
        # as a plain Attribute func, but plain string/list/dict
        # method calls (``"".join(...)``, ``"-".join(words)``) must
        # not be mistaken for Thread.join.  Those receivers are
        # literals or calls, never lock/thread expressions.
        if isinstance(func, ast.Attribute) and isinstance(
            func.value,
            (
                ast.Constant,
                ast.List,
                ast.Tuple,
                ast.Set,
                ast.Dict,
                ast.JoinedStr,
                ast.ListComp,
                ast.SetComp,
                ast.DictComp,
                ast.GeneratorExp,
            ),
        ):
            self._walk_call_args(call)
            return

        # Detached-thread wrappers: arguments run off-loop, so the
        # callable is not a same-task call.  Still walk other args.
        tail = dotted.rsplit(".", 1)[-1] if dotted else ""
        if tail in {"to_thread", "run_in_executor"}:
            for arg in call.args[1:]:
                self.walk_expr(arg)
            for keyword in call.keywords:
                self.walk_expr(keyword.value)
            return

        if isinstance(func, ast.Attribute):
            attr = func.attr
            receiver_key = _receiver_key(func.value)
            lock = self._lock_for_key(receiver_key)

            if lock is not None and attr == "acquire":
                if self._is_unconditional_acquire(call):
                    self._emit("acquire", call, lock=lock)
                    self.state.push_acquire(lock.key, self._acquire_origin())
                return
            if lock is not None and attr == "release":
                self._emit("release", call, lock=lock)
                self.state.pop_release(lock.key)
                return
            if lock is not None and attr == "__enter__":
                self._emit("acquire", call, lock=lock)
                self.state.push_acquire(lock.key, _HELD_MANUAL)
                return
            if lock is not None and attr == "__exit__":
                self._emit("release", call, lock=lock)
                self.state.pop_release(lock.key)
                return

            # Event done-flag facts: ``ev.set()`` / ``ev.clear()``.
            if attr in {"set", "clear"}:
                fact = self._event_fact_for(func.value)
                if fact is not None:
                    value = attr == "set"
                    self._emit("fact", call, fact=fact, fact_value=value)
                    self.state.set_fact(fact, value)
                    return

            # Thread start: fresh thread, targets run with empty lockset.
            if attr == "start":
                targets = self._thread_start_targets(call, receiver_key)
                if targets:
                    self._emit(
                        "thread_start",
                        call,
                        callee_names=tuple(sorted(targets)),
                        callee_label=dotted,
                    )
                    return

            if (
                attr in self.config.bridge_methods
                or tail == "run_until_complete"
            ):
                self._emit(
                    "bridge",
                    call,
                    callee_label=dotted,
                    has_timeout=self._has_timeout(call),
                    target_hint=receiver_key or dotted_name(func.value),
                )
                return

            if attr in self.config.join_methods:
                # ``os.path.join`` & friends are path joins, not thread
                # joins.  Skip path-module receivers and calls with
                # >=2 positional args (Thread.join takes at most a
                # single timeout).
                receiver_dotted = dotted_name(func.value)
                receiver_head = (
                    receiver_dotted.split(".")[0] if receiver_dotted else ""
                )
                is_path_module = receiver_dotted in {
                    "os.path",
                    "posixpath",
                    "ntpath",
                    "pathlib",
                    "pathlib.PosixPath",
                    "pathlib.WindowsPath",
                    "pathlib.Path",
                    "PurePath",
                    "PurePosixPath",
                    "PureWindowsPath",
                } or receiver_head in {"posixpath", "ntpath"}
                if not is_path_module and len(call.args) < 2:
                    self._emit(
                        "join",
                        call,
                        callee_label=dotted,
                        has_timeout=self._has_timeout(call) or bool(call.args),
                        target_hint=receiver_key or dotted_name(func.value),
                    )
                    return

            if attr == "wait" and not awaited:
                hint = (receiver_key or "").lower()
                if "cond" not in hint:
                    self._emit(
                        "wait",
                        call,
                        callee_label=dotted,
                        has_timeout=self._has_timeout(call),
                        target_hint=receiver_key or dotted_name(func.value),
                    )
                    return

            if attr == "get" and not awaited:
                hint = (receiver_key or "").lower()
                if "queue" in hint:
                    self._emit(
                        "wait",
                        call,
                        callee_label=dotted,
                        has_timeout=self._has_timeout(call),
                        target_hint=receiver_key or dotted_name(func.value),
                    )
                    return

        # Slow/blocking operations (subprocess, network, sleep, ...):
        # recorded for the ASYNC_CALLS_*_SYNC_LOCK classification.
        # Checked before ordinary-call resolution so e.g.
        # ``subprocess.run`` is not also followed as a call.
        if dotted and self.config.is_slow_op(dotted):
            self._emit("slowop", call, callee_label=dotted)
            self._walk_call_args(call)
            return

        # Constructor calls that create locks/threads are not calls
        # into analysed functions worth following same-thread.
        if (
            self.config.match_lock(dotted, {}, len(call.args)) is not None
            and dotted
        ):
            self._walk_call_args(call)
            return
        if tail in {"Thread", "Process"} and dotted:
            self._walk_call_args(call)
            return

        # Ordinary call: record callee candidates.  Bare/non-attribute
        # calls use the simple name and the dotted expression.  An
        # attribute call (obj.method()) resolves by dotted name
        # only, EXCEPT self.method() which is this class's own method
        # dispatch: resolve it by tail name like a bare call.  This
        # keeps obj.method() from matching every same-named function
        # in the tree while preserving self.method() chaining (helper
        # and mutual-recursion cases).
        names: set[str] = set()
        if isinstance(func, ast.Attribute):
            receiver = func.value
            if _receiver_key(receiver) is None:
                # Receiver is a computed expression (BoolOp, Call,
                # Subscript with computed base, ...): dotted_name
                # collapses it to the bare tail attr, which would
                # resolve to every same-named function.  Only emit a
                # call event when the receiver is a plain name chain
                # (obj.method, self.method, mod.func).
                pass
            elif (
                isinstance(receiver, ast.Name)
                and receiver.id == "self"
                and func.attr
            ):
                names.add(func.attr)
                if dotted:
                    names.add(dotted)
            elif dotted:
                names.add(dotted)
        else:
            if tail:
                names.add(tail)
            if dotted:
                names.add(dotted)
        if names:
            self._emit(
                "call",
                call,
                callee_names=tuple(sorted(names)),
                callee_label=dotted or tail,
                live_facts=self.state.snapshot_facts(),
                requires_absent=self.state.current_absent(),
                awaited=awaited,
            )
        self._walk_call_args(call)

    def _walk_call_args(self, call: ast.Call) -> None:
        if isinstance(call.func, ast.Attribute):
            self.walk_expr(call.func.value)
        for arg in call.args:
            self.walk_expr(arg)
        for keyword in call.keywords:
            self.walk_expr(keyword.value)

    def _thread_start_targets(
        self, call: ast.Call, receiver_key: str | None
    ) -> set[str]:
        targets: set[str] = set()
        if receiver_key is not None:
            targets.update(
                self.collected.thread_targets.get(receiver_key, set())
            )
        func = call.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Call):
            inner = func.value
            for keyword in inner.keywords:
                if keyword.arg == "target":
                    targets |= _names_of(keyword.value)
            for arg in inner.args:
                targets |= _names_of(arg)
        return targets


def _names_of(node: ast.AST) -> set[str]:
    dotted = dotted_name(node)
    names: set[str] = set()
    if dotted:
        names.add(dotted)
        names.add(dotted.rsplit(".", 1)[-1])
    return names


def _annotate_parents(node: ast.AST) -> None:
    for child in ast.iter_child_nodes(node):
        child._parent = node  # ty: ignore[missing-attribute]
        _annotate_parents(child)


def _entry_guard_alternatives(
    extractor: _Extractor, node: FunctionNode
) -> tuple[frozenset[str], ...]:
    """DNF alternatives of facts that return ``node`` at entry.

    Leading ``if <cond>: return`` statements (before any acquire)
    contribute alternatives: ``A or B`` → ``{A}``, ``{B}`` (either
    fact returning suffices); ``A and B`` → ``{A, B}``.
    """
    alternatives: list[frozenset[str]] = []
    saved_aliases = dict(extractor.state.aliases)
    for stmt in node.body:
        # Docstring / bare string statement: not a guard, skip.
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    extractor.state.aliases[target.id] = stmt.value
            continue
        if isinstance(stmt, ast.If) and extractor._is_early_return_body(
            stmt.body
        ):
            alternatives.extend(extractor._dnf_facts(stmt.test, True))
            continue
        break
    extractor.state.aliases = saved_aliases
    return tuple(alternatives)


def _event_facts_guaranteed(
    extractor: _Extractor, node: FunctionNode
) -> frozenset[str]:
    """Event facts set on every path past the last statement.

    Direct ``<event>.set()`` calls reachable without passing an
    ``if``/``while`` branch (descending through ``with`` and
    ``try``/``finally`` bodies), plus facts ensured by unconditional
    top-level calls (filled in transitively by the analyser).
    """
    facts: set[str] = set()

    def visit(body: list[ast.stmt]) -> None:
        for stmt in body:
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                call = stmt.value
                func = call.func
                if isinstance(func, ast.Attribute) and func.attr == "set":
                    fact = extractor._event_fact_for(func.value)
                    if fact is not None:
                        facts.add(fact)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                visit(stmt.body)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                visit(stmt.body)
                visit(stmt.finalbody)
            # If/While branches are conditional: skip.

    visit(node.body)
    return frozenset(facts)


def extract_events(
    node: FunctionNode,
    info: FunctionInfo,
    config: Config,
    collected: Collected,
) -> None:
    """Fill ``info.events`` and exit deltas from a function AST."""
    _annotate_parents(node)
    extractor = _Extractor(info, config, collected)
    extractor.walk_body(node.body)
    extractor.state.record_exit(
        "fallthrough", _site(info.path, node.body[-1] if node.body else node)
    )
    info.events = extractor.state.events
    info.exit_deltas = extractor.state.exits
    info.has_yield = extractor.state.has_yield
    alternatives = _entry_guard_alternatives(extractor, node)
    info.entry_guard_alternatives = alternatives
    info.entry_guards = frozenset(
        fact for alternative in alternatives for fact in alternative
    )
    info.ensures_facts = _event_facts_guaranteed(extractor, node)
    info.is_context_manager = any(
        dotted_name(
            decorator.func if isinstance(decorator, ast.Call) else decorator
        ).rsplit(".", 1)[-1]
        in _CONTEXTMANAGER_DECORATORS
        for decorator in node.decorator_list
    )
