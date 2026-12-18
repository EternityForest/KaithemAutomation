# SPDX-License-Identifier: GPL-3.0-or-later
"""Filesystem-join safety (the KAITRAVERSAL construction check).

Complements taint: even *untainted* but non-constant path components
joined with ``os.path.join`` are flagged unless the result is
sanitized, because the analyser cannot prove the component cannot
contain ``..``.  Tainted components reaching fs sinks are flagged by
the taint check regardless of construction.
"""

from __future__ import annotations

import ast

from . import astutil
from .model import Summary
from .tags import Tables


def is_constant(node: ast.AST, tables: Tables) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        lowered = node.id.lower()
        return (
            node.id == "__file__"
            or lowered in tables.root_name_hints
            or lowered.endswith(tables.root_attr_hints)
        )
    if isinstance(node, ast.Attribute):
        return node.attr.lower().endswith(
            tables.root_attr_hints
        ) or node.attr in {
            "datadir",
            "vardir",
            "htmldir",
            "logdir",
            "moduledir",
        }
    return (
        isinstance(node, ast.Call)
        and astutil.call_name(node)
        in {"dirname", "realpath", "abspath", "expanduser"}
        and all(is_constant(arg, tables) for arg in node.args)
    )


def _arg_is_safe(
    arg: ast.AST,
    tables: Tables,
    summaries: dict[str, Summary],
    safe_names: set[str],
) -> bool:
    if is_constant(arg, tables):
        return True
    if isinstance(arg, ast.Name) and arg.id in safe_names:
        return True
    if isinstance(arg, ast.Call):
        name = astutil.call_name(arg)
        summary = summaries.get(name)
        if summary is not None and summary.is_sanitizer:
            return True
        if (
            "_path" in name
            or name.startswith("sanitize_")
            or name.endswith(("_dir", "safe_join"))
            or name in tables.sanitizer_calls
        ):
            return True
    return False


def join_is_unsafe(
    node: ast.Call,
    tables: Tables,
    summaries: dict[str, Summary],
    safe_names: set[str],
) -> bool:
    dotted = astutil.dotted_name(node.func)
    if dotted == "os.path.join" or (
        astutil.call_name(node) == "join" and "path" in dotted
    ):
        return any(
            not _arg_is_safe(arg, tables, summaries, safe_names)
            for arg in node.args
        )
    return False


def sanitized_names(
    handler: ast.AST,
    tables: Tables,
    summaries: dict[str, Summary],
) -> set[str]:
    """Variables holding sanitized paths (assignments from sanitizers,
    ``*_path``/``*_dir`` helpers, or propagation from such variables)."""
    safe: set[str] = set()

    def targets_of(node: ast.AST) -> list[str]:
        value: ast.AST | None = None
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            value = node.value
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            value = node.value
            targets = [node.target]
        names: list[str] = []
        for target in targets:
            if isinstance(target, ast.Name):
                names.append(target.id)
        return names if value is not None else []

    # Iterate: propagation through plain assignments needs a fixpoint.
    for _ in range(8):
        changed = False
        for node in ast.walk(handler):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            value = node.value
            if value is None:
                continue
            names = targets_of(node)
            newly_safe = False
            if isinstance(value, ast.Call):
                cname = astutil.call_name(value)
                summary = summaries.get(cname)
                if (
                    (summary is not None and summary.is_sanitizer)
                    or cname.endswith(("safe_join", "_dir"))
                    or "_path" in cname
                    or cname.startswith("sanitize_")
                    or cname
                    in {
                        "filename_for_file_resource",
                        "getModuleDir",
                        "get_thumbnail",
                        "try_get_thumbnail",
                    }
                ):
                    newly_safe = True
                if (
                    cname == "dirname"
                    and value.args
                    and isinstance(value.args[0], ast.Name)
                    and value.args[0].id in safe
                ):
                    newly_safe = True
            if isinstance(value, ast.Name) and value.id in safe:
                newly_safe = True
            if isinstance(value, ast.IfExp):
                branch_names = [
                    n.id for n in ast.walk(value) if isinstance(n, ast.Name)
                ]
                if branch_names and all(n in safe for n in branch_names):
                    newly_safe = True
            if newly_safe:
                for name in names:
                    if name not in safe:
                        safe.add(name)
                        changed = True
        if not changed:
            break
    return safe
