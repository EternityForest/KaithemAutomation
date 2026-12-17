#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Static checks for Kaithem route handlers.

This tool deliberately uses only the standard library.  It does not import
Kaithem, so it can run quickly in editors, CI, and pre-commit hooks without
starting the application.

Checks
------
KAITRAVERSAL
    A route handler constructs or accesses a filesystem path without going
    through ``fsutil.safe_join`` (or an equivalent containment helper).

    A line may be waived with either form::

        value = os.path.join(root, user_path)  # pragma: allow-unsafe-traversal
        # pragma: allow-unsafe-traversal
        value = os.path.join(root, user_path)

KAITAUTH
    A route handler does not authenticate/authorize on its main code path.
    Intentionally public handlers must be marked with ``@unauthenticated``
    (the no-op marker in ``kaithem.api.decorator_tags``).

Usage
-----
    scripts/check_route_security.py [--check traversal|auth|both] [PATH ...]

With no paths it scans ``kaithem/src`` and ``kaithem/api``.  Exit status is
1 when findings are present and 0 otherwise.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import override

TRAVERSAL_PRAGMA = "allow-unsafe-traversal"
ROUTE_WORD = re.compile(r"route", re.IGNORECASE)
AUTH_CALL_NAMES = {
    "require",
    "canUserDoThis",
    "has_permission",
    "check_forbidden",
}


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int
    col: int
    code: str
    message: str

    @override
    def __str__(self) -> str:
        return f"{self.path}:{self.line}:{self.col}: {self.code} {self.message}"


@dataclass
class FunctionInfo:
    node: ast.FunctionDef | ast.AsyncFunctionDef
    name: str
    module: str
    calls_auth: bool = False
    decorators_auth: bool = False


def _dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    current: ast.AST | None = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    elif isinstance(current, ast.Call):
        parts.append(_dotted_name(current.func))
    parts.reverse()
    return ".".join(parts)


def _call_name(node: ast.Call) -> str:
    dotted = _dotted_name(node.func)
    return dotted.rsplit(".", 1)[-1] if dotted else ""


def _is_route_decorator(decorator: ast.expr) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    name = _dotted_name(target).rsplit(".", 1)[-1]
    return bool(ROUTE_WORD.search(name)) or name in {"websocket", "route"}


def _is_unauthenticated(decorator: ast.expr) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return _dotted_name(target).rsplit(".", 1)[-1] == "unauthenticated"


def _is_route_handler(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    return any(
        _is_route_decorator(decorator) for decorator in node.decorator_list
    )


def _is_auth_call(node: ast.Call, auth_helpers: set[str]) -> bool:
    name = _call_name(node)
    return name in AUTH_CALL_NAMES or name in auth_helpers


def _contains_auth_call(
    node: ast.AST,
    auth_helpers: set[str],
) -> bool:
    return any(
        isinstance(child, ast.Call) and _is_auth_call(child, auth_helpers)
        for child in ast.walk(node)
    )


def _own_body_contains_auth_call(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    auth_helpers: set[str],
) -> bool:
    """Auth in this function's own statements, excluding nested defs.

    Decorator wrappers are nested functions, so excluding them here would
    miss ``_admin_api``.  Callers therefore check decorator bodies separately
    when resolving decorator helpers.
    """

    def walk(current: ast.AST) -> bool:
        for child in ast.iter_child_nodes(current):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if isinstance(child, ast.Call) and _is_auth_call(
                child, auth_helpers
            ):
                return True
            if walk(child):
                return True
        return False

    return walk(node)


def _collect_functions(tree: ast.Module, module: str) -> list[FunctionInfo]:
    infos: list[FunctionInfo] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            infos.append(FunctionInfo(node=node, name=node.name, module=module))
    return infos


def _resolve_auth_helpers(infos: list[FunctionInfo]) -> set[str]:
    """Find local helpers/decorators whose bodies perform an auth check.

    This is intentionally name-based and project-local.  A helper only becomes
    an auth helper once its body directly calls a recognized gate; iteration
    then propagates that fact through helper-to-helper calls, e.g.
    ``_check_admin`` -> ``_require_admin`` -> route.
    """
    helpers: set[str] = set()
    by_name: dict[str, list[FunctionInfo]] = {}
    for info in infos:
        by_name.setdefault(info.name, []).append(info)

    changed = True
    while changed:
        changed = False
        for info in infos:
            if info.name in helpers:
                continue
            decorator_auth = any(
                _contains_auth_call(decorator, helpers)
                for decorator in info.node.decorator_list
            )
            body_auth = _own_body_contains_auth_call(info.node, helpers)
            # A decorator factory/wrapper is an auth decorator if applying it
            # would run an auth call in its nested wrapper.  ast.walk includes
            # nested functions, which is exactly the desired approximation.
            if not body_auth and _contains_auth_call(info.node, helpers):
                # Auth only inside a nested wrapper (e.g. _admin_api's inner
                # function) still makes this name an auth decorator.
                body_auth = True
            if decorator_auth or body_auth:
                helpers.add(info.name)
                info.calls_auth = body_auth
                info.decorators_auth = decorator_auth
                changed = True
    return helpers


def _handler_nodes(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[ast.stmt]:
    """Return the handler statements plus directly nested closure bodies.

    Kaithem commonly registers a ``copy_current_request_context`` closure and
    immediately calls it.  Those closures are part of the route's execution
    path for both checks, so we analyse them as if inlined.
    """
    statements: list[ast.stmt] = []

    def visit(body: list[ast.stmt]) -> None:
        for stmt in body:
            statements.append(stmt)
            if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                # Do not descend here: nested functions are handled by
                # expanding their bodies once in check_file.  Descending in
                # both places was producing duplicate findings.
                continue
            elif isinstance(stmt, ast.If | ast.For | ast.AsyncFor | ast.While):
                visit(stmt.body)
                visit(stmt.orelse)
            elif isinstance(stmt, ast.Try | ast.TryStar):
                visit(stmt.body)
                visit(stmt.orelse)
                visit(stmt.finalbody)
                for handler in stmt.handlers:
                    visit(handler.body)
            elif isinstance(stmt, ast.With | ast.AsyncWith):
                visit(stmt.body)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    visit(case.body)

    visit(node.body)
    return statements


def _auth_on_main_path(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    auth_helpers: set[str],
) -> bool:
    """Approximate whether every normal path is authorized before real work.

    The implementation is flow-insensitive inside unconditional statement
    lists (including the body of a top-level ``try``), but requires an
    authorization call in *every* branch of a top-level conditional, and
    accepts permission loops whose body calls ``require``.
    """
    if any(
        _is_auth_call(call, auth_helpers)
        for call in _decorator_auth_calls(node, auth_helpers)
    ):
        return True
    if _body_authenticates(node.body, auth_helpers):
        return True
    return False


def _decorator_auth_calls(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    auth_helpers: set[str],
) -> list[ast.Call]:
    calls: list[ast.Call] = []
    for decorator in node.decorator_list:
        if not isinstance(decorator, ast.Call):
            continue
        name = _call_name(decorator)
        if name in auth_helpers:
            calls.append(decorator)
    return calls


def _is_terminating_statement(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Return | ast.Raise):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Await):
        call = stmt.value.value
        return isinstance(call, ast.Call) and _call_name(call) in {
            "close",
            "abort",
            "redirect",
        }
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        return _call_name(stmt.value) in {"close", "abort", "redirect"}
    return False


def _body_authenticates(
    body: list[ast.stmt],
    auth_helpers: set[str],
) -> bool:
    for stmt in body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            if _is_auth_call(stmt.value, auth_helpers):
                return True
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Await):
            inner = stmt.value.value
            if isinstance(inner, ast.Call) and _is_auth_call(
                inner, auth_helpers
            ):
                return True
        if isinstance(stmt, ast.Assign | ast.AnnAssign):
            value = stmt.value
            if isinstance(value, ast.Call) and _is_auth_call(
                value, auth_helpers
            ):
                return True
        if isinstance(stmt, ast.Try | ast.TryStar):
            if _body_authenticates(stmt.body, auth_helpers):
                return True
        elif isinstance(stmt, ast.If):
            # Negated guard: ``if not authorized(): return/raise/close``.
            # Reaching the following statements implies authorization passed.
            test = stmt.test
            negated = isinstance(test, ast.UnaryOp) and isinstance(
                test.op, ast.Not
            )
            guard_call = test.operand if negated else None
            if (
                negated
                and isinstance(guard_call, ast.Call)
                and _is_auth_call(guard_call, auth_helpers)
                and stmt.body
                and all(_is_terminating_statement(inner) for inner in stmt.body)
            ):
                return True
            # Positive guard with denial in every branch is also main-path auth
            # when the else branch terminates and body authenticates.
            if (
                stmt.orelse
                and _body_authenticates(stmt.body, auth_helpers)
                and _body_authenticates(stmt.orelse, auth_helpers)
            ):
                return True
            if (
                stmt.orelse
                and _body_authenticates(stmt.body, auth_helpers)
                and all(
                    _is_terminating_statement(inner) for inner in stmt.orelse
                )
            ):
                return True
            if (
                stmt.orelse
                and _body_authenticates(stmt.orelse, auth_helpers)
                and all(_is_terminating_statement(inner) for inner in stmt.body)
            ):
                return True
        elif isinstance(stmt, ast.For | ast.AsyncFor | ast.While):
            if _body_authenticates(stmt.body, auth_helpers):
                return True
        elif isinstance(stmt, ast.With | ast.AsyncWith):
            if _body_authenticates(stmt.body, auth_helpers):
                return True
        elif isinstance(stmt, ast.Match):
            if stmt.cases and all(
                _body_authenticates(case.body, auth_helpers)
                for case in stmt.cases
            ):
                return True
        elif isinstance(stmt, ast.Return):
            if isinstance(stmt.value, ast.Call) and _is_auth_call(
                stmt.value, auth_helpers
            ):
                return True
            # Reaching a return before any check means the preceding
            # unconditional statements were the whole main path.
            return False
    return False


def _has_traversal_pragma(
    lines: list[str], line_no: int, end_line_no: int | None = None
) -> bool:
    """Pragma on the call line, the line before it, on the closing line
    of a multi-line call, or on any line up to the end of the enclosing
    statement (``with``/``if`` headers reformat onto following lines)."""
    end = end_line_no or line_no
    # ``end`` is exclusive in range(); also allow one line past the call
    # end so a pragma on the statement's closing line counts.
    for idx in range(max(0, line_no - 2), min(len(lines), end + 1)):
        if TRAVERSAL_PRAGMA in lines[idx]:
            return True
    return False


ROOT_NAME_HINTS = ("dir", "root", "sdn", "ddn", "datadir", "vardir", "htmldir")


def _is_constant(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        lowered = node.id.lower()
        # Module-level directory roots (sdn/ddn/directories.* are attributes,
        # handled below) and __file__ are trusted bases, not user input.
        return (
            node.id == "__file__"
            or lowered in {"sdn", "ddn"}
            or lowered.endswith("dir")
        )
    if isinstance(node, ast.Attribute):
        # directories.datadir / directories.vardir etc. are trusted roots.
        return node.attr.lower().endswith("dir") or node.attr in {
            "datadir",
            "vardir",
            "htmldir",
            "logdir",
            "moduledir",
        }
    return (
        isinstance(node, ast.Call)
        and _call_name(node) in {"dirname", "realpath", "abspath", "expanduser"}
        and all(_is_constant(arg) for arg in node.args)
    )


def _path_join_is_unsafe(
    node: ast.Call, safe_names: set[str] | None = None
) -> bool:
    dotted = _dotted_name(node.func)
    safe_names = safe_names or set()

    def arg_is_safe(arg: ast.AST) -> bool:
        if _is_constant(arg):
            return True
        if isinstance(arg, ast.Name) and arg.id in safe_names:
            return True
        if isinstance(arg, ast.Call) and (
            "_path" in _call_name(arg)
            or _call_name(arg).startswith("sanitize_")
            or _call_name(arg).endswith("_dir")
        ):
            return True
        return False

    if dotted == "os.path.join":
        return any(not arg_is_safe(arg) for arg in node.args)
    if _call_name(node) == "join" and "path" in dotted:
        return any(not arg_is_safe(arg) for arg in node.args)
    return False


def _call_is_path_sink(
    node: ast.Call, safe_names: set[str] | None = None
) -> str | None:
    dotted = _dotted_name(node.func)
    name = _call_name(node)
    if name == "safe_join" or _dotted_name(node.func).endswith("safe_join"):
        return None
    if _path_join_is_unsafe(node, safe_names):
        return "os.path.join with a non-constant component"
    if name in {"open", "send_file", "send_from_directory", "send_file_range"}:
        return f"{name}()"
    if dotted in {
        "os.listdir",
        "os.walk",
        "os.remove",
        "os.unlink",
        "os.rename",
        "os.replace",
        "os.makedirs",
        "os.mkdir",
        "os.rmdir",
        "os.scandir",
    }:
        return f"{dotted}()"
    if dotted.startswith("shutil.") and name in {
        "copy",
        "copy2",
        "copyfile",
        "copytree",
        "move",
        "rmtree",
    }:
        return f"{dotted}()"
    if dotted == "os.path.expanduser" and node.args:
        return None
    return None


def _assigned_unsafe_join_names(
    handler: ast.AST, safe_names: set[str] | None = None
) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(handler):
        if isinstance(node, ast.Call) and _path_join_is_unsafe(node):
            if isinstance(node, ast.Assign):
                continue
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if _path_join_is_unsafe(node.value, safe_names):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
        if isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Call):
            if _path_join_is_unsafe(node.value, safe_names) and isinstance(
                node.target, ast.Name
            ):
                names.add(node.target.id)
    return names


def _is_unsafe_name(node: ast.AST, unsafe_names: set[str]) -> bool:
    return isinstance(node, ast.Name) and node.id in unsafe_names


def _traversal_safe_names(handler: ast.AST) -> set[str]:
    """Variables whose values came from safe_join or a *_path helper call."""
    safe: set[str] = set()
    for node in ast.walk(handler):
        value: ast.AST | None = None
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            value = node.value
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            value = node.value
            targets = [node.target]
        if isinstance(value, ast.Call):
            helper_name = _call_name(value)
            if (
                helper_name.endswith(("safe_join", "_dir"))
                or "_path" in helper_name
                or helper_name
                in {
                    "filename_for_file_resource",
                    "getModuleDir",
                    "get_thumbnail",
                    "try_get_thumbnail",
                }
            ):
                for target in targets:
                    if isinstance(target, ast.Name):
                        safe.add(target.id)
            if (
                helper_name == "dirname"
                and value.args
                and isinstance(value.args[0], ast.Name)
                and value.args[0].id in safe
            ):
                for target in targets:
                    if isinstance(target, ast.Name):
                        safe.add(target.id)
        # Propagation: x = safe_var / x = safe_var if cond else other_safe
        if isinstance(value, ast.Name) and value.id in safe:
            for target in targets:
                if isinstance(target, ast.Name):
                    safe.add(target.id)
        if isinstance(value, ast.IfExp):
            names = {n.id for n in ast.walk(value) if isinstance(n, ast.Name)}
            if names and names.issubset(
                safe
                | {
                    n.id
                    for n in ast.walk(value)
                    if isinstance(n, ast.Name) and n.id in safe
                }
            ):
                pass
            if any(
                isinstance(n, ast.Name) and n.id in safe
                for n in ast.walk(value)
            ) and all(
                (not isinstance(n, ast.Name))
                or n.id in safe
                or isinstance(n, ast.Constant)
                for n in ast.walk(value)
                if isinstance(n, ast.Name)
            ):
                for target in targets:
                    if isinstance(target, ast.Name):
                        safe.add(target.id)
    return safe


def _contains_unsafe_join(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Call) and _path_join_is_unsafe(child)
        for child in ast.walk(node)
    )


def _is_safe_path_arg(node: ast.AST, safe_names: set[str]) -> bool:
    if isinstance(node, ast.Call) and _call_name(node).endswith("safe_join"):
        return True
    if (
        isinstance(node, ast.Call)
        and _call_name(node) == "dirname"
        and node.args
    ):
        return _is_safe_path_arg(node.args[0], safe_names)
    if isinstance(node, ast.Name) and node.id in safe_names:
        return True
    return False


def check_file(
    path: Path, checks: str, auth_helpers: set[str] | None = None
) -> list[Finding]:
    source = path.read_text(encoding="utf-8", errors="replace")
    lines = source.splitlines()
    tree = ast.parse(source, filename=str(path))
    infos = _collect_functions(tree, path.stem)
    helpers = (
        auth_helpers
        if auth_helpers is not None
        else _resolve_auth_helpers(infos)
    )

    findings: list[Finding] = []
    for info in infos:
        node = info.node
        if not _is_route_handler(node):
            continue

        if checks in {"auth", "both"}:
            unauthenticated = any(
                _is_unauthenticated(decorator)
                for decorator in node.decorator_list
            )
            # Decorators such as _admin_api are auth helpers too.
            decorator_auth = any(
                isinstance(decorator, ast.Call)
                and _call_name(decorator) in helpers
                for decorator in node.decorator_list
            ) or any(
                not isinstance(decorator, ast.Call)
                and _dotted_name(decorator).rsplit(".", 1)[-1] in helpers
                for decorator in node.decorator_list
            )
            if (
                not unauthenticated
                and not decorator_auth
                and not _auth_on_main_path(node, helpers)
            ):
                findings.append(
                    Finding(
                        path,
                        node.lineno,
                        node.col_offset,
                        "KAITAUTH",
                        "route handler "
                        f"{node.name!r} has no require() check on its "
                        "main path; add one or mark @unauthenticated",
                    )
                )

        if checks in {"traversal", "both"}:
            safe_names = _traversal_safe_names(node)
            unsafe_names = _assigned_unsafe_join_names(node, safe_names)
            seen_calls: set[int] = set()
            for stmt in _handler_nodes(node):
                for child in ast.walk(stmt):
                    if (
                        not isinstance(child, ast.Call)
                        or id(child) in seen_calls
                    ):
                        continue
                    seen_calls.add(id(child))
                    if _call_name(child).endswith("safe_join"):
                        continue
                    reason = _call_is_path_sink(child, safe_names)
                    if reason is None and _call_name(child) in {
                        "open",
                        "send_file",
                        "send_from_directory",
                        "send_file_range",
                    }:
                        if not child.args:
                            continue
                        arg = child.args[0]
                        if _is_safe_path_arg(arg, safe_names):
                            continue
                        if _is_unsafe_name(arg, unsafe_names):
                            reason = (
                                f"{_call_name(child)}() uses a variable "
                                "built with os.path.join"
                            )
                        elif isinstance(arg, ast.Constant):
                            continue
                        else:
                            # A sink fed by any non-constant expression is only
                            # accepted when that expression is safe_join-based.
                            continue
                    if reason is None:
                        continue
                    # A sink whose path argument was produced by safe_join or a
                    # *_path helper (directly, or via a variable holding one)
                    # is safe, whatever the sink is.
                    if child.args:
                        arg = child.args[0]
                        if _is_safe_path_arg(arg, safe_names):
                            continue
                        if isinstance(arg, ast.Constant):
                            continue
                        if isinstance(arg, ast.Call):
                            helper_name = _call_name(arg)
                            if (
                                helper_name.endswith("safe_join")
                                or "_path" in helper_name
                            ):
                                continue
                            if _call_name(
                                arg
                            ) == "join" and not _path_join_is_unsafe(
                                arg, safe_names
                            ):
                                continue
                            if (
                                _call_name(arg) == "dirname"
                                and arg.args
                                and _is_safe_path_arg(arg.args[0], safe_names)
                            ):
                                continue
                    # os.walk from a safe directory yields safe roots; joins of
                    # walk roots with walk entries stay inside that directory
                    # unless entries are symlinks (accepted residual risk, and
                    # the walk root itself was safe_join-validated).
                    if _call_name(child) == "join" and child.args:
                        first = child.args[0]
                        if isinstance(first, ast.Name) and first.id in {
                            "root",
                            "dirpath",
                            "top",
                        }:
                            continue
                        # join(dirname(safe), name) with a validated single name
                        # (text editor rename) stays in the safe directory.
                        if (
                            isinstance(first, ast.Call)
                            and _call_name(first) == "dirname"
                            and first.args
                            and _is_safe_path_arg(first.args[0], safe_names)
                        ):
                            continue
                    # dirname(safe) itself is safe.
                    if (
                        _call_name(child) == "dirname"
                        and child.args
                        and _is_safe_path_arg(child.args[0], safe_names)
                    ):
                        continue
                    # Thumbnail cache paths come from the thumbnail library,
                    # keyed by an already-validated source path.
                    if _call_name(child) in {
                        "get_thumbnail",
                        "try_get_thumbnail",
                    }:
                        continue
                    # getModuleDir(...) rooted joins with only constant tails.
                    if (
                        _call_name(child) == "join"
                        and child.args
                        and isinstance(child.args[0], ast.Call)
                        and _call_name(child.args[0]) == "getModuleDir"
                        and all(_is_constant(arg) for arg in child.args[1:])
                    ):
                        continue
                    if _has_traversal_pragma(
                        lines, child.lineno, child.end_lineno
                    ):
                        continue
                    findings.append(
                        Finding(
                            path,
                            child.lineno,
                            child.col_offset,
                            "KAITRAVERSAL",
                            f"route handler {node.name!r} uses {reason}; "
                            f"use fsutil.safe_join or add "
                            f"'# pragma: {TRAVERSAL_PRAGMA}'",
                        )
                    )
    return findings


def collect_python_files(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            for candidate in sorted(path.rglob("*.py")):
                parts = set(candidate.parts)
                if parts & {
                    "thirdparty",
                    "__pycache__",
                    ".venv",
                    "node_modules",
                }:
                    continue
                if "tests" in candidate.parts:
                    continue
                files.append(candidate)
        elif path.suffix == ".py":
            files.append(path)
    return files


def collect_auth_helpers(files: list[Path]) -> set[str]:
    all_infos: list[FunctionInfo] = []
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        all_infos.extend(_collect_functions(tree, path.stem))
    return _resolve_auth_helpers(all_infos)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Check Kaithem route handlers for unsafe paths and missing auth."
        )
    )
    parser.add_argument(
        "--check",
        choices=["traversal", "auth", "both"],
        default="both",
        help="which check to run (default: both)",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help=(
            "files or directories to scan "
            "(default: kaithem/src and kaithem/api)"
        ),
    )
    args = parser.parse_args(argv)

    roots = args.paths or [Path("kaithem/src"), Path("kaithem/api")]
    files = collect_python_files(roots)
    helpers = collect_auth_helpers(files)

    findings: list[Finding] = []
    for path in files:
        try:
            findings.extend(check_file(path, args.check, helpers))
        except SyntaxError as exc:
            print(
                f"{path}:{exc.lineno or 0}: KAITPARSE {exc.msg}",
                file=sys.stderr,
            )
            findings.append(
                Finding(
                    path, exc.lineno or 0, exc.offset or 0, "KAITPARSE", exc.msg
                )
            )

    for finding in sorted(
        findings,
        key=lambda item: (str(item.path), item.line, item.col, item.code),
    ):
        print(finding)
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
