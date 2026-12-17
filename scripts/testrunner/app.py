# SPDX-License-Identifier: GPL-3.0-or-later
"""Textual TUI: dashboard, tree sidebar, inspector rail.

Layout:
* Header     — title, config path, running indicator.
* Left rail  — filter Input + Tree (Dashboard root node, Fixtures,
               TestGroups → files) with status glyphs.
* Center     — log pane for the selected node (Dashboard = combined).
* Right rail — Inspector: status/last/next action, plus action
               buttons (Run selected / Run group / Run all / Stop /
               Teardown / Sudo password…).
* Footer     — keybinds.

Sudo: the password modal (``p``) captures it into RAM only; it is
cleared on exit.  Never written anywhere, never shown in a log.
"""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import override

from textual import on
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Label,
    Log,
    Static,
    Tree,
)
from textual.widgets._tree import TreeNode

from .config import command_text
from .engine import Engine, NodeState, Status

GLYPH = {
    Status.IDLE: "○",
    Status.RUNNING: "▶",
    Status.PASSED: "✓",
    Status.FAILED: "✗",
    Status.STOPPED: "■",
    Status.SKIPPED: "»",
}


def _fmt_time(stamp: float | None) -> str:
    if stamp is None:
        return "—"
    return time.strftime("%H:%M:%S", time.localtime(stamp))


def _fmt_dur(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    return f"{seconds:.1f}s"


class PasswordModal(ModalScreen[str | None]):
    """Ask for the sudo password; returns it or None. RAM only."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    @override
    def compose(self) -> ComposeResult:
        with Vertical(id="pw-box"):
            yield Label(
                "sudo password (kept in RAM until you close "
                "the TUI; leave blank to skip)"
            )
            yield Input(placeholder="password", password=True, id="pw-input")
            yield Label("[Enter] confirm   [Esc] cancel")

    def on_mount(self) -> None:
        self.query_one("#pw-input", Input).focus()

    @on(Input.Submitted, "#pw-input")
    def _submit(self) -> None:
        value = self.query_one("#pw-input", Input).value
        self.dismiss(value or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmModal(ModalScreen[bool]):
    """Yes/no confirmation for destructive actions."""

    BINDINGS = [("escape", "cancel", "No")]

    def __init__(self, question: str) -> None:
        super().__init__()
        self._question = question

    @override
    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Label(self._question)
            with Horizontal():
                yield Button("Yes", id="confirm-yes", variant="error")
                yield Button("No", id="confirm-no")

    @on(Button.Pressed, "#confirm-yes")
    def _yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#confirm-no")
    def _no(self) -> None:
        self.dismiss(False)

    def action_cancel(self) -> None:
        self.dismiss(False)


class TestRunnerApp(App[None]):
    """Dashboard TUI over an Engine instance."""

    TITLE = "run-tests"
    CSS = """
    Screen { layout: horizontal; }
    #left-rail { width: 38; }
    #center-pane { width: 1fr; }
    #inspector { width: 42; }
    #tree { height: 1fr; }
    #log-pane { height: 1fr; }
    #pw-box, #confirm-box {
        width: 60; height: auto; padding: 1 2;
        background: $surface; border: thick $primary;
    }
    """

    BINDINGS = [
        ("r", "run_selected", "Run selected"),
        ("R", "run_all", "Run all"),
        ("s", "stop", "Stop"),
        ("t", "teardown", "Teardown fixtures"),
        ("p", "password", "Sudo password…"),
        ("/", "focus_filter", "Filter"),
        ("escape", "clear_filter", "Clear filter"),
        ("q", "quit_app", "Quit"),
    ]

    def __init__(self, engine: Engine) -> None:
        super().__init__()
        self.engine = engine
        self._selected = "dashboard"
        self._lines_seen: dict[str, int] = {}
        self._pw_task: asyncio.Task[str | None] | None = None
        self._tree_nodes: dict[str, TreeNode] = {}
        self._app_thread_id: int | None = None
        engine.listener = self._on_engine_line

    # -- threading --------------------------------------------------------
    # The engine runs on this app's event loop (asyncio subprocesses,
    # workers with thread=False), so its listener fires on the app
    # thread. Widget updates must then be *direct*:
    # call_from_thread() raises RuntimeError on the app thread by
    # design. We only hop threads if a listener ever fires off-loop.

    def _on_app_thread(self) -> bool:
        return (
            self._app_thread_id is None
            or threading.get_ident() == self._app_thread_id
        )

    def _dispatch_to_app(self, callback: Callable, *args: object) -> None:
        """Run callback on the app thread, from whichever thread."""
        if self._on_app_thread():
            callback(*args)
        else:
            self.call_from_thread(callback, *args)  # type: ignore[arg-type]

    # -- sudo provider (called from engine worker, app thread) ------------

    async def _ask_password(self) -> str | None:
        if self.engine.has_sudo_password:
            return self.engine._sudo_password  # noqa: SLF001
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str | None] = loop.create_future()

        def _done(value: str | None) -> None:
            if not future.done():
                future.set_result(value)

        def _open() -> None:
            try:
                self.push_screen(PasswordModal(), callback=lambda v: _done(v))
            except Exception:  # noqa: BLE001 - headless fallback
                _done(None)

        self._dispatch_to_app(_open)
        try:
            return await asyncio.wait_for(future, timeout=300)
        except TimeoutError:
            return None

    # -- engine listener --------------------------------------------------

    def _on_engine_line(self, kind: str, node_id: str, line: str) -> None:
        if kind != "line":
            return
        self._dispatch_to_app(self._refresh_panes, node_id, line)

    # -- layout -----------------------------------------------------------

    @override
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal():
            with Vertical(id="left-rail"):
                yield Input(
                    placeholder="filter…  ( / to focus )", id="filter-input"
                )
                yield Tree("Tests", id="tree")
            with Vertical(id="center-pane"):
                yield Log(id="log-pane", highlight=True)
            with Vertical(id="inspector"):
                yield Static("Inspector", id="insp-title")
                yield VerticalScroll(Static("…", id="insp-body"))
                yield Button("▶ Run selected  (r)", id="btn-run-selected")
                yield Button("▶▶ Run group / Run all  (R)", id="btn-run-all")
                yield Button("■ Stop  (s)", id="btn-stop", variant="error")
                yield Button("⤺ Teardown fixtures  (t)", id="btn-teardown")
                yield Button("🔑 Sudo password…  (p)", id="btn-password")
                yield Static("", id="insp-status")
        yield Footer()

    def on_mount(self) -> None:
        self._app_thread_id = threading.get_ident()
        tree = self.query_one("#tree", Tree)
        tree.show_root = False
        self._build_tree()
        self._load_log("dashboard")
        self._refresh_inspector()
        self.set_interval(0.5, self._tick)

    # -- tree helpers -------------------------------------------------------

    def _label(self, node_id: str) -> str:
        node = self.engine.nodes.get(node_id)
        if node is None:
            return node_id
        return f"{GLYPH[node.status]} {node.label}  [{node.status}]"

    def _build_tree(self) -> None:
        """Scan config once and build the tree (boot/filter only).

        Must NOT be called on every log line or tick: rebuilding
        resets expansion, scroll, and cursor. Status changes are
        applied in place via _update_tree_labels().
        """
        tree = self.query_one("#tree", Tree)
        needle = self.query_one("#filter-input", Input).value.lower()
        tree.clear()
        self._tree_nodes.clear()
        root = tree.root
        root.set_label("Tests")
        dash = root.add(self._label("dashboard"), data="dashboard")
        self._tree_nodes["dashboard"] = dash
        fixture_nodes = [
            f"fixture:{name}"
            for name in self.engine.config.fixtures
            if not needle or self._matches(f"fixture:{name}", needle)
        ]
        if fixture_nodes or not needle:
            parent = root.add("Fixtures", data=None)
            for nid in fixture_nodes:
                parent.add_leaf(self._label(nid), data=nid)
                leaf = self._find_node(root, nid)
                if leaf is not None:
                    self._tree_nodes[nid] = leaf
        for gname, group in self.engine.config.groups.items():
            files = [
                fname
                for fname in self.engine.config.group_files(group)
                if not needle or self._matches(f"test:{gname}:{fname}", needle)
            ]
            if not files and needle:
                continue
            gnode = root.add(gname, data=f"group:{gname}")
            self._tree_nodes[f"group:{gname}"] = gnode
            for fname in files:
                tid = f"test:{gname}:{fname}"
                gnode.add_leaf(self._label(tid), data=tid)
                leaf = self._find_node(gnode, tid)
                if leaf is not None:
                    self._tree_nodes[tid] = leaf
        root.expand_all()
        target = self._tree_nodes.get(self._selected)
        if target is not None:
            tree.move_cursor(target)
        else:
            tree.move_cursor(dash)

    def _update_tree_labels(self) -> None:
        """Refresh status glyphs in place (no rebuild, no scroll)."""
        for node_id, tree_node in list(self._tree_nodes.items()):
            tree_node.set_label(self._label(node_id))
        # Group headers show their own aggregated glyph too.
        for node_id, tree_node in list(self._tree_nodes.items()):
            if node_id.startswith("group:"):
                tree_node.set_label(self._label(node_id))

    def _matches(self, node_id: str, needle: str) -> bool:
        node = self.engine.nodes.get(node_id)
        haystack = f"{node_id} {node.label if node else ''}".lower()
        return needle in haystack

    def _find_node(self, node: TreeNode, wanted: object) -> TreeNode | None:
        if node.data == wanted:
            return node
        for child in node.children:
            found = self._find_node(child, wanted)
            if found is not None:
                return found
        return None

    def _node_id_for_data(self, data: object) -> str | None:
        if isinstance(data, str) and data in self.engine.nodes:
            return data
        if data == "dashboard":
            return "dashboard"
        return None

    # -- log pane -----------------------------------------------------------

    def _load_log(self, node_id: str) -> None:
        log = self.query_one("#log-pane", Log)
        log.clear()
        node = self.engine.nodes.get(node_id)
        if node is None:
            return
        for line in node.log:
            log.write_line(line)
        self._lines_seen[node_id] = len(node.log)

    def _refresh_panes(self, node_id: str, _line: str) -> None:
        if node_id == self._selected:
            node = self.engine.nodes.get(node_id)
            log = self.query_one("#log-pane", Log)
            seen = self._lines_seen.get(node_id, 0)
            if node is not None:
                for line in list(node.log)[seen:]:
                    log.write_line(line)
                self._lines_seen[node_id] = len(node.log)
        self._update_tree_labels()
        self._refresh_inspector()

    def _tick(self) -> None:
        self._update_tree_labels()
        self._refresh_inspector()
        if self.engine.busy:
            self.query_one("#insp-status", Static).update("● running…")

    # -- inspector ------------------------------------------------------------

    def _refresh_inspector(self) -> None:
        node = self.engine.nodes.get(self._selected)
        body = self.query_one("#insp-body", Static)
        if node is None:
            body.update("Nothing selected.")
            return
        if self._selected == "dashboard":
            text = self._dashboard_summary()
        else:
            text = self._node_summary(node)
        body.update(text)

    def _dashboard_summary(self) -> str:
        nodes = list(self.engine.nodes.values())
        counts: dict[Status, int] = {}
        for node in nodes:
            counts[node.status] = counts.get(node.status, 0) + 1
        lines = [
            "Dashboard",
            "",
            f"passed    {counts.get(Status.PASSED, 0)}",
            f"failed    {counts.get(Status.FAILED, 0)}",
            f"running   {counts.get(Status.RUNNING, 0)}",
            f"stopped   {counts.get(Status.STOPPED, 0)}",
            f"idle      {counts.get(Status.IDLE, 0)}",
            "",
            "sudo password: "
            + (
                "set (RAM only)" if self.engine.has_sudo_password else "not set"
            ),
            "",
            "R  run all groups in series",
            "s  stop current run",
            "t  tear down all fixtures (confirm)",
            "p  set/change sudo password",
        ]
        return "\n".join(lines)

    def _node_summary(self, node: NodeState) -> str:
        first = node.node_id
        lines = [
            f"{node.label}",
            "",
            f"status       {node.status}",
            f"last ran     {_fmt_time(node.last_ran)}",
            f"last passed  {_fmt_time(node.last_passed)}",
            f"duration     {_fmt_dur(node.duration)}",
            f"exit code    "
            f"{node.exit_code if node.exit_code is not None else '—'}",
            "",
        ]
        if first.startswith("fixture:"):
            name = first.split(":", 1)[1]
            fixture = self.engine.config.fixtures[name]
            deps = fixture.get("depends", [])
            lines.append(f"depends      {', '.join(deps) or '—'}")
            for key in ("run", "start", "detect", "teardown"):
                if key in fixture:
                    mark = " [sudo]" if self._is_sudo(fixture[key]) else ""
                    lines.append(f"{key:<13}{command_text(fixture[key])}{mark}")
        elif first.startswith("test:"):
            _kind, group, _file = first.split(":", 2)
            grp = self.engine.config.groups[group]
            deps = grp.get("depends", [])
            lines.append(f"group        {group}")
            lines.append(f"depends      {', '.join(deps) or '—'}")
            template = grp.get("run_one", grp.get("run_many", grp.get("run")))
            if template is not None:
                expanded = self.engine.config.expand(
                    template, grp, [node.label]
                )
                lines.append(f"command      {expanded}")
        elif first.startswith("group:"):
            name = first.split(":", 1)[1]
            grp = self.engine.config.groups[name]
            lines.append(
                f"depends      {', '.join(grp.get('depends', [])) or '—'}"
            )
            template = grp.get("run_one", grp.get("run_many", grp.get("run")))
            if template is not None:
                lines.append(
                    f"command      {self.engine.config.expand(template, grp)}"
                )
        lines += ["", "r  rerun/refresh this node", "s  stop current run"]
        return "\n".join(lines)

    @staticmethod
    def _is_sudo(command: object) -> bool:
        return isinstance(command, dict) and "sudo" in command

    # -- selection ----------------------------------------------------------

    @on(Tree.NodeSelected)
    def _on_tree_selected(self, event: Tree.NodeSelected) -> None:
        node_id = self._node_id_for_data(event.node.data)
        if node_id is None:
            node_id = "dashboard"
        self._selected = node_id
        self._load_log(node_id)
        self._refresh_inspector()
        self.query_one("#tree", Tree).move_cursor(event.node)

    @on(Input.Changed, "#filter-input")
    def _on_filter(self) -> None:
        # Filter is the one interactive reason to rebuild: it changes
        # which nodes exist. Expansion resets once per keystroke here,
        # never during runs.
        self._build_tree()

    # -- actions --------------------------------------------------------------

    def _start_worker(
        self, coro_factory: Callable[[], Awaitable[object]], name: str
    ) -> None:
        async def _wrapped() -> None:
            try:
                await coro_factory()
            except Exception as error:  # noqa: BLE001
                self._notify_error(str(error))
            finally:
                self._update_tree_labels()
                self._refresh_inspector()

        self.run_worker(_wrapped(), name=name, exclusive=True, thread=False)

    def _notify_error(self, text: str) -> None:
        self.query_one("#insp-status", Static).update(f"⚠ {text}")

    def action_run_selected(self) -> None:
        selected = self._selected
        engine = self.engine
        if selected == "dashboard":
            self._start_worker(lambda: engine.run_all(), "run-all")
        elif selected.startswith("test:"):
            _k, group, fname = selected.split(":", 2)
            self._start_worker(
                lambda: engine.run_one_file(group, fname), "rerun"
            )
        elif selected.startswith("group:"):
            name = selected.split(":", 1)[1]
            self._start_worker(lambda: engine.run_groups([name]), "run-group")
        elif selected.startswith("fixture:"):
            name = selected.split(":", 1)[1]
            self._start_worker(
                lambda: engine.ensure_fixtures([name]), "fixture"
            )

    def action_run_all(self) -> None:
        if self._selected.startswith("group:"):
            name = self._selected.split(":", 1)[1]
            self._start_worker(
                lambda: self.engine.run_groups([name]), "run-group"
            )
        else:
            self._start_worker(lambda: self.engine.run_all(), "run-all")

    def action_stop(self) -> None:
        self.run_worker(
            self.engine.stop(), name="stop", exclusive=False, thread=False
        )

    def action_teardown(self) -> None:
        async def _confirm() -> None:
            answer = await self.push_screen_wait(
                ConfirmModal("Tear down ALL fixtures?")
            )
            if answer:
                self._start_worker(
                    lambda: self.engine.teardown_all(), "teardown"
                )

        self.run_worker(
            _confirm(), name="confirm-teardown", exclusive=False, thread=False
        )

    def action_password(self) -> None:
        async def _ask() -> None:
            value = await self.push_screen_wait(PasswordModal())
            if value:
                self.engine._sudo_password = value  # noqa: SLF001
                self.query_one("#insp-status", Static).update(
                    "🔑 sudo password set (RAM only)"
                )
            self._refresh_inspector()

        self.run_worker(_ask(), name="password", exclusive=False, thread=False)

    def action_focus_filter(self) -> None:
        self.query_one("#filter-input", Input).focus()

    def action_clear_filter(self) -> None:
        box = self.query_one("#filter-input", Input)
        box.value = ""
        box.blur()
        self._build_tree()

    def action_quit_app(self) -> None:
        async def _quit() -> None:
            if self.engine.busy:
                answer = await self.push_screen_wait(
                    ConfirmModal("A run is in progress. Stop it and quit?")
                )
                if not answer:
                    return
                await self.engine.stop()
            await self.engine.shutdown()
            self.exit()

        self.run_worker(_quit(), name="quit", exclusive=False, thread=False)

    # -- buttons --------------------------------------------------------------

    @on(Button.Pressed, "#btn-run-selected")
    def _btn_run_selected(self) -> None:
        self.action_run_selected()

    @on(Button.Pressed, "#btn-run-all")
    def _btn_run_all(self) -> None:
        self.action_run_all()

    @on(Button.Pressed, "#btn-stop")
    def _btn_stop(self) -> None:
        self.action_stop()

    @on(Button.Pressed, "#btn-teardown")
    def _btn_teardown(self) -> None:
        self.action_teardown()

    @on(Button.Pressed, "#btn-password")
    def _btn_password(self) -> None:
        self.action_password()


async def run_tui(engine: Engine) -> None:
    """Run the TUI on an existing engine (password asked via modal)."""
    app = TestRunnerApp(engine)

    async def _provider() -> str | None:
        return await app._ask_password()

    engine.sudo_provider = _provider
    await app.run_async(size=(140, 40))


def main(config_path: str | None = None) -> None:
    """Console entry: load config from repo root upward."""
    from .config import Config
    from .engine import Engine as _Engine

    config = (
        Config.find_config(Path(config_path).parent if config_path else None)
        if config_path
        else Config.find_config()
    )
    engine = _Engine(config)
    app = TestRunnerApp(engine)

    async def _provider() -> str | None:
        return await app._ask_password()

    engine.sudo_provider = _provider
    app.run()
