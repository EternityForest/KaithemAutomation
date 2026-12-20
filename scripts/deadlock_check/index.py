# SPDX-License-Identifier: GPL-3.0-or-later
"""AST extraction: lock registry, functions, and per-function events.

Recognition is deliberately name-based (no imports required), like the
companion ``route_taint`` analyser:

* A lock is created where a constructor call matches a
  :class:`~deadlock_check.config.LockPattern`.  The variable that
  receives it (plain name, ``self.attr``, ``obj.attr``, subscript-free
  assignments) becomes its identity.  ``self.attr`` identities are
  scoped by the enclosing class (``<path>:<Class>::self.attr``) so a
  ``threading.Lock`` in one class cannot silently turn a
  ``threading.RLock`` in another into a non-reentrant lock; usages
  resolve to the scoped identity when the enclosing class is known
  and fall back to the bare receiver key otherwise.  Annotations
  alone (``self._lock: threading.Lock``) register the identity as
  ``unknown`` kind until a constructor refines it.
* ``with <expr>:`` / ``async with`` where ``<expr>`` resolves to a
  known lock identity is an acquire/release pair.  ``async with`` on a
  sync lock is still an acquire (it will be flagged as await-under-lock
  hazards elsewhere, not here).
* ``<lock>.acquire()`` / ``.release()`` / ``await <lock>.acquire()`` /
  context-manager ``__enter__``/``__exit__`` calls are events.
* ``<expr>.join(...)`` (configurable), ``<expr>.result(...)``
  (configurable bridge methods), ``Event.wait()`` and
  ``Queue.get()`` are blocking events.

Unresolved ``with`` targets are ignored: treating every context
manager as a lock would drown the report in false positives.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import override

from . import model
from .config import Config, LockPattern
from .model import FunctionInfo, LockId, Site

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

_ACQUIRE = "acquire"
_RELEASE = "release"


def dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    current: ast.AST | None = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    elif isinstance(current, ast.Call):
        parts.append(dotted_name(current.func))
    elif isinstance(current, ast.Subscript):
        parts.append(dotted_name(current.value))
    parts.reverse()
    return ".".join(parts)


@dataclass
class Collected:
    functions: dict[str, FunctionInfo] = field(default_factory=dict)
    locks: dict[str, LockId] = field(default_factory=dict)
    lock_sites: dict[str, Site] = field(default_factory=dict)
    # ``threading.local()`` / ``threading.Event()`` variables, keyed
    # with the same scoping as locks.  Their attributes / set state
    # are the thread-local reentry guards the walker models as facts.
    tls_vars: dict[str, Site] = field(default_factory=dict)
    event_vars: dict[str, Site] = field(default_factory=dict)
    # Import records ``(from_path, module, local_name, orig_name)``
    # and resolved aliases ``(from_path, local_name) -> scoped key``
    # for lock/TLS/Event variables imported from another scanned
    # module (third-party / cross-module mediation).
    import_records: list[tuple[Path, str, str, str]] = field(
        default_factory=list
    )
    var_aliases: dict[tuple[Path, str], str] = field(default_factory=dict)
    # Thread pools: variable -> target function names (simple names)
    thread_targets: dict[str, set[str]] = field(default_factory=dict)
    entry_decorators: set[str] = field(default_factory=set)


def _site(path: Path, node: ast.AST) -> Site:
    return Site(
        path, getattr(node, "lineno", 0), getattr(node, "col_offset", 0)
    )


def _literal_keywords(call: ast.Call) -> dict[str, object]:
    values: dict[str, object] = {}
    for keyword in call.keywords:
        if keyword.arg is None:
            continue
        if isinstance(keyword.value, ast.Constant):
            values[keyword.arg] = keyword.value.value
    return values


def _receiver_key(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _receiver_key(node.value)
        if base is not None:
            return f"{base}.{node.attr}"
        return None
    if isinstance(node, ast.Subscript):
        base = _receiver_key(node.value)
        if base is not None:
            return f"{base}[]"
        return None
    return None


def scoped_receiver_key(
    key: str | None, class_stack: list[str], path: Path
) -> str | None:
    """Scope a receiver key to its owning class or module-global file.

    Two unrelated classes using ``self.lock`` must not share a lock
    identity: merging them ANDs their reentrancy, so an ``RLock`` in
    one class is reported as a non-reentrant ``Lock`` merely because
    another class uses ``Lock``.  The same applies to module globals
    (``lock = threading.Lock()`` in one module must not poison an
    ``RLock`` named ``lock`` in another).  Bare names and ``self.*``
    resolve by file + class scope; ``obj.attr`` receivers are
    returned unchanged (their owning type is unknown name-based).
    """
    if key is None:
        return None
    if key.startswith("self."):
        if not class_stack:
            return key
        return f"{path}:{'.'.join(class_stack)}::{key}"
    if "." not in key and "[]" not in key:
        # Bare name (module global or local).  Scope by file so
        # same-named globals in different modules stay distinct.
        return f"{path}::{key}"
    return key


def resolve_lock(
    locks: dict[str, LockId], key: str | None, info: FunctionInfo | None
) -> LockId | None:
    """Look up ``key`` preferring the scoped identity.

    ``info`` carries the enclosing function (``path`` + ``qname``);
    the class qualname is recovered from the qname suffix.  Falls
    back to the bare key when no scoped identity is registered.
    """
    if key is None:
        return None
    if info is not None:
        studly = key.startswith("self.") or (
            "." not in key and "[]" not in key
        )
        if studly:
            qname_parts = info.qname.split(":", 1)[-1].rsplit(".", 1)[0]
            candidates = []
            if key.startswith("self."):
                candidates.append(f"{info.path}:{qname_parts}::{key}")
            candidates.append(f"{info.path}::{key}")
            for scoped in candidates:
                found = locks.get(scoped)
                if found is not None:
                    return found
    return locks.get(key)


def resolve_var(
    registry: dict[str, Site], key: str | None, info: FunctionInfo | None
) -> str | None:
    """Resolve a TLS/Event receiver key to its registered scoped key."""
    if key is None:
        return None
    if info is not None:
        studly = key.startswith("self.") or (
            "." not in key and "[]" not in key
        )
        if studly:
            qname_parts = info.qname.split(":", 1)[-1].rsplit(".", 1)[0]
            candidates = []
            if key.startswith("self."):
                candidates.append(f"{info.path}:{qname_parts}::{key}")
            candidates.append(f"{info.path}::{key}")
            for scoped in candidates:
                if scoped in registry:
                    return scoped
    return key if key in registry else None


def resolve_import_aliases(collected: Collected) -> None:
    """Populate ``var_aliases`` from import records.

    ``from app import y_lock`` in file F resolves to the scoped key
    registered for ``y_lock`` in the scanned file whose module name
    (basename without suffix, or dotted tail) matches ``app``.
    Ambiguous basenames (several scanned files with the same stem)
    resolve to the first sorted candidate — name-based analysis
    cannot do better without full import resolution.
    """
    # Scoped keys are ``<path>::<name>`` (module globals) — index by
    # file stem and by bare name for TLS/Event/lock registries.
    by_stem_and_name: dict[tuple[str, str], str] = {}
    stem_paths: dict[str, list[Path]] = {}
    all_keys = (
        list(collected.locks)
        + list(collected.tls_vars)
        + list(collected.event_vars)
    )
    for key in all_keys:
        if "::" not in key:
            continue
        head, _, tail = key.rpartition("::")
        # head is ``<path>`` or ``<path>:<Class>``
        file_part = head.rsplit(":", 1)[0] if ":" in head else head
        stem = Path(file_part).stem
        stem_paths.setdefault(stem, []).append(Path(file_part))
        by_stem_and_name.setdefault((stem, tail), key)
    for path, module, local, orig in collected.import_records:
        if not module:
            continue
        stem = module.rsplit(".", 1)[-1]
        # Direct global: ``<stemfile>::<orig>``
        candidates = [
            p for p in stem_paths.get(stem, [])
        ]
        resolved: str | None = None
        for candidate in sorted(candidates, key=str):
            key = by_stem_and_name.get((stem, orig))
            # Verify the key actually belongs to the candidate file.
            if key is not None and key.startswith(f"{candidate}::"):
                resolved = key
                break
            if key is not None and f"{candidate}:" in key:
                resolved = key
                break
        if resolved is None:
            resolved = by_stem_and_name.get((stem, orig))
        if resolved is not None:
            collected.var_aliases[(path, local)] = resolved


def _annotation_lock_kind(node: ast.AST, config: Config) -> LockPattern | None:
    dotted = dotted_name(node)
    if not dotted:
        return None
    for pattern in config.lock_patterns:
        if pattern.matches_class(dotted):
            return pattern
    return None


class _IndexVisitor(ast.NodeVisitor):
    def __init__(self, path: Path, config: Config, collected: Collected):
        self.path = path
        self.config = config
        self.collected = collected
        self.class_stack: list[str] = []
        self.function_stack: list[FunctionNode] = []

    # -- registration ---------------------------------------------------

    def _register_lock(self, key: str, pattern: LockPattern, site: Site):
        existing = self.collected.locks.get(key)
        kind = pattern.kind
        reentrant = pattern.reentrant
        if existing is not None and existing.kind != model.KIND_UNKNOWN:
            if existing.kind != kind:
                kind = model.KIND_UNKNOWN
            reentrant = existing.reentrant and reentrant
        self.collected.locks[key] = LockId(key, kind, reentrant)
        self.collected.lock_sites.setdefault(key, site)

    def _owning_key(self, key: str | None) -> str | None:
        return scoped_receiver_key(key, self.class_stack, self.path)

    def _register_from_call(
        self, call: ast.Call, targets: list[ast.AST]
    ) -> None:
        callee = dotted_name(call.func)
        site = _site(self.path, call)
        tail = callee.rsplit(".", 1)[-1]
        # threading.local() registries and threading.Event() done
        # flags: guard facts for the walker (name-based, like locks).
        if tail in {"local", "Event"}:
            registry = (
                self.collected.tls_vars
                if tail == "local"
                else self.collected.event_vars
            )
            for target in targets:
                for name_node in _target_names(target):
                    key = self._owning_key(_receiver_key(name_node))
                    if key is not None:
                        registry.setdefault(key, site)
            return
        pattern = self.config.match_lock(
            callee, _literal_keywords(call), len(call.args)
        )
        if pattern is None:
            return
        for target in targets:
            for name_node in _target_names(target):
                key = self._owning_key(_receiver_key(name_node))
                if key is not None:
                    self._register_lock(key, pattern, site)

    def _register_annotation(self, targets: list[ast.AST], ann: ast.AST):
        pattern = _annotation_lock_kind(ann, self.config)
        if pattern is None:
            return
        site = _site(self.path, ann)
        for target in targets:
            key = self._owning_key(_receiver_key(target))
            if key is not None and key not in self.collected.locks:
                self.collected.locks[key] = LockId(
                    key, model.KIND_UNKNOWN, pattern.reentrant
                )
                self.collected.lock_sites[key] = site

    # -- visitors ---------------------------------------------------------

    @override
    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.class_stack.append(node.name)
        self.generic_visit(node)
        self.class_stack.pop()

    @override
    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    @override
    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _visit_function(self, node: FunctionNode) -> None:
        qual = ".".join([*self.class_stack, node.name])
        qname = f"{self.path}:{qual}"
        info = FunctionInfo(
            qname=qname,
            name=node.name,
            path=self.path,
            line=node.lineno,
            col=node.col_offset,
            is_async=isinstance(node, ast.AsyncFunctionDef),
        )
        # @something.entry_point(...) decorates the lock: entering the
        # decorated function acquires that lock.  The decorator target
        # is matched by method name entry_point.
        entry_locks: list[LockId] = []
        for decorator in node.decorator_list:
            target = (
                decorator.func if isinstance(decorator, ast.Call) else decorator
            )
            dotted = dotted_name(target)
            tail = dotted.rsplit(".", 1)[-1]
            if tail in {
                "entry_point",
                "object_session_entry_point",
                "session_entry_point",
            }:
                base = dotted.rsplit(".", 1)[0] if "." in dotted else ""
                key = _receiver_key(
                    ast.parse(base, mode="eval").body
                    if base
                    else ast.Name(id="", ctx=ast.Load())
                )
                if key:
                    entry_locks.append(LockId(key))
                    self.collected.entry_decorators.add(key)
        info.entry_locks = tuple(entry_locks)
        self.collected.functions[qname] = info
        self.function_stack.append(node)
        self.generic_visit(node)
        self.function_stack.pop()

    @override
    def visit_Assign(self, node: ast.Assign) -> None:
        if isinstance(node.value, ast.Call):
            self._register_from_call(node.value, list(node.targets))
            self._register_thread_target(node.value, list(node.targets))
        self.generic_visit(node)

    @override
    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname or alias.name
            self.collected.import_records.append(
                (self.path, module, local, alias.name)
            )
        self.generic_visit(node)

    @override
    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._register_annotation([node.target], node.annotation)
        if isinstance(node.value, ast.Call):
            self._register_from_call(node.value, [node.target])
            self._register_thread_target(node.value, [node.target])
        self.generic_visit(node)

    def _register_thread_target(
        self, call: ast.Call, targets: list[ast.AST]
    ) -> None:
        callee = dotted_name(call.func)
        if callee.rsplit(".", 1)[-1] not in {"Thread", "Process"}:
            return
        names: set[str] = set()
        for keyword in call.keywords:
            if keyword.arg == "target":
                names |= _callable_names(keyword.value)
        for arg in call.args:
            names |= _callable_names(arg)
        if not names:
            return
        for target in targets:
            for name_node in _target_names(target):
                key = _receiver_key(name_node)
                if key is not None:
                    self.collected.thread_targets.setdefault(key, set()).update(
                        names
                    )


def _target_names(target: ast.AST):
    if isinstance(target, ast.Name | ast.Attribute):
        yield target
    elif isinstance(target, ast.Starred):
        yield from _target_names(target.value)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _target_names(element)


def _callable_names(node: ast.AST) -> set[str]:
    dotted = dotted_name(node)
    names: set[str] = set()
    if dotted:
        names.add(dotted.rsplit(".", 1)[-1])
        names.add(dotted)
    if isinstance(node, ast.Lambda):
        names.add("<lambda>")
    return names


def index_tree(
    tree: ast.Module,
    path: Path,
    config: Config,
    collected: Collected | None = None,
) -> Collected:
    if collected is None:
        collected = Collected()
    _IndexVisitor(path, config, collected).visit(tree)
    return collected


def collect_files(
    roots: list[Path], config: Config | None = None
) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        if root.is_dir():
            for candidate in sorted(root.rglob("*.py")):
                parts = set(candidate.parts)
                if parts & {
                    "thirdparty",
                    "__pycache__",
                    ".venv",
                    "node_modules",
                }:
                    continue
                # Exclude globs apply to directory walks only;
                # explicitly-passed files are always analysed.
                if config is not None and config.is_excluded(candidate):
                    continue
                files.append(candidate)
        elif root.suffix == ".py":
            files.append(root)
    return files
