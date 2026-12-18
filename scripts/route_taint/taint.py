# SPDX-License-Identifier: GPL-3.0-or-later
"""Flow-sensitive intra-procedural taint for one function body.

Taint is a may-analysis: a variable is tainted if *any* assignment
reaching a use may be tainted.  Branches are merged by union, loops
are iterated to a fixpoint.  Closures defined in the body inherit the
enclosing taint environment (Kaithem's
``copy_current_request_context`` pattern).
"""

from __future__ import annotations

import ast

from . import astutil
from .model import Summary
from .tags import Tables

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

# Sink call sites collected during the walk:
# (call node, sink kind) where kind is "fs" or "generic".
SinkSite = tuple[ast.Call, str]


class TaintWalker:
    def __init__(
        self,
        tables: Tables,
        summaries: dict[str, Summary],
        tainted_params: set[str],
    ):
        self.tables = tables
        self.summaries = summaries
        self.tainted_params = set(tainted_params)
        self.sinks: list[SinkSite] = []

    # -- expression taint -------------------------------------------------

    def expr_tainted(self, node: ast.AST | None, env: set[str]) -> bool:
        if node is None:
            return False
        if isinstance(node, ast.Constant):
            return False
        if isinstance(node, ast.Name):
            return node.id in env
        if isinstance(node, ast.Attribute):
            if node.attr in self.tables.tainted_attributes:
                return True
            dotted = astutil.dotted_name(node)
            if self._under_tainted_root(dotted):
                return True
            return self.expr_tainted(node.value, env)
        if isinstance(node, ast.Subscript):
            if self.expr_tainted(node.value, env):
                return True
            return self.expr_tainted(node.slice, env)
        if isinstance(node, ast.Call):
            return self._call_tainted(node, env)
        if isinstance(node, ast.Await):
            return self.expr_tainted(node.value, env)
        if isinstance(node, ast.IfExp):
            return self.expr_tainted(node.body, env) or self.expr_tainted(
                node.orelse, env
            )
        if isinstance(node, ast.BinOp):
            return self.expr_tainted(node.left, env) or self.expr_tainted(
                node.right, env
            )
        if isinstance(node, ast.BoolOp):
            return any(self.expr_tainted(v, env) for v in node.values)
        if isinstance(node, ast.JoinedStr):  # f-string
            return any(self.expr_tainted(v, env) for v in node.values)
        if isinstance(node, ast.FormattedValue):
            return self.expr_tainted(node.value, env)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return any(self.expr_tainted(e, env) for e in node.elts)
        if isinstance(node, ast.Dict):
            return any(
                self.expr_tainted(k, env) or self.expr_tainted(v, env)
                for k, v in zip(node.keys, node.values)
            )
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return self.expr_tainted(node.elt, env) or any(
                self.expr_tainted(gen.iter, env) for gen in node.generators
            )
        if isinstance(node, ast.DictComp):
            return (
                self.expr_tainted(node.key, env)
                or self.expr_tainted(node.value, env)
                or any(
                    self.expr_tainted(gen.iter, env) for gen in node.generators
                )
            )
        if isinstance(node, ast.UnaryOp):
            return self.expr_tainted(node.operand, env)
        if isinstance(node, ast.Starred):
            return self.expr_tainted(node.value, env)
        if isinstance(node, ast.NamedExpr):
            return self.expr_tainted(node.value, env)
        if isinstance(node, ast.Lambda):
            return False
        # Conservative fallback: any tainted child taints the expression,
        # except calls handled above and comparisons (bool results).
        if isinstance(node, ast.Compare):
            return False
        return any(
            self.expr_tainted(child, env)
            for child in ast.iter_child_nodes(node)
            if isinstance(child, ast.expr)
        )

    def _under_tainted_root(self, dotted: str) -> bool:
        return any(
            dotted == root or dotted.startswith(root + ".")
            for root in self.tables.tainted_roots
        )

    def _call_tainted(self, node: ast.Call, env: set[str]) -> bool:
        name = astutil.call_name(node)
        dotted = astutil.dotted_name(node.func)
        summary = self.summaries.get(name)

        if summary is not None and summary.is_sanitizer:
            return False
        if name in self.tables.sanitizer_calls or name.endswith("safe_join"):
            return False
        if (
            name.startswith("sanitize_")
            or "_path" in name
            or name.endswith("_dir")
        ):
            return False
        if summary is not None and summary.returns_untrusted:
            return True
        if name in self.tables.returns_untrusted_calls:
            return True
        if dotted in self.tables.sink_dotted and name in {"get_data"}:
            return True
        # Method call on a tainted object: .get/.strip/.split/... propagate.
        func = node.func
        if isinstance(func, ast.Attribute):
            if self.expr_tainted(func.value, env):
                # String transformations stay tainted; a few are known
                # non-propagating for our purposes (bool/int conversion
                # sanitizes for generic sinks but NOT for paths — handled
                # by callers only for sink purposes; keep taint here).
                if name in {"isdigit", "isnumeric", "isalpha", "isalnum"}:
                    return False
                return True
        if summary is not None and summary.returns_tainted_if_params_tainted:
            return any(
                self.expr_tainted(arg, env)
                for arg in list(node.args) + [kw.value for kw in node.keywords]
            )
        # Unknown call: taint propagates from arguments (conservative for
        # helpers in the same project; stdlib noise is limited because
        # sink checks only fire on tainted args).
        return any(
            self.expr_tainted(arg, env)
            for arg in list(node.args) + [kw.value for kw in node.keywords]
        )

    # -- sink classification ----------------------------------------------

    def sink_kind(self, node: ast.Call) -> str | None:
        name = astutil.call_name(node)
        dotted = astutil.dotted_name(node.func)
        if dotted == "re.compile":
            return None
        summary = self.summaries.get(name)
        if summary is not None and summary.is_sanitizer:
            return None
        if (
            name in self.tables.fs_sink_calls
            or dotted in self.tables.fs_sink_dotted
        ):
            return "fs"
        if summary is not None and summary.is_no_untrusted:
            return "generic"
        if name in self.tables.sink_calls or dotted in self.tables.sink_dotted:
            # yaml.load/safe_load distinction: safe_load is fine.
            if name in {"load", "loads"} and dotted.startswith("yaml"):
                if "safe" in dotted:
                    return None
                return "generic"
            if name == "compile" and dotted == "re.compile":
                return None
            if name == "getattr" and len(node.args) < 3:
                # getattr(obj, "name") with tainted name is still a sink
                # candidate; keep it.
                return "generic"
            return "generic"
        if name == "join" and "path" in dotted:
            return "fs_join"
        return None

    def collect_sinks(self, body: list[ast.stmt]) -> list[SinkSite]:
        self.sinks = []
        env: set[str] = set(self.tainted_params)
        self._walk_body(body, env)
        return self.sinks

    # -- statement walk -----------------------------------------------------

    def _walk_body(self, body: list[ast.stmt], env: set[str]) -> set[str]:
        for stmt in body:
            env = self._walk_stmt(stmt, env)
        return env

    def _record_sinks_in(self, node: ast.AST, env: set[str]) -> None:
        for child in ast.walk(node):
            if isinstance(child, ast.Call):
                kind = self.sink_kind(child)
                if kind is not None:
                    self.sinks.append((child, kind))

    def _targets(self, target: ast.AST) -> list[str]:
        if isinstance(target, ast.Name):
            return [target.id]
        if isinstance(target, (ast.Tuple, ast.List)):
            names: list[str] = []
            for elt in target.elts:
                names.extend(self._targets(elt))
            return names
        if isinstance(target, ast.Starred):
            return self._targets(target.value)
        return []

    def _walk_stmt(self, stmt: ast.stmt, env: set[str]) -> set[str]:
        env = set(env)
        self._record_sinks_in(stmt, env)

        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            value = stmt.value
            tainted = self.expr_tainted(value, env)
            targets = (
                list(stmt.targets)
                if isinstance(stmt, ast.Assign)
                else [stmt.target]
            )
            for target in targets:
                for name in self._targets(target):
                    if tainted:
                        env.add(name)
                    else:
                        env.discard(name)
            return env

        if isinstance(stmt, ast.AugAssign):
            if self.expr_tainted(stmt.value, env):
                for name in self._targets(stmt.target):
                    env.add(name)
            return env

        if isinstance(stmt, ast.If):
            body_env = self._walk_body(stmt.body, env)
            else_env = (
                self._walk_body(stmt.orelse, env) if stmt.orelse else set(env)
            )
            return body_env | else_env

        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            loop_env = set(env)
            for _ in range(8):
                updated = set(loop_env)
                if isinstance(stmt, (ast.For, ast.AsyncFor)):
                    if self.expr_tainted(stmt.iter, loop_env):
                        for name in self._targets(stmt.target):
                            updated.add(name)
                updated = self._walk_body(stmt.body, updated)
                if updated == loop_env:
                    loop_env = updated
                    break
                loop_env = updated
            if stmt.orelse:
                loop_env = self._walk_body(stmt.orelse, loop_env)
            return env | loop_env

        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                if item.optional_vars is not None and self.expr_tainted(
                    item.context_expr, env
                ):
                    for name in self._targets(item.optional_vars):
                        env.add(name)
            return self._walk_body(stmt.body, env)

        if isinstance(stmt, (ast.Try, ast.TryStar)):
            merged = self._walk_body(stmt.body, env)
            for handler in stmt.handlers:
                merged |= self._walk_body(handler.body, env)
            if stmt.orelse:
                merged = self._walk_body(stmt.orelse, merged)
            return (
                self._walk_body(stmt.finalbody, merged)
                if stmt.finalbody
                else merged
            )

        if isinstance(stmt, ast.Match):
            merged = set(env)
            for case in stmt.cases:
                case_env = set(env)
                if case.pattern is not None:
                    for sub in ast.walk(case.pattern):
                        if isinstance(sub, ast.MatchAs) and sub.name:
                            # Pattern binding from a tainted subject is
                            # approximated by tainting on any MatchAs when
                            # the subject is tainted.
                            if self.expr_tainted(stmt.subject, env):
                                case_env.add(sub.name)
                merged |= self._walk_body(case.body, case_env)
            return merged

        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Closures inherit the enclosing environment; their internal
            # sinks are collected when the closure is analysed as part of
            # the handler (see analyzer).  Still record sinks reachable
            # via this definition's subtree with current env.
            inner_params = {
                arg.arg
                for arg in stmt.args.posonlyargs
                + stmt.args.args
                + stmt.args.kwonlyargs
            }
            inner_env = (env - inner_params) | {
                p for p in inner_params if p in self.tainted_params
            }
            saved = set(self.tainted_params)
            self._walk_body(stmt.body, inner_env)
            self.tainted_params = saved
            return env

        if isinstance(
            stmt,
            (ast.Import, ast.ImportFrom, ast.Pass, ast.Break, ast.Continue),
        ):
            return env

        # Expr/Return/Raise/etc.: NamedExpr targets handled generically.
        for child in ast.walk(stmt):
            if isinstance(child, ast.NamedExpr) and isinstance(
                child.target, ast.Name
            ):
                if self.expr_tainted(child.value, env):
                    env.add(child.target.id)
        return env
