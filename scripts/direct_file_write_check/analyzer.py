# SPDX-License-Identifier: GPL-3.0-or-later
"""Detect direct writes to constant (non-atomic) file paths.

Writing in place (``open(path, "w")``, ``Path.write_text()``,
``os.open(path, O_TRUNC)``, ...) to a path that is the same on every
run is not atomic: a crash or power loss mid-write leaves a partial
file at the canonical location.  The safe pattern is to write a
temporary file in the same directory and ``os.replace()`` it over
the destination.

This checker flags direct non-append writes whose path it can prove
is *constant at runtime* — the same value for the lifetime of the
module, class, or instance:

* string literals and path constructions from stable parts
  (``os.path.join``, ``Path(...) / "name"``, ``+``, ``%``, f-strings)
  where every variable part is itself stable;
* module globals and class attributes that are only ever assigned
  stable values (and never reassigned elsewhere or ``AugAssign``ed);
* instance attributes (``self.path``) whose every assignment in the
  class happens in ``__init__`` with a stable value — ``__init__``
  parameters count as stable atoms there, so
  ``self.path = os.path.join(foo, "boottime")`` qualifies;
* function locals whose every assignment is stable.

Not stable: function parameters (outside ``__init__``), call results
(including ``tempfile`` products, so temp-file-then-rename code is
not flagged), subscripts, ``os.environ`` lookups, and attributes of
objects other than ``self``/a module class/imported names.

Analysis is flow-insensitive within a scope (a name is stable only
if *all* its assignments are) and resolves names within the file;
imported names are treated as stable atoms.  Append modes are
excluded.  A write is also suppressed when the path it writes is
the source of an ``os.replace``/``os.rename``/``Path.replace``/
``shutil.move`` in the same function (the ``dest + ".tmp"`` idiom).

Waive a finding with::

    # pragma: allow-direct-constant-file-write
"""

from __future__ import annotations

import ast
import fnmatch
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .model import Finding, Site

CODE = "DIRECT_CONSTANT_WRITE"
PARSE_CODE = "PARSE_ERROR"
PRAGMA = "allow-direct-constant-file-write"
DEFAULT_EXCLUDE = ("test_*.py", "conftest.py", "*/tests/*")

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

_PATH_CLASSES = {
    "Path",
    "PurePath",
    "PurePosixPath",
    "PureWindowsPath",
    "PosixPath",
    "WindowsPath",
}
_STRING_FUNCS = {
    "expanduser",
    "expandvars",
    "abspath",
    "normpath",
    "realpath",
    "dirname",
}
_DATACLASS_DECORATORS = {"dataclass", "define", "attrs", "kw_only"}
_NON_FIELD_ANNOTATIONS = {"ClassVar", "InitVar"}


def _dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    current: ast.AST | None = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    elif isinstance(current, ast.Call):
        base = _dotted_name(current.func)
        if base:
            parts.append(base)
    parts.reverse()
    return ".".join(parts)


def _tail(dotted: str) -> str:
    return dotted.rsplit(".", 1)[-1] if dotted else ""


def _all_stable(
    values: Iterator[bool],
) -> bool:
    return all(values)


def _has_pragma(lines: list[str], start: int, end: int) -> bool:
    lo = max(0, start - 2)
    hi = min(len(lines), end)
    return any(PRAGMA in lines[idx] for idx in range(lo, hi))


# -- scope collection -------------------------------------------------------
#
# An assignment entry is an RHS expression, or None for a "poison"
# binding (loop/with targets, deletions, AugAssign, unpacking from an
# unknown shape, ...).  A name can only be stable when it has at
# least one entry and every entry is a stable expression.


@dataclass
class _ScopeData:
    assignments: dict[str, list[ast.expr | None]] = field(default_factory=dict)
    imports: set[str] = field(default_factory=set)
    globals_declared: set[str] = field(default_factory=set)
    nonlocals_declared: set[str] = field(default_factory=set)
    annotated: set[str] = field(default_factory=set)

    def bind(self, name: str, value: ast.expr | None) -> None:
        self.assignments.setdefault(name, []).append(value)


def _target_names(target: ast.expr) -> list[str]:
    names: list[str] = []
    if isinstance(target, ast.Name):
        names.append(target.id)
    elif isinstance(target, ast.Starred):
        names.extend(_target_names(target.value))
    elif isinstance(target, ast.Tuple | ast.List):
        for elt in target.elts:
            names.extend(_target_names(elt))
    return names


def _bind_target(
    data: _ScopeData,
    target: ast.expr,
    value: ast.expr | None,
) -> None:
    if isinstance(target, ast.Name):
        data.bind(target.id, value)
    elif isinstance(target, ast.Tuple | ast.List):
        elts = target.elts
        if (
            isinstance(value, ast.Tuple | ast.List)
            and len(value.elts) == len(elts)
            and not any(isinstance(elt, ast.Starred) for elt in elts)
        ):
            for elt, sub_value in zip(elts, value.elts):
                _bind_target(data, elt, sub_value)
        else:
            for name in _target_names(target):
                data.bind(name, None)
    elif isinstance(target, ast.Starred):
        for name in _target_names(target.value):
            data.bind(name, None)


def _scan_walrus(data: _ScopeData, node: ast.AST) -> None:
    """Record ``:=`` bindings in this scope (skipping nested scopes)."""

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.NamedExpr):
            _bind_target(data, node.target, node.value)
        for child in ast.iter_child_nodes(node):
            if isinstance(
                child,
                ast.FunctionDef
                | ast.AsyncFunctionDef
                | ast.ClassDef
                | ast.Lambda,
            ):
                continue
            visit(child)

    visit(node)


def _is_field_annotation(annotation: ast.expr) -> bool:
    target = (
        annotation.value
        if isinstance(annotation, ast.Subscript)
        else annotation
    )
    return _tail(_dotted_name(target)) not in _NON_FIELD_ANNOTATIONS


def _collect_scope(stmts: list[ast.stmt]) -> _ScopeData:
    data = _ScopeData()

    def visit_list(body: list[ast.stmt]) -> None:
        for stmt in body:
            visit_stmt(stmt)

    def visit_stmt(stmt: ast.stmt) -> None:
        if isinstance(
            stmt,
            ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
        ):
            data.bind(stmt.name, None)
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Nonlocal):
                    for name in sub.names:
                        data.bind(name, None)
            for decorator in stmt.decorator_list:
                _scan_walrus(data, decorator)
            if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                for default in stmt.args.defaults:
                    _scan_walrus(data, default)
                for default in stmt.args.kw_defaults:
                    if default is not None:
                        _scan_walrus(data, default)
            return
        _scan_walrus(data, stmt)
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                _bind_target(data, target, stmt.value)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name):
                if _is_field_annotation(stmt.annotation):
                    data.annotated.add(stmt.target.id)
            if stmt.value is not None:
                _bind_target(data, stmt.target, stmt.value)
        elif isinstance(stmt, ast.AugAssign):
            _bind_target(data, stmt.target, None)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                data.imports.add(bound)
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name != "*":
                    data.imports.add(alias.asname or alias.name)
        elif isinstance(stmt, ast.Global):
            data.globals_declared.update(stmt.names)
        elif isinstance(stmt, ast.Nonlocal):
            data.nonlocals_declared.update(stmt.names)
            for name in stmt.names:
                data.bind(name, None)
        elif isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                _bind_target(data, target, None)
        elif isinstance(stmt, ast.For | ast.AsyncFor):
            _bind_target(data, stmt.target, None)
            visit_list(stmt.body)
            visit_list(stmt.orelse)
        elif isinstance(stmt, ast.With | ast.AsyncWith):
            for item in stmt.items:
                if item.optional_vars is not None:
                    _bind_target(data, item.optional_vars, None)
            visit_list(stmt.body)
        elif isinstance(stmt, ast.Try | ast.TryStar):
            visit_list(stmt.body)
            for handler in stmt.handlers:
                if handler.name:
                    data.bind(handler.name, None)
                visit_list(handler.body)
            visit_list(stmt.orelse)
            visit_list(stmt.finalbody)
        elif isinstance(stmt, ast.If | ast.While):
            visit_list(stmt.body)
            visit_list(stmt.orelse)
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                for sub in ast.walk(case.pattern):
                    if isinstance(sub, ast.MatchAs) and sub.name:
                        data.bind(sub.name, None)
                    elif isinstance(sub, ast.MatchStar) and sub.name:
                        data.bind(sub.name, None)
                    elif isinstance(sub, ast.MatchMapping) and sub.rest:
                        data.bind(sub.rest, None)
                visit_list(case.body)
        else:
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.stmt):
                    visit_stmt(child)

    visit_list(stmts)
    return data


def _function_params(
    node: FunctionNode | ast.Lambda,
) -> set[str]:
    params = {
        arg.arg
        for arg in (
            node.args.posonlyargs + node.args.args + node.args.kwonlyargs
        )
    }
    if node.args.vararg:
        params.add(node.args.vararg.arg)
    if node.args.kwarg:
        params.add(node.args.kwarg.arg)
    return params


def _self_name(node: FunctionNode) -> str | None:
    positional = node.args.posonlyargs + node.args.args
    return positional[0].arg if positional else None


# -- collected scopes -------------------------------------------------------


@dataclass
class _ClassInfo:
    node: ast.ClassDef
    name: str
    decorators: set[str]
    assignments: dict[str, list[ast.expr | None]]
    annotated: set[str]
    methods: list[FunctionNode]
    # attr -> [(enclosing method name, RHS or None for AugAssign)]
    self_assignments: dict[str, list[tuple[str, ast.expr | None]]] = field(
        default_factory=dict
    )

    @property
    def is_dataclass_like(self) -> bool:
        return bool(self.decorators & _DATACLASS_DECORATORS)


@dataclass
class _FunctionInfo:
    node: FunctionNode
    name: str
    class_info: _ClassInfo | None
    effective_self_name: str | None
    is_init_method: bool
    params: set[str]
    assignments: dict[str, list[ast.expr | None]]
    imports: set[str]
    globals_declared: set[str]
    nonlocals_declared: set[str]
    stable_locals: set[str] = field(default_factory=set)
    rename_source_keys: set[tuple[str, ...]] = field(default_factory=set)


@dataclass
class _ScanContext:
    function: _FunctionInfo | None = None
    class_info: _ClassInfo | None = None
    self_name: str | None = None
    allow_params: bool = False
    in_class_body: bool = False
    shadow: frozenset[str] = frozenset()


class _FileAnalyzer:
    """Analyse one parsed file."""

    def __init__(self, source: str, path: Path, tree: ast.Module):
        self.source = source
        self.path = path
        self.lines = source.splitlines()
        self.tree = tree
        module_data = _collect_scope(tree.body)
        self.module_assignments = module_data.assignments
        self.module_imports = module_data.imports
        self.global_poison = {
            name
            for sub in ast.walk(tree)
            if isinstance(sub, ast.Global)
            for name in sub.names
        }
        self.from_os: dict[str, str] = {}
        self.from_shutil: dict[str, str] = {}
        for sub in ast.walk(tree):
            if isinstance(sub, ast.ImportFrom) and sub.module == "os":
                for alias in sub.names:
                    self.from_os[alias.asname or alias.name] = alias.name
            elif isinstance(sub, ast.ImportFrom) and sub.module == "shutil":
                for alias in sub.names:
                    self.from_shutil[alias.asname or alias.name] = alias.name
        self.classes: list[_ClassInfo] = []
        self.class_by_node: dict[int, _ClassInfo] = {}
        for sub in ast.walk(tree):
            if isinstance(sub, ast.ClassDef):
                info = self._build_class(sub)
                self.classes.append(info)
                self.class_by_node[id(sub)] = info
        self.functions: list[_FunctionInfo] = []
        self.function_by_node: dict[int, _FunctionInfo] = {}
        self._collect_functions()
        self.stable_globals: set[str] = set()
        self.class_stable: dict[int, set[str]] = {
            id(info): set() for info in self.classes
        }
        self.self_stable: dict[int, set[str]] = {
            id(info): set() for info in self.classes
        }
        self.module_rename_keys: set[tuple[str, ...]] = set()

    # -- collection ---------------------------------------------------------

    def _build_class(self, node: ast.ClassDef) -> _ClassInfo:
        data = _collect_scope(node.body)
        decorators = {
            _tail(
                _dotted_name(deco.func if isinstance(deco, ast.Call) else deco)
            )
            for deco in node.decorator_list
        }
        methods = [
            child
            for child in node.body
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
        ]
        info = _ClassInfo(
            node=node,
            name=node.name,
            decorators=decorators,
            assignments=data.assignments,
            annotated=data.annotated,
            methods=methods,
        )

        def bind_self(
            target: ast.expr,
            value: ast.expr | None,
            method_name: str,
            self_name: str,
        ) -> None:
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == self_name
            ):
                entries = info.self_assignments.setdefault(target.attr, [])
                entries.append((method_name, value))
            elif isinstance(target, ast.Tuple | ast.List):
                elts = target.elts
                if (
                    isinstance(value, ast.Tuple | ast.List)
                    and len(value.elts) == len(elts)
                    and not any(isinstance(elt, ast.Starred) for elt in elts)
                ):
                    for elt, sub_value in zip(elts, value.elts):
                        bind_self(elt, sub_value, method_name, self_name)
                else:
                    for elt in elts:
                        bind_self(elt, None, method_name, self_name)

        for method in methods:
            self_name = _self_name(method) or "self"
            for sub in ast.walk(method):
                if isinstance(sub, ast.Assign):
                    for target in sub.targets:
                        bind_self(target, sub.value, method.name, self_name)
                elif isinstance(sub, ast.AnnAssign):
                    bind_self(sub.target, sub.value, method.name, self_name)
                elif isinstance(sub, ast.AugAssign):
                    bind_self(sub.target, None, method.name, self_name)
        return info

    def _collect_functions(self) -> None:
        def visit(
            node: ast.AST,
            class_info: _ClassInfo | None,
            inherited_self: str | None,
        ) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.ClassDef):
                    visit(
                        child,
                        self.class_by_node.get(id(child)),
                        None,
                    )
                elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                    own_self = _self_name(child)
                    effective_self = own_self or inherited_self
                    is_direct_method = (
                        isinstance(node, ast.ClassDef)
                        and class_info is not None
                    )
                    data = _collect_scope(child.body)
                    info = _FunctionInfo(
                        node=child,
                        name=child.name,
                        class_info=class_info,
                        effective_self_name=effective_self,
                        is_init_method=bool(
                            is_direct_method and child.name == "__init__"
                        ),
                        params=_function_params(child),
                        assignments=data.assignments,
                        imports=data.imports,
                        globals_declared=data.globals_declared,
                        nonlocals_declared=data.nonlocals_declared,
                    )
                    self.functions.append(info)
                    self.function_by_node[id(child)] = info
                    visit(child, class_info, effective_self)
                else:
                    visit(child, class_info, inherited_self)

        visit(self.tree, None, None)

    def _lookup_class(
        self, name: str, preferred: _ClassInfo | None
    ) -> _ClassInfo | None:
        candidates = [info for info in self.classes if info.name == name]
        if preferred is not None and preferred in candidates:
            return preferred
        return candidates[0] if candidates else None

    # -- stability proof -----------------------------------------------------

    def _name_is_stable(
        self,
        name: str,
        module_stable: set[str],
        class_stable: dict[int, set[str]],
        *,
        function: _FunctionInfo | None,
        class_info: _ClassInfo | None,
        local_stable: set[str] | frozenset[str],
        allow_params: bool,
        class_scope: bool,
        shadow: frozenset[str],
    ) -> bool:
        if name in shadow:
            return False
        if name == "__file__":
            return True
        if function is not None:
            if name in function.nonlocals_declared:
                return False
            if name not in function.globals_declared:
                is_local = (
                    name in function.assignments or name in function.params
                )
                if is_local:
                    if name in local_stable:
                        return True
                    return bool(
                        allow_params
                        and name in function.params
                        and name not in function.assignments
                    )
                if name in function.imports:
                    return True
        if (
            class_scope
            and class_info is not None
            and name in class_stable.get(id(class_info), set())
        ):
            return True
        if name in module_stable:
            return True
        if name in self.module_assignments:
            return False
        return name in self.module_imports

    def _is_local_name(self, name: str, function: _FunctionInfo | None) -> bool:
        return function is not None and (
            name in function.assignments or name in function.params
        )

    def _stable(
        self,
        node: ast.AST,
        module_stable: set[str],
        class_stable: dict[int, set[str]],
        self_stable: dict[int, set[str]],
        *,
        function: _FunctionInfo | None = None,
        class_info: _ClassInfo | None = None,
        self_name: str | None = None,
        local_stable: set[str] | frozenset[str] = frozenset(),
        allow_params: bool = False,
        class_scope: bool = False,
        shadow: frozenset[str] = frozenset(),
    ) -> bool:
        def recurse(child: ast.AST) -> bool:
            return self._stable(
                child,
                module_stable,
                class_stable,
                self_stable,
                function=function,
                class_info=class_info,
                self_name=self_name,
                local_stable=local_stable,
                allow_params=allow_params,
                class_scope=class_scope,
                shadow=shadow,
            )

        if isinstance(node, ast.Constant):
            return isinstance(node.value, str | bytes)
        if isinstance(node, ast.Name):
            return self._name_is_stable(
                node.id,
                module_stable,
                class_stable,
                function=function,
                class_info=class_info,
                local_stable=local_stable,
                allow_params=allow_params,
                class_scope=class_scope,
                shadow=shadow,
            )
        if isinstance(node, ast.Attribute):
            value = node.value
            if (
                class_info is not None
                and self_name
                and isinstance(value, ast.Name)
                and value.id == self_name
            ):
                return node.attr in self_stable.get(
                    id(class_info), set()
                ) or node.attr in class_stable.get(id(class_info), set())
            if isinstance(value, ast.Name) and not self._is_local_name(
                value.id, function
            ):
                klass = self._lookup_class(value.id, class_info)
                if klass is not None:
                    return node.attr in class_stable.get(id(klass), set())
            return recurse(value)
        if isinstance(node, ast.Call):
            return self._call_is_stable(
                node,
                module_stable,
                class_stable,
                self_stable,
                function=function,
                class_info=class_info,
                self_name=self_name,
                local_stable=local_stable,
                allow_params=allow_params,
                class_scope=class_scope,
                shadow=shadow,
            )
        if isinstance(node, ast.BinOp):
            return (
                isinstance(node.op, ast.Add | ast.Mod | ast.Div)
                and recurse(node.left)
                and recurse(node.right)
            )
        if isinstance(node, ast.JoinedStr):
            return _all_stable(recurse(v) for v in node.values)
        if isinstance(node, ast.FormattedValue):
            return recurse(node.value) and (
                node.format_spec is None or recurse(node.format_spec)
            )
        if isinstance(node, ast.IfExp):
            return recurse(node.body) and recurse(node.orelse)
        if isinstance(node, ast.BoolOp):
            return _all_stable(recurse(v) for v in node.values)
        if isinstance(node, ast.Tuple | ast.List | ast.Set):
            return _all_stable(recurse(e) for e in node.elts)
        if isinstance(node, ast.Starred):
            return recurse(node.value)
        if isinstance(node, ast.NamedExpr):
            return recurse(node.value)
        return False

    def _call_is_stable(
        self,
        node: ast.Call,
        module_stable: set[str],
        class_stable: dict[int, set[str]],
        self_stable: dict[int, set[str]],
        *,
        function: _FunctionInfo | None,
        class_info: _ClassInfo | None,
        self_name: str | None,
        local_stable: set[str] | frozenset[str],
        allow_params: bool,
        class_scope: bool,
        shadow: frozenset[str],
    ) -> bool:
        def recurse(child: ast.AST) -> bool:
            return self._stable(
                child,
                module_stable,
                class_stable,
                self_stable,
                function=function,
                class_info=class_info,
                self_name=self_name,
                local_stable=local_stable,
                allow_params=allow_params,
                class_scope=class_scope,
                shadow=shadow,
            )

        args_ok = _all_stable(recurse(arg) for arg in node.args) and (
            _all_stable(recurse(kw.value) for kw in node.keywords)
        )
        dotted = _dotted_name(node.func)
        tail = _tail(dotted)
        if tail == "join" and (
            isinstance(node.func, ast.Name) or "path" in dotted
        ):
            return bool(node.args) and args_ok
        if tail in _PATH_CLASSES:
            return args_ok
        if isinstance(node.func, ast.Name) and tail == "str":
            return args_ok
        if tail in _STRING_FUNCS and (
            isinstance(node.func, ast.Name) or "path" in dotted
        ):
            return bool(node.args) and args_ok
        if isinstance(node.func, ast.Attribute):
            receiver_ok = recurse(node.func.value)
            if tail == "joinpath":
                return receiver_ok and args_ok
            if tail in {"with_name", "with_suffix", "with_stem"}:
                return receiver_ok and args_ok
            if tail == "format":
                return receiver_ok and args_ok
        return False

    def _compute_local_stable(
        self,
        info: _FunctionInfo,
        module_stable: set[str],
        class_stable: dict[int, set[str]],
        self_stable: dict[int, set[str]],
    ) -> set[str]:
        stable: set[str] = set()
        allow_params = info.is_init_method
        for _round in range(len(info.assignments) + 2):
            changed = False
            for name, entries in info.assignments.items():
                if (
                    name in stable
                    or name in info.globals_declared
                    or name in info.nonlocals_declared
                ):
                    continue
                if entries and _all_stable(
                    entry is not None
                    and self._stable(
                        entry,
                        module_stable,
                        class_stable,
                        self_stable,
                        function=info,
                        class_info=info.class_info,
                        self_name=info.effective_self_name,
                        local_stable=stable,
                        allow_params=allow_params,
                    )
                    for entry in entries
                ):
                    stable.add(name)
                    changed = True
            if not changed:
                break
        return stable

    def _compute_stable_sets(self) -> None:
        module_stable: set[str] = set()
        class_stable: dict[int, set[str]] = {
            id(info): set() for info in self.classes
        }
        self_stable: dict[int, set[str]] = {
            id(info): set() for info in self.classes
        }
        total = (
            len(self.module_assignments)
            + sum(
                len(info.assignments) + len(info.self_assignments)
                for info in self.classes
            )
            + 10
        )
        for _round in range(total):
            next_module = {
                name
                for name, entries in self.module_assignments.items()
                if name not in self.global_poison
                and entries
                and _all_stable(
                    entry is not None
                    and self._stable(
                        entry, module_stable, class_stable, self_stable
                    )
                    for entry in entries
                )
            }
            next_class: dict[int, set[str]] = {}
            for info in self.classes:
                current = class_stable[id(info)]
                next_class[id(info)] = {
                    name
                    for name, entries in info.assignments.items()
                    if entries
                    and _all_stable(
                        entry is not None
                        and self._stable(
                            entry,
                            module_stable,
                            class_stable,
                            self_stable,
                            class_info=info,
                            local_stable=current,
                            class_scope=True,
                        )
                        for entry in entries
                    )
                }
            next_self: dict[int, set[str]] = {}
            for info in self.classes:
                init_infos = [
                    self.function_by_node[id(method)]
                    for method in info.methods
                    if method.name == "__init__"
                    and id(method) in self.function_by_node
                ]
                init_locals = {
                    id(finfo): self._compute_local_stable(
                        finfo, module_stable, class_stable, self_stable
                    )
                    for finfo in init_infos
                }
                stable_attrs: set[str] = set()
                for attr, entries in info.self_assignments.items():
                    init_info = init_infos[0] if init_infos else None
                    if not entries or init_info is None:
                        continue
                    if _all_stable(
                        method_name == "__init__"
                        and rhs is not None
                        and self._stable(
                            rhs,
                            module_stable,
                            class_stable,
                            self_stable,
                            function=init_info,
                            class_info=info,
                            self_name=init_info.effective_self_name,
                            local_stable=init_locals.get(id(init_info), set()),
                            allow_params=True,
                        )
                        for method_name, rhs in entries
                    ):
                        stable_attrs.add(attr)
                if info.is_dataclass_like:
                    for attr in info.annotated:
                        entries = info.self_assignments.get(attr, [])
                        if _all_stable(
                            method_name == "__init__" and rhs is not None
                            for method_name, rhs in entries
                        ):
                            stable_attrs.add(attr)
                next_self[id(info)] = stable_attrs
            if (
                next_module == module_stable
                and next_class == class_stable
                and next_self == self_stable
            ):
                break
            module_stable = next_module
            class_stable = next_class
            self_stable = next_self
        self.stable_globals = module_stable
        self.class_stable = class_stable
        self.self_stable = self_stable
        for info in self.functions:
            info.stable_locals = self._compute_local_stable(
                info, module_stable, class_stable, self_stable
            )

    # -- constant mode / flags resolution ------------------------------------

    def _entries_const_string(
        self,
        entries: list[ast.expr | None],
        function: _FunctionInfo | None,
        class_info: _ClassInfo | None,
        self_name: str | None,
        seen: frozenset[tuple[str, str]],
    ) -> str | None:
        if not entries or any(entry is None for entry in entries):
            return None
        values: set[str] = set()
        for entry in entries:
            assert entry is not None
            value = self._const_string(
                entry, function, class_info, self_name, seen
            )
            if value is None:
                return None
            values.add(value)
        return values.pop() if len(values) == 1 else None

    def _const_string(
        self,
        node: ast.AST,
        function: _FunctionInfo | None = None,
        class_info: _ClassInfo | None = None,
        self_name: str | None = None,
        seen: frozenset[tuple[str, str]] = frozenset(),
    ) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self._const_string(
                node.left, function, class_info, self_name, seen
            )
            right = self._const_string(
                node.right, function, class_info, self_name, seen
            )
            if left is not None and right is not None:
                return left + right
            return None
        if isinstance(node, ast.Name):
            key = ("name", node.id)
            if key in seen:
                return None
            seen = seen | {key}
            if (
                function is not None
                and node.id in function.assignments
                and node.id not in function.globals_declared
            ):
                return self._entries_const_string(
                    function.assignments[node.id],
                    function,
                    class_info,
                    self_name,
                    seen,
                )
            if node.id in self.module_assignments:
                return self._entries_const_string(
                    self.module_assignments[node.id],
                    function,
                    class_info,
                    self_name,
                    seen,
                )
            return None
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            key = ("attr", f"{node.value.id}.{node.attr}")
            if key in seen:
                return None
            seen = seen | {key}
            if (
                class_info is not None
                and self_name
                and node.value.id == self_name
            ):
                entries = [
                    rhs
                    for _method, rhs in class_info.self_assignments.get(
                        node.attr, []
                    )
                ]
                return self._entries_const_string(
                    entries, function, class_info, self_name, seen
                )
            klass = self._lookup_class(node.value.id, class_info)
            if klass is not None:
                return self._entries_const_string(
                    klass.assignments.get(node.attr, []),
                    function,
                    class_info,
                    self_name,
                    seen,
                )
        return None

    def _const_int(
        self,
        node: ast.AST,
        seen: frozenset[str] = frozenset(),
    ) -> int | None:
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, int)
            and not isinstance(node.value, bool)
        ):
            return node.value
        if isinstance(node, ast.Attribute):
            value = getattr(os, node.attr, None)
            return value if isinstance(value, int) else None
        if isinstance(node, ast.Name):
            value = getattr(os, node.id, None)
            if isinstance(value, int):
                return value
            if node.id in seen or node.id not in self.module_assignments:
                return None
            values = {
                self._const_int(entry, seen | {node.id})
                for entry in self.module_assignments[node.id]
                if entry is not None
            }
            if len(self.module_assignments[node.id]) != len(values):
                return None
            return values.pop() if len(values) == 1 else None
        if isinstance(node, ast.BinOp):
            left = self._const_int(node.left, seen)
            right = self._const_int(node.right, seen)
            if left is None or right is None:
                return None
            if isinstance(node.op, ast.BitOr):
                return left | right
            if isinstance(node.op, ast.BitAnd):
                return left & right
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
            value = self._const_int(node.operand, seen)
            return ~value if value is not None else None
        return None

    def _mode_is_writable(
        self, mode_node: ast.expr | None, ctx: _ScanContext
    ) -> bool:
        if mode_node is None:
            return False
        mode = self._const_string(
            mode_node, ctx.function, ctx.class_info, ctx.self_name
        )
        if mode is None:
            return False
        return "a" not in mode and any(char in mode for char in "wx+")

    def _flags_are_writable(self, flags_node: ast.expr) -> bool:
        value = self._const_int(flags_node)
        if value is not None:
            if value & os.O_APPEND:
                return False
            accmode = getattr(os, "O_ACCMODE", os.O_WRONLY | os.O_RDWR)
            return bool(value & os.O_TRUNC) or bool(value & accmode)
        names = {
            sub.attr if isinstance(sub, ast.Attribute) else sub.id
            for sub in ast.walk(flags_node)
            if isinstance(sub, ast.Attribute | ast.Name)
        }
        if "O_APPEND" in names:
            return False
        return bool(names & {"O_WRONLY", "O_RDWR", "O_TRUNC"})

    # -- rename suppression ---------------------------------------------------

    def _path_key(
        self, node: ast.AST, self_name: str | None
    ) -> tuple[str, ...]:
        if isinstance(node, ast.Name):
            return ("name", node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if self_name and node.value.id == self_name:
                return ("self", node.attr)
            return ("attr", node.value.id, node.attr)
        return ("dump", ast.dump(node))

    def _rename_source_keys(
        self, root: ast.AST, self_name: str | None
    ) -> set[tuple[str, ...]]:
        keys: set[tuple[str, ...]] = set()
        for sub in ast.walk(root):
            if not isinstance(sub, ast.Call) or not sub.args:
                continue
            dotted = _dotted_name(sub.func)
            tail = _tail(dotted)
            source: ast.expr | None = None
            if dotted in {"os.replace", "os.rename", "shutil.move"}:
                source = sub.args[0]
            elif isinstance(sub.func, ast.Name) and (
                self.from_os.get(sub.func.id) in {"replace", "rename"}
                or self.from_shutil.get(sub.func.id) == "move"
            ):
                source = sub.args[0]
            elif tail in {"replace", "rename"} and isinstance(
                sub.func, ast.Attribute
            ):
                source = sub.func.value
            if source is not None:
                keys.add(self._path_key(source, self_name))
        return keys

    # -- sink scan -------------------------------------------------------------

    def _keyword_arg(self, node: ast.Call, *names: str) -> ast.expr | None:
        for keyword in node.keywords:
            if keyword.arg in names:
                return keyword.value
        return None

    def _resolution_stable(self, node: ast.AST, ctx: _ScanContext) -> bool:
        if ctx.function is not None:
            local_stable: set[str] | frozenset[str] = ctx.function.stable_locals
        elif ctx.in_class_body and ctx.class_info is not None:
            local_stable = self.class_stable.get(id(ctx.class_info), set())
        else:
            local_stable = frozenset()
        return self._stable(
            node,
            self.stable_globals,
            self.class_stable,
            self.self_stable,
            function=ctx.function,
            class_info=ctx.class_info,
            self_name=ctx.self_name,
            local_stable=local_stable,
            allow_params=ctx.allow_params,
            class_scope=ctx.in_class_body,
            shadow=ctx.shadow,
        )

    def _check_call(
        self,
        node: ast.Call,
        ctx: _ScanContext,
        findings: list[Finding],
    ) -> None:
        func = node.func
        dotted = _dotted_name(func)
        tail = _tail(dotted)
        path_node: ast.expr | None = None
        is_os_open = dotted == "os.open" or (
            isinstance(func, ast.Name) and self.from_os.get(func.id) == "open"
        )
        if is_os_open:
            path_node = (
                node.args[0]
                if node.args
                else self._keyword_arg(node, "path", "file")
            )
            flags_node = (
                node.args[1]
                if len(node.args) > 1
                else self._keyword_arg(node, "flags")
            )
            if flags_node is None or not self._flags_are_writable(flags_node):
                return
        elif isinstance(func, ast.Name) and func.id == "open":
            path_node = (
                node.args[0]
                if node.args
                else self._keyword_arg(node, "file", "path")
            )
            mode_node = (
                node.args[1]
                if len(node.args) > 1
                else self._keyword_arg(node, "mode")
            )
            if not self._mode_is_writable(mode_node, ctx):
                return
        elif isinstance(func, ast.Attribute) and tail == "open":
            if dotted in {"io.open", "builtins.open", "codecs.open"}:
                path_node = (
                    node.args[0]
                    if node.args
                    else self._keyword_arg(node, "file", "path")
                )
                mode_node = (
                    node.args[1]
                    if len(node.args) > 1
                    else self._keyword_arg(node, "mode")
                )
            else:
                path_node = func.value
                mode_node = (
                    node.args[0]
                    if node.args
                    else self._keyword_arg(node, "mode")
                )
            if not self._mode_is_writable(mode_node, ctx):
                return
        elif isinstance(func, ast.Attribute) and tail in {
            "write_text",
            "write_bytes",
        }:
            path_node = func.value
        else:
            return
        if path_node is None:
            return
        if not self._resolution_stable(path_node, ctx):
            return
        end_line = node.end_lineno or node.lineno
        if _has_pragma(self.lines, node.lineno, end_line):
            return
        rename_keys = (
            ctx.function.rename_source_keys
            if ctx.function is not None
            else self.module_rename_keys
        )
        if self._path_key(path_node, ctx.self_name) in rename_keys:
            return
        segment = ast.get_source_segment(self.source, node) or ""
        segment = " ".join(segment.split())[:100]
        findings.append(
            Finding(
                code=CODE,
                severity="error",
                message=("direct (non-atomic) write to a constant file path"),
                site=Site(self.path, node.lineno, node.col_offset),
                detail=(
                    f"{segment} -- write a temporary file in the same "
                    "directory and os.replace() it over the destination, "
                    "or waive with '# pragma: "
                    "allow-direct-constant-file-write'"
                ),
            )
        )

    def _scan(self, findings: list[Finding]) -> None:
        def visit(node: ast.AST, ctx: _ScanContext) -> None:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                for decorator in node.decorator_list:
                    visit(decorator, ctx)
                for default in node.args.defaults:
                    visit(default, ctx)
                for default in node.args.kw_defaults:
                    if default is not None:
                        visit(default, ctx)
                info = self.function_by_node.get(id(node))
                inner = _ScanContext(
                    function=info,
                    class_info=info.class_info if info else ctx.class_info,
                    self_name=(
                        info.effective_self_name if info else ctx.self_name
                    ),
                    allow_params=bool(info and info.is_init_method),
                    shadow=ctx.shadow,
                )
                for stmt in node.body:
                    visit(stmt, inner)
                return
            if isinstance(node, ast.ClassDef):
                for decorator in node.decorator_list:
                    visit(decorator, ctx)
                for base in node.bases:
                    visit(base, ctx)
                inner = _ScanContext(
                    class_info=self.class_by_node.get(id(node)),
                    in_class_body=True,
                    shadow=ctx.shadow,
                )
                for stmt in node.body:
                    visit(stmt, inner)
                return
            if isinstance(node, ast.Lambda):
                for default in node.args.defaults:
                    visit(default, ctx)
                for default in node.args.kw_defaults:
                    if default is not None:
                        visit(default, ctx)
                shadow = ctx.shadow | _function_params(node)
                visit(
                    node.body,
                    _ScanContext(
                        function=ctx.function,
                        class_info=ctx.class_info,
                        self_name=ctx.self_name,
                        allow_params=ctx.allow_params,
                        in_class_body=ctx.in_class_body,
                        shadow=frozenset(shadow),
                    ),
                )
                return
            if isinstance(
                node,
                ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp,
            ):
                shadow = set(ctx.shadow)
                for generator in node.generators:
                    shadow.update(_target_names(generator.target))
                inner = _ScanContext(
                    function=ctx.function,
                    class_info=ctx.class_info,
                    self_name=ctx.self_name,
                    allow_params=ctx.allow_params,
                    in_class_body=ctx.in_class_body,
                    shadow=frozenset(shadow),
                )
                for child in ast.iter_child_nodes(node):
                    visit(child, inner)
                return
            if isinstance(node, ast.Call):
                self._check_call(node, ctx, findings)
            for child in ast.iter_child_nodes(node):
                visit(child, ctx)

        visit(self.tree, _ScanContext())

    def analyze(self) -> list[Finding]:
        self._compute_stable_sets()
        for info in self.functions:
            info.rename_source_keys = self._rename_source_keys(
                info.node, info.effective_self_name
            )
        self.module_rename_keys = self._rename_source_keys(self.tree, None)
        findings: list[Finding] = []
        self._scan(findings)
        findings.sort(
            key=lambda finding: (
                str(finding.site.path),
                finding.site.line,
                finding.site.col,
                finding.code,
            )
        )
        return findings


def _is_excluded(path: Path, patterns: tuple[str, ...]) -> bool:
    return any(
        fnmatch.fnmatch(path.name, pattern)
        or fnmatch.fnmatch(str(path), pattern)
        for pattern in patterns
    )


class Analyzer:
    """Analyse Python sources for direct writes to constant paths."""

    def __init__(self, exclude_patterns: tuple[str, ...] = DEFAULT_EXCLUDE):
        self.exclude_patterns = exclude_patterns

    def check_source(self, source: str, path: Path) -> list[Finding]:
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            return [
                Finding(
                    code=PARSE_CODE,
                    severity="error",
                    message=f"cannot parse Python source: {exc.msg}",
                    site=Site(
                        path,
                        exc.lineno or 1,
                        (exc.offset - 1) if exc.offset else 0,
                    ),
                    detail=str(exc),
                )
            ]
        return _FileAnalyzer(source, path, tree).analyze()

    def run(self, roots: list[Path]) -> tuple[list[Finding], dict[Path, str]]:
        findings: list[Finding] = []
        sources: dict[Path, str] = {}
        for root in roots:
            if root.is_file():
                candidates = [root]
            elif root.is_dir():
                candidates = sorted(
                    candidate
                    for candidate in root.rglob("*.py")
                    if "__pycache__" not in candidate.parts
                    and not _is_excluded(candidate, self.exclude_patterns)
                )
            else:
                raise OSError(f"no such file or directory: {root}")
            for candidate in candidates:
                source = candidate.read_text(encoding="utf-8", errors="replace")
                sources[candidate] = source
                findings.extend(self.check_source(source, candidate))
        findings.sort(
            key=lambda finding: (
                str(finding.site.path),
                finding.site.line,
                finding.site.col,
                finding.code,
            )
        )
        return findings, sources
