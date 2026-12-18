# SPDX-License-Identifier: GPL-3.0-or-later
"""Test runner engine: fixture lifecycle, test execution, logging.

UI-agnostic: listeners receive (kind, node_id, line) events; the CLI
prints them, the Textual app renders them.  No kaithem imports here so
this package can be spun off with only the stdlib.

Lifecycle rules:
* Exactly one run at a time (an asyncio lock guards every operation).
* Before a run, each needed fixture is made fresh: if ``detect``
  already passes, ``teardown`` runs first; then ``run``; then
  ``start`` (background) and ``detect`` is polled until it passes,
  the background process dies, or ``detect_timeout`` elapses.
* Fixtures are *not* torn down after a run unless asked (TUI leaves
  them up for debugging; the CLI tears down at the end unless
  ``--leave-fixtures``).  ``teardown_after`` in a group releases
  fixtures mid run-all sequence.
* Stopping kills the whole process group: SIGTERM, grace, SIGKILL.
"""

import asyncio
import fcntl
import json
import os
import pty
import pwd
import signal
import struct
import termios
import time
import tomllib
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from .config import (
    ActionDef,
    CommandSpec,
    Config,
    FixtureDef,
    command_sudo,
    command_text,
)

DEFAULT_TIMEOUT = 3600.0
DEFAULT_DETECT_TIMEOUT = 120.0
DETECT_INTERVAL = 0.5
STOP_GRACE = 5.0
MAX_LOG_LINES = 10000
SUDO_MAX_ATTEMPTS = 3


class SudoPasswordProvider(Protocol):
    """Supplies the sudo password on demand; RAM-only by contract."""

    async def __call__(self) -> str | None:
        """Return the password, or None to abort the sudo command."""
        ...


class Status(StrEnum):
    IDLE = "idle"
    PENDING = "pending"  # queued: waiting on fixtures / earlier groups
    BLOCKED = "blocked"  # was queued, but a dependency failed
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    STOPPED = "stopped"
    SKIPPED = "skipped"


class DetectedState(StrEnum):
    """Reality according to a fixture's detect= probe (not our child)."""

    UNKNOWN = "unknown"  # never probed
    RUNNING = "running"  # detect passes right now
    STOPPED = "stopped"  # detect fails right now
    FAILED_TO_STOP = "failed to stop"  # teardown ran, detect still passes
    FAILED = "failed"  # start ran, detect still fails / proc died


@dataclass
class NodeState:
    """Observable state of one fixture or test file/group node."""

    node_id: str  # "dashboard", "fixture:<name>", "test:<group>:<file>",
    #               "group:<name>", "action:<path>", "session:<n>"
    label: str
    status: Status = Status.IDLE
    pending_reason: str | None = None  # why PENDING/BLOCKED, if queued
    detected: DetectedState = DetectedState.UNKNOWN
    last_ran: float | None = None
    last_passed: float | None = None
    last_exit: float | None = None  # for action sessions: when it ended
    last_disk_write: int | None = None  # bytes written by last process tree
    failures: list[str] = field(default_factory=list)  # failing tests
    duration: float | None = None
    exit_code: int | None = None
    log: deque[str] = field(default_factory=lambda: deque(maxlen=MAX_LOG_LINES))


@dataclass
class ActionSession:
    """One running (or finished) interactive/non-interactive action."""

    session_id: str  # "session:<n>"
    action_id: str  # "action:<category>/<name>"
    label: str
    proc: asyncio.subprocess.Process | None = None
    master_fd: int | None = None
    started_at: float = 0.0  # monotonic
    started_wall: float = 0.0
    ended_at: float | None = None
    exit_code: int | None = None
    interactive: bool = True
    _pending_password: str | None = None  # fed to sudo -S, then dropped
    raw_output: bytearray = field(default_factory=bytearray)
    cols: int = 100
    rows: int = 30

    def elapsed(self) -> float:
        end = self.ended_at or time.monotonic()
        return max(0.0, end - self.started_at)

    @property
    def running(self) -> bool:
        if self.proc is not None:
            return self.proc.returncode is None
        return self.master_fd is not None and self.ended_at is None


Listener = Callable[[str, str, "str | bytes"], None]  # (kind, node, payload)


# -- process stats (/proc) ---------------------------------------------
# CPU/RAM/disk for "all processes associated with" a node. Host-side
# processes are read from /proc directly. Container workloads
# (pytest inside kaithem-dev, Playwright in its service) appear on
# the host only as the docker/compose client stub, so their real
# numbers come from the container's own /proc via `docker exec`
# snapshots taken by the caller when available; the aggregate API
# below just sums whatever pid sets it is given.

_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


@dataclass
class ProcStats:
    cpu_seconds: float = 0.0  # utime+stime summed over the tree
    rss_bytes: int = 0
    write_bytes: int = 0  # /proc/<pid>/io write_bytes (actual disk)
    processes: int = 0


def _read_proc_pids() -> dict[int, int]:
    """pid -> ppid for every process in /proc."""
    parents: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        # comm may contain spaces/parens; fields after the last ')'
        # start at state, so ppid is index 1 of the tail.
        close = stat.rfind(")")
        if close < 0:
            continue
        tail = stat[close + 2 :].split()
        if len(tail) < 2:
            continue
        try:
            parents[int(entry.name)] = int(tail[1])
        except ValueError:
            continue
    return parents


def descendant_pids(root_pid: int) -> set[int]:
    """Root pid plus all transitive children."""
    parents = _read_proc_pids()
    children: dict[int, list[int]] = {}
    for pid, ppid in parents.items():
        children.setdefault(ppid, []).append(pid)
    seen: set[int] = set()
    stack = [root_pid]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        stack.extend(children.get(pid, []))
    return seen


def pid_stats(pid: int) -> ProcStats:
    """Stats for one pid (cpu time, RSS, disk write_bytes)."""
    stats = ProcStats(processes=1)
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_text()
    except OSError:
        return ProcStats()
    close = stat.rfind(")")
    tail = stat[close + 2 :].split() if close >= 0 else []
    # tail[0]=state, [1]=ppid, [11]=utime, [12]=stime, [21]=rss pages
    try:
        utime = int(tail[11])
        stime = int(tail[12])
        stats.cpu_seconds = (utime + stime) / _CLK_TCK
    except (IndexError, ValueError):
        pass
    try:
        rss_pages = int(tail[21])
        stats.rss_bytes = max(0, rss_pages) * _PAGE_SIZE
    except (IndexError, ValueError):
        pass
    if stats.rss_bytes == 0:
        try:
            statm = (Path("/proc") / str(pid) / "statm").read_text().split()
            stats.rss_bytes = int(statm[1]) * _PAGE_SIZE
        except (OSError, IndexError, ValueError):
            pass
    try:
        io_text = (Path("/proc") / str(pid) / "io").read_text()
        for line in io_text.splitlines():
            if line.startswith("write_bytes:"):
                stats.write_bytes = int(line.split(":", 1)[1].strip())
                break
    except (OSError, ValueError):
        pass
    return stats


def aggregate_stats(pids: set[int]) -> ProcStats:
    """Sum pid_stats over a pid set (missing pids contribute 0)."""
    total = ProcStats()
    for pid in pids:
        one = pid_stats(pid)
        total.cpu_seconds += one.cpu_seconds
        total.rss_bytes += one.rss_bytes
        total.write_bytes += one.write_bytes
        total.processes += one.processes
    return total


def stats_for_root(root_pid: int) -> ProcStats:
    """Stats for a root pid and its whole descendant tree."""
    return aggregate_stats(descendant_pids(root_pid))


# Worst-outcome ranking for sticky report aggregation: a later
# passing phase (e.g. pytest teardown) must never erase an
# earlier failure (call) for the same test.
_OUTCOME_RANK = {
    "passed": 0,
    "skipped": 1,
    "xfailed": 1,
    "xpassed": 0,
    "failed": 2,
    "error": 2,
}


@dataclass
class ReportTally:
    """Per-file aggregation of streamed report events."""

    outcomes: dict[str, str] = field(default_factory=dict)  # test -> worst
    failures: list[str] = field(default_factory=list)  # "nodeid: message"
    file_done: bool = False
    file_done_passed: bool | None = None

    def record(self, test_id: str, outcome: str) -> None:
        current = self.outcomes.get(test_id, "passed")
        if _OUTCOME_RANK.get(outcome, 0) > _OUTCOME_RANK.get(current, 0):
            self.outcomes[test_id] = outcome
        elif test_id not in self.outcomes:
            self.outcomes[test_id] = outcome

    def worst(self) -> str:
        if not self.outcomes:
            return "passed"
        return max(
            self.outcomes.values(),
            key=lambda o: _OUTCOME_RANK.get(o, 0),
        )

    def counts(self) -> str:
        passed = sum(1 for o in self.outcomes.values() if o == "passed")
        failed = sum(1 for o in self.outcomes.values() if o == "failed")
        skipped = sum(
            1 for o in self.outcomes.values() if o in ("skipped", "xfailed")
        )
        return f"{passed} passed, {failed} failed, {skipped} skipped"


class RunError(Exception):
    """A fixture step failed; the run cannot proceed."""


class Engine:
    """Runs fixtures and tests from a Config, emitting log events."""

    def __init__(
        self,
        config: Config,
        sudo_provider: SudoPasswordProvider | None = None,
        listener: Listener | None = None,
    ) -> None:
        self.config = config
        self.sudo_provider = sudo_provider
        self.listener = listener  # callable(kind, node_id, line)
        self.nodes: dict[str, NodeState] = {}
        self._lock = asyncio.Lock()
        self._child: asyncio.subprocess.Process | None = None
        self._bg: dict[str, asyncio.subprocess.Process] = {}
        self._bg_fresh: set[str] = set()
        self._sudo_password: str | None = None
        self._stopped = False
        self.sessions: dict[str, ActionSession] = {}
        self._session_counter = 0
        self._session_readers: dict[str, asyncio.Task[None]] = {}
        self._pty_procs: dict[str, int] = {}  # session_id -> pid
        self._pty_waiters: dict[str, asyncio.Task[int]] = {}
        self._run_counter = 0
        self._current_sessionid = ""
        # node_id -> (root pid to watch, write_bytes at start)
        self._stat_baselines: dict[str, tuple[int, int]] = {}
        self._build_nodes()

    # -- node/state bookkeeping ----------------------------------------

    def _build_nodes(self) -> None:
        self.nodes["dashboard"] = NodeState("dashboard", "Dashboard")
        for name in self.config.fixtures:
            self.nodes[f"fixture:{name}"] = NodeState(
                f"fixture:{name}", f"fixture:{name}"
            )
        for group_name, group in self.config.groups.items():
            gid = f"group:{group_name}"
            self.nodes[gid] = NodeState(gid, f"group:{group_name}")
            for name in self.config.group_files(group):
                tid = f"test:{group_name}:{name}"
                self.nodes[tid] = NodeState(tid, name)
        for action in self.config.actions:
            aid = Config.action_id(action)
            label = action["name"]
            self.nodes[aid] = NodeState(aid, label)
        for page in self.config.pages:
            pid = Config.page_id(page)
            leaf = Config.page_parts(page)[-1]
            self.nodes[pid] = NodeState(pid, leaf)

    def _emit(self, kind: str, node_id: str, line: str) -> None:
        node = self.nodes.get(node_id)
        if node is not None:
            node.log.append(line)
        self.nodes["dashboard"].log.append(f"[{node_id}] {line}")
        if self.listener is not None:
            self.listener(kind, node_id, line)

    def _begin(self, node: NodeState) -> float:
        node.status = Status.RUNNING
        node.pending_reason = None
        node.exit_code = None
        return time.monotonic()

    def _note_process(self, node_id: str, pid: int | None) -> None:
        """Remember a node's process root for live/last-run stats."""
        if pid is None:
            return
        baseline = pid_stats(pid).write_bytes
        self._stat_baselines[node_id] = (pid, baseline)

    def _record_disk_write(self, node: NodeState) -> None:
        entry = self._stat_baselines.pop(node.node_id, None)
        if entry is None:
            return
        pid, baseline = entry
        current = stats_for_root(pid).write_bytes
        node.last_disk_write = max(0, current - baseline)

    def node_stats(self, node_id: str) -> ProcStats | None:
        """Live stats for whatever processes are bound to a node."""
        if node_id.startswith("fixture:"):
            name = node_id.split(":", 1)[1]
            proc = self._bg.get(name)
            if proc is not None:
                return stats_for_root(proc.pid)
            return None
        if node_id.startswith("session:"):
            session = self.sessions.get(node_id)
            if session is None:
                return None
            if session.master_fd is not None:
                pid = self._pty_procs.get(node_id)
                return stats_for_root(pid) if pid else None
            if session.proc is not None:
                return stats_for_root(session.proc.pid)
            return None
        if node_id.startswith("action:"):
            live = [
                s
                for s in self.sessions.values()
                if s.action_id == node_id and s.ended_at is None
            ]
            if not live:
                return None
            combined = ProcStats()
            for session in live:
                one = self.node_stats(session.session_id)
                if one is not None:
                    combined.cpu_seconds += one.cpu_seconds
                    combined.rss_bytes += one.rss_bytes
                    combined.write_bytes += one.write_bytes
                    combined.processes += one.processes
            return combined
        if node_id.startswith(("group:", "test:")):
            entry = self._stat_baselines.get(node_id)
            if entry is not None:
                return stats_for_root(entry[0])
            # While running, the foreground child belongs to the
            # currently-running node; attribute it to the group.
            if self._child is not None and node_id.startswith("group:"):
                return stats_for_root(self._child.pid)
            return None
        return None

    def _mark_pending(self, node: NodeState, reason: str) -> None:
        node.status = Status.PENDING
        node.pending_reason = reason
        self._emit("state", node.node_id, f"[pending: {reason}]")

    def _mark_blocked(self, node: NodeState, reason: str) -> None:
        node.status = Status.BLOCKED
        node.pending_reason = reason
        self._emit("state", node.node_id, f"[blocked: {reason}]")

    def _clear_pending(self, node: NodeState) -> None:
        if node.status in (Status.PENDING, Status.BLOCKED):
            node.status = Status.IDLE
        node.pending_reason = None

    def _intended_nodes(
        self, group_names: list[str], selected_files: dict[str, list[str]]
    ) -> list[NodeState]:
        nodes: list[NodeState] = []
        for group_name in group_names:
            group_node = self.nodes.get(f"group:{group_name}")
            if group_node is not None:
                nodes.append(group_node)
            for fname in selected_files.get(group_name, []):
                tid = f"test:{group_name}:{fname}"
                node = self.nodes.get(tid)
                if node is None:
                    node = NodeState(tid, fname)
                    self.nodes[tid] = node
                nodes.append(node)
        return nodes

    def _mark_run_pending(
        self,
        group_names: list[str],
        selected_files: dict[str, list[str]],
        needed: list[str],
    ) -> None:
        for name in self.config.fixture_order(needed):
            node = self.nodes[f"fixture:{name}"]
            if node.status is not Status.RUNNING:
                self._mark_pending(node, f"needed by {', '.join(group_names)}")
        for node in self._intended_nodes(group_names, selected_files):
            self._mark_pending(node, "waiting for fixtures")

    def _mark_run_blocked(
        self,
        group_names: list[str],
        selected_files: dict[str, list[str]],
        reason: str,
    ) -> None:
        for node in self._intended_nodes(group_names, selected_files):
            self._mark_blocked(node, reason)

    def _mark_groups_blocked(
        self,
        group_names: list[str],
        selected_files: dict[str, list[str]],
        reason: str,
    ) -> None:
        self._mark_run_blocked(group_names, selected_files, reason)

    def _clear_leftover_pending(
        self,
        group_names: list[str],
        selected_files: dict[str, list[str]],
    ) -> None:
        for node in self._intended_nodes(group_names, selected_files):
            if node.status is Status.PENDING:
                self._clear_pending(node)

    def _finish(self, node: NodeState, started: float, exit_code: int) -> None:
        self._record_disk_write(node)
        node.duration = time.monotonic() - started
        node.last_ran = time.time()
        node.exit_code = exit_code
        node.pending_reason = None
        if self._stopped:
            node.status = Status.STOPPED
        elif exit_code == 0:
            node.status = Status.PASSED
            node.last_passed = node.last_ran
        else:
            node.status = Status.FAILED

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def has_sudo_password(self) -> bool:
        return self._sudo_password is not None

    def clear_sudo_password(self) -> None:
        self._sudo_password = None

    # -- environment ------------------------------------------------------
    # The old Makefile exported these before every compose command;
    # the compose file *requires* KAITHEM_VERSION/UID/GROUP/USER and
    # resolves images as ${IMAGE_PREFIX:-}cooperskeep/... . Without
    # the Make exports, compose cannot even interpolate ("docker
    # can't find the image"). Mirror Make here: explicit values
    # (even empty IMAGE_PREFIX) always win; only fill what's unset.

    _kaithem_version_cache: str | None = None

    def _project_version(self) -> str | None:
        if Engine._kaithem_version_cache is not None:
            return Engine._kaithem_version_cache
        candidate = self.config.root / "pyproject.toml"
        version: str | None = None
        try:
            with candidate.open("rb") as handle:
                data = tomllib.load(handle)
            raw = data["project"]["version"]
            if isinstance(raw, str) and raw.strip():
                version = raw.strip()
        except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError):
            version = None
        Engine._kaithem_version_cache = version
        return version

    def _base_env(self) -> dict[str, str]:
        env = dict(os.environ)
        user = env.get("KAITHEM_USER")
        if not user:
            try:
                user = pwd.getpwuid(os.getuid()).pw_name
            except KeyError:
                user = str(os.getuid())
            env["KAITHEM_USER"] = user
        env.setdefault("KAITHEM_UID", str(os.getuid()))
        env.setdefault("KAITHEM_GROUP", str(os.getgid()))
        if not env.get("KAITHEM_VERSION"):
            version = self._project_version()
            if version:
                env["KAITHEM_VERSION"] = version
        # dev-run-all-tests / prod exported localhost:5000/ : the
        # locally built images live in the dev registry. An explicit
        # value (including empty = Docker Hub names) is respected.
        if "IMAGE_PREFIX" not in env:
            env["IMAGE_PREFIX"] = "localhost:5000/"
        env.setdefault("USER", user)
        env.setdefault("SOURCE_DATE_EPOCH", "0")
        # The dev container bind-mounts the host .venv and a shared
        # uv cache on a different filesystem: uv's hardlinks fail
        # there ("Installed 1 package" + UV_LINK_MODE warning, and
        # slower retries). The repo's Dockerfiles already use copy
        # mode for the same reason; explicit values still win.
        env.setdefault("UV_LINK_MODE", "copy")
        return env

    # -- sudo -------------------------------------------------------------

    async def _get_sudo_password(self) -> str | None:
        if self._sudo_password is not None:
            return self._sudo_password
        if self.sudo_provider is None:
            return None
        password = await self.sudo_provider()
        if password:
            self._sudo_password = password
        return password

    async def _spawn(
        self, command: str, node_id: str, env: dict[str, str] | None, sudo: bool
    ) -> asyncio.subprocess.Process:
        merged = self._base_env()
        if env:
            merged.update(env)
        self._emit(
            "line", node_id, f"$ {command}" + ("  [sudo]" if sudo else "")
        )
        argv: list[str]
        password: str | None = None
        if sudo:
            # Fetch the password BEFORE spawning: no half-started
            # sudo sitting on a pipe, and the prompt/log line is
            # visible before anything can block. sudo -S then reads
            # it from stdin; the command runs under bash -c so
            # pipes/redirects in the TOML string work. The password
            # is written to the child's stdin pipe only, never
            # through argv and never logged.
            if self._sudo_password is None:
                self._emit(
                    "line",
                    node_id,
                    "[sudo] password required (prompting…)",
                )
            password = await self._get_sudo_password()
            if password is None:
                raise RunError("sudo password not supplied")
            argv = ["sudo", "-S", "-p", "", "--", "/bin/bash", "-c", command]
        else:
            argv = ["/bin/bash", "-c", command]
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(self.config.root),
            env=merged,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        if sudo:
            if proc.stdin is None or password is None:
                await self._kill_group(proc)
                raise RunError("sudo password not supplied")
            try:
                proc.stdin.write((password + "\n").encode())
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif proc.stdin is not None:
            # Never leave stdin open: `docker compose exec` (and
            # anything reading stdin) would otherwise block forever
            # waiting for input nobody will send.
            proc.stdin.close()
        return proc

    async def _drain(
        self, proc: asyncio.subprocess.Process, node_id: str
    ) -> None:
        """Stream child output into the node log, chunk by chunk.

        Deliberately NOT readline(): asyncio caps lines at 64KiB
        (LimitOverrunError kills this task mid-run and the child then
        blocks on a full pipe while the UI spins — the classic
        "100% CPU, docker child at 0%" hang). Chunked reads have no
        line-length limit; we split on newlines ourselves and flush
        any partial tail at EOF.
        """
        assert proc.stdout is not None
        buffer = ""
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            buffer += chunk.decode(errors="replace")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                self._emit("line", node_id, line.rstrip("\r"))
        if buffer:
            self._emit("line", node_id, buffer.rstrip("\r"))

    async def _wait_for_exit(
        self, proc: asyncio.subprocess.Process, timeout: float
    ) -> int | None:
        """Exit code, or None on timeout. Pipe-EOF independent."""
        deadline = time.monotonic() + timeout
        while True:
            if proc.returncode is not None:
                return proc.returncode
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.05)

    async def _run_command(
        self,
        command: str,
        node_id: str,
        env: dict[str, str] | None,
        sudo: bool,
        timeout: float,
        attempts: int = 1,
    ) -> int:
        """Run one foreground command, streaming output. Returns exit."""
        last_code = 1
        for attempt in range(attempts):
            proc = await self._spawn(command, node_id, env, sudo)
            self._child = proc
            self._note_process(node_id, proc.pid)
            try:
                drain = asyncio.create_task(self._drain(proc, node_id))
                # NOTE: proc.wait() also waits for pipe EOF in
                # CPython's transport, so a background grandchild
                # holding stdout would block it forever even after
                # the command itself exited. Poll returncode (set
                # on exit, pipe-independent) against the deadline
                # instead; the drain grace below handles the rest.
                last_code = await self._wait_for_exit(proc, timeout)
                if last_code is None:
                    self._emit(
                        "line", node_id, f"[timeout after {timeout:.0f}s]"
                    )
                    await self._kill_group(proc)
                    last_code = await self._wait_for_exit(proc, STOP_GRACE + 2)
                    if last_code is None or last_code == 0:
                        last_code = 124
                # The command has exited; drain only what is already
                # buffered. A background grandchild that inherited
                # stdout (daemonised helpers) must not hold us here
                # forever waiting for pipe EOF that never comes.
                try:
                    await asyncio.wait_for(drain, timeout=2.0)
                except TimeoutError:
                    drain.cancel()
                    self._emit(
                        "line",
                        node_id,
                        "[output continues in background; not waiting for it]",
                    )
            finally:
                if self._child is proc:
                    self._child = None
            if last_code == 0 or not sudo or self._stopped:
                return last_code
            # sudo auth failure (1 with "[sudo] incorrect password"
            # is not visible to us; bash/sudo exit 1): offer retry.
            self._emit("line", node_id, "[sudo] command failed; asking again")
            self._sudo_password = None
            if attempt + 1 < attempts:
                await self._get_sudo_password()
        return last_code

    async def _kill_group(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
        if await self._wait_for_exit(proc, STOP_GRACE) is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    async def stop(self) -> None:
        """Stop the currently running foreground command, if any."""
        self._stopped = True
        for node in self.nodes.values():
            if node.status is Status.PENDING:
                node.status = Status.STOPPED
                node.pending_reason = None
        proc = self._child
        if proc is not None:
            await self._kill_group(proc)

    # -- fixture lifecycle --------------------------------------------------

    def _fixture_env(self, name: str) -> dict[str, str]:
        fixture = self.config.fixtures[name]
        env = dict(fixture.get("env", {}))
        env.setdefault("KAITHEM_UID", str(os.getuid()))
        env.setdefault("KAITHEM_GROUP", str(os.getgid()))
        env.setdefault("IMAGE_PREFIX", "localhost:5000/")
        return env

    async def _detect_passes(self, name: str) -> bool:
        fixture = self.config.fixtures[name]
        detect = fixture.get("detect")
        if detect is None:
            return name in self._bg
        from .config import command_text as _text

        proc = await asyncio.create_subprocess_shell(
            _text(detect),
            cwd=str(self.config.root),
            env={**self._base_env(), **self._fixture_env(name)},
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            code = await asyncio.wait_for(proc.wait(), 10)
        except TimeoutError:
            await self._kill_group(proc)
            return False
        return code == 0

    def _set_detected(self, name: str, state: DetectedState) -> None:
        node = self.nodes[f"fixture:{name}"]
        if node.detected != state:
            node.detected = state
            self._emit("state", node.node_id, f"[detected: {state}]")

    def _is_background(self, name: str) -> bool:
        return "background" in self.config.fixtures[name]

    async def _probe_detect(self, name: str) -> DetectedState:
        """Run detect= once; RUNNING if it passes else STOPPED.

        Inline fixtures have no detect= by design: their state is
        UNKNOWN (they are done once run= completes; teardown= is
        only zombie cleanup). A sudo detect is run without a
        password prompt (probes must never block on a modal); it
        is treated as non-sudo text.
        """
        if not self._is_background(name):
            return DetectedState.UNKNOWN
        if await self._detect_passes(name):
            return DetectedState.RUNNING
        return DetectedState.STOPPED

    async def scan_fixtures(
        self, names: list[str] | None = None
    ) -> dict[str, DetectedState]:
        """Probe every fixture (or the given ones) with detect=.

        This is the boot/live truth source: it reflects whatever is
        actually answering, including servers started outside us.
        Does not take the run lock, so the TUI can refresh freely.
        """
        wanted = names or list(self.config.fixtures)
        results: dict[str, DetectedState] = {}
        for name in wanted:
            state = await self._probe_detect(name)
            self._set_detected(name, state)
            results[name] = state
        return results

    async def _fixture_teardown_locked(self, name: str) -> bool:
        fixture = self.config.fixtures[name]
        node = self.nodes[f"fixture:{name}"]
        started = self._begin(node)
        node_id = node.node_id
        ok = True
        teardown = fixture.get("teardown")
        if teardown is not None:
            code = await self._run_command(
                _cmd_text(teardown),
                node_id,
                self._fixture_env(name),
                command_sudo(teardown),
                float(fixture.get("timeout", DEFAULT_TIMEOUT)),
            )
            ok = code == 0
        proc = self._bg.pop(name, None)
        if proc is not None and proc.returncode is None:
            await self._kill_group(proc)
            await proc.wait()
        self._bg_fresh.discard(name)
        if self._is_background(name):
            # Verify with detect=: "failed to stop" if it answers.
            state = await self._probe_detect(name)
            if state is DetectedState.RUNNING:
                self._set_detected(name, DetectedState.FAILED_TO_STOP)
                ok = False
            else:
                self._set_detected(name, DetectedState.STOPPED)
        else:
            # Inline fixture: transient setup, nothing to verify.
            self._set_detected(name, DetectedState.UNKNOWN)
        self._finish(node, started, 0 if ok else 1)
        return ok

    async def _poll_ready(
        self,
        name: str,
        command: str,
        timeout: float,
        fail_fast: asyncio.Task | None,
    ) -> bool:
        """Poll a ready_wait probe until it passes (old wget poll).

        Runs in parallel with the fixture's own start/run work:
        returns True as soon as the probe passes, False on timeout
        or when fail_fast (the start/run task) finishes or fails.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if fail_fast is not None and fail_fast.done():
                return True  # main work finished; let caller judge
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=str(self.config.root),
                env={**self._base_env(), **self._fixture_env(name)},
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                code = await asyncio.wait_for(proc.wait(), 10)
            except TimeoutError:
                await self._kill_group(proc)
                code = 1
            if code == 0:
                return True
            await asyncio.sleep(DETECT_INTERVAL)
        return False

    async def _ensure_fixture_locked(
        self, name: str, reuse_running: bool
    ) -> None:
        """Make one fixture fresh (or reuse it if allowed+running).

        With ready_wait= set, the probe runs in parallel with the
        run/start work (old Makefile `wget --retry-connrefused`
        semantics): the fixture is ready when *both* the work has
        succeeded *and* the probe passes, whichever finishes last;
        a work failure fails fast, a probe timeout fails after
        detect_timeout.
        """
        fixture = self.config.fixtures[name]
        node = self.nodes[f"fixture:{name}"]
        node_id = node.node_id
        ready_wait_cmd = fixture.get("ready_wait")
        ready_task: asyncio.Task[bool] | None = None
        # Probe first: detect= is the truth, not our child table.
        detected = await self._probe_detect(name)
        self._set_detected(name, detected)
        if reuse_running and detected is DetectedState.RUNNING:
            self._clear_pending(node)
            self._emit("line", node_id, "[fixture already running; reusing]")
            self._bg_fresh.add(name)
            return
        if detected is DetectedState.RUNNING:
            self._emit(
                "line",
                node_id,
                "[fixture already up; tearing down for a fresh start]",
            )
            await self._fixture_teardown_locked(name)
        started = self._begin(node)
        work_task = asyncio.create_task(
            self._bring_up_fixture(name, fixture, node, started)
        )
        if ready_wait_cmd:
            detect_timeout = float(
                fixture.get("detect_timeout", DEFAULT_DETECT_TIMEOUT)
            )
            ready_task = asyncio.create_task(
                self._poll_ready(
                    name,
                    command_text(ready_wait_cmd),  # type: ignore[arg-type]
                    detect_timeout,
                    work_task,
                )
            )
            self._emit(
                "line",
                node_id,
                f"[ready_wait: polling in parallel "
                f"(timeout {detect_timeout:.0f}s)]",
            )
        try:
            await work_task
        except Exception:
            if ready_task is not None:
                ready_task.cancel()
            raise
        if ready_task is not None:
            ready = await ready_task
            if not ready:
                self._set_detected(name, DetectedState.FAILED)
                limit = float(
                    fixture.get("detect_timeout", DEFAULT_DETECT_TIMEOUT)
                )
                raise RunError(
                    f"fixture {name} ready_wait did not pass "
                    f"within {limit:.0f}s"
                )
            self._emit("line", node_id, "[ready_wait: ready]")

    async def _bring_up_fixture(
        self, name: str, fixture: FixtureDef, node: NodeState, started: float
    ) -> None:
        """Bring one fixture up: inline run= XOR background=.

        Inline fixtures run to completion and are then done.
        Background fixtures spawn a long-lived process whose output
        streams straight into the fixture node log (no redirection
        through intermediate files); we then wait for detect=.
        ready_wait= (handled by the caller) races in parallel for
        either kind.
        """
        node_id = node.node_id
        run = fixture.get("run")
        if run is not None:
            code = await self._run_command(
                _cmd_text(run),
                node_id,
                self._fixture_env(name),
                command_sudo(run),
                float(fixture.get("timeout", DEFAULT_TIMEOUT)),
                attempts=SUDO_MAX_ATTEMPTS if command_sudo(run) else 1,
            )
            self._finish(node, started, code)
            if code != 0:
                self._set_detected(name, DetectedState.FAILED)
                raise RunError(f"fixture {name} run= failed ({code})")
            # One-shot fixture: probe so the UI shows reality.
            self._set_detected(name, await self._probe_detect(name))
            self._bg_fresh.add(name)
            return
        background = fixture.get("background")
        if background is not None:
            proc = await self._spawn(
                _cmd_text(background),
                node_id,
                self._fixture_env(name),
                command_sudo(background),
            )
            self._bg[name] = proc
            self._note_process(node_id, proc.pid)
            asyncio.create_task(self._drain(proc, node_id))
            detect_timeout = float(
                fixture.get("detect_timeout", DEFAULT_DETECT_TIMEOUT)
            )
            deadline = time.monotonic() + detect_timeout
            ready = False
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    code = await proc.wait()
                    self._finish(node, started, code or 1)
                    self._set_detected(name, DetectedState.FAILED)
                    raise RunError(
                        f"fixture {name} exited early ({code}); "
                        "see fixture log above"
                    )
                if await self._detect_passes(name):
                    ready = True
                    break
                await asyncio.sleep(DETECT_INTERVAL)
            if not ready:
                await self._kill_group(proc)
                self._finish(node, started, 1)
                self._set_detected(name, DetectedState.FAILED)
                raise RunError(
                    f"fixture {name} did not become ready within "
                    f"{detect_timeout:.0f}s"
                )
            self._set_detected(name, DetectedState.RUNNING)
        else:
            self._set_detected(name, await self._probe_detect(name))
        self._finish(node, started, 0)
        self._bg_fresh.add(name)

    # -- public operations (serialized by the lock) -----------------------

    async def ensure_fixtures(
        self, names: list[str], reuse_running: bool = False
    ) -> None:
        async with self._lock:
            self._stopped = False
            for name in self.config.fixture_order(names):
                await self._ensure_fixture_locked(name, reuse_running)

    async def teardown_fixtures(self, names: list[str]) -> bool:
        async with self._lock:
            ok = True
            for name in reversed(self.config.fixture_order(names)):
                ok = await self._fixture_teardown_locked(name) and ok
            return ok

    async def teardown_all(self) -> bool:
        return await self.teardown_fixtures(list(self.config.fixtures))

    async def start_fixture(self, name: str) -> None:
        """Bring one fixture up fresh (with its dependencies).

        Afterwards every fixture is re-scanned: fixtures affect
        each other in unknown ways (stopping a container kills its
        server, starting one may revive another), so detected
        states are refreshed globally, success or failure alike.
        """
        if name not in self.config.fixtures:
            raise RunError(f"unknown fixture: {name}")
        wanted = self.config.fixture_order([name])
        try:
            async with self._lock:
                self._stopped = False
                self._mark_pending(
                    self.nodes[f"fixture:{name}"],
                    f"starting fixture {name}",
                )
                try:
                    for dep in wanted:
                        await self._ensure_fixture_locked(
                            dep, reuse_running=False
                        )
                except RunError:
                    node = self.nodes[f"fixture:{name}"]
                    if node.status is Status.PENDING:
                        node.status = Status.FAILED
                        node.pending_reason = None
                    raise
        finally:
            await self.scan_fixtures()

    async def stop_fixture(self, name: str) -> bool:
        """Tear down one fixture only; verify via detect= after.

        Re-scans every fixture afterwards (see start_fixture).
        """
        if name not in self.config.fixtures:
            raise RunError(f"unknown fixture: {name}")
        try:
            async with self._lock:
                return await self._fixture_teardown_locked(name)
        finally:
            await self.scan_fixtures()

    # -- running tests ------------------------------------------------------

    def _new_run_sessionid(self) -> str:
        self._run_counter += 1
        sessionid = f"{os.getpid()}-{self._run_counter}-{uuid.uuid4().hex[:8]}"
        self._current_sessionid = sessionid
        return sessionid

    def _group_env(self, group_name: str) -> dict[str, str]:
        group = self.config.groups[group_name]
        env = dict(group.get("env", {}))
        if self._current_sessionid:
            env.setdefault("KAITHEM_TEST_SESSIONID", self._current_sessionid)
            reportlog = group.get("reportlog_file")
            if reportlog:
                env.setdefault(
                    "KAITHEM_REPORTLOG_FILE",
                    Config.expand_file(reportlog, self._current_sessionid),
                )
        return env

    # -- report watching ---------------------------------------------------
    # A group may declare reportlog_file= (JSONL). While its tests
    # run we tail that file (in /dev/shm, mounted into containers)
    # and map per-test events onto file nodes as they happen:
    # pytest-reportlog emits one line per test; our Playwright
    # reporter emits one "file_done" line per spec file ("one
    # complete file is done"). Either way the UI learns each file's
    # fate the moment it finishes instead of at the end.

    def _report_path(self, group_name: str) -> Path | None:
        group = self.config.groups[group_name]
        raw = group.get("reportlog_file")
        if not raw:
            return None
        expanded = Config.expand_file(raw, self._current_sessionid)
        path = Path(expanded)
        if not path.is_absolute():
            path = self.config.root / path
        return path

    async def _watch_report(
        self,
        group_name: str,
        path: Path,
        done: asyncio.Event,
        seen_files: set[str],
    ) -> None:
        tallies: dict[str, ReportTally] = {}
        offset = 0
        buffer = ""
        while not done.is_set():
            try:
                size = path.stat().st_size
            except OSError:
                size = -1
            if size > offset:
                try:
                    with path.open("rb") as handle:
                        handle.seek(offset)
                        data = handle.read()
                        offset = handle.tell()
                except OSError:
                    data = b""
                if data:
                    buffer += data.decode(errors="replace")
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        self._handle_report_line(
                            group_name, line, seen_files, tallies
                        )
            await asyncio.sleep(0.2)
        # Final drain after the run ends, then reconcile every file
        # from its tally (definitive statuses; provisional pending
        # files that never produced a definitive event stay as-is).
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                buffer += handle.read().decode(errors="replace")
        except OSError:
            pass
        for line in buffer.splitlines():
            if line.strip():
                self._handle_report_line(group_name, line, seen_files, tallies)
        for rel, tally in tallies.items():
            self._reconcile_report_tally(group_name, rel, tally)

    def _handle_report_line(
        self,
        group_name: str,
        line: str,
        seen_files: set[str],
        tallies: dict[str, ReportTally] | None = None,
    ) -> None:
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(event, dict):
            return
        file_value = event.get("file") or event.get("location")
        if isinstance(file_value, list):  # pytest-reportlog location
            file_value = file_value[0] if file_value else None
        outcome = event.get("outcome") or event.get("status")
        is_file_done = (
            event.get("type") == "file_done"
            or event.get("event") == "file_done"
        )
        if not isinstance(file_value, str) or not file_value:
            # nodeid-only events (some reporters): derive the file.
            nodeid = event.get("nodeid")
            if isinstance(nodeid, str) and "::" in nodeid:
                file_value = nodeid.split("::", 1)[0]
            else:
                return
        rel = self._report_rel_path(group_name, file_value)
        if rel is None:
            return
        seen_files.add(rel)
        node = self.nodes.get(f"test:{group_name}:{rel}")
        if node is None:
            return
        if tallies is None:
            tallies = {}
        tally = tallies.setdefault(rel, ReportTally())
        nodeid = event.get("nodeid")
        test_id = nodeid if isinstance(nodeid, str) and nodeid else rel
        if is_file_done:
            tally.file_done = True
            tally.file_done_passed = event.get("passed") is not False
            self._reconcile_report_tally(group_name, rel, tally)
            return
        if outcome not in _OUTCOME_RANK:
            return
        tally.record(test_id, outcome)
        if outcome == "failed":
            message = self._crash_message(event)
            entry = f"{test_id}: {message}" if message else test_id
            if entry not in tally.failures:
                tally.failures.append(entry)
            # Say *which* test failed, in the file's own log.
            self._emit("line", node.node_id, f"[report] FAILED {entry}")
            node.failures = list(tally.failures)
            node.status = Status.FAILED
            node.pending_reason = None
            node.last_ran = time.time()
            node.exit_code = 1
            self._emit("state", node.node_id, "[report: failed]")
            return
        # Provisional: never claim "passed" mid-run — pytest sends
        # setup/call/teardown per test, and a later phase may fail.
        # Nor may a passing phase demote a file already known failed.
        node.failures = list(tally.failures)
        if tally.failures:
            node.status = Status.FAILED
            node.pending_reason = None
            node.exit_code = 1
            node.last_ran = time.time()
            self._emit("state", node.node_id, "[report: failed]")
            return
        node.status = Status.PENDING
        node.pending_reason = tally.counts()
        node.last_ran = time.time()
        self._emit("state", node.node_id, f"[report: {tally.counts()}]")

    @staticmethod
    def _crash_message(event: dict) -> str:
        longrepr = event.get("longrepr")
        if isinstance(longrepr, dict):
            crash = longrepr.get("reprcrash")
            if isinstance(crash, dict):
                message = crash.get("message")
                if isinstance(message, str) and message.strip():
                    return message.strip().splitlines()[0][:200]
            entries = longrepr.get("reprentries")
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        lines = entry.get("lines")
                        if isinstance(lines, list):
                            for text in reversed(lines):
                                if isinstance(text, str) and text.strip():
                                    return text.strip()[:200]
        if isinstance(longrepr, str) and longrepr.strip():
            return longrepr.strip().splitlines()[-1][:200]
        return ""

    def _reconcile_report_tally(
        self, group_name: str, rel: str, tally: ReportTally
    ) -> None:
        """Definitive per-file status from its aggregated tally."""
        node = self.nodes.get(f"test:{group_name}:{rel}")
        if node is None:
            return
        if tally.file_done and tally.file_done_passed is not None:
            status = Status.PASSED if tally.file_done_passed else Status.FAILED
            # A recorded failure always wins over a passing flag.
            if tally.failures:
                status = Status.FAILED
        else:
            worst = tally.worst()
            if worst == "failed":
                status = Status.FAILED
            elif worst in ("skipped", "xfailed"):
                status = (
                    Status.SKIPPED
                    if tally.outcomes
                    and all(
                        o in ("skipped", "xfailed")
                        for o in tally.outcomes.values()
                    )
                    else Status.PASSED
                )
            else:
                status = Status.PASSED
        if tally.failures:
            status = Status.FAILED
        changed = node.status is not status
        node.status = status
        node.pending_reason = None
        node.failures = list(tally.failures)
        node.last_ran = time.time()
        node.exit_code = 0 if status is Status.PASSED else 1
        if status is Status.PASSED:
            node.last_passed = node.last_ran
        self._emit(
            "state", node.node_id, f"[report: {status} {tally.counts()}]"
        )
        if changed:
            self._emit(
                "line",
                node.node_id,
                f"[report] file {status}: {tally.counts()}",
            )

    def _report_rel_path(self, group_name: str, reported: str) -> str | None:
        reported = reported.replace("\\", "/")
        candidates = [reported]
        try:
            candidates.append(
                str(Path(reported).relative_to(self.config.root)).replace(
                    "\\", "/"
                )
            )
        except ValueError:
            pass
        prefix = f"test:{group_name}:"
        for candidate in candidates:
            if f"{prefix}{candidate}" in self.nodes:
                return candidate
        # Suffix match: reporters may emit absolute or prefixed paths.
        for node_id in self.nodes:
            if node_id.startswith(prefix):
                rel = node_id[len(prefix) :]
                if candidate.endswith(rel) or rel.endswith(candidate):
                    return rel
        return candidates[0]

    async def _run_cleanup_locked(
        self, group_name: str, sessionid: str
    ) -> None:
        group = self.config.groups[group_name]
        cleanup = group.get("cleanup")
        if cleanup is None:
            return
        node_id = f"group:{group_name}"
        command = self.config.expand(cleanup, group, sessionid=sessionid)
        self._emit("line", node_id, f"[cleanup] {command}")
        await self._run_command(
            command,
            node_id,
            self._group_env(group_name),
            command_sudo(cleanup),
            float(group.get("timeout", DEFAULT_TIMEOUT)),
        )

    async def _run_tests_locked(
        self, group_name: str, files: list[str] | None
    ) -> bool:
        """Run one group (all files, or the given subset).

        One run session per invocation: fresh sessionid (env +
        %sessionid expansion), report watcher if configured, and
        cleanup= afterwards on success, failure, and stop alike.
        """
        group = self.config.groups[group_name]
        group_node = self.nodes[f"group:{group_name}"]
        timeout = float(group.get("timeout", DEFAULT_TIMEOUT))
        sessionid = self._new_run_sessionid()
        env = self._group_env(group_name)
        all_files = (
            files if files is not None else self.config.group_files(group)
        )
        report_path = self._report_path(group_name)
        watcher: asyncio.Task[None] | None = None
        watch_done = asyncio.Event()
        seen_files: set[str] = set()
        if report_path is not None:
            try:
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.unlink(missing_ok=True)
            except OSError:
                pass
            watcher = asyncio.create_task(
                self._watch_report(
                    group_name, report_path, watch_done, seen_files
                )
            )
        ok = True
        try:
            ok = await self._run_group_body(
                group_name, all_files, files, timeout, env, sessionid
            )
        finally:
            if watcher is not None:
                watch_done.set()
                try:
                    await asyncio.wait_for(watcher, timeout=5)
                except (TimeoutError, asyncio.CancelledError):
                    watcher.cancel()
            await self._run_cleanup_locked(group_name, sessionid)
            # Files the reporter never mentioned (no reportlog_file,
            # or the run died early) keep their pending/begin state;
            # clear leftovers so the tree never sticks on "pending".
            for fname in all_files:
                node = self.nodes.get(f"test:{group_name}:{fname}")
                if node is not None and node.status is Status.PENDING:
                    self._clear_pending(node)
            if group_node.status is Status.PENDING:
                self._clear_pending(group_node)
        return ok

    async def _run_group_body(
        self,
        group_name: str,
        all_files: list[str],
        files: list[str] | None,
        timeout: float,
        env: dict[str, str],
        sessionid: str,
    ) -> bool:
        group = self.config.groups[group_name]
        group_node = self.nodes[f"group:{group_name}"]
        ok = True
        run_many = group.get("run_many", group.get("run"))
        started = self._begin(group_node)
        if files is None and run_many is not None:
            for name in all_files:
                tid = f"test:{group_name}:{name}"
                existing = self.nodes.get(tid)
                if existing is not None:
                    existing.failures = []
            command = self.config.expand(run_many, group, sessionid=sessionid)
            code = await self._run_command(
                command,
                group_node.node_id,
                env,
                command_sudo(run_many),
                timeout,
                attempts=SUDO_MAX_ATTEMPTS if command_sudo(run_many) else 1,
            )
            self._finish(group_node, started, code)
            ok = code == 0
            self._attribute_run_many(group_name, code)
        else:
            run_one = group.get("run_one", group.get("run"))
            if run_one is None:
                raise RunError(f"group {group_name} has no run command")
            if not all_files and group.get("pattern") is not None:
                self._emit(
                    "line", group_node.node_id, "[no files matched pattern]"
                )
                self._finish(group_node, started, 0)
                return True
            for name in all_files:
                tid = f"test:{group_name}:{name}"
                node = self.nodes.get(tid)
                if node is None:
                    node = NodeState(tid, name)
                    self.nodes[tid] = node
                node.failures = []
                file_started = self._begin(node)
                command = self.config.expand(
                    run_one, group, [name], sessionid=sessionid
                )
                code = await self._run_command(
                    command, tid, env, command_sudo(run_one), timeout
                )
                self._finish(node, file_started, code)
                ok = ok and code == 0
                if self._stopped:
                    break
            self._finish(group_node, started, 0 if ok else 1)
        return ok

    def _attribute_run_many(self, group_name: str, code: int) -> None:
        """Fallback attribution when no reportlog_file is configured.

        With a report watcher, per-file states already arrived live
        and must not be overwritten by the aggregate exit code.
        """
        group = self.config.groups[group_name]
        if group.get("reportlog_file"):
            return
        status = Status.PASSED if code == 0 else Status.FAILED
        if self._stopped:
            status = Status.STOPPED
        prefix = f"test:{group_name}:"
        for node_id, node in self.nodes.items():
            if node_id.startswith(prefix):
                node.status = status
                node.pending_reason = None
                node.exit_code = code
                node.last_ran = time.time()

    async def run_groups(
        self,
        group_names: list[str],
        files: dict[str, list[str]] | None = None,
        reuse_fixtures: bool = False,
        fail_fast: bool = False,
    ) -> bool:
        """Run groups in order, ensuring fixtures fresh first.

        Honors each group's teardown_after between groups.  Returns
        True if everything passed.
        """
        async with self._lock:
            self._stopped = False
            for group_name in group_names:
                if group_name not in self.config.groups:
                    raise RunError(f"unknown test group: {group_name}")
            # Instant feedback: mark everything we intend to run (and
            # the fixtures it needs) as pending *now*, before any
            # slow fixture bring-up hides that anything is happening.
            needed = self.config.needed_fixtures(group_names)
            selected_files: dict[str, list[str]] = {}
            for group_name in group_names:
                subset = (files or {}).get(group_name)
                if subset is not None:
                    selected_files[group_name] = list(subset)
                else:
                    selected_files[group_name] = self.config.group_files(
                        self.config.groups[group_name]
                    )
            self._mark_run_pending(group_names, selected_files, needed)
            ok = True
            try:
                for name in self.config.fixture_order(needed):
                    await self._ensure_fixture_locked(
                        name, reuse_running=reuse_fixtures
                    )
            except RunError as error:
                reason = f"fixture failed: {error}"
                self._emit("line", "dashboard", f"[blocked] {reason}")
                self._mark_run_blocked(group_names, selected_files, reason)
                return False
            for index, group_name in enumerate(group_names):
                subset = (files or {}).get(group_name)
                try:
                    passed = await self._run_tests_locked(group_name, subset)
                except RunError as error:
                    self._emit("line", "dashboard", f"[error] {error}")
                    gnode = self.nodes.get(f"group:{group_name}")
                    if gnode is not None:
                        gnode.status = Status.FAILED
                        gnode.pending_reason = None
                    passed = False
                ok = ok and passed
                after = self.config.groups[group_name].get("teardown_after", [])
                if after:
                    for dep in reversed(self.config.fixture_order(list(after))):
                        await self._fixture_teardown_locked(dep)
                if self._stopped or (fail_fast and not passed):
                    # Remaining groups will never run: say so in place.
                    remaining = group_names[index + 1 :]
                    if remaining:
                        why = (
                            "stopped by user"
                            if self._stopped
                            else f"earlier group failed: {group_name}"
                        )
                        self._mark_groups_blocked(
                            remaining, selected_files, why
                        )
                    break
            self._clear_leftover_pending(group_names, selected_files)
            return ok

    async def run_one_file(
        self, group_name: str, name: str, reuse_fixtures: bool = True
    ) -> bool:
        return await self.run_groups(
            [group_name],
            files={group_name: [name]},
            reuse_fixtures=reuse_fixtures,
        )

    async def run_all(
        self, reuse_fixtures: bool = False, fail_fast: bool = False
    ) -> bool:
        """Run the configured run_all sequence (or every group)."""
        names = self.config.run_all or list(self.config.groups)
        return await self.run_groups(
            names, reuse_fixtures=reuse_fixtures, fail_fast=fail_fast
        )

    async def shutdown(self) -> None:
        """Kill any surviving background fixtures + action sessions."""
        self._stopped = True
        if self._child is not None:
            await self._kill_group(self._child)
        for proc in list(self._bg.values()):
            await self._kill_group(proc)
        self._bg.clear()
        for session_id in list(self.sessions):
            await self.stop_session(session_id)
        self.clear_sudo_password()

    # -- actions (simultaneous, PTY-backed) --------------------------------

    def action_by_id(self, action_id: str) -> ActionDef | None:
        for action in self.config.actions:
            if Config.action_id(action) == action_id:
                return action
        return None

    def _new_session(self, action: ActionDef) -> ActionSession:
        self._session_counter += 1
        number = self._session_counter
        action_id = Config.action_id(action)
        session_id = f"session:{number}"
        label = f"#{number} {action['name']}"
        session = ActionSession(
            session_id=session_id,
            action_id=action_id,
            label=label,
            started_at=time.monotonic(),
            started_wall=time.time(),
            interactive=bool(action.get("interactive", False)),
        )
        self.sessions[session_id] = session
        node = NodeState(session_id, label)
        node.status = Status.RUNNING
        node.last_ran = session.started_wall
        self.nodes[session_id] = node
        # Keep the definition node's last-run fresh for the inspector.
        def_node = self.nodes.get(action_id)
        if def_node is not None:
            def_node.last_ran = session.started_wall
            def_node.status = Status.RUNNING
        return session

    async def launch_action(
        self, action_id: str, *, ensure_fixtures: bool = True
    ) -> ActionSession:
        """Start one action session. Unlimited simultaneous sessions.

        Interactive actions get a real PTY (controlling terminal, so
        shells/job control work); non-interactive ones get pipes.
        Never takes the run lock: actions run beside test runs.
        """
        action = self.action_by_id(action_id)
        if action is None:
            raise RunError(f"unknown action: {action_id}")
        if ensure_fixtures and action.get("depends"):
            await self.ensure_fixtures(
                list(action["depends"]), reuse_running=True
            )
        session = self._new_session(action)
        node_id = session.session_id
        command = command_text(action["cmd"])  # type: ignore[arg-type]
        sudo = command_sudo(action["cmd"])  # type: ignore[arg-type]
        env = dict(action.get("env", {}))
        env.setdefault("KAITHEM_UID", str(os.getuid()))
        env.setdefault("KAITHEM_GROUP", str(os.getgid()))
        env.setdefault("IMAGE_PREFIX", "localhost:5000/")
        self._emit(
            "line", node_id, f"$ {command}" + ("  [sudo]" if sudo else "")
        )
        if session.interactive:
            await self._start_pty_session(session, command, env, sudo)
        else:
            proc = await self._spawn(command, node_id, env, sudo)
            session.proc = proc
            asyncio.create_task(self._watch_pipe_session(session))
        return session

    async def _start_pty_session(
        self,
        session: ActionSession,
        command: str,
        env: dict[str, str],
        sudo: bool,
    ) -> None:
        master_fd, slave_fd = pty.openpty()
        merged = self._base_env()
        merged.update(env)
        merged.setdefault("TERM", "xterm-256color")
        if sudo:
            password = await self._get_sudo_password()
            if password is None:
                os.close(master_fd)
                os.close(slave_fd)
                raise RunError("sudo password not supplied")
            argv = ["sudo", "-S", "-p", "", "--", "/bin/bash", "-c", command]
            # Password is written to the PTY master below (stdin).
            session._pending_password = password
        else:
            argv = ["/bin/bash", "-c", command]
        pid = os.fork()
        if pid == 0:  # child: new session, slave as controlling tty
            try:
                os.setsid()
                fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
                os.dup2(slave_fd, 0)
                os.dup2(slave_fd, 1)
                os.dup2(slave_fd, 2)
                os.close(master_fd)
                if slave_fd > 2:
                    os.close(slave_fd)
                os.chdir(str(self.config.root))
                os.execvpe(argv[0], argv, merged)
            except Exception:
                os._exit(127)
        os.close(slave_fd)
        os.set_blocking(master_fd, False)
        session.master_fd = master_fd
        self._pty_procs[session.session_id] = pid
        self._note_process(session.session_id, pid)
        pending = session._pending_password
        if pending:
            try:
                os.write(master_fd, (pending + "\n").encode())
            except OSError:
                pass
            session._pending_password = None
        self._session_readers[session.session_id] = asyncio.create_task(
            self._read_pty(session)
        )
        self._pty_waiters[session.session_id] = asyncio.create_task(
            self._wait_pty_pid(session.session_id, pid)
        )

    async def _wait_pty_pid(self, session_id: str, pid: int) -> int:
        loop = asyncio.get_running_loop()
        code = await loop.run_in_executor(None, self._waitpid_blocking, pid)
        session = self.sessions.get(session_id)
        if session is not None and session.ended_at is None:
            self._finish_session(session, code)
        return code

    @staticmethod
    def _waitpid_blocking(pid: int) -> int:
        _pid, status = os.waitpid(pid, 0)
        if os.WIFEXITED(status):
            return os.WEXITSTATUS(status)
        if os.WIFSIGNALED(status):
            return -os.WTERMSIG(status)
        return 1

    async def _read_pty(self, session: ActionSession) -> None:
        assert session.master_fd is not None
        loop = asyncio.get_running_loop()
        while session.master_fd is not None:
            try:
                data = await loop.run_in_executor(
                    None, self._read_fd_once, session.master_fd
                )
            except BlockingIOError:
                # Short poll: 50ms here added visible keystroke lag
                # on top of the UI's repaint interval.
                await asyncio.sleep(0.005)
                continue
            except OSError:
                break
            if not data:
                # EOF: give the waiter a moment, then finish.
                await asyncio.sleep(0.1)
                if session.ended_at is None and not session.running:
                    break
                await asyncio.sleep(0.05)
                continue
            session.raw_output.extend(data)
            if len(session.raw_output) > 1_000_000:
                del session.raw_output[: len(session.raw_output) - 1_000_000]
            # pty events carry raw bytes (the terminal needs exact
            # escape sequences); other kinds carry str lines. Bypass
            # _emit so raw bytes never land in the text logs.
            if self.listener is not None:
                self.listener("pty", session.session_id, data)

    @staticmethod
    def _read_fd_once(fd: int) -> bytes:
        return os.read(fd, 65536)

    async def _watch_pipe_session(self, session: ActionSession) -> None:
        assert session.proc is not None
        await self._drain(session.proc, session.session_id)
        code = session.proc.returncode
        if code is None:
            code = await session.proc.wait()
        self._finish_session(session, code)

    def _finish_session(self, session: ActionSession, code: int) -> None:
        if session.ended_at is not None:
            return
        session.ended_at = time.monotonic()
        session.exit_code = code
        for store in (
            self.nodes.get(session.session_id),
            self.nodes.get(session.action_id),
        ):
            if store is None:
                continue
            self._record_disk_write(store)
            store.duration = session.elapsed()
            store.exit_code = code
            store.last_ran = session.started_wall
            store.last_exit = time.time()
            if code == 0:
                store.status = Status.PASSED
                store.last_passed = store.last_exit
            elif code < 0:
                store.status = Status.STOPPED
            else:
                store.status = Status.FAILED
        self._emit(
            "line",
            session.session_id,
            f"[exited {code} after {session.elapsed():.1f}s]",
        )

    def write_session(self, session_id: str, data: str) -> bool:
        """Send input to a session (PTY master, else pipe stdin)."""
        session = self.sessions.get(session_id)
        if session is None or session.ended_at is not None:
            return False
        if session.master_fd is not None:
            try:
                os.write(session.master_fd, data.encode())
            except OSError:
                return False
            else:
                return True
        proc = session.proc
        if proc is not None and proc.stdin is not None:
            try:
                proc.stdin.write(data.encode())
            except (BrokenPipeError, ConnectionResetError):
                return False
            else:
                return True
        return False

    def resize_session(self, session_id: str, cols: int, rows: int) -> None:
        session = self.sessions.get(session_id)
        if session is None or session.master_fd is None:
            return
        try:
            packed = struct.pack("HHHH", rows, cols, 0, 0)
            fcntl.ioctl(session.master_fd, termios.TIOCSWINSZ, packed)
        except OSError:
            pass

    async def stop_session(self, session_id: str) -> bool:
        """Terminate one session's whole process group."""
        session = self.sessions.get(session_id)
        if session is None or session.ended_at is not None:
            return False
        if session.master_fd is not None:
            pid = self._pty_procs.get(session_id)
            if pid is not None:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                await asyncio.sleep(0.3)
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            waiter = self._pty_waiters.pop(session_id, None)
            code = -signal.SIGTERM
            if waiter is not None:
                try:
                    code = await asyncio.wait_for(
                        asyncio.shield(waiter), timeout=STOP_GRACE + 2
                    )
                except (TimeoutError, asyncio.CancelledError):
                    pass
            reader = self._session_readers.pop(session_id, None)
            if reader is not None:
                reader.cancel()
            if session.master_fd is not None:
                try:
                    os.close(session.master_fd)
                except OSError:
                    pass
                session.master_fd = None
            self._finish_session(session, code)
            return True
        proc = session.proc
        if proc is not None:
            await self._kill_group(proc)
            code = proc.returncode
            if code is None:
                code = await proc.wait()
            self._finish_session(session, code)
            return True
        return False

    def remove_session(self, session_id: str) -> bool:
        """Forget a finished session and its tree/log record.

        Live sessions refuse: stop them first.  Frees the retained
        raw PTY output and node log along with the bookkeeping
        entries, so the TUI tree does not resurrect the leaf.
        """
        session = self.sessions.get(session_id)
        if session is None or session.ended_at is None:
            return False
        reader = self._session_readers.pop(session_id, None)
        if reader is not None:
            reader.cancel()
        self._pty_waiters.pop(session_id, None)
        self._pty_procs.pop(session_id, None)
        self._stat_baselines.pop(session_id, None)
        self.sessions.pop(session_id, None)
        self.nodes.pop(session_id, None)
        return True

    def session_elapsed(self, session_id: str) -> float | None:
        session = self.sessions.get(session_id)
        return session.elapsed() if session is not None else None


def _cmd_text(command: str | CommandSpec) -> str:
    return command_text(command)
