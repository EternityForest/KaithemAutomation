# SPDX-License-Identifier: GPL-3.0-or-later
"""Graph helpers built on rustworkx.

Two graphs are used:

* a *state graph* keyed by ``(Function, LockSet)`` states, walked to a
  fixpoint (see analyzer), and
* a *lock-order graph* whose nodes are locks and whose edges record
  "was acquired while held" pairs; cycles there are deadlocks.

rustworkx is a hard dependency of this tool (``[dependency-groups].dev``
in the project pyproject, or ``pip install rustworkx`` standalone).
"""

from __future__ import annotations

import rustworkx as rx


def strongly_connected_components(
    nodes: list[str], edges: list[tuple[str, str]]
) -> list[list[str]]:
    """SCCs (each sorted) of a small directed graph, via rustworkx."""
    graph: rx.PyDiGraph = rx.PyDiGraph()
    index: dict[str, int] = {}
    for node in nodes:
        index[node] = graph.add_node(node)
    for src, dst in edges:
        if src in index and dst in index and src != dst:
            graph.add_edge(index[src], index[dst], None)
    components = rx.strongly_connected_components(graph)
    result: list[list[str]] = []
    for component in components:
        labels = sorted(str(graph[node]) for node in component)
        result.append(labels)
    result.sort(key=lambda labels: labels[0] if labels else "")
    return result


def find_cycle_path(
    nodes: list[str], edges: list[tuple[str, str]], start: str
) -> list[str]:
    """A concrete cycle through ``start`` as ``[a, b, ..., a]``, or []."""
    graph: rx.PyDiGraph = rx.PyDiGraph()
    index: dict[str, int] = {}
    for node in nodes:
        index[node] = graph.add_node(node)
    for src, dst in edges:
        if src in index and dst in index:
            graph.add_edge(index[src], index[dst], None)
    cycle_edges = rx.digraph_find_cycle(graph, source=index[start])
    path = [str(graph[src]) for src, _dst in cycle_edges]
    if path:
        path.append(path[0])
    return path


def reachable_from(roots: list[str], edges: list[tuple[str, str]]) -> set[str]:
    """Nodes reachable from ``roots`` following ``edges``."""
    adjacency: dict[str, list[str]] = {}
    for src, dst in edges:
        adjacency.setdefault(src, []).append(dst)
    seen: set[str] = set(roots)
    stack = list(roots)
    while stack:
        node = stack.pop()
        for nxt in adjacency.get(node, ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen
