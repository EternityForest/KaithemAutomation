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
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .index import Collected, _receiver_key, dotted_name, resolve_lock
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
    has_yield: bool = False

    def acquire_keys(self) -> set[str]:
        return {entry.key for entry in self.held}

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
        return resolve_lock(self.collected.locks, key, self.info)

    def _is_unconditional_acquire(self, call: ast.Call) -> bool:
        """True when ``call`` is a bare ``.acquire()`` statement.

        Acquires used as conditions/guards (``if lock.acquire():``,
        ``if not lock.acquire(): raise``, ``while lock.acquire():``)
        are conditional: on the failure path nothing is held, so
        pushing them as unconditionally held manufactures leaks.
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

    def _walk_if(self, stmt: ast.If) -> None:
        snapshot = self.state.snapshot_held()
        negated_keys = self._guard_acquire_keys(stmt.test, negated=True)
        positive_keys = self._guard_acquire_keys(stmt.test, negated=False)
        self.walk_expr(stmt.test)
        # Failure guard: ``if not lock.acquire(): raise`` runs with
        # nothing held — suppress the guarded lock inside the body.
        if negated_keys:
            self.state.suppressed_keys_stack.append(
                frozenset(negated_keys)
            )
        self.walk_body(stmt.body)
        if negated_keys:
            self.state.suppressed_keys_stack.pop()
        # A conditional acquire held inside the body does not
        # unconditionally hold after the if (and the failure path
        # holds nothing): restore the pre-if held set.
        self.state.restore_held(snapshot)
        self.walk_body(stmt.orelse)
        self.state.restore_held(snapshot)

    def _walk_while(self, stmt: ast.While) -> None:
        snapshot = self.state.snapshot_held()
        positive_keys = self._guard_acquire_keys(stmt.test, negated=False)
        negated_keys = self._guard_acquire_keys(stmt.test, negated=True)
        self.walk_expr(stmt.test)
        if positive_keys:
            # ``while lock.acquire():`` body runs with the lock held.
            self.walk_body(stmt.body)
            self.state.restore_held(snapshot)
        elif negated_keys:
            self.state.suppressed_keys_stack.append(
                frozenset(negated_keys)
            )
            self.walk_body(stmt.body)
            self.state.suppressed_keys_stack.pop()
            self.state.restore_held(snapshot)
        else:
            self.walk_body(stmt.body)
            self.state.restore_held(snapshot)
        self.walk_body(stmt.orelse)

    def _guard_acquire_keys(
        self, test: ast.expr, negated: bool
    ) -> set[str]:
        """Lock keys acquired by ``test`` under the given polarity.

        ``lock.acquire()`` is positive, ``not lock.acquire()`` /
        ``lock.acquire() == False`` are negated forms.
        """
        keys: set[str] = set()
        stack: list[tuple[ast.expr, bool]] = [(test, negated)]
        seen: set[int] = set()
        while stack:
            node, want_negated = stack.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            if isinstance(node, ast.UnaryOp) and isinstance(
                node.op, ast.Not
            ):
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
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "acquire"
                ):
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
                self._emit("acquire", call, lock=lock)
                if self._is_unconditional_acquire(call):
                    self.state.push_acquire(
                        lock.key, self._acquire_origin()
                    )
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
        child._parent = node  # type: ignore[attr-defined]
        _annotate_parents(child)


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
    info.is_context_manager = any(
        dotted_name(
            decorator.func if isinstance(decorator, ast.Call) else decorator
        ).rsplit(".", 1)[-1]
        in _CONTEXTMANAGER_DECORATORS
        for decorator in node.decorator_list
    )
