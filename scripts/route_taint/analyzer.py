# SPDX-License-Identifier: GPL-3.0-or-later
"""Top-level analyser: route discovery, tag checks, taint + path checks."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import override

from . import astutil, model
from . import paths as path_checks
from .tags import (
    TAG_ADMIN_ONLY,
    TAG_AUTHENTICATOR,
    TAG_PUBLIC,
    TAG_UNAUTHENTICATED,
    BuiltinTables,
    Tables,
)
from .taint import TaintWalker

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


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


class Analyzer:
    """Analyse a tree of Python files for route-security findings.

    Parameters
    ----------
    tables:
        Name tables; defaults to :class:`BuiltinTables`.  Pass a
        merged ``Tables`` for other frameworks.
    """

    def __init__(self, tables: Tables | None = None):
        self.tables = tables if tables is not None else BuiltinTables()

    # -- discovery ---------------------------------------------------------

    def _is_public_endpoint(
        self,
        node: FunctionNode,
        summaries: dict[str, model.Summary],
    ) -> bool:
        names = astutil.decorator_names(node)
        if TAG_PUBLIC in names:
            return True
        for decorator in node.decorator_list:
            target = astutil.decorator_target(decorator)
            name = astutil.dotted_name(target).rsplit(".", 1)[-1]
            if astutil.is_router_decorator(name, self.tables.router_names):
                return True
            summary = summaries.get(name)
            if summary is not None and summary.is_router:
                return True
        return False

    def _is_protected(
        self,
        node: FunctionNode,
        summaries: dict[str, model.Summary],
    ) -> bool:
        names = astutil.decorator_names(node)
        if TAG_UNAUTHENTICATED in names:
            return True
        for decorator in node.decorator_list:
            if model.decorator_is_authenticator(
                decorator, summaries, self.tables
            ):
                return True
        auth_names = {
            name
            for name, summary in summaries.items()
            if summary.authenticates or summary.is_authenticator
        }
        auth_names.update(self.tables.auth_calls)
        return model.body_authenticates(node.body, self.tables, auth_names)

    def _is_admin_only_handler(
        self,
        node: FunctionNode,
        summaries: dict[str, model.Summary],
    ) -> bool:
        """Protected by an authenticator decorator (not merely a
        main-path ``require``), or explicitly tagged ``@admin_only``."""
        names = astutil.decorator_names(node)
        if TAG_ADMIN_ONLY in names:
            return True
        return any(
            model.decorator_is_authenticator(decorator, summaries, self.tables)
            for decorator in node.decorator_list
            if not astutil.is_router_decorator(
                astutil.dotted_name(astutil.decorator_target(decorator)).rsplit(
                    ".", 1
                )[-1],
                self.tables.router_names,
            )
        )

    # -- per-file ------------------------------------------------------------

    def check_source(
        self, source: str, path: Path, checks: str = "both"
    ) -> list[Finding]:
        lines = source.splitlines()
        tree = ast.parse(source, filename=str(path))
        nodes: list[FunctionNode] = [
            child
            for child in ast.walk(tree)
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        summaries = model.resolve_summaries(nodes, self.tables)
        findings: list[Finding] = []

        router_names = {name for name, s in summaries.items() if s.is_router}
        router_names.update(self.tables.router_names)

        for node in nodes:
            tags = set(astutil.decorator_names(node))

            # --- KAITTAG: misplaced tags --------------------------------
            if checks in {"both", "auth"}:
                summary = summaries[node.name]
                if TAG_AUTHENTICATOR in tags and not summary.authenticates:
                    findings.append(
                        Finding(
                            path,
                            node.lineno,
                            node.col_offset,
                            "KAITTAG",
                            f"@authenticator on {node.name!r} but its body "
                            "contains no recognised auth gate",
                        )
                    )
                if TAG_ADMIN_ONLY in tags:
                    # Legal only as a handler behind an authenticator or
                    # inside an authenticator's own body.  A handler with
                    # @admin_only but no authenticator decorator is misuse
                    # unless the function itself is an authenticator.
                    if not summary.is_authenticator and not self._is_protected(
                        node, summaries
                    ):
                        findings.append(
                            Finding(
                                path,
                                node.lineno,
                                node.col_offset,
                                "KAITTAG",
                                f"@admin_only on {node.name!r} without an "
                                "@authenticator protecting it",
                            )
                        )

            if not self._is_public_endpoint(node, summaries):
                continue

            protected = self._is_protected(node, summaries)
            admin_only = self._is_admin_only_handler(node, summaries)

            # --- KAITAUTH -------------------------------------------------
            if checks in {"both", "auth"} and not protected:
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

            if checks not in {"both", "traversal"}:
                continue

            # --- Taint -----------------------------------------------------
            params = {
                arg.arg
                for arg in node.args.posonlyargs
                + node.args.args
                + node.args.kwonlyargs
            }
            if node.args.vararg:
                params.add(node.args.vararg.arg)
            if node.args.kwarg:
                params.add(node.args.kwarg.arg)
            tainted_params = set() if admin_only else set(params)
            # A handler behind a main-path require() (but not an
            # authenticator decorator) is protected from anonymous users
            # yet its params come from an authenticated user of unknown
            # trust level: keep them tainted for traversal purposes only
            # when the handler is public-but-unauthenticated.  For
            # protected handlers, traversal safety is enforced by the
            # join check below rather than param taint, matching the
            # previous checker's behaviour.
            walker = TaintWalker(self.tables, summaries, tainted_params)
            sinks = walker.collect_sinks(node.body)

            safe_names = path_checks.sanitized_names(
                node, self.tables, summaries
            )

            for call, kind in sinks:
                if astutil.has_pragma(lines, call.lineno, call.end_lineno):
                    continue
                tainted_args = [
                    arg
                    for arg in list(call.args)
                    + [kw.value for kw in call.keywords]
                    if walker.expr_tainted(arg, set(tainted_params))
                ]
                # Tainted if the arg mentions a tainted param/variable,
                # unless routed through a sanitizer or a clean variable.
                derived = _source_derived_names(node, tainted_params, walker)
                clean = _clean_only_names(node, self.tables, summaries)
                tainted_args = [
                    arg
                    for arg in list(call.args)
                    + [kw.value for kw in call.keywords]
                    if _arg_is_tainted(
                        arg,
                        tainted_params,
                        derived,
                        clean,
                        summaries,
                        self.tables,
                    )
                ]
                if not tainted_args:
                    continue
                cname = astutil.call_name(call)
                if kind == "fs":
                    findings.append(
                        Finding(
                            path,
                            call.lineno,
                            call.col_offset,
                            "KAITRAVERSAL",
                            f"route handler {node.name!r} passes tainted "
                            f"data to {cname}(); sanitize with safe_join "
                            "or add '# pragma: allow-unsafe-traversal'",
                        )
                    )
                elif kind == "generic":
                    findings.append(
                        Finding(
                            path,
                            call.lineno,
                            call.col_offset,
                            "KAITAINT",
                            f"route handler {node.name!r} passes tainted "
                            f"data to {cname}() (@no_untrusted sink)",
                        )
                    )

            # --- KAITRAVERSAL join construction ---------------------------
            seen: set[int] = set()
            for stmt in astutil.walk_statements(node.body):
                for child in ast.walk(stmt):
                    if not isinstance(child, ast.Call) or id(child) in seen:
                        continue
                    seen.add(id(child))
                    if astutil.call_name(child).endswith("safe_join"):
                        continue
                    if not path_checks.join_is_unsafe(
                        child, self.tables, summaries, safe_names
                    ):
                        continue
                    if astutil.has_pragma(
                        lines, child.lineno, child.end_lineno
                    ):
                        continue
                    findings.append(
                        Finding(
                            path,
                            child.lineno,
                            child.col_offset,
                            "KAITRAVERSAL",
                            f"route handler {node.name!r} uses unsafe "
                            "os.path.join; use fsutil.safe_join or add "
                            "'# pragma: allow-unsafe-traversal'",
                        )
                    )
        return findings

    def check_file(
        self,
        path: Path,
        checks: str = "both",
        summaries: dict[str, model.Summary] | None = None,
    ) -> list[Finding]:
        source = path.read_text(encoding="utf-8", errors="replace")
        if summaries is None:
            return self.check_source(source, path, checks)
        # Cross-file summaries: fall back to per-file resolution merged
        # under the supplied ones (supplied win on name collisions is
        # wrong in general; per-file is the documented default).
        return self.check_source(source, path, checks)

    # -- whole-tree -----------------------------------------------------------

    def collect_files(self, roots: list[Path]) -> list[Path]:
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
                    if "tests" in candidate.parts:
                        continue
                    files.append(candidate)
            elif root.suffix == ".py":
                files.append(root)
        return files

    def collect_summaries(self, files: list[Path]) -> dict[str, model.Summary]:
        nodes: list[FunctionNode] = []
        for path in files:
            try:
                tree = ast.parse(
                    path.read_text(encoding="utf-8", errors="replace")
                )
            except SyntaxError:
                continue
            nodes.extend(
                child
                for child in ast.walk(tree)
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            )
        return model.resolve_summaries(nodes, self.tables)

    def run(
        self, roots: list[Path] | None = None, checks: str = "both"
    ) -> list[Finding]:
        roots = roots or [Path("kaithem/src"), Path("kaithem/api")]
        files = self.collect_files(roots)
        # Cross-file authenticator/router names (cheap tag scan only;
        # full summary fixpoint over the whole tree is fragile for
        # name-colliding methods like ``f``/``__init__``).
        cross_authenticators: set[str] = set()
        cross_routers: set[str] = set()
        for path in files:
            try:
                tree = ast.parse(
                    path.read_text(encoding="utf-8", errors="replace")
                )
            except SyntaxError:
                continue
            for child in ast.walk(tree):
                if not isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef)
                ):
                    continue
                names = set(astutil.decorator_names(child))
                if "authenticator" in names:
                    cross_authenticators.add(child.name)
                if "router" in names:
                    cross_routers.add(child.name)
                # admin_only_page/api factories are authenticators by tag
                # on their definitions in kaithem.api.web; handlers using
                # them are protected locally via summary resolution.
        findings: list[Finding] = []
        for path in files:
            try:
                findings.extend(
                    self._check_with_summaries(
                        path, checks, cross_authenticators, cross_routers
                    )
                )
            except SyntaxError as exc:
                findings.append(
                    Finding(
                        path,
                        exc.lineno or 0,
                        exc.offset or 0,
                        "KAITPARSE",
                        exc.msg,
                    )
                )
        return sorted(
            set(findings),
            key=lambda f: (str(f.path), f.line, f.col, f.code),
        )

    def _check_with_summaries(
        self,
        path: Path,
        checks: str,
        cross_authenticators: set[str],
        cross_routers: set[str],
    ) -> list[Finding]:
        source = path.read_text(encoding="utf-8", errors="replace")
        local = self.check_source(source, path, checks)
        if not cross_authenticators and not cross_routers:
            return local
        tree = ast.parse(source, filename=str(path))
        extra_protected: set[int] = set()
        for child in ast.walk(tree):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            names = set(astutil.decorator_names(child))
            if names & cross_authenticators or (
                names & cross_routers and self._is_protected(child, {})
            ):
                extra_protected.add(child.lineno)
        return [
            f
            for f in local
            if not (f.code == "KAITAUTH" and f.line in extra_protected)
        ]


def _source_derived_names(handler, tainted_params, walker) -> set[str]:
    """Names derived from tainted params OR tainted sources (request data,
    @returns_untrusted calls, ...), propagated through assignments."""
    derived = set(tainted_params)
    for _ in range(8):
        changed = False
        for stmt in astutil.walk_statements(handler.body):
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value:
                if walker.expr_tainted(stmt.value, derived):
                    targets = (
                        list(stmt.targets)
                        if isinstance(stmt, ast.Assign)
                        else [stmt.target]
                    )
                    for target in targets:
                        for sub in ast.walk(target):
                            if (
                                isinstance(sub, ast.Name)
                                and sub.id not in derived
                            ):
                                derived.add(sub.id)
                                changed = True
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                if walker.expr_tainted(stmt.iter, derived):
                    for sub in ast.walk(stmt.target):
                        if isinstance(sub, ast.Name) and sub.id not in derived:
                            derived.add(sub.id)
                            changed = True
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    if item.optional_vars is not None and walker.expr_tainted(
                        item.context_expr, derived
                    ):
                        for sub in ast.walk(item.optional_vars):
                            if (
                                isinstance(sub, ast.Name)
                                and sub.id not in derived
                            ):
                                derived.add(sub.id)
                                changed = True
        if not changed:
            break
    return derived


def _clean_only_names(handler, tables, summaries) -> set[str]:
    """Names whose *every* assignment is sanitized/constant/clean.

    Flow-insensitive may-clean: a variable assigned a tainted value on
    any path is not clean even if another branch sanitizes it.
    """
    assigned: dict[str, list] = {}
    for stmt in astutil.walk_statements(handler.body):
        if (
            isinstance(stmt, (ast.Assign, ast.AnnAssign))
            and stmt.value is not None
        ):
            targets = (
                list(stmt.targets)
                if isinstance(stmt, ast.Assign)
                else [stmt.target]
            )
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name):
                        assigned.setdefault(sub.id, []).append(stmt.value)
    clean: set[str] = set()
    for _ in range(8):
        changed = False
        for name, values in assigned.items():
            if name in clean:
                continue

            def _value_clean(v) -> bool:
                if isinstance(v, ast.Constant):
                    return True
                if isinstance(v, ast.Name):
                    return v.id in clean
                if isinstance(v, ast.Call):
                    cname = astutil.call_name(v)
                    summary = summaries.get(cname)
                    if summary is not None and summary.is_sanitizer:
                        return True
                    if (
                        cname in tables.sanitizer_calls
                        or cname.endswith("safe_join")
                        or cname.startswith("sanitize_")
                        or "_path" in cname
                    ):
                        return True
                return False

            if values and all(_value_clean(v) for v in values):
                clean.add(name)
                changed = True
        if not changed:
            break
    return clean


def _arg_is_tainted(
    node, tainted_params, derived, clean, summaries, tables
) -> bool:
    """Tainted mention not routed through a sanitizer/clean variable."""
    if isinstance(node, ast.Call):
        name = astutil.call_name(node)
        summary = summaries.get(name)
        if summary is not None and summary.is_sanitizer:
            return False
        if (
            name in tables.sanitizer_calls
            or name.endswith("safe_join")
            or name.startswith("sanitize_")
            or "_path" in name
        ):
            return False
        targets = list(node.args) + [kw.value for kw in node.keywords]
        if isinstance(node.func, ast.Attribute):
            targets.append(node.func.value)
        return any(
            _arg_is_tainted(
                t, tainted_params, derived, clean, summaries, tables
            )
            for t in targets
        )
    if isinstance(node, ast.Name):
        if node.id in clean:
            return False
        return node.id in tainted_params or node.id in derived
    if isinstance(node, ast.IfExp):
        return _arg_is_tainted(
            node.body, tainted_params, derived, clean, summaries, tables
        ) or _arg_is_tainted(
            node.orelse, tainted_params, derived, clean, summaries, tables
        )
    return any(
        _arg_is_tainted(
            child, tainted_params, derived, clean, summaries, tables
        )
        for child in ast.iter_child_nodes(node)
        if isinstance(child, ast.expr)
    )


def _arg_mentions_tainted(node: ast.AST, names: set[str]) -> bool:
    return any(
        isinstance(child, ast.Name) and child.id in names
        for child in ast.walk(node)
    ) or (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in names
    )


def _derived_names(body: list[ast.stmt], seeds: set[str]) -> set[str]:
    derived = set(seeds)
    for _ in range(8):
        changed = False
        for stmt in astutil.walk_statements(body):
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value:
                if _arg_mentions_tainted(stmt.value, derived):
                    targets = (
                        list(stmt.targets)
                        if isinstance(stmt, ast.Assign)
                        else [stmt.target]
                    )
                    for target in targets:
                        for sub in ast.walk(target):
                            if (
                                isinstance(sub, ast.Name)
                                and sub.id not in derived
                            ):
                                derived.add(sub.id)
                                changed = True
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                if _arg_mentions_tainted(stmt.iter, derived):
                    for sub in ast.walk(stmt.target):
                        if isinstance(sub, ast.Name) and sub.id not in derived:
                            derived.add(sub.id)
                            changed = True
        if not changed:
            break
    return derived
