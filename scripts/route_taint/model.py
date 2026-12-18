# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-function summaries, inferred by fixed-point iteration.

A summary records what the analyser can prove about a function
without knowing its callers:

* ``authenticates`` — body (or a nested wrapper it returns) performs
  an auth gate on its main path, or delegates to a helper that does.
* ``is_authenticator`` — tagged ``@authenticator``, or a decorator
  whose wrapper authenticates.  Applying it protects its target.
* ``is_router`` — tagged ``@router`` or a built-in router name.
* ``returns_tainted`` — some return value may be tainted, assuming
  tainted params (conservative for helpers; handlers use their own
  param taint instead).
* ``sanitizes`` — tagged ``@sanitizer``, named ``sanitize_*`` /
  ``*_path`` / ``safe_join``, or every tainted-capable return path
  goes through a sanitizer (name-based approximation kept from the
  previous checker, now also honouring the explicit tag).
* ``sinks_on_taint`` — body reaches a ``@no_untrusted`` sink with a
  value derived from a parameter.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

from . import astutil
from .tags import (
    TAG_AUTHENTICATOR,
    TAG_NO_UNTRUSTED,
    TAG_RETURNS_UNTRUSTED,
    TAG_ROUTER,
    TAG_SANITIZER,
    Tables,
)

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

_NODE_CACHE: dict[int, dict] = {}


@dataclass
class Summary:
    node: FunctionNode
    name: str
    authenticates: bool = False
    is_authenticator: bool = False
    is_router: bool = False
    is_sanitizer: bool = False
    is_no_untrusted: bool = False
    returns_untrusted: bool = False
    returns_tainted_if_params_tainted: bool = False
    sinks_on_taint: bool = False
    calls_auth: bool = False


def _call_is_auth(node: ast.Call, tables: Tables, auth_names: set[str]) -> bool:
    name = astutil.call_name(node)
    return name in tables.auth_calls or name in auth_names


def _own_body_has_auth_call(
    node: FunctionNode, tables: Tables, auth_names: set[str]
) -> bool:
    def walk(current: ast.AST) -> bool:
        for child in ast.iter_child_nodes(current):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if isinstance(child, ast.Call) and _call_is_auth(
                child, tables, auth_names
            ):
                return True
            if walk(child):
                return True
        return False

    return walk(node)


def _any_auth_call(node: ast.AST, tables: Tables, auth_names: set[str]) -> bool:
    return any(
        isinstance(child, ast.Call) and _call_is_auth(child, tables, auth_names)
        for child in ast.walk(node)
    )


def _is_terminating(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Return | ast.Raise):
        return True
    value = stmt.value if isinstance(stmt, ast.Expr) else None
    if isinstance(value, ast.Await):
        value = value.value
    if isinstance(value, ast.Call):
        return astutil.call_name(value) in {"close", "abort", "redirect"}
    return False


def body_authenticates(
    body: list[ast.stmt], tables: Tables, auth_names: set[str]
) -> bool:
    """Main-path auth approximation (see previous checker for rationale)."""
    for stmt in body:
        value = getattr(stmt, "value", None)
        if isinstance(stmt, ast.Expr) and isinstance(value, ast.Call):
            if _call_is_auth(value, tables, auth_names):
                return True
        if isinstance(stmt, ast.Expr) and isinstance(value, ast.Await):
            inner = value.value
            if isinstance(inner, ast.Call) and _call_is_auth(
                inner, tables, auth_names
            ):
                return True
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            if isinstance(value, ast.Call) and _call_is_auth(
                value, tables, auth_names
            ):
                return True
        if isinstance(stmt, (ast.Try, ast.TryStar)):
            if body_authenticates(stmt.body, tables, auth_names):
                return True
        elif isinstance(stmt, ast.If):
            test = stmt.test
            negated = isinstance(test, ast.UnaryOp) and isinstance(
                test.op, ast.Not
            )
            guard = test.operand if negated else None
            if (
                negated
                and isinstance(guard, ast.Call)
                and (
                    _call_is_auth(guard, tables, auth_names)
                    or astutil.call_name(guard) == "compare_digest"
                )
                and stmt.body
                and all(_is_terminating(s) for s in stmt.body)
            ):
                return True
            if stmt.orelse:
                if body_authenticates(
                    stmt.body, tables, auth_names
                ) and body_authenticates(stmt.orelse, tables, auth_names):
                    return True
                if body_authenticates(stmt.body, tables, auth_names) and all(
                    _is_terminating(s) for s in stmt.orelse
                ):
                    return True
                if body_authenticates(stmt.orelse, tables, auth_names) and all(
                    _is_terminating(s) for s in stmt.body
                ):
                    return True
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            if body_authenticates(stmt.body, tables, auth_names):
                return True
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            if body_authenticates(stmt.body, tables, auth_names):
                return True
        elif isinstance(stmt, ast.Match):
            if stmt.cases and all(
                body_authenticates(case.body, tables, auth_names)
                for case in stmt.cases
            ):
                return True
        elif isinstance(stmt, ast.Return):
            if isinstance(value, ast.Call) and _call_is_auth(
                value, tables, auth_names
            ):
                return True
            return False
    return False


def _looks_like_sanitizer(name: str, tables: Tables) -> bool:
    return (
        name in tables.sanitizer_calls
        or name.startswith("sanitize_")
        or "_path" in name
        or name.endswith(("safe_join", "_dir"))
    )


def _returns_param_derived(node: FunctionNode) -> bool:
    """Any return expression mentions a parameter (rough)."""
    params = {
        arg.arg
        for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs
    }
    if node.args.vararg:
        params.add(node.args.vararg.arg)
    if node.args.kwarg:
        params.add(node.args.kwarg.arg)
    for stmt in ast.walk(node):
        if isinstance(stmt, ast.Return) and stmt.value is not None:
            for child in ast.walk(stmt.value):
                if isinstance(child, ast.Name) and child.id in params:
                    return True
                if isinstance(child, ast.Attribute) and isinstance(
                    child.value, ast.Name
                ):
                    if child.value.id in params:
                        return True
                if isinstance(child, ast.Subscript) and isinstance(
                    child.value, ast.Name
                ):
                    if child.value.id in params:
                        return True
    return False


def _sink_reached_with_param(
    node: FunctionNode, tables: Tables, summaries: dict[str, Summary]
) -> bool:
    params = {
        arg.arg
        for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs
    }
    derived = set(params)
    # One propagation pass is enough for summary purposes: summary only
    # needs "may reach a sink with param-derived data".
    for stmt in astutil.walk_statements(node.body):
        for child in ast.walk(stmt):
            if isinstance(child, (ast.Assign, ast.AnnAssign)) and (
                isinstance(child.value, ast.Name)
            ):
                if child.value.id in derived:
                    targets = (
                        list(child.targets)
                        if isinstance(child, ast.Assign)
                        else [child.target]
                    )
                    for target in targets:
                        if isinstance(target, ast.Name):
                            derived.add(target.id)
    for stmt in astutil.walk_statements(node.body):
        for child in ast.walk(stmt):
            if not isinstance(child, ast.Call):
                continue
            name = astutil.call_name(child)
            dotted = astutil.dotted_name(child.func)
            is_sink = (
                name in tables.sink_calls
                or dotted in tables.sink_dotted
                or (name in summaries and summaries[name].is_no_untrusted)
            )
            # re.compile is not code execution.
            if dotted == "re.compile":
                is_sink = False
            if not is_sink:
                continue
            for arg in list(child.args) + [kw.value for kw in child.keywords]:
                for sub in ast.walk(arg):
                    if isinstance(sub, ast.Name) and sub.id in derived:
                        return True
                    if isinstance(sub, ast.Attribute) and isinstance(
                        sub.value, ast.Name
                    ):
                        if sub.value.id in derived:
                            return True
                    if isinstance(sub, ast.Subscript) and isinstance(
                        sub.value, ast.Name
                    ):
                        if sub.value.id in derived:
                            return True
    return False


def resolve_summaries(
    nodes: list[FunctionNode], tables: Tables
) -> dict[str, Summary]:
    """Fixed-point summary resolution over all functions in scope."""
    summaries: dict[str, Summary] = {}
    for node in nodes:
        summaries.setdefault(node.name, Summary(node=node, name=node.name))

    auth_names: set[str] = set()

    def refresh_auth_names() -> None:
        auth_names.clear()
        for name, summary in summaries.items():
            if summary.authenticates or summary.is_authenticator:
                auth_names.add(name)
        auth_names.update(tables.auth_calls)

    changed = True
    _iterations = 0
    while changed:
        _iterations += 1
        if _iterations > 60:
            break
        changed = False
        refresh_auth_names()
        for node in nodes:
            summary = summaries[node.name]
            before = (
                summary.authenticates,
                summary.is_authenticator,
                summary.is_router,
                summary.is_sanitizer,
                summary.is_no_untrusted,
                summary.returns_untrusted,
                summary.returns_tainted_if_params_tainted,
                summary.sinks_on_taint,
            )

            tags = set(astutil.decorator_names(node))
            own_auth = _own_body_has_auth_call(node, tables, auth_names)
            nested_auth = _any_auth_call(node, tables, auth_names)
            main_auth = body_authenticates(node.body, tables, auth_names)

            summary.calls_auth = own_auth
            summary.authenticates = bool(
                main_auth
                or (own_auth and TAG_AUTHENTICATOR not in tags)
                or (TAG_AUTHENTICATOR in tags and (own_auth or nested_auth))
            )
            # A decorator factory whose wrapper authenticates is an
            # authenticator even without the explicit tag (back-compat
            # with _admin_api-style helpers).
            # Untagged decorator factories whose *nested wrapper*
            # authenticates (e.g. _admin_api) count as authenticators.
            # Require an actual nested function whose own body contains
            # the auth call, so plain callers of helpers (WebChandler-
            # Console style: many nested closures calling helpers) do
            # not oscillate into the authenticator set.
            has_auth_wrapper = False
            if not own_auth and nested_auth:
                for child in ast.walk(node):
                    if child is node:
                        continue
                    if isinstance(
                        child, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) and _own_body_has_auth_call(child, tables, auth_names):
                        has_auth_wrapper = True
                        break
            summary.is_authenticator = bool(
                TAG_AUTHENTICATOR in tags or has_auth_wrapper
            )
            summary.is_router = bool(
                TAG_ROUTER in tags
                or any(
                    astutil.is_router_decorator(name, tables.router_names)
                    for name in tags
                )
            )
            summary.is_sanitizer = bool(
                TAG_SANITIZER in tags
                or _looks_like_sanitizer(node.name, tables)
            )
            summary.is_no_untrusted = bool(TAG_NO_UNTRUSTED in tags)
            summary.returns_untrusted = bool(
                TAG_RETURNS_UNTRUSTED in tags
                or node.name in tables.returns_untrusted_calls
            )
            cache = _NODE_CACHE.get(id(node))
            if cache is None:
                cache = {
                    "returns_param": _returns_param_derived(node),
                    "nested_auth_nodes": None,
                }
                _NODE_CACHE[id(node)] = cache
            summary.returns_tainted_if_params_tainted = bool(
                summary.returns_untrusted or cache["returns_param"]
            )
            if "sinks_on_taint" not in cache:
                cache["sinks_on_taint"] = _sink_reached_with_param(
                    node, tables, summaries
                )
            summary.sinks_on_taint = bool(cache["sinks_on_taint"])

            after = (
                summary.authenticates,
                summary.is_authenticator,
                summary.is_router,
                summary.is_sanitizer,
                summary.is_no_untrusted,
                summary.returns_untrusted,
                summary.returns_tainted_if_params_tainted,
                summary.sinks_on_taint,
            )
            if after != before:
                changed = True
    refresh_auth_names()
    return summaries


def decorator_is_authenticator(
    decorator: ast.expr,
    summaries: dict[str, Summary],
    tables: Tables,
) -> bool:
    target = astutil.decorator_target(decorator)
    name = astutil.dotted_name(target).rsplit(".", 1)[-1]
    if name in tables.auth_calls or name in tables.authenticator_names:
        return True
    summary = summaries.get(name)
    return bool(summary and (summary.is_authenticator or summary.authenticates))
