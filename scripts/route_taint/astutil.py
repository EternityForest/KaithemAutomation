# SPDX-License-Identifier: GPL-3.0-or-later
"""AST helpers shared by the analyser modules."""

from __future__ import annotations

import ast
import re

ROUTE_WORD = re.compile(r"route", re.IGNORECASE)
TRAVERSE_PRAGMA = "allow-unsafe-traversal"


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


def call_name(node: ast.Call) -> str:
    dotted = dotted_name(node.func)
    return dotted.rsplit(".", 1)[-1] if dotted else ""


def decorator_target(decorator: ast.expr) -> ast.expr:
    return decorator.func if isinstance(decorator, ast.Call) else decorator


def decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    names = []
    for decorator in node.decorator_list:
        dotted = dotted_name(decorator_target(decorator))
        if dotted:
            names.append(dotted.rsplit(".", 1)[-1])
    return names


def has_tag(node: ast.FunctionDef | ast.AsyncFunctionDef, tag: str) -> bool:
    return tag in decorator_names(node)


def is_router_decorator(name: str, router_names: frozenset[str]) -> bool:
    return name in router_names or bool(ROUTE_WORD.search(name))


def has_pragma(
    lines: list[str], line_no: int, end_line_no: int | None = None
) -> bool:
    end = end_line_no or line_no
    for idx in range(max(0, line_no - 2), min(len(lines), end + 1)):
        if TRAVERSE_PRAGMA in lines[idx]:
            return True
    return False


def walk_statements(body: list[ast.stmt]) -> list[ast.stmt]:
    """All statements in a handler, descending into compound statements
    but not into nested function definitions (handled separately)."""
    statements: list[ast.stmt] = []

    def visit(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            statements.append(stmt)
            if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            inner_bodies: list[list[ast.stmt]] = []
            if isinstance(stmt, ast.If | ast.For | ast.AsyncFor | ast.While):
                inner_bodies = [stmt.body, stmt.orelse]
            elif isinstance(stmt, ast.Try | ast.TryStar):
                inner_bodies = [stmt.body, stmt.orelse, stmt.finalbody]
                inner_bodies.extend(h.body for h in stmt.handlers)
            elif isinstance(stmt, ast.With | ast.AsyncWith):
                inner_bodies = [stmt.body]
            elif isinstance(stmt, ast.Match):
                inner_bodies = [case.body for case in stmt.cases]
            for inner in inner_bodies:
                visit(inner)

    visit(body)
    return statements


def nested_functions(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Direct nested function definitions anywhere in node's body."""
    found: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for child in ast.walk(node):
        if child is node:
            continue
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            found.append(child)
    return found
