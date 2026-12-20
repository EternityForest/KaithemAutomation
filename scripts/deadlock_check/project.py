# SPDX-License-Identifier: GPL-3.0-or-later
"""Index every Python file, then extract per-function events."""

from __future__ import annotations

import ast
from pathlib import Path

from . import walker
from .config import Config
from .index import (
    Collected,
    collect_files,
    dotted_name,
    index_tree,
    resolve_import_aliases,
)
from .model import FunctionInfo


def build_index(
    roots: list[Path], config: Config
) -> tuple[Collected, dict[Path, str]]:
    """Parse all files under ``roots`` and extract function events."""
    collected = Collected()
    trees: dict[Path, ast.Module] = {}
    sources: dict[Path, str] = {}
    files = collect_files(roots, config)
    for path in files:
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(path))
        except (OSError, SyntaxError, ValueError):
            continue
        trees[path] = tree
        sources[path] = source
        index_tree(tree, path, config, collected)

    # Resolve entry-point decorator locks now that all constructors
    # are known (decorator receiver may be a lock created elsewhere).
    resolve_import_aliases(collected)
    for info in collected.functions.values():
        refined: list = []
        for lock in info.entry_locks:
            known = collected.locks.get(lock.key)
            refined.append(known if known is not None else lock)
        info.entry_locks = tuple(refined)

    # A bare key registered without scope (e.g. an annotation seen
    # where the class stack was unknown) must not override a scoped
    # constructor identity: prefer a known scoped entry when one
    # exists for the same receiver name.
    for key in list(collected.locks):
        if "::" in key:
            continue
        scoped_variants = [
            lock
            for scoped_key, lock in collected.locks.items()
            if scoped_key.endswith(f"::{key}")
        ]
        known_scoped = [
            lock for lock in scoped_variants if lock.kind != "unknown"
        ]
        if known_scoped and collected.locks[key].kind == "unknown":
            collected.locks[key] = known_scoped[0]

    # Extract events with the complete lock registry.
    for path, tree in trees.items():
        _extract_from_tree(tree, path, config, collected)
    return collected, sources


def _extract_from_tree(
    tree: ast.Module, path: Path, config: Config, collected: Collected
) -> None:
    nodes: dict[tuple[int, int], FunctionInfo] = {}
    for info in collected.functions.values():
        if info.path == path:
            nodes[(info.line, info.col)] = info

    def visit(node: ast.AST, qual_stack: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, [*qual_stack, child.name])
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = ".".join([*qual_stack, child.name])
                key = (child.lineno, child.col_offset)
                info = nodes.get(key)
                if info is None or info.qname != f"{path}:{qual}":
                    info = collected.functions.get(f"{path}:{qual}")
                if info is not None:
                    walker.extract_events(child, info, config, collected)
                visit(child, [*qual_stack, child.name])
            else:
                visit(child, qual_stack)

    visit(tree, [])


def simple_name_index(
    collected: Collected,
) -> dict[str, list[FunctionInfo]]:
    """Map simple (and dotted) callee names to candidate functions."""
    # Key choice matters for precision: bare calls (``get()``) look up
    # their simple name, so the simple-name bucket is the one bare
    # resolution reads.  A dotted key (``Class.method``) is only fed
    # by an explicit ``Class.method(...)`` call and is looked up
    # directly, so its bucket stays small even when the simple-name
    # bucket for the same tail is large.  ``self.method(...)`` calls
    # are resolved by tail name in the walker, so method bodies are
    # reachable from their own class; the cross-class tail noise
    # they add is what the fan-out cap in the analyser bounds.
    by_name: dict[str, list[FunctionInfo]] = {}
    for info in collected.functions.values():
        by_name.setdefault(info.name, []).append(info)
        dotted = info.qname.split(":", 1)[-1]
        by_name.setdefault(dotted, []).append(info)
    return by_name


__all__ = ["build_index", "simple_name_index", "dotted_name"]
