# SPDX-License-Identifier: GPL-3.0-or-later
"""Textual TUI: dashboard, tree sidebar, inspector rail.

Layout:
* Header     — title, config path, running indicator.
* Left rail  — filter Input + Tree (Dashboard root node, Fixtures,
               TestGroups → files) with status glyphs.
* Center     — log pane for the selected node (Dashboard = combined).
* Right rail — Inspector: status/last/next action, plus action
               buttons (Run selected / Run group / Run all / Stop /
               Teardown / Sudo password…) and a clickable pending
               count (opens a list of pending/waiting/failed nodes).

Keybinds are deliberately minimal (r/s/x/d/Filter/Quit — no
single-letter run-all/teardown/password), and there is no Footer:
the inspector buttons carry the hints that remain.

Sudo: the Sudo password button opens a modal that captures the
password into RAM only; it is cleared on exit, and the engine also
asks on demand when a sudo command runs.  Never written anywhere,
never shown in a log.
"""

import asyncio
import threading
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from itertools import islice
from pathlib import Path
from typing import cast, override

import pyte
from textual import on
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Click, Key, MouseScrollDown, MouseScrollUp, Paste
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Header,
    Input,
    Label,
    Log,
    Markdown,
    RichLog,
    Static,
    Tree,
)
from textual.widgets._tree import TreeNode

from .config import Config, GroupDef, command_text
from .engine import ActionSession, Engine, NodeState, ProcStats, Status

# One glyph per lifecycle state, used everywhere the tree is drawn.
GLYPH = {
    Status.UNKNOWN: "?",
    Status.STOPPED: "○",
    Status.STARTING: "~",
    Status.STOPPING: "◌",
    Status.PENDING: "…",
    Status.WAITING: "…",
    Status.RUNNING: "▶",
    Status.PASSED: "✓",
    Status.FAILED: "✗",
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


def _fmt_bytes(count: int | None) -> str:
    if count is None:
        return "—"
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def _rich_color(color: str) -> str:
    """pyte fg/bg value -> Rich style color spec.

    pyte yields color names ("red"), bright names without the
    underscore Rich wants ("brightred" -> "bright_red"), and
    256/RGB colors as bare 6-hex-digit strings ("ff0000" ->
    "#ff0000").  "default" is handled by the caller.
    """
    if len(color) == 6 and all(
        char in "0123456789abcdefABCDEF" for char in color
    ):
        return f"#{color}"
    if color.startswith("bright"):
        return "bright_" + color[6:]
    return color


_NAMED_KEY_ANSI: dict[str, str] = {
    "enter": "\r",
    "backspace": "\x7f",
    "tab": "\t",
    "shift+tab": "\x1b[Z",
    "escape": "\x1b",
    "delete": "\x1b[3~",
    "insert": "\x1b[2~",
    "home": "\x1b[H",
    "end": "\x1b[F",
    "pageup": "\x1b[5~",
    "pagedown": "\x1b[6~",
    "up": "\x1b[A",
    "down": "\x1b[B",
    "right": "\x1b[C",
    "left": "\x1b[D",
    "f1": "\x1bOP",
    "f2": "\x1bOQ",
    "f3": "\x1bOR",
    "f4": "\x1bOS",
    "f5": "\x1b[15~",
    "f6": "\x1b[17~",
    "f7": "\x1b[18~",
    "f8": "\x1b[19~",
    "f9": "\x1b[20~",
    "f10": "\x1b[21~",
    "f11": "\x1b[23~",
    "f12": "\x1b[24~",
}


def _key_to_ansi(event: Key) -> str | None:
    """Map a Textual key event to the bytes a terminal would send."""
    named = _NAMED_KEY_ANSI.get(event.key)
    if named is not None:
        return named
    if event.key.startswith("ctrl+"):
        name = event.key[5:]
        if len(name) == 1 and name.isalpha():
            return chr(ord(name.upper()) & 0x1F)
        if name == "space":
            return "\x00"
        return None
    if event.key.startswith("alt+"):
        if event.character:
            return "\x1b" + event.character
        name = event.key[4:]
        return "\x1b" + name if len(name) == 1 else None
    character = event.character
    if (
        character is not None
        and len(character) == 1
        and character.isprintable()
    ):
        return character
    return None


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


class PendingModal(ModalScreen[None]):
    """List exactly which nodes are pending, waiting, or failed."""

    BINDINGS = [("escape", "cancel", "Close")]

    def __init__(
        self,
        pending: list[str],
        waiting: list[str],
        failed: list[str],
    ) -> None:
        super().__init__(classes="pending-modal-screen")
        self._pending = pending
        self._waiting = waiting
        self._failed = failed

    @override
    def compose(self) -> ComposeResult:
        with Vertical(id="pending-box"):
            yield Label("Pending actions")
            with VerticalScroll(id="pending-list"):
                yield Static(self._body_text(), id="pending-body")
            yield Button("Close", id="pending-close")

    def on_mount(self) -> None:
        self.query_one("#pending-close", Button).focus()

    def _body_text(self) -> str:
        sections: list[str] = []
        for title, glyph, entries in (
            ("Pending", GLYPH[Status.PENDING], self._pending),
            ("Waiting", GLYPH[Status.WAITING], self._waiting),
            ("Failed", GLYPH[Status.FAILED], self._failed),
        ):
            if entries:
                sections.append(
                    f"{glyph} {title} ({len(entries)})\n" + "\n".join(entries)
                )
        return "\n\n".join(sections) or "Nothing pending."

    @on(Button.Pressed, "#pending-close")
    def _close(self) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class TerminalLog(RichLog):
    """Console RichLog that forwards all keyboard input to the PTY.

    Clicking focuses the widget; while focused, every key (and paste)
    is sent to the shown interactive session and stopped before it
    can reach App bindings, so ``r``/``s``/``q`` type into the session
    instead of driving the TUI.  Clicking the tree (or any other
    widget) hands the keyboard back to the app.
    """

    def on_click(self, event: Click) -> None:
        self.focus()

    def on_key(self, event: Key) -> None:
        app = cast("BridgeApp", self.app)
        if app.forward_terminal_key(event):
            event.stop()
            event.prevent_default()

    def on_paste(self, event: Paste) -> None:
        app = cast("BridgeApp", self.app)
        if app.forward_terminal_paste(event.text):
            event.stop()
            event.prevent_default()

    @override
    def _on_mouse_scroll_up(self, event: MouseScrollUp) -> None:
        # First wheel-up over a screen-only console expands it to
        # full scrollback (rendering 500 history rows every frame
        # would cost ~100ms); later notches scroll normally.
        app = cast("BridgeApp", self.app)
        if app.expand_console_history():
            event.stop()
            return
        super()._on_mouse_scroll_up(event)

    @override
    def _on_mouse_scroll_down(self, event: MouseScrollDown) -> None:
        super()._on_mouse_scroll_down(event)
        # Wheeling back to the live bottom collapses the expanded
        # scrollback render back to the cheap screen-only path.
        app = cast("BridgeApp", self.app)
        app.collapse_console_history()


class BridgeApp(App[None]):
    """Dashboard TUI over an Engine instance."""

    TITLE = "cooperskeep-bridge"
    CSS = """
    Screen { layout: horizontal; }
    #left-rail { width: 38; }
    #center-pane { width: 1fr; }
    #inspector { width: 42; }
    #tree { height: 1fr; }
    #log-pane { height: 1fr; }
    #console-pane { height: 1fr; display: none; }
    #console-pane.visible { display: block; }
    #console-toolbar { height: 3; }
    #pages-pane { height: 1fr; display: none; }
    #pages-pane.visible { display: block; }
    #pages-scroll { height: 1fr; }
    #pw-box, #confirm-box {
        width: 60; height: auto; padding: 1 2;
        background: $surface; border: thick $primary;
    }
    #pending-box {
        width: 80; height: auto; max-height: 80%; padding: 1 2;
        background: $surface; border: thick $primary;
    }
    #pending-list { height: auto; max-height: 20; }
    .pending-modal-screen { align: center middle; }
    #btn-pending { display: none; }
    #btn-pending.visible { display: block; }
    """

    BINDINGS = [
        ("r", "run_selected", "Run selected test / launch action"),
        ("s", "stop", "Stop test run / session"),
        ("x", "remove_session", "Remove stopped session record"),
        ("d", "scan_fixtures", "Scan fixtures (detect)"),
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
        self._action_parents: dict[str, TreeNode] = {}
        self._session_nodes: dict[str, TreeNode] = {}
        self._app_thread_id: int | None = None
        self._console_session: str | None = None
        # Log lines arrive far faster than the UI can repaint; only
        # append on each line and flush labels/inspector on the tick.
        self._panes_dirty = False
        # Batched log flush (100ms): counts of engine _emit appends
        # per node, mirroring the engine deques; lets _flush_log
        # find unseen lines even after a deque wraps (maxlen).
        self._log_dirty = False
        self._emitted: dict[str, int] = {}
        # node_id -> _emitted count at last console clear; output
        # before that stays hidden when the node is reselected.
        self._cleared_at: dict[str, int] = {}
        self._label_cache: dict[str, str] = {}
        self._group_files_cache: dict[str, list[str]] = {}
        self._insp_text_cache: str | None = None
        self._pending_cache: tuple[str, bool] = ("", False)
        self._insp_status_cache: str | None = None
        self._dyn_signature: tuple[tuple[str, str], ...] | None = None
        self._dyn_generation = 0
        # node_id -> (monotonic stamp, stats); node_stats walks /proc,
        # so the inspector reuses a result for ~5s (see _cached_stats).
        self._stats_cache: dict[str, tuple[float, ProcStats | None]] = {}
        # Periodic fixture rescan (every ~5s of ticks), one at a time.
        self._tick_count = 0
        self._periodic_scan_active = False
        # VT100 terminal state per interactive session (pyte).
        self._vt_screens: dict[str, pyte.HistoryScreen] = {}
        self._vt_streams: dict[str, pyte.ByteStream] = {}
        self._vt_dirty: set[str] = set()
        # Scrollback expansion is opt-in per session (wheel-up):
        # the ordinary render stays screen-only and cheap.
        self._vt_expanded_session: str | None = None
        self._vt_rendered_session: str | None = None
        self._vt_last_expanded_render = 0.0
        # session_id -> len(raw_output) at last console clear.
        self._cleared_bytes: dict[str, int] = {}
        # session_id -> raw_output offset the VT screen has been
        # fed up to (live chunks), so a rebuild after a clear does
        # not re-feed bytes the fresh screen already received.
        self._vt_fed: dict[str, int] = {}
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

    def _on_engine_line(
        self, kind: str, node_id: str, line: str | bytes
    ) -> None:
        if kind == "pty":
            data = line if isinstance(line, bytes) else str(line).encode()
            self._dispatch_to_app(self._feed_pty, node_id, data)
            return
        # "line"/"state" events append to the target node's deque
        # (if it exists) and to the dashboard deque in the engine;
        # mirror those counts for the batched log flush. PTY data
        # bypasses the text logs entirely.
        if node_id in self.engine.nodes:
            self._emitted[node_id] = self._emitted.get(node_id, 0) + 1
        self._emitted["dashboard"] = self._emitted.get("dashboard", 0) + 1
        if kind == "state":
            self._dispatch_to_app(self._refresh_state_only, node_id)
            return
        if kind != "line":
            return
        self._dispatch_to_app(self._refresh_panes, node_id, line)

    def _refresh_state_only(self, node_id: str) -> None:
        # Lifecycle transitions (start/stop/finish) invalidate the
        # cached live-process stats for that node.
        self._stats_cache.pop(node_id, None)
        self._log_dirty = True
        self._update_tree_labels()
        self._refresh_inspector()

    def _append_pty(self, node_id: str, text: str) -> None:
        # Legacy text path (unused for interactive sessions now).
        if node_id == self._selected or node_id == "dashboard":
            if self._console_session == node_id:
                self.query_one("#console-pane", RichLog).write(text)
        self._panes_dirty = True

    # -- VT100 terminal (pyte) -------------------------------------------
    # Interactive sessions are real PTYs; their byte stream is fed
    # through a pyte Screen so cursor movement, colours, line editing
    # (readline/vim/htop…) render correctly instead of raw escapes in
    # a log widget. Rendering happens on a ~16ms timer when the
    # stream is dirty, not per chunk.

    def _vt_for(
        self, session_id: str
    ) -> tuple[pyte.HistoryScreen, pyte.ByteStream] | None:
        if pyte is None:
            return None
        existing = self._vt_screens.get(session_id)
        if existing is not None:
            return existing, self._vt_streams[session_id]
        session = self.engine.sessions.get(session_id)
        cols = session.cols if session else 100
        rows = session.rows if session else 30
        # HistoryScreen keeps lines that scroll off the top (up to
        # the history cap) so the console pane has real scrollback
        # to wheel through instead of only the live screenful.
        screen = pyte.HistoryScreen(cols, rows, history=500)
        stream = pyte.ByteStream(screen)
        self._vt_screens[session_id] = screen
        self._vt_streams[session_id] = stream
        return screen, stream

    def _feed_pty(self, node_id: str, data: bytes) -> None:
        pair = self._vt_for(node_id)
        if pair is None:
            return
        _screen, stream = pair
        try:
            stream.feed(data)
        except Exception:  # noqa: BLE001 - terminal must never kill UI
            return
        self._vt_fed[node_id] = self._vt_fed.get(node_id, 0) + len(data)
        self._vt_dirty.add(node_id)

    def _console_size(self) -> tuple[int, int]:
        try:
            richlog = self.query_one("#console-log", RichLog)
            size = richlog.size
            cols = max(20, size.width - 2)
            rows = max(5, size.height - 1)
        except Exception:  # noqa: BLE001
            return 100, 30
        return cols, rows

    def _render_vt(self, session_id: str) -> None:
        pair = self._vt_for(session_id)
        if pair is None:
            return
        screen, _stream = pair
        cols, rows = self._console_size()
        session = self.engine.sessions.get(session_id)
        if session is not None and (
            session.cols != cols or session.rows != rows
        ):
            session.cols, session.rows = cols, rows
            try:
                screen.resize(rows, cols)
            except Exception:  # noqa: BLE001
                pass
            self.engine.resize_session(session_id, cols, rows)
        console = self.query_one("#console-log", RichLog)
        # Preserve the reading position across the clear+rewrite:
        # output arriving while the user is scrolled into the
        # scrollback must not yank the view back to the bottom.
        # A different session than last rendered starts at the
        # bottom regardless of where the old view was scrolled.
        prev_y = console.scroll_y
        max_y = console.max_scroll_y
        at_bottom = prev_y >= max_y
        if self._vt_rendered_session != session_id:
            prev_y = 0.0
            at_bottom = True
        # Scrollback rendering is gated: writing up to 500 history
        # rows per frame costs ~100ms, so history is rendered only
        # after a wheel-up expands the console, throttled to ~80ms,
        # until a wheel-down back to the bottom collapses it.
        expanded = self._vt_expanded_session == session_id
        if expanded:
            now = time.monotonic()
            if now - self._vt_last_expanded_render < 0.08:
                self._vt_dirty.add(session_id)
                return
        self._vt_rendered_session = session_id
        console.clear()
        # Render scrollback (lines that scrolled off the VT screen
        # into HistoryScreen.history.top) above the live screen so
        # the RichLog has content to wheel through. Index buffer by
        # row number: pyte >= 0.8 buffer is a dict of row index ->
        # row (iterating it yields int keys, not rows; indexing
        # creates blank rows on demand); older buffers are lists
        # indexed the same way.  The cursor is overlaid on its own
        # row/column, not appended after the last row.
        if expanded:
            for row in screen.history.top:
                console.write(self._vt_row_text(row), scroll_end=False)
        buffer = screen.buffer
        cursor = screen.cursor
        show_cursor = cursor is not None and not cursor.hidden
        for y in range(screen.lines):
            cursor_x = cursor.x if show_cursor and y == cursor.y else None
            console.write(
                self._vt_row_text(buffer[y], cursor_x), scroll_end=False
            )

        # Writes are deferred renders: virtual size (and thus
        # max_scroll_y) only catches up after refresh, so position
        # the view from a post-refresh callback or it lands at 0.
        def _restore_view() -> None:
            try:
                if at_bottom:
                    console.scroll_end(animate=False)
                elif prev_y:
                    console.scroll_to(y=prev_y, animate=False)
            except Exception:  # noqa: BLE001 - widgets mid-teardown
                pass

        console.call_after_refresh(_restore_view)
        if expanded:
            # Stamp completion, not start: an expanded render can
            # take longer than the throttle window itself.
            self._vt_last_expanded_render = time.monotonic()

    def expand_console_history(self) -> bool:
        """Expand the shown console to full scrollback (wheel-up).

        Returns True when this call expanded (the wheel notch is
        consumed by the expansion itself); False when already
        expanded or no interactive console is shown.
        """
        session_id = self._console_session
        if session_id is None or self._vt_expanded_session == session_id:
            return False
        session = self.engine.sessions.get(session_id)
        if session is None or not session.interactive:
            return False
        self._vt_expanded_session = session_id
        self._render_vt(session_id)
        return True

    def collapse_console_history(self) -> None:
        """Drop the expanded scrollback render when at the bottom."""
        session_id = self._vt_expanded_session
        if session_id is None:
            return
        try:
            console = self.query_one("#console-log", RichLog)
        except Exception:  # noqa: BLE001 - widgets mid-teardown
            return
        if console.scroll_y < console.max_scroll_y:
            return
        self._vt_expanded_session = None
        self._render_vt(session_id)

    def _render_vt_dirty(self) -> None:
        """Render the selected session's VT screen if it changed.

        Runs on a fast (~16ms) interval and from the 0.5s tick, so
        keystroke echo feels native instead of waiting for a tick.
        """
        if not self._vt_dirty:
            return
        try:
            dirty = list(self._vt_dirty)
            self._vt_dirty.clear()
            if self._selected in dirty:
                self._render_vt(self._selected)
        except Exception:  # noqa: BLE001 - widgets mid-teardown
            return

    @staticmethod
    def _vt_row_text(row: object, cursor_x: int | None = None) -> object:
        """One pyte screen row (dict x->Char) -> styled Text.

        When ``cursor_x`` is given, the cell at that column gets a
        ``reverse`` style (the block cursor); a cursor past the last
        written cell pads with spaces and a reversed space.
        """
        from typing import cast

        from textual.content import Content

        items = (
            cast("dict[int, pyte.screens.Char]", row).items()
            if hasattr(row, "items")
            else []
        )
        parts: list[tuple[str, str]] = []
        current_style = ""
        text = ""
        last_x = -1
        for x, char in sorted(items):
            if not hasattr(char, "data"):
                continue  # wide-char placeholder ints etc.
            last_x = max(last_x, x)
            style_bits = []
            if getattr(char, "bold", False):
                style_bits.append("bold")
            if getattr(char, "italics", False):
                style_bits.append("italic")
            if getattr(char, "underscore", False):
                style_bits.append("underline")
            if getattr(char, "strikethrough", False):
                style_bits.append("strike")
            if getattr(char, "reverse", False):
                style_bits.append("reverse")
            fg = getattr(char, "fg", "default")
            bg = getattr(char, "bg", "default")
            if fg and fg != "default":
                style_bits.append(_rich_color(str(fg)))
            if bg and bg != "default":
                style_bits.append(f"on {_rich_color(str(bg))}")
            if cursor_x is not None and x == cursor_x:
                style_bits.append("reverse")
            style = " ".join(style_bits)
            if style != current_style:
                if text:
                    parts.append((text, current_style))
                text = char.data
                current_style = style
            else:
                text += char.data
        if text:
            parts.append((text, current_style))
        if cursor_x is not None and cursor_x > last_x:
            pad = " " * (cursor_x - last_x - 1)
            if pad:
                parts.append((pad, ""))
            parts.append((" ", "reverse"))
        # Content.assemble tuples are (text, style).
        return Content.assemble(
            *[(chunk, style) if style else chunk for chunk, style in parts]
        )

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
                with Horizontal(id="console-toolbar"):
                    yield Static("Console", id="console-title")
                    yield Button("Clear console", id="btn-clear-console")
                yield Log(id="log-pane", highlight=True, max_lines=5000)
                with Vertical(id="console-pane"):
                    yield TerminalLog(
                        id="console-log", highlight=False, max_lines=5000
                    )
                with Vertical(id="pages-pane"):
                    # Markdown is height:auto with overflow hidden;
                    # without a scrollable ancestor long pages are
                    # clipped with no way to reach the rest.
                    with VerticalScroll(id="pages-scroll"):
                        yield Markdown(
                            "# Help\n\nPick a page in the sidebar.",
                            id="pages-markdown",
                        )
            with Vertical(id="inspector"):
                yield Static("Inspector", id="insp-title")
                yield VerticalScroll(Static("…", id="insp-body"))
                yield Vertical(id="dyn-buttons")
                yield Button(
                    "⏳ 0 pending", id="btn-pending", name="dyn-pending"
                )
                yield Static("", id="insp-status")

    def on_mount(self) -> None:
        self._app_thread_id = threading.get_ident()
        tree = self.query_one("#tree", Tree)
        tree.show_root = False
        self._build_tree()
        tree.focus()  # filter must not swallow r/R/s keybindings
        self._load_log("dashboard")
        self._refresh_inspector()
        self.set_interval(0.5, self._tick)
        # Batched log-pane writes: coalesce bursts into one
        # write_lines() call per flush instead of per line.
        self.set_interval(0.1, self._flush_log)
        # VT repaint on its own fast timer: keystroke echo must not
        # wait for the 0.5s inspector tick.
        self.set_interval(0.016, self._render_vt_dirty)
        # Boot scan: show detected fixture reality immediately.
        self.run_worker(
            self.engine.scan_fixtures(),
            name="boot-scan",
            exclusive=False,
            thread=False,
        )

    # -- tree helpers -------------------------------------------------------

    def _label(self, node_id: str) -> str:
        node = self.engine.nodes.get(node_id)
        if node is None:
            return node_id
        glyph = GLYPH[node.status]
        # Queued/coming-up/failed nodes carry the reason they are so.
        if node.status in (
            Status.PENDING,
            Status.WAITING,
            Status.STARTING,
            Status.STOPPING,
            Status.FAILED,
        ):
            reason = node.pending_reason or node.status
            return f"{glyph} {node.label}  [{node.status}: {reason}]"
        if node_id.startswith("session:"):
            session = self.engine.sessions.get(node_id)
            if session is not None:
                elapsed = session.elapsed()
                state = (
                    f"running {elapsed:.0f}s"
                    if session.ended_at is None
                    else f"{node.status} {elapsed:.0f}s"
                )
                return f"{glyph} {node.label}  [{state}]"
        if node_id.startswith("action:"):
            return (
                f"▸ {node.label}"
                if node.status is Status.STOPPED
                else f"{glyph} {node.label}  [{node.status}]"
            )
        return f"{glyph} {node.label}  [{node.status}]"

    def _build_tree(self) -> None:
        """Scan config once and build the tree (boot/filter only).

        Must NOT be called on every log line or tick: rebuilding
        resets expansion, scroll, and cursor. All subtrees start
        closed. Status/detect changes are applied in place via
        _update_tree_labels().
        """
        tree = self.query_one("#tree", Tree)
        needle = self.query_one("#filter-input", Input).value.lower()
        tree.clear()
        self._tree_nodes.clear()
        self._action_parents.clear()
        self._session_nodes.clear()
        self._label_cache.clear()
        root = tree.root
        root.set_label("Tests")
        dash_label = self._label("dashboard")
        self._label_cache["dashboard"] = dash_label
        dash = root.add(dash_label, data="dashboard")
        self._tree_nodes["dashboard"] = dash
        # Fixtures stay top-level (actions may depend on them later).
        fixture_nodes = [
            f"fixture:{name}"
            for name in self.engine.config.fixtures
            if not needle or self._matches(f"fixture:{name}", needle)
        ]
        if fixture_nodes or not needle:
            parent = root.add("Fixtures", data=None)
            for nid in fixture_nodes:
                label = self._label(nid)
                self._label_cache[nid] = label
                self._tree_nodes[nid] = parent.add_leaf(label, data=nid)
        tests_root = root.add("Tests", data=None)
        for gname, group in self.engine.config.groups.items():
            files = [
                fname
                for fname in self._cached_group_files(gname, group)
                if not needle or self._matches(f"test:{gname}:{fname}", needle)
            ]
            if not files and needle:
                continue
            gnode = tests_root.add(gname, data=f"group:{gname}")
            self._tree_nodes[f"group:{gname}"] = gnode
            for fname in files:
                tid = f"test:{gname}:{fname}"
                label = self._label(tid)
                self._label_cache[tid] = label
                self._tree_nodes[tid] = gnode.add_leaf(label, data=tid)
        if self.engine.config.actions:
            actions_root = root.add("Actions", data=None)
            self._build_action_tree(actions_root, needle)
        if self.engine.config.pages:
            pages_root = root.add("Pages", data=None)
            self._build_pages_tree(pages_root, needle)
        # Everything starts closed; only an expanded path to the
        # current selection is opened.
        target = self._tree_nodes.get(self._selected)
        if target is not None:
            tree.move_cursor(target)
        else:
            tree.move_cursor(dash)
            self._selected = "dashboard"

    def _build_action_tree(self, root: TreeNode, needle: str) -> None:
        """Nested category tree: "Foo/Bar Baz" -> Foo > Bar Baz."""
        for action in self.engine.config.actions:
            aid = Config.action_id(action)
            if needle and not self._matches(aid, needle):
                continue
            parts = Config.action_parts(action)
            parent = root
            prefix = "action-cat:"
            for part in parts[:-1]:
                prefix = f"{prefix}{part}/"
                key = prefix.rstrip("/")
                existing = self._action_parents.get(key)
                if existing is None:
                    existing = parent.add(part, data=None)
                    self._action_parents[key] = existing
                parent = existing
            label = self._label(aid)
            self._label_cache[aid] = label
            self._tree_nodes[aid] = parent.add_leaf(label, data=aid)

    def _build_pages_tree(self, root: TreeNode, needle: str) -> None:
        """Nested shortcut tree; leaves are page: nodes."""
        for page in self.engine.config.pages:
            pid = Config.page_id(page)
            if needle and not self._matches(pid, needle):
                continue
            parts = Config.page_parts(page)
            parent = root
            prefix = "page-cat:"
            for part in parts[:-1]:
                prefix = f"{prefix}{part}/"
                key = prefix.rstrip("/")
                existing = self._action_parents.get(key)
                if existing is None:
                    existing = parent.add(part, data=None)
                    self._action_parents[key] = existing
                parent = existing
            # Not label-cached: the leaf shows the bare page name
            # until the first _update_tree_labels puts the glyph on.
            self._tree_nodes[pid] = parent.add_leaf(parts[-1], data=pid)

    def _ensure_session_node(self, session_id: str) -> TreeNode | None:
        """Attach a session leaf under its action definition node."""
        existing = self._session_nodes.get(session_id)
        if existing is not None:
            return existing
        session = self.engine.sessions.get(session_id)
        if session is None:
            return None
        parent = self._tree_nodes.get(session.action_id)
        if parent is None:
            return None
        leaf_label = self._label(session_id)
        self._label_cache[session_id] = leaf_label
        leaf = parent.add_leaf(leaf_label, data=session_id)
        self._session_nodes[session_id] = leaf
        self._tree_nodes[session_id] = leaf
        parent.expand()
        return leaf

    def _cached_group_files(self, gname: str, group: GroupDef) -> list[str]:
        """group_files() globbed once per group for this app run.

        The engine built its nodes from the same glob at startup,
        so the displayed tree cannot diverge from this cache.
        """
        cached = self._group_files_cache.get(gname)
        if cached is None:
            cached = self.engine.config.group_files(group)
            self._group_files_cache[gname] = cached
        return cached

    def _update_tree_labels(self) -> None:
        """Refresh glyphs in place (no rebuild, no scroll reset).

        set_label() re-processes markup and schedules a reflow even
        when the label is unchanged, so only nodes whose label
        actually changed are touched.
        """
        for session_id in list(self.engine.sessions):
            self._ensure_session_node(session_id)
        for node_id, tree_node in list(self._tree_nodes.items()):
            label = self._label(node_id)
            if self._label_cache.get(node_id) != label:
                self._label_cache[node_id] = label
                tree_node.set_label(label)

    def _matches(self, node_id: str, needle: str) -> bool:
        node = self.engine.nodes.get(node_id)
        haystack = f"{node_id} {node.label if node else ''}".lower()
        return needle in haystack

    def _node_id_for_data(self, data: object) -> str | None:
        if isinstance(data, str) and data in self.engine.nodes:
            return data
        if data == "dashboard":
            return "dashboard"
        return None

    # -- log / console panes ------------------------------------------------

    def _update_console_title(self, node_id: str) -> None:
        node = self.engine.nodes.get(node_id)
        title = self.query_one("#console-title", Static)
        if node_id.startswith("page:"):
            title.update("Help")
        elif node_id.startswith("session:"):
            label = node.label if node else node_id
            title.update(f"Console — {label}")
        elif node_id == "dashboard":
            title.update("Console — dashboard (combined output)")
        else:
            label = node.label if node else node_id
            title.update(f"Console — {label}")

    def _show_page(self, node_id: str) -> None:
        page_name = node_id.split(":", 1)[1]
        page = next(
            (p for p in self.engine.config.pages if p["page"] == page_name),
            None,
        )
        markdown = self.query_one("#pages-markdown", Markdown)
        # A freshly shown page starts at the top, not wherever the
        # previous page was scrolled to.
        self.query_one("#pages-scroll", VerticalScroll).scroll_home(
            animate=False
        )
        if page is None:
            markdown.update("# Help\n\nPage not found.")
            return
        fs_file = self.engine.config.resolve_page_file(page)
        if fs_file is None:
            markdown.update(
                "# Help\n\nThis page has no file to show yet "
                f"(`{page['path']}`)."
            )
            return
        try:
            text = fs_file.read_text(encoding="utf-8")
        except OSError as error:
            markdown.update(f"# Help\n\nCould not read {fs_file}: {error}")
            return
        self._current_page_file = fs_file
        markdown.update(text)

    def _resolve_markdown_link(self, href: str) -> Path | None:
        """Resolve a markdown link against the real filesystem.

        Links are resolved relative to the directory of the markdown
        file actually being shown — the shortcut tree path
        (page="foo/Bar") is only a sidebar label and plays no part.
        """
        current = getattr(self, "_current_page_file", None)
        if current is None:
            return None
        parsed = urllib.parse.urlparse(href)
        if parsed.scheme in ("http", "https", "mailto"):
            return None  # let Textual open externally
        target = urllib.parse.unquote(parsed.path)
        if not target:
            return None
        candidate = Path(target)
        if not candidate.is_absolute():
            candidate = current.parent / candidate
        candidate = candidate.resolve()
        if candidate.is_dir():
            index = candidate / "index.md"
            return index if index.is_file() else None
        return candidate if candidate.is_file() else None

    @on(Markdown.LinkClicked)
    def _on_markdown_link(self, event: Markdown.LinkClicked) -> None:
        target = self._resolve_markdown_link(event.href)
        if target is None:
            return  # external link: default handling opens it
        try:
            text = target.read_text(encoding="utf-8")
        except OSError as error:
            self._notify_error(f"could not read {target}: {error}")
            return
        self._current_page_file = target
        self.query_one("#pages-markdown", Markdown).update(text)
        self.query_one("#pages-scroll", VerticalScroll).scroll_home(
            animate=False
        )

    def action_clear_console(self) -> None:
        """Clear the visible console/log pane (with confirmation).

        The clear is remembered per node: reselecting the node
        replays only output emitted after the clear. Engine-side
        history is untouched.
        """

        async def _confirm() -> None:
            answer = await self.push_screen_wait(
                ConfirmModal(
                    "Clear the console output for the selected "
                    "node? It stays cleared until new output arrives."
                )
            )
            if not answer:
                return
            selected = self._selected
            if selected.startswith("page:"):
                return
            if selected.startswith("session:"):
                session = self.engine.sessions.get(selected)
                if session is not None and session.interactive:
                    self._clear_console_session(selected, session)
                    return
            node = self.engine.nodes.get(selected)
            if node is None:
                return
            self._cleared_at[selected] = self._emitted_count(selected, node)
            self.query_one("#log-pane", Log).clear()
            self._mark_seen(selected, node)

        self.run_worker(
            _confirm(),
            name="clear-console",
            exclusive=False,
            thread=False,
        )

    @on(Button.Pressed, "#btn-clear-console")
    def _btn_clear_console(self) -> None:
        self.action_clear_console()

    def _clear_console_session(
        self, session_id: str, session: ActionSession
    ) -> None:
        """Remember the clear point and blank the VT screen."""
        self._cleared_bytes[session_id] = len(session.raw_output)
        self._vt_fed[session_id] = len(session.raw_output)
        # Drop the screen so live chunks feed a fresh one; _load_log
        # replays only post-clear bytes if it is ever rebuilt.
        self._vt_screens.pop(session_id, None)
        self._vt_streams.pop(session_id, None)
        self._vt_for(session_id)
        if self._vt_expanded_session == session_id:
            self._vt_expanded_session = None
        self._vt_dirty.discard(session_id)
        node = self.engine.nodes.get(session_id)
        if node is not None:
            self._mark_seen(session_id, node)
        if self._console_session == session_id:
            self._render_vt(session_id)

    def _reset_cleared_vt(
        self, session_id: str, session: ActionSession
    ) -> None:
        """Drop VT state so reselection replays post-clear bytes."""
        cleared = self._cleared_bytes.get(session_id)
        if cleared is None:
            return
        if cleared > len(session.raw_output):
            # raw_output was trimmed (1MB cap) past the clear
            # point: the offset is meaningless, replay the rest.
            self._cleared_bytes[session_id] = 0
            self._vt_fed.pop(session_id, None)
        self._vt_screens.pop(session_id, None)
        self._vt_streams.pop(session_id, None)
        self._vt_dirty.discard(session_id)
        if self._vt_expanded_session == session_id:
            self._vt_expanded_session = None
        if self._vt_rendered_session == session_id:
            self._vt_rendered_session = None

    def _log_slice(self, node_id: str, node: NodeState, keep: int) -> list[str]:
        """Lines of ``node.log`` to show now, honoring clears.

        Returns at most ``keep`` lines. A recorded clear means
        only lines emitted after it are shown; counts are in the
        _emitted/log-index space shared with _flush_log, clamped
        when the deque has wrapped under them.
        """
        total = self._emitted_count(node_id, node)
        cleared = self._cleared_at.get(node_id, 0)
        start_index = max(0, len(node.log) - keep)
        if cleared > 0:
            hidden = cleared - (total - len(node.log))
            start_index = max(start_index, hidden)
        if start_index >= len(node.log):
            return []
        return list(islice(node.log, start_index, None))

    def _emitted_count(self, node_id: str, node: NodeState) -> int:
        return self._emitted.get(node_id, len(node.log))

    def _mark_seen(self, node_id: str, node: NodeState) -> None:
        """Baseline seen/emitted at the node's current log length.

        Seeding both counters together keeps _flush_log's pending
        arithmetic in lockstep even when the engine deque has
        wrapped past its maxlen. A recorded console clear is in
        the same counter space, so rebase it by the same drift.
        """
        total = self._emitted_count(node_id, node)
        seen = len(node.log)
        drift = total - seen
        if drift > 0 and node_id in self._cleared_at:
            self._cleared_at[node_id] = max(
                0, self._cleared_at[node_id] - drift
            )
        self._emitted[node_id] = seen
        self._lines_seen[node_id] = seen

    def _load_log(self, node_id: str) -> None:
        pages_pane = self.query_one("#pages-pane", Vertical)
        is_page = node_id.startswith("page:")
        pages_pane.set_class(is_page, "visible")
        self.query_one("#log-pane", Log).display = not is_page
        self.query_one("#console-toolbar").display = not is_page
        self._update_console_title(node_id)
        if is_page:
            self._show_page(node_id)
            return
        log_pane = self.query_one("#console-pane", Vertical)
        show_console = node_id.startswith("session:")
        session = self.engine.sessions.get(node_id)
        interactive = bool(session and session.interactive)
        log_pane.set_class(show_console and interactive, "visible")
        self.query_one("#log-pane", Log).display = not (
            show_console and interactive
        )
        if show_console and interactive:
            self._console_session = node_id
            if node_id in self._cleared_bytes:
                self._reset_cleared_vt(node_id, session)
            # Replay raw_output only on first view — replaying a
            # megabyte stream took seconds. Live PTY chunks feed
            # the cached screen meanwhile.
            cached = node_id in self._vt_screens
            pair = self._vt_for(node_id)
            sess = self.engine.sessions.get(node_id)
            if pair is not None and sess is not None:
                if not cached:
                    _screen, stream = pair
                    try:
                        start = self._cleared_bytes.get(node_id, 0)
                        fed = self._vt_fed.get(node_id, 0)
                        raw = bytes(sess.raw_output)
                        if start > len(raw) or fed < start:
                            start, fed = 0, 0
                        stream.feed(raw[max(start, fed) :])
                        self._vt_fed[node_id] = len(raw)
                    except Exception:  # noqa: BLE001
                        pass
                self._render_vt(node_id)
            else:
                console = self.query_one("#console-log", RichLog)
                console.clear()
                node = self.engine.nodes.get(node_id)
                if node is not None:
                    for line in self._log_slice(
                        node_id, node, console.max_lines or len(node.log)
                    ):
                        console.write(line)
            node = self.engine.nodes.get(node_id)
            if node is not None:
                self._mark_seen(node_id, node)
            return
        self._console_session = None
        log = self.query_one("#log-pane", Log)
        log.clear()
        node = self.engine.nodes.get(node_id)
        if node is None:
            return
        # One batched write of only what the widget can hold;
        # per-line writes on a 10k-line log froze the UI for seconds.
        keep = log.max_lines or len(node.log)
        fresh = self._log_slice(node_id, node, keep)
        if fresh:
            log.write_lines(fresh)
        self._mark_seen(node_id, node)

    def _refresh_panes(self, node_id: str, _line: str) -> None:
        # Per-line widget writes pegged the UI during verbose runs.
        # Just flag dirty; _flush_log (100ms) batches the unseen
        # lines into one write_lines() call. This also fixes the
        # dashboard live log: lines emitted for a real node never
        # matched the selected "dashboard" id here before.
        if node_id.startswith("session:"):
            self._ensure_session_node(node_id)
        # Labels/inspector refresh on the 0.5s tick, not per line:
        # per-line relabeling of every node is quadratic in log size
        # and pegs a core during verbose test runs.
        self._panes_dirty = True
        self._log_dirty = True

    def _flush_log(self) -> None:
        """Append unseen lines for the selected node, batched."""
        if not self._log_dirty or not self.is_running:
            return
        self._log_dirty = False
        try:
            selected = self._selected
            if selected.startswith("page:"):
                return
            node = self.engine.nodes.get(selected)
            if node is None:
                return
            if selected.startswith("session:"):
                session = self.engine.sessions.get(selected)
                if session is not None and session.interactive:
                    # VT path renders from the raw stream.
                    self._mark_seen(selected, node)
                    return
            total = self._emitted_count(selected, node)
            seen = self._lines_seen.get(selected, total)
            pending = total - seen
            if pending <= 0:
                self._lines_seen[selected] = total
                return
            start = max(0, len(node.log) - pending)
            fresh = list(islice(node.log, start, None))
            self._lines_seen[selected] = total
            if fresh:
                self.query_one("#log-pane", Log).write_lines(fresh)
        except Exception:  # noqa: BLE001 - widgets mid-teardown
            return

    def _tick(self) -> None:
        if not self.is_running:
            return
        # Every ~5s (10 ticks) re-probe fixtures so externally
        # started/killed servers are noticed without pressing d.
        # One scan at a time; transient nodes are left to their
        # owner loop inside scan_fixtures.
        self._tick_count += 1
        if self._tick_count % 10 == 0 and not self._periodic_scan_active:
            self.run_worker(
                self._periodic_scan(),
                name="periodic-scan",
                exclusive=False,
                thread=False,
            )
        try:
            if self._panes_dirty:
                self._panes_dirty = False
                self._update_tree_labels()
            self._render_vt_dirty()
            self._refresh_inspector()
            pending, waiting, failed = self._queued_nodes()
            button = self.query_one("#btn-pending", Button)
            visible = bool(pending or waiting or failed)
            label_text = ""
            if visible:
                bits: list[str] = []
                for status, nodes in (
                    (Status.PENDING, pending),
                    (Status.WAITING, waiting),
                    (Status.FAILED, failed),
                ):
                    if nodes:
                        bits.append(f"{GLYPH[status]} {len(nodes)} {status}")
                label_text = "  ".join(bits)
            if (label_text, visible) != self._pending_cache:
                self._pending_cache = (label_text, visible)
                if visible:
                    button.label = label_text
                button.set_class(visible, "visible")
        except Exception:  # noqa: BLE001 - widgets mid-teardown
            return
        if self._selected.startswith("session:"):
            session = self.engine.sessions.get(self._selected)
            if session is not None and session.ended_at is None:
                text = f"● session running {session.elapsed():.0f}s"
                if text != self._insp_status_cache:
                    self._insp_status_cache = text
                    try:
                        self.query_one("#insp-status", Static).update(text)
                    except Exception:  # noqa: BLE001
                        pass

    # -- pending actions --------------------------------------------------

    def _queued_nodes(
        self,
    ) -> tuple[list[NodeState], list[NodeState], list[NodeState]]:
        """Nodes that are queued, waiting, or failed-with-a-reason."""
        pending: list[NodeState] = []
        waiting: list[NodeState] = []
        failed: list[NodeState] = []
        for node in self.engine.nodes.values():
            if node.status is Status.PENDING:
                pending.append(node)
            elif node.status is Status.WAITING:
                waiting.append(node)
            elif node.status is Status.FAILED and node.pending_reason:
                failed.append(node)
        return pending, waiting, failed

    @staticmethod
    def _pending_line(node: NodeState, fallback: str) -> str:
        reason = node.pending_reason or fallback
        if node.label != node.node_id:
            return f"• {node.label} ({node.node_id}) — {reason}"
        return f"• {node.label} — {reason}"

    def action_show_pending(self) -> None:
        pending, waiting, failed = self._queued_nodes()
        self.push_screen(
            PendingModal(
                [self._pending_line(n, "queued") for n in pending],
                [self._pending_line(n, "waiting") for n in waiting],
                [self._pending_line(n, "dependency failed") for n in failed],
            )
        )

    # -- inspector ------------------------------------------------------------

    def _refresh_inspector(self) -> None:
        node = self.engine.nodes.get(self._selected)
        if node is None:
            return
        try:
            body = self.query_one("#insp-body", Static)
        except Exception:  # noqa: BLE001 - shutting down
            return
        if self._selected == "dashboard":
            text = self._dashboard_summary()
        else:
            text = self._node_summary(node)
        # Static.update() re-visualizes + reflows even when the
        # text is unchanged; the tick calls this twice a second.
        if text != self._insp_text_cache:
            self._insp_text_cache = text
            body.update(text)
        self._refresh_buttons()

    # -- dynamic inspector buttons --------------------------------------
    # The button column is rebuilt for the selected node: the primary
    # button always names what it will do to *this* node, and
    # everything irrelevant to the selection is simply not shown.

    def _short_label(self, node_id: str) -> str:
        node = self.engine.nodes.get(node_id)
        if node is None:
            return node_id
        label = node.label
        if node_id.startswith("fixture:"):
            label = node_id.split(":", 1)[1]
        elif node_id.startswith("group:"):
            label = node_id.split(":", 1)[1]
        elif node_id.startswith("action:"):
            label = node_id.split(":", 1)[1].rsplit("/", 1)[-1]
        if len(label) > 34:
            label = label[:31] + "…"
        return label

    def _context_buttons(self) -> list[tuple[str, str, str]]:
        """(button_id, label, variant) for the current selection.

        Run/Launch/Start buttons are shown only when the thing is
        not already running (and, for test runs, no other test run
        holds the lock); Stop buttons appear only while active.
        """
        selected = self._selected
        short = self._short_label(selected)
        node = self.engine.nodes.get(selected)
        node_running = node is not None and node.status is Status.RUNNING
        any_run = self.engine.busy
        if (
            node_running
            and not any_run
            and selected.startswith(("test:", "group:"))
        ):
            # Safety net: a test/group node still RUNNING while no
            # run holds the lock is stranded (an exception path
            # missed settling it).  Offer Run again instead of
            # only Stop, which has nothing to stop.  Fixtures are
            # exempt: RUNNING is their resting state when up.
            node_running = False
        buttons: list[tuple[str, str, str]] = []
        if selected == "dashboard":
            if not any_run:
                buttons.append(("dyn-primary", "▶▶ Run all tests", "success"))
            else:
                buttons.append(
                    ("dyn-stop-run", "■ Stop test run  (s)", "error")
                )
            buttons += [
                ("dyn-teardown-all", "⤺ Teardown all fixtures", "warning"),
                ("dyn-scan", "◎ Scan fixtures (detect)  (d)", ""),
                ("dyn-password", "🔑 Sudo password…", ""),
            ]
        elif selected.startswith("test:"):
            if node_running:
                buttons.append(
                    ("dyn-stop-run", "■ Stop test run  (s)", "error")
                )
            elif node is not None and node.status is Status.STOPPING:
                if self.engine.has_direct_proc(selected):
                    buttons.append(
                        (
                            "dyn-force-stop",
                            f"⛔ Force-stop {short} (kill -9)",
                            "error",
                        )
                    )
            elif not any_run:
                buttons.append(
                    ("dyn-primary", f"▶ Run test {short}  (r)", "success")
                )
        elif selected.startswith("group:"):
            if node_running:
                buttons.append(
                    (
                        "dyn-stop-run",
                        f"■ Stop group {short} test run  (s)",
                        "error",
                    )
                )
            elif node is not None and node.status is Status.STOPPING:
                if self.engine.has_direct_proc(selected):
                    buttons.append(
                        (
                            "dyn-force-stop",
                            f"⛔ Force-stop group {short} (kill -9)",
                            "error",
                        )
                    )
            elif not any_run:
                buttons.append(
                    ("dyn-primary", f"▶ Run group {short}  (r)", "success")
                )
                buttons.append(("dyn-run-all", "▶▶ Run all tests", ""))
        elif selected.startswith("fixture:"):
            status = self.engine.nodes[selected].status
            # Stop/force-stop by pid exist only for a direct
            # subprocess we own; a detect-only fixture has
            # nothing to signal (its teardown= is the way).
            direct = self.engine.has_direct_proc(selected)
            if status is Status.STOPPING:
                buttons = []
                if direct:
                    buttons.append(
                        (
                            "dyn-fixture-force-stop",
                            f"⛔ Force-stop fixture {short} (kill -9)",
                            "error",
                        )
                    )
                buttons.append(
                    ("dyn-scan", "◎ Re-scan fixture (detect)  (d)", ""),
                )
            elif status is Status.RUNNING:
                buttons = [
                    ("dyn-fixture-stop", f"■ Stop fixture {short}", "error"),
                    (
                        "dyn-fixture-start",
                        f"↻ Restart fixture {short}  (r)",
                        "",
                    ),
                    ("dyn-scan", "◎ Re-scan fixture (detect)  (d)", ""),
                ]
            elif status is Status.STARTING:
                # Owned by an in-flight bring-up holding the lock:
                # the lock-taking stop cannot rescue a hung start,
                # so offer direct-pid stop / force-stop instead.
                buttons = []
                if direct:
                    buttons.append(
                        (
                            "dyn-fixture-stop-request",
                            f"■ Stop fixture {short}",
                            "error",
                        )
                    )
                    buttons.append(
                        (
                            "dyn-fixture-force-stop",
                            f"⛔ Force-stop fixture {short} (kill -9)",
                            "error",
                        )
                    )
                buttons.append(
                    ("dyn-scan", "◎ Re-scan fixture (detect)  (d)", ""),
                )
            else:
                buttons = [
                    (
                        "dyn-fixture-start",
                        f"▶ Start fixture {short}  (r)",
                        "success",
                    ),
                    ("dyn-scan", "◎ Scan fixture (detect)  (d)", ""),
                ]
        elif selected.startswith("action:"):
            buttons = [
                ("dyn-primary", f"▶ Launch {short}  (r)", "success"),
            ]
            live = [
                s
                for s in self.engine.sessions.values()
                if s.action_id == selected and s.ended_at is None
            ]
            if live:
                buttons.append(
                    (
                        "dyn-stop-session",
                        f"■ Stop latest {short} session  (s)",
                        "error",
                    )
                )
        elif selected.startswith("session:"):
            session = self.engine.sessions.get(selected)
            if session is not None and session.ended_at is None:
                buttons = [
                    (
                        "dyn-stop-session",
                        f"■ Stop session {short}  (s)",
                        "error",
                    ),
                ]
                if self.engine.has_direct_proc(selected):
                    buttons.append(
                        (
                            "dyn-force-stop",
                            f"⛔ Force-stop session {short} (kill -9)",
                            "error",
                        )
                    )
            elif session is not None:
                buttons = [
                    (
                        "dyn-remove-session",
                        "🗑 Remove session record  (x)",
                        "warning",
                    ),
                ]
        elif selected.startswith("page:"):
            buttons = []
        if selected != "dashboard" and not selected.startswith("page:"):
            label = (
                "Clear console"
                if not selected.startswith("session:")
                else "Clear session console"
            )
            buttons.append(("dyn-clear", f"🧹 {label}", ""))
        return buttons

    def _refresh_buttons(self) -> None:
        try:
            host = self.query_one("#dyn-buttons", Vertical)
        except Exception:  # noqa: BLE001 - shutting down
            return
        buttons = self._context_buttons()
        signature: tuple[tuple[str, str], ...] = tuple(
            (bid, label) for bid, label, _v in buttons
        ) + (("busy", str(self.engine.busy)),)
        if getattr(self, "_dyn_signature", None) == signature:
            return
        self._dyn_signature = signature
        # remove_children() is async: mounting the replacement set
        # immediately would collide on widget IDs. Use a per-rebuild
        # generation suffix and route presses by action name.
        self._dyn_generation = getattr(self, "_dyn_generation", 0) + 1
        generation = self._dyn_generation
        host.remove_children()
        for bid, label, variant in buttons:
            button_variant = (
                variant
                if variant in ("primary", "success", "warning", "error")
                else "default"
            )
            host.mount(
                Button(
                    label,
                    id=f"{bid}-g{generation}",
                    variant=button_variant,  # type: ignore[arg-type]
                    name=bid,
                )
            )

    # -- dynamic button handlers ----------------------------------------
    # Buttons carry name=<action> and id=<action>-g<generation>; one
    # pressed-handler dispatches on the stable name.

    @on(Button.Pressed)
    def _on_any_button(self, event: Button.Pressed) -> None:
        name = event.button.name or ""
        if name == "dyn-primary":
            self.action_run_selected()
        elif name == "dyn-run-all":
            self.action_run_all()
        elif name == "dyn-stop-run":
            self.run_worker(
                self.engine.stop(),
                name="stop-run",
                exclusive=False,
                thread=False,
            )
        elif name == "dyn-stop-session":
            self.action_stop_session()
        elif name == "dyn-remove-session":
            self.action_remove_session()
        elif name == "dyn-fixture-start":
            self.action_fixture_start()
        elif name == "dyn-fixture-stop":
            self.action_fixture_stop()
        elif name == "dyn-fixture-stop-request":
            self.action_fixture_request_stop()
        elif name == "dyn-fixture-force-stop":
            self.action_fixture_force_stop()
        elif name == "dyn-force-stop":
            self.action_force_stop()
        elif name == "dyn-teardown-all":
            self.action_teardown()
        elif name == "dyn-scan":
            self.action_scan_fixtures()
        elif name == "dyn-password":
            self.action_password()
        elif name == "dyn-clear":
            self.action_clear_console()
        elif name == "dyn-pending":
            self.action_show_pending()

    def action_fixture_start(self) -> None:
        selected = self._selected
        if not selected.startswith("fixture:"):
            return
        name = selected.split(":", 1)[1]

        async def _start() -> None:
            await self.engine.start_fixture(name)
            self._update_tree_labels()
            self._refresh_inspector()

        self.run_worker(
            _start(), name="fixture-start", exclusive=True, thread=False
        )

    def action_fixture_stop(self) -> None:
        selected = self._selected
        if not selected.startswith("fixture:"):
            return
        name = selected.split(":", 1)[1]

        async def _confirm() -> None:
            answer = await self.push_screen_wait(
                ConfirmModal(
                    f"Stop fixture {name}? Running tests that "
                    "depend on it will lose it."
                )
            )
            if not answer:
                return

            async def _stop() -> None:
                ok = await self.engine.stop_fixture(name)
                self._update_tree_labels()
                self._refresh_inspector()
                if not ok:
                    self._notify_error(
                        f"fixture {name} may still be running (failed to stop)"
                    )

            self.run_worker(
                _stop(),
                name="fixture-stop",
                exclusive=True,
                thread=False,
            )

        self.run_worker(
            _confirm(),
            name="confirm-fixture-stop",
            exclusive=False,
            thread=False,
        )

    def action_fixture_request_stop(self) -> None:
        """Lock-free SIGTERM for a fixture owned by a bring-up.

        stop_fixture() would block on the run lock the bring-up
        holds; this signals the direct process instead and the
        bring-up loop settles the node STOPPED when it exits.
        """
        selected = self._selected
        if not selected.startswith("fixture:"):
            return
        name = selected.split(":", 1)[1]

        async def _request() -> None:
            await self.engine.request_stop_fixture(name)
            self._update_tree_labels()
            self._refresh_inspector()

        self.run_worker(
            _request(),
            name="fixture-request-stop",
            exclusive=False,
            thread=False,
        )

    def action_fixture_force_stop(self) -> None:
        """Confirm, then SIGKILL a fixture's direct process."""
        selected = self._selected
        if not selected.startswith("fixture:"):
            return
        name = selected.split(":", 1)[1]

        async def _confirm() -> None:
            answer = await self.push_screen_wait(
                ConfirmModal(
                    f"Force-stop fixture {name} with kill -9? "
                    "It cannot clean up; the process group is "
                    "killed immediately."
                )
            )
            if not answer:
                return

            async def _force() -> None:
                await self.engine.force_stop_fixture(name)
                self._update_tree_labels()
                self._refresh_inspector()

            self.run_worker(
                _force(),
                name="fixture-force-stop",
                exclusive=False,
                thread=False,
            )

        self.run_worker(
            _confirm(),
            name="confirm-fixture-force-stop",
            exclusive=False,
            thread=False,
        )

    def action_force_stop(self) -> None:
        """Confirm, then SIGKILL the selected node's direct proc."""
        selected = self._selected
        if selected.startswith("fixture:"):
            self.action_fixture_force_stop()
            return
        if not self.engine.has_direct_proc(selected):
            return

        async def _confirm() -> None:
            answer = await self.push_screen_wait(
                ConfirmModal(
                    f"Force-stop {selected} with kill -9? "
                    "The process group is killed immediately."
                )
            )
            if not answer:
                return

            async def _force() -> None:
                await self.engine.force_stop_node(selected)
                self._update_tree_labels()
                self._refresh_inspector()

            self.run_worker(
                _force(),
                name="force-stop",
                exclusive=False,
                thread=False,
            )

        self.run_worker(
            _confirm(),
            name="confirm-force-stop",
            exclusive=False,
            thread=False,
        )

    def _dashboard_summary(self) -> str:
        nodes = list(self.engine.nodes.values())
        counts: dict[Status, int] = {}
        for node in nodes:
            counts[node.status] = counts.get(node.status, 0) + 1
        lines = ["Dashboard", ""]
        lines += [
            f"{GLYPH[status]} {status:<10}{counts.get(status, 0)}"
            for status in Status
        ]
        lines += [
            "",
            "sudo password: "
            + (
                "set (RAM only)" if self.engine.has_sudo_password else "not set"
            ),
            "",
            "s  stop the test run / selected session",
            "d  scan fixtures with detect=",
            "",
            "New here? Open Pages in the sidebar for help.",
        ]
        return "\n".join(lines)

    def _cached_stats(self, node_id: str) -> ProcStats | None:
        """``node_stats`` throttled to ~2s per node.

        A live-stats read walks every ``/proc`` entry for the
        process tree; the inspector refresh runs on the 0.5s tick,
        so without this cache the TUI re-walks /proc twice a second
        for whichever node is selected.  Selection changes and
        engine state events drop the cache entry (see
        ``_select_node`` / ``_refresh_state_only``), so lifecycle
        changes are still reflected immediately.
        """
        now = time.monotonic()
        hit = self._stats_cache.get(node_id)
        if hit is not None and now - hit[0] < 2.0:
            return hit[1]
        stats = self.engine.node_stats(node_id)
        self._stats_cache[node_id] = (now, stats)
        return stats

    def _node_summary(self, node: NodeState) -> str:
        first = node.node_id
        lines = [
            f"{node.label}",
            "",
            f"status       {GLYPH[node.status]} {node.status}",
        ]
        if node.pending_reason:
            lines.append(f"reason       {node.pending_reason}")
        lines += [
            f"last ran     {_fmt_time(node.last_ran)}",
            f"last passed  {_fmt_time(node.last_passed)}",
            f"last wrote   {_fmt_bytes(node.last_disk_write)}",
            f"last net     {_fmt_bytes(node.last_net_total)}"
            f"  (lan/wan {_fmt_bytes(node.last_net_external)})",
            f"duration     {_fmt_dur(node.duration)}",
            f"exit code    "
            f"{node.exit_code if node.exit_code is not None else '—'}",
            "",
        ]
        stats = self._cached_stats(node.node_id)
        if stats is not None:
            lines += [
                "live processes:",
                f"  count      {stats.processes}",
                f"  cpu time   {stats.cpu_seconds:.1f}s",
                f"  ram        {_fmt_bytes(stats.rss_bytes)}",
                f"  disk wrote {_fmt_bytes(stats.write_bytes)}",
                f"  net        {_fmt_bytes(stats.net_total)}"
                f"  (lan/wan {_fmt_bytes(stats.net_external)})",
                "",
            ]
        if first.startswith("fixture:"):
            name = first.split(":", 1)[1]
            fixture = self.engine.config.fixtures[name]
            deps = fixture.get("depends", [])
            lines.append(f"depends      {', '.join(deps) or '—'}")
            for key in (
                "run",
                "background",
                "detect",
                "teardown",
                "ready_wait",
            ):
                if key in fixture:
                    mark = " [sudo]" if self._is_sudo(fixture[key]) else ""
                    lines.append(f"{key:<13}{command_text(fixture[key])}{mark}")
            lines += [
                "",
                f"ckbridge     fixtures/{name}",
                f"             ckbridge --stop fixtures/{name}",
                "",
                "d  re-scan fixture with detect=",
                "r  start / restart this fixture",
                "s  stop this fixture (confirm)",
            ]
        elif first.startswith("action:"):
            action = self.engine.action_by_id(first)
            if action is not None:
                category = action.get("category", "") or "—"
                lines.append(f"category     {category}")
                desc = action.get("description", "")
                if desc:
                    lines.append(f"description  {desc}")
                kind = (
                    "interactive (PTY)" if action.get("interactive") else "pipe"
                )
                lines.append(f"kind         {kind}")
                deps = action.get("depends", [])
                lines.append(f"depends      {', '.join(deps) or '—'}")
                for key in ("preconditions", "includes"):
                    refs = action.get(key, [])
                    if refs:
                        lines.append(f"{key:<13}{', '.join(refs)}")
                command = action.get("cmd")
                if command is not None:
                    mark = " [sudo]" if self._is_sudo(command) else ""
                    lines.append(f"command      {command_text(command)}{mark}")
                else:
                    lines.append("command      — (composite only)")
                live = [
                    s
                    for s in self.engine.sessions.values()
                    if s.action_id == first and s.ended_at is None
                ]
                lines.append(f"live         {len(live)} session(s)")
                lines.append(f"ckbridge     {Config.cli_action_path(action)}")
            lines += [
                "",
                "r  launch a new session",
                "s  stop the latest live session of this action",
            ]
        elif first.startswith("session:"):
            session = self.engine.sessions.get(first)
            lines.append(f"status       {node.status}")
            if session is not None:
                lines.append(f"running for  {session.elapsed():.1f}s")
                lines.append(f"started      {_fmt_time(session.started_wall)}")
                lines.append(f"interactive  {session.interactive}")
                lines.append(f"action       {session.action_id}")
            if session is not None and session.ended_at is not None:
                lines += [
                    "",
                    "x  remove this finished session record",
                ]
            else:
                lines += [
                    "",
                    "click the terminal above and type — all keys",
                    "go to the session. Click the tree to use",
                    "app keys (s stops this session) again.",
                ]
        elif first.startswith("test:"):
            _kind, group, _file = first.split(":", 2)
            grp = self.engine.config.groups[group]
            deps = grp.get("depends", [])
            lines.append(f"group        {group}")
            lines.append(f"depends      {', '.join(deps) or '—'}")
            if node.failures:
                lines.append("")
                lines.append("failing tests:")
                for failure in node.failures[:20]:
                    lines.append(f"  ✗ {failure}")
                if len(node.failures) > 20:
                    lines.append(f"  … +{len(node.failures) - 20} more")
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
            lines.append(f"ckbridge     tests/{name}")
        lines += ["", "r  rerun this test / group", "s  stop the test run"]
        return "\n".join(lines)

    @staticmethod
    def _is_sudo(command: object) -> bool:
        return isinstance(command, dict) and "sudo" in command

    # -- selection ----------------------------------------------------------

    @on(Tree.NodeSelected)
    def _on_tree_selected(self, event: Tree.NodeSelected) -> None:
        node_id = self._node_id_for_data(event.node.data)
        if node_id is None:
            # Category parent (Fixtures/Tests/Pages/action folders):
            # expand/collapse only — keep the current selection and
            # pane exactly as they are. Falling back to the dashboard
            # here made every folder click jump the view for nothing.
            return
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
        message = f"⚠ {text}"
        self._insp_status_cache = message
        self.query_one("#insp-status", Static).update(message)

    def action_run_selected(self) -> None:
        selected = self._selected
        engine = self.engine
        if selected == "dashboard":
            self._start_worker(lambda: engine.run_all(), "run-all")
        elif selected.startswith("test:"):
            _k, group, fname = selected.split(":", 2)
            gnode = self._tree_nodes.get(f"group:{group}")
            if gnode is not None:
                gnode.expand()
            self._start_worker(
                lambda: engine.run_one_file(group, fname), "rerun"
            )
        elif selected.startswith("group:"):
            name = selected.split(":", 1)[1]
            self._start_worker(lambda: engine.run_groups([name]), "run-group")
        elif selected.startswith("fixture:"):
            self.action_fixture_start()
        elif selected.startswith("action:"):
            self._launch_action(selected)
        elif selected.startswith("session:"):
            # Re-focus the console for the selected session.
            self._load_log(selected)
            self._select_node(selected)

    def _launch_action(self, action_id: str) -> None:
        async def _launch() -> None:
            try:
                session = await self.engine.launch_action(action_id)
            except Exception as error:  # noqa: BLE001
                self._notify_error(str(error))
                return
            self._ensure_session_node(session.session_id)
            self._select_node(session.session_id)

        self.run_worker(
            _launch(), name="launch-action", exclusive=False, thread=False
        )

    def _select_node(self, node_id: str) -> None:
        self._selected = node_id
        self._stats_cache.pop(node_id, None)
        tree_node = self._tree_nodes.get(node_id)
        if tree_node is not None:
            self.query_one("#tree", Tree).move_cursor(tree_node)
        self._load_log(node_id)
        self._refresh_inspector()
        self._update_tree_labels()

    def action_stop_session(self) -> None:
        selected = self._selected
        target: str | None = None
        if selected.startswith("session:"):
            target = selected
        elif selected.startswith("action:"):
            live = [
                s
                for s in self.engine.sessions.values()
                if s.action_id == selected and s.ended_at is None
            ]
            if live:
                target = live[-1].session_id
        if target is not None:
            stop_id = target
            self.run_worker(
                self.engine.stop_session(stop_id),
                name="stop-session",
                exclusive=False,
                thread=False,
            )
            return
        self.action_stop()

    def action_remove_session(self) -> None:
        """Forget a finished session record (tree leaf + history)."""
        selected = self._selected
        session = self.engine.sessions.get(selected)
        if session is None or session.ended_at is None:
            return
        parent_id = session.action_id

        async def _confirm() -> None:
            answer = await self.push_screen_wait(
                ConfirmModal(
                    "Remove this finished session record? "
                    "Its output history will be discarded."
                )
            )
            if not answer:
                return
            if not self.engine.remove_session(selected):
                return
            self._vt_screens.pop(selected, None)
            self._vt_streams.pop(selected, None)
            self._vt_fed.pop(selected, None)
            if self._vt_expanded_session == selected:
                self._vt_expanded_session = None
            if self._vt_rendered_session == selected:
                self._vt_rendered_session = None
            self._lines_seen.pop(selected, None)
            self._emitted.pop(selected, None)
            self._cleared_at.pop(selected, None)
            self._cleared_bytes.pop(selected, None)
            self._label_cache.pop(selected, None)
            self._stats_cache.pop(selected, None)
            tree_node = self._tree_nodes.pop(selected, None)
            self._session_nodes.pop(selected, None)
            if tree_node is not None:
                tree_node.remove()
            self._select_node(
                parent_id if parent_id in self._tree_nodes else "dashboard"
            )
            self.query_one("#tree", Tree).focus()

        self.run_worker(
            _confirm(),
            name="remove-session",
            exclusive=False,
            thread=False,
        )

    def action_scan_fixtures(self) -> None:
        async def _scan() -> None:
            await self.engine.scan_fixtures()
            self._update_tree_labels()
            self._refresh_inspector()

        self.run_worker(_scan(), name="scan", exclusive=False, thread=False)

    async def _periodic_scan(self) -> None:
        """One throttled rescan; failures retry on the next tick."""
        self._periodic_scan_active = True
        try:
            await self.engine.scan_fixtures()
        except Exception:  # noqa: BLE001 - next tick retries
            return
        finally:
            self._periodic_scan_active = False
        self._update_tree_labels()
        self._refresh_inspector()

    # -- terminal input ---------------------------------------------------
    # TerminalLog forwards here while it has focus and an interactive
    # session is shown.  Returning True means the input was captured
    # (even if the particular key has no ANSI mapping).

    def _live_console_session(self) -> str | None:
        session_id = self._console_session
        if session_id is None or self._selected != session_id:
            return None
        session = self.engine.sessions.get(session_id)
        if (
            session is None
            or session.ended_at is not None
            or not session.interactive
        ):
            return None
        return session_id

    def forward_terminal_key(self, event: Key) -> bool:
        session_id = self._live_console_session()
        if session_id is None:
            return False
        data = _key_to_ansi(event)
        if data:
            self.engine.write_session(session_id, data)
        return True

    def forward_terminal_paste(self, text: str) -> bool:
        session_id = self._live_console_session()
        if session_id is None or not text:
            return False
        self.engine.write_session(session_id, text)
        return True

    def action_run_all(self) -> None:
        if self._selected.startswith("group:"):
            name = self._selected.split(":", 1)[1]
            self._start_worker(
                lambda: self.engine.run_groups([name]), "run-group"
            )
        else:
            self._start_worker(lambda: self.engine.run_all(), "run-all")

    def action_stop(self) -> None:
        # A selected session stops itself; a selected fixture stops
        # itself; otherwise stop the test run. A fixture that is
        # still starting/stopping is owned by a lock-holding
        # bring-up, so it gets the lock-free direct-pid request.
        if self._selected.startswith("fixture:"):
            node = self.engine.nodes.get(self._selected)
            if node is not None and node.status in (
                Status.STARTING,
                Status.STOPPING,
            ):
                self.action_fixture_request_stop()
                return
            self.action_fixture_stop()
            return
        if self._selected.startswith("session:") or self._selected.startswith(
            "action:"
        ):
            self.action_stop_session()
            return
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
                message = "🔑 sudo password set (RAM only)"
                self._insp_status_cache = message
                self.query_one("#insp-status", Static).update(message)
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
                    ConfirmModal(
                        "A test run is in progress. Stop the test run and quit?"
                    )
                )
                if not answer:
                    return
                await self.engine.stop()
            await self.engine.shutdown()
            self.exit()

        self.run_worker(_quit(), name="quit", exclusive=False, thread=False)

    # -- buttons --------------------------------------------------------------
    # Fixed buttons were replaced by the dynamic set above
    # (#dyn-buttons, rebuilt per selection in _refresh_buttons).


async def run_tui(engine: Engine) -> None:
    """Run the TUI on an existing engine (password asked via modal)."""
    app = BridgeApp(engine)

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
    app = BridgeApp(engine)

    async def _provider() -> str | None:
        return await app._ask_password()

    engine.sudo_provider = _provider
    app.run()


# Backwards-compatible alias within the package (older tests/docs).
TestRunnerApp = BridgeApp
