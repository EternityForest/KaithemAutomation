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
import re
import shlex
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
from typing import Protocol, cast

from .config import (
    ActionDef,
    CommandSpec,
    Config,
    FixtureDef,
    command_sudo,
    command_text,
)
from .container import ContainerError, ProcessedContainer, process_container

DEFAULT_TIMEOUT = 3600.0
DEFAULT_DETECT_TIMEOUT = 120.0
DETECT_INTERVAL = 0.5
STOP_GRACE = 5.0
MAX_LOG_LINES = 10000
SUDO_MAX_ATTEMPTS = 3
SAMPLE_INTERVAL = 0.5  # live process-tree metrics cadence (seconds)


class SudoPasswordProvider(Protocol):
    """Supplies the sudo password on demand; RAM-only by contract."""

    async def __call__(self) -> str | None:
        """Return the password, or None to abort the sudo command."""
        ...


class Status(StrEnum):
    """One lifecycle vocabulary for every node in the tree.

    UNKNOWN   could be running; we cannot (or do not) detect it
    STOPPED   definitively known to be stopped, and not requested
    STARTING  coming up: waiting on detect= or ready_wait=
    STOPPING  stop requested; signal sent, process not yet gone
    PENDING   queued up, will run next
    WAITING   waiting on something else (fixtures / an earlier group)
    RUNNING   actively executing right now
    PASSED    finished successfully
    FAILED    this failed, or a dependency failed so it never ran
    SKIPPED   finished without running (all tests skipped)
    """

    UNKNOWN = "unknown"
    STOPPED = "stopped"
    STARTING = "starting"
    STOPPING = "stopping"
    PENDING = "pending"
    WAITING = "waiting"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


# States owned by an in-flight operation; a background scan must not
# clobber them.
TRANSIENT_STATUSES = frozenset(
    {Status.STARTING, Status.STOPPING, Status.PENDING, Status.WAITING}
)


@dataclass
class NodeState:
    """Observable state of one fixture or test file/group node."""

    node_id: str  # "dashboard", "fixture:<name>", "test:<group>:<file>",
    #               "group:<name>", "action:<path>", "session:<n>"
    label: str
    status: Status = Status.STOPPED
    pending_reason: str | None = None  # why queued/waiting/failed
    last_ran: float | None = None
    last_passed: float | None = None
    last_exit: float | None = None  # for action sessions: when it ended
    last_disk_write: int | None = None  # bytes written by last process tree
    last_net_total: int | None = None  # bytes sent+recv by last process tree
    last_net_external: int | None = None  # ...excluding loopback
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
    # Pipe/composite runner task and its live step processes
    # (preconditions run several at once). PTY sessions use
    # master_fd instead and leave both empty.
    task: asyncio.Task[None] | None = None
    procs: set[asyncio.subprocess.Process] = field(default_factory=set)
    # Every descendant/group pid seen under a step root while it
    # ran. Snapshotted live (leaders reparent children when they
    # die, and setsid escapes leave the group), then SIGKILLed on
    # stop/cancel so no background grandchild leaks past the stop.
    tree_pids: set[int] = field(default_factory=set)
    cancel_code: int = -signal.SIGTERM  # exit code when cancelled
    master_fd: int | None = None
    started_at: float = 0.0  # monotonic
    started_wall: float = 0.0
    ended_at: float | None = None
    exit_code: int | None = None
    interactive: bool = True
    container_name: str | None = None  # shared container (PTY sessions)
    _pending_password: str | None = None  # fed to sudo -S, then dropped
    raw_output: bytearray = field(default_factory=bytearray)
    cols: int = 100
    rows: int = 30

    def elapsed(self) -> float:
        end = self.ended_at or time.monotonic()
        return max(0.0, end - self.started_at)

    @property
    def running(self) -> bool:
        if self.task is not None:
            return not self.task.done()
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
    net_total: int = 0  # bytes sent+received over TCP (ss -tinp)
    net_external: int = 0  # ...of which not loopback (LAN/WAN)
    processes: int = 0


@dataclass
class SocketStat:
    """One TCP socket from ``ss -tinp``, attributed to a pid."""

    pid: int
    local: str  # "host:port" as ss prints it
    peer: str
    bytes_sent: int = 0
    bytes_received: int = 0
    external: bool = False  # neither endpoint is loopback


_SS_PID = re.compile(r"pid=(\d+)")
_SS_SENT = re.compile(r"bytes_sent:(\d+)")
_SS_RECV = re.compile(r"bytes_received:(\d+)")


def _addr_host(addr: str) -> str:
    """Host part of an ``ss`` address ("1.2.3.4:80", "[::1]:80")."""
    if addr.startswith("["):
        end = addr.find("]")
        return addr[1:end] if end > 0 else addr
    host, _sep, _port = addr.rpartition(":")
    return host or addr


def _is_loopback(addr: str) -> bool:
    host = _addr_host(addr)
    if host in ("::1", "localhost", "ip6-localhost"):
        return True
    return host.startswith("127.")


def parse_ss(text: str) -> list[SocketStat]:
    """Parse ``ss -tinp`` output into per-socket byte counters.

    Each connection line is followed by a tab-indented info line
    carrying ``bytes_sent:``/``bytes_received:``.  Sockets with no
    owning pid (kernel, other users without root) are skipped.
    """
    stats: list[SocketStat] = []
    current: SocketStat | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if raw[:1].isspace():
            if current is None:
                continue
            sent = _SS_SENT.search(line)
            recv = _SS_RECV.search(line)
            if sent:
                current.bytes_sent = int(sent.group(1))
            if recv:
                current.bytes_received = int(recv.group(1))
            continue
        fields = line.split()
        if len(fields) < 5:
            continue
        pid_match = _SS_PID.search(line)
        if pid_match is None:
            current = None  # header or unowned socket
            continue
        local, peer = fields[3], fields[4]
        current = SocketStat(
            pid=int(pid_match.group(1)),
            local=local,
            peer=peer,
            external=not _is_loopback(local) and not _is_loopback(peer),
        )
        stats.append(current)
    return stats


async def sample_sockets() -> list[SocketStat]:
    """Run ``ss -tinp`` once; empty list if ss is unavailable."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ss",
            "-tinp",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except (FileNotFoundError, OSError):
        return []
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return []
    return parse_ss(out.decode(errors="replace"))


@dataclass
class _Metrics:
    """Accumulated per-node process-tree totals between samples."""

    disk: int = 0
    net_total: int = 0
    net_external: int = 0
    cpu: float = 0.0
    rss: int = 0
    procs: int = 0
    disk_seen: dict[int, int] = field(default_factory=dict)
    net_seen: dict[tuple[int, str, str], tuple[int, int]] = field(
        default_factory=dict
    )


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


def _group_pids(pgid: int) -> set[int]:
    """Every pid currently in process group ``pgid`` (via /proc)."""
    members: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        close = stat.rfind(")")
        if close < 0:
            continue
        # Tail fields start at state: [0]=state, [1]=ppid, [2]=pgrp.
        tail = stat[close + 2 :].split()
        try:
            if int(tail[2]) == pgid:
                members.add(int(entry.name))
        except (IndexError, ValueError):
            continue
    return members


def _descendants_from(parents: dict[int, int], root_pid: int) -> set[int]:
    """Root pid plus all transitive children, from a /proc snapshot."""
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


def _tree_pids(root_pid: int) -> set[int] | None:
    """Root pid plus descendants via /proc/<pid>/task/<pid>/children.

    Walking children files costs one small read per tree pid
    instead of a full /proc scan (~100ms) per sampler tick.
    Returns None when the root's children file cannot be read
    (e.g. permission), signalling the caller should fall back to
    a full snapshot. A vanished pid is just a leaf.
    """
    seen: set[int] = {root_pid}
    stack = [root_pid]
    while stack:
        pid = stack.pop()
        try:
            text = (
                Path("/proc") / str(pid) / "task" / str(pid) / "children"
            ).read_text()
        except FileNotFoundError:
            continue
        except OSError:
            if pid == root_pid:
                return None
            continue
        for token in text.split():
            try:
                child = int(token)
            except ValueError:
                continue
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


def descendant_pids(root_pid: int) -> set[int]:
    """Root pid plus all transitive children."""
    walked = _tree_pids(root_pid)
    if walked is not None:
        return walked
    return _descendants_from(_read_proc_pids(), root_pid)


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
        # node_id owning _child (fixture/group/test running a
        # foreground command); distinguishes a fixture's inline
        # run=/teardown= from a test run for stop/force-stop.
        self._child_owner: str | None = None
        self._bg: dict[str, asyncio.subprocess.Process] = {}
        self._bg_watchers: dict[str, asyncio.Task[None]] = {}
        self._bg_fresh: set[str] = set()
        # Shared container instances by container name, with a
        # refcount of the nodes currently using each one.  Fixture
        # name -> container name for the fixtures that acquired one.
        self._container_instances: dict[str, ProcessedContainer] = {}
        self._container_refs: dict[str, int] = {}
        self._fixture_containers: dict[str, str] = {}
        # Node ids with a stop request in flight: their owner
        # loop settles them STOPPED (not FAILED) when the process
        # actually exits.
        self._stop_requested: set[str] = set()
        self._sudo_password: str | None = None
        self._stopped = False
        self.sessions: dict[str, ActionSession] = {}
        self._session_counter = 0
        self._session_readers: dict[str, asyncio.Task[None]] = {}
        self._pty_procs: dict[str, int] = {}  # session_id -> pid
        self._pty_waiters: dict[str, asyncio.Task[int]] = {}
        self._run_counter = 0
        self._current_sessionid = ""
        # node_id -> root pid whose whole tree we sample for stats.
        self._stat_roots: dict[str, int] = {}
        # node_id -> accumulated totals between sampler ticks.
        self._metrics: dict[str, _Metrics] = {}
        self._sampler_task: asyncio.Task[None] | None = None
        self._build_nodes()

    # -- node/state bookkeeping ----------------------------------------

    def _build_nodes(self) -> None:
        self.nodes["dashboard"] = NodeState("dashboard", "Dashboard")
        for name in self.config.fixtures:
            self.nodes[f"fixture:{name}"] = NodeState(
                f"fixture:{name}",
                f"fixture:{name}",
                status=Status.UNKNOWN,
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
        """Mark a node as actively executing; bank its prior metrics."""
        self._bank_metrics(node.node_id)
        self._metrics.pop(node.node_id, None)
        self._stat_roots.pop(node.node_id, None)
        node.status = Status.RUNNING
        node.pending_reason = None
        node.exit_code = None
        return time.monotonic()

    def _begin_fixture(self, node: NodeState, reason: str) -> float:
        """A fixture is coming up: not running yet, and not queued."""
        self._bank_metrics(node.node_id)
        self._metrics.pop(node.node_id, None)
        self._stat_roots.pop(node.node_id, None)
        # A fresh bring-up clears any stop request from a prior one.
        self._stop_requested.discard(node.node_id)
        node.status = Status.STARTING
        node.pending_reason = reason
        node.exit_code = None
        self._emit("state", node.node_id, f"[starting: {reason}]")
        return time.monotonic()

    def _note_process(self, node_id: str, pid: int | None) -> None:
        """Remember a node's process root for live/last-run stats."""
        if pid is None:
            return
        self._stat_roots[node_id] = pid
        metrics = self._metrics.get(node_id)
        if metrics is None:
            metrics = _Metrics()
            self._metrics[node_id] = metrics
        # Baseline the root only: children start near zero and are
        # counted in full the first time the sampler sees them.
        metrics.disk_seen[pid] = pid_stats(pid).write_bytes
        self._ensure_sampler()

    def _bank_metrics(self, node_id: str) -> None:
        """Fold accumulated metrics into the node's last-run totals."""
        metrics = self._metrics.pop(node_id, None)
        node = self.nodes.get(node_id)
        if metrics is None or node is None:
            return
        node.last_disk_write = metrics.disk
        node.last_net_total = metrics.net_total
        node.last_net_external = metrics.net_external

    def _accumulated(self, node_id: str) -> ProcStats | None:
        """Accumulated live totals, once the sampler has seen the tree."""
        metrics = self._metrics.get(node_id)
        if metrics is None or metrics.procs == 0:
            return None
        return ProcStats(
            cpu_seconds=metrics.cpu,
            rss_bytes=metrics.rss,
            write_bytes=metrics.disk,
            net_total=metrics.net_total,
            net_external=metrics.net_external,
            processes=metrics.procs,
        )

    def _ensure_sampler(self) -> None:
        if self._sampler_task is None or self._sampler_task.done():
            self._sampler_task = asyncio.create_task(self._sample_loop())

    async def _sample_loop(self) -> None:
        """Accumulate disk/net totals for every tracked process tree."""
        tick = 0
        while True:
            await asyncio.sleep(SAMPLE_INTERVAL)
            tick += 1
            roots = dict(self._stat_roots)
            if not roots:
                continue
            try:
                # /proc metrics first: ``ss`` can take seconds (or
                # hit its timeout), and CPU/RAM/disk must not wait
                # on it — only the net counters do. Process trees
                # come from children-file walks, not a full /proc
                # scan per tick.
                proc_pids: dict[str, set[int]] = {}
                parents: dict[int, int] | None = None
                for node_id, root_pid in roots.items():
                    pids = _tree_pids(root_pid)
                    if pids is None:
                        if parents is None:
                            parents = _read_proc_pids()
                        pids = _descendants_from(parents, root_pid)
                    proc_pids[node_id] = self._sample_proc_pids(node_id, pids)
                # ``ss -tinp`` is a subprocess worth ~200ms; net
                # counters are cumulative deltas, so sampling every
                # 4th tick (~2s) loses nothing but responsiveness.
                if tick % 4 != 0:
                    continue
                sockets = await sample_sockets()
                for node_id, pids in proc_pids.items():
                    if pids:
                        self._sample_net(node_id, pids, sockets)
            except Exception:
                # A bad tick must never stop live metrics.
                continue

    def _sample_node(
        self,
        node_id: str,
        root_pid: int,
        parents: dict[int, int],
        sockets: list[SocketStat],
    ) -> None:
        """Add one tick's deltas for a node's process tree."""
        pids = self._sample_proc(node_id, root_pid, parents)
        if pids:
            self._sample_net(node_id, pids, sockets)

    def _sample_proc(
        self,
        node_id: str,
        root_pid: int,
        parents: dict[int, int],
    ) -> set[int]:
        """Update CPU/RAM/disk totals for a node's tree.

        Returns the tree's pids (empty if the node is untracked or
        its root is gone), for the caller's net pass.
        """
        if self._metrics.get(node_id) is None:
            return set()
        pids = _descendants_from(parents, root_pid)
        return self._sample_proc_pids(node_id, pids)

    def _sample_proc_pids(self, node_id: str, pids: set[int]) -> set[int]:
        """_sample_proc core for an already-resolved pid set."""
        metrics = self._metrics.get(node_id)
        if metrics is None:
            return set()
        if not pids:
            return set()
        disk_live: dict[int, int] = {}
        cpu = 0.0
        rss = 0
        for pid in pids:
            one = pid_stats(pid)
            disk_live[pid] = one.write_bytes
            cpu += one.cpu_seconds
            rss += one.rss_bytes
        for pid, current in disk_live.items():
            # A pid we have never seen starts near zero: count it all.
            metrics.disk += max(0, current - metrics.disk_seen.get(pid, 0))
        metrics.disk_seen = disk_live
        metrics.cpu = cpu
        metrics.rss = rss
        metrics.procs = len(pids)
        return pids

    def _sample_net(
        self,
        node_id: str,
        pids: set[int],
        sockets: list[SocketStat],
    ) -> None:
        """Fold one ``ss`` snapshot into a node's net totals."""
        metrics = self._metrics.get(node_id)
        if metrics is None:
            return
        net_live: dict[tuple[int, str, str], tuple[int, int]] = {}
        for sock in sockets:
            if sock.pid not in pids:
                continue
            key = (sock.pid, sock.local, sock.peer)
            net_live[key] = (sock.bytes_sent, sock.bytes_received)
            sent, recv = sock.bytes_sent, sock.bytes_received
            previous = metrics.net_seen.get(key)
            if previous is not None:
                sent -= previous[0]
                recv -= previous[1]
            delta = max(0, sent) + max(0, recv)
            metrics.net_total += delta
            if sock.external:
                metrics.net_external += delta
        metrics.net_seen = net_live

    def node_stats(self, node_id: str) -> ProcStats | None:
        """Live stats for whatever processes are bound to a node."""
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
                    combined.net_total += one.net_total
                    combined.net_external += one.net_external
                    combined.processes += one.processes
            return combined
        accumulated = self._accumulated(node_id)
        if accumulated is not None:
            return accumulated
        if node_id.startswith("fixture:"):
            name = node_id.split(":", 1)[1]
            proc = self._bg.get(name)
            if proc is not None:
                return stats_for_root(proc.pid)
            # No owned background proc: an inline run=/teardown=
            # may still be the foreground child (fallback below).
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
        # Direct /proc fallback for the foreground child, used
        # when the sampler has not ticked for this node yet (or
        # the process is tracked under a sibling node). The
        # child is attributed to its owner only, plus — for a
        # whole-group run — to the group's test files that the
        # report watcher has marked RUNNING. Previously any
        # child was attributed to the group (even a fixture's),
        # and test files in run_many runs got no stats at all.
        child = self._child
        owner = self._child_owner
        if child is None or child.returncode is not None or owner is None:
            return None
        if owner == node_id:
            return stats_for_root(child.pid)
        if node_id.startswith("group:"):
            group = node_id.split(":", 1)[1]
            if owner.startswith(f"test:{group}:"):
                return self._accumulated(owner) or stats_for_root(child.pid)
        if node_id.startswith("test:"):
            parts = node_id.split(":", 2)
            node = self.nodes.get(node_id)
            if (
                len(parts) == 3
                and owner == f"group:{parts[1]}"
                and node is not None
                and node.status is Status.RUNNING
            ):
                return self._accumulated(owner) or stats_for_root(child.pid)
        return None

    def _mark_pending(self, node: NodeState, reason: str) -> None:
        node.status = Status.PENDING
        node.pending_reason = reason
        self._emit("state", node.node_id, f"[pending: {reason}]")

    def _mark_waiting(self, node: NodeState, reason: str) -> None:
        node.status = Status.WAITING
        node.pending_reason = reason
        self._emit("state", node.node_id, f"[waiting: {reason}]")

    def _mark_failed(self, node: NodeState, reason: str) -> None:
        node.status = Status.FAILED
        node.pending_reason = reason
        self._emit("state", node.node_id, f"[failed: {reason}]")

    def _mark_stopping(self, node: NodeState, reason: str) -> None:
        """Stop signal sent; the owning loop settles us on exit."""
        node.status = Status.STOPPING
        node.pending_reason = reason
        self._emit("state", node.node_id, f"[stopping: {reason}]")

    def direct_pid(self, node_id: str) -> int | None:
        """Pid of the direct subprocess owned for this node.

        Fixtures: the background= process, or the foreground
        child when this fixture's inline run=/teardown= is the
        command executing. Sessions: any live step process (or
        the PTY pid). Groups/tests: the foreground child while
        owned. Returns None when we own no live process for the
        node (e.g. a detect-only fixture started externally, or
        the gap between fixture steps) -- then there is nothing
        to signal by pid, and no force-stop is offered. For
        composite sessions this is one representative pid; the
        stop paths signal every live step (see _signal_node).
        """
        if node_id.startswith("session:"):
            session = self.sessions.get(node_id)
            if session is None or session.ended_at is not None:
                return None
            if session.master_fd is not None:
                return self._pty_procs.get(node_id)
            for proc in session.procs:
                if proc.returncode is None:
                    return proc.pid
            if session.proc is not None and session.proc.returncode is None:
                return session.proc.pid
            return None
        if node_id.startswith("fixture:"):
            name = node_id.split(":", 1)[1]
            proc = self._bg.get(name)
            if proc is not None and proc.returncode is None:
                return proc.pid
        if (
            self._child is not None
            and self._child_owner == node_id
            and self._child.returncode is None
        ):
            return self._child.pid
        return None

    def has_direct_proc(self, node_id: str) -> bool:
        """True if a live direct subprocess exists for this node.

        Composite sessions count their runner task too: between
        steps no process may be live for an instant, but the
        session is still stoppable (and force-stoppable).
        """
        if node_id.startswith("session:"):
            session = self.sessions.get(node_id)
            if session is None or session.ended_at is not None:
                return False
            if session.task is not None and not session.task.done():
                return True
        pid = self.direct_pid(node_id)
        if pid is None:
            return False
        if node_id.startswith("session:"):
            session = self.sessions.get(node_id)
            if session is not None and session.master_fd is not None:
                # PTY pid: no Process object to poll; probe it.
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return False
                except PermissionError:
                    return True
        return True

    @staticmethod
    def _signal_group(pid: int, sig: signal.Signals) -> bool:
        """Signal the process group rooted at pid. False if gone.

        Spawns run in a new session (``start_new_session``/PTY
        ``setsid``), so pgid == pid by construction. Signalling
        group ``pid`` directly still reaches group survivors
        after the leader died, where ``getpgid(dead_pid)`` raises
        and would orphan them. Fall back to ``getpgid`` for pids
        that are not group leaders.
        """
        try:
            os.killpg(pid, sig)
            return True
        except PermissionError:
            return False
        except ProcessLookupError:
            pass
        try:
            os.killpg(os.getpgid(pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            return False
        return True

    def _signal_tree(
        self,
        root_pid: int,
        sig: signal.Signals,
        known: set[int] | None = None,
    ) -> tuple[bool, set[int]]:
        """Signal root's group plus every known descendant pid.

        Group signalling alone misses job-control pgrps and
        ``setsid`` escapes; descendant signalling alone misses
        grandchildren reparented when the leader died. Snapshot
        both (children walk + /proc group scan), signal the
        group, then each pid. Returns (sent, full pid set) so
        callers can remember escapes for the final sweep.
        """
        tree = set(known) if known else set()
        tree |= descendant_pids(root_pid)
        tree |= _group_pids(root_pid)
        sent = self._signal_group(root_pid, sig)
        for pid in tree:
            if pid == root_pid:
                continue
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError, OSError):
                continue
            sent = True
        return sent, tree

    def _clear_queued(self, node: NodeState) -> None:
        """Drop a queue marker that no longer applies."""
        if node.status in (Status.PENDING, Status.WAITING):
            node.status = Status.STOPPED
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
            self._mark_waiting(node, "waiting for fixtures")

    def _promote_group(
        self,
        group_name: str,
        selected_files: dict[str, list[str]],
    ) -> None:
        """This group is next: its queued nodes become pending."""
        for node in self._intended_nodes([group_name], selected_files):
            if node.status is Status.WAITING:
                self._mark_pending(node, "queued to run")

    def _mark_run_failed(
        self,
        group_names: list[str],
        selected_files: dict[str, list[str]],
        reason: str,
    ) -> None:
        for node in self._intended_nodes(group_names, selected_files):
            if node.status in (Status.PENDING, Status.WAITING):
                self._mark_failed(node, reason)

    def _mark_groups_stopped(
        self,
        group_names: list[str],
        selected_files: dict[str, list[str]],
    ) -> None:
        for node in self._intended_nodes(group_names, selected_files):
            self._clear_queued(node)

    def _mark_groups_failed(
        self,
        group_names: list[str],
        selected_files: dict[str, list[str]],
        reason: str,
    ) -> None:
        self._mark_run_failed(group_names, selected_files, reason)

    def _clear_leftover_queued(
        self,
        group_names: list[str],
        selected_files: dict[str, list[str]],
    ) -> None:
        for node in self._intended_nodes(group_names, selected_files):
            self._clear_queued(node)

    def _finish(
        self,
        node: NodeState,
        started: float,
        exit_code: int,
        status: Status | None = None,
    ) -> None:
        self._bank_metrics(node.node_id)
        self._stat_roots.pop(node.node_id, None)
        node.duration = time.monotonic() - started
        node.last_ran = time.time()
        node.exit_code = exit_code
        node.pending_reason = None
        if status is None:
            if self._stopped:
                status = Status.STOPPED
            elif exit_code == 0:
                status = Status.PASSED
            else:
                status = Status.FAILED
        node.status = status
        if status in (Status.PASSED, Status.RUNNING):
            node.last_passed = node.last_ran

    def _finish_fixture(
        self,
        node: NodeState,
        started: float,
        exit_code: int,
        status: Status,
        stamp: bool = True,
    ) -> None:
        """Settle a fixture into a resting state (it has no pass/fail).

        ``stamp=False`` keeps the previous last-ran time: a teardown
        is not the fixture running.
        """
        self._bank_metrics(node.node_id)
        self._stat_roots.pop(node.node_id, None)
        node.duration = time.monotonic() - started
        node.exit_code = exit_code
        node.pending_reason = None
        node.status = status
        if stamp:
            node.last_ran = time.time()
            if status is Status.RUNNING:
                node.last_passed = node.last_ran
        self._emit("state", node.node_id, f"[{status}]")

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def has_sudo_password(self) -> bool:
        return self._sudo_password is not None

    def clear_sudo_password(self) -> None:
        self._sudo_password = None

    # -- environment ------------------------------------------------------
    # These env vars are exported before every compose command;
    # the compose file *requires* KAITHEM_VERSION/UID/GROUP/USER and
    # resolves images as ${IMAGE_PREFIX:-}cooperskeep/... . Without
    # them, compose cannot even interpolate ("docker
    # can't find the image"). Mirror that here: explicit values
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

    # -- containers (raw podman, shared instances) ------------------------
    # A node (fixture/group/action) with container= runs every one
    # of its commands in one shared container instance: a keepalive
    # (sleep infinity) created once from the processed spec, with
    # commands `podman exec`'d in.  Shutdown is always generated
    # (stop, or remove when ephemeral); there is no teardown=.

    def _processed_for(self, spec: dict, node_name: str) -> ProcessedContainer:
        """Processing without acquiring (probes, name derivation)."""
        try:
            return process_container(
                spec,
                project_name=self.config.project_name,
                node_name=node_name,
                host_env=dict(os.environ),
                base_dir=str(self.config.root),
                passthrough_env=True,
            )
        except ContainerError as error:
            raise RunError(str(error)) from error

    @staticmethod
    def _container_exec_text(
        processed: ProcessedContainer,
        command: str,
        env: dict[str, str] | None,
        interactive: bool = False,
    ) -> str:
        """Shell text running *command* inside the shared container."""
        argv = ["podman", "exec", "-i"]
        if interactive:
            argv.append("-t")
        for key, value in (env or {}).items():
            argv += ["-e", f"{key}={value}"]
        argv += [processed.name, "/bin/bash", "-c", command]
        return "exec " + shlex.join(argv)

    async def _podman(
        self, *args: str, timeout: float = 120.0
    ) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                "podman",
                *args,
                cwd=str(self.config.root),
                env=dict(os.environ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as error:
            raise RunError(
                "podman not found on PATH (container= needs podman)"
            ) from error
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise RunError(f"podman {' '.join(args[:2])} timed out") from None
        return (
            proc.returncode or 0,
            out.decode(errors="replace"),
            err.decode(errors="replace"),
        )

    async def _container_status(self, name: str) -> str:
        try:
            code, out, _err = await self._podman(
                "container",
                "inspect",
                "--format",
                "{{.State.Status}}",
                name,
                timeout=30,
            )
        except RunError:
            return "missing"
        if code != 0:
            return "missing"
        return out.strip() or "missing"

    async def _create_container(
        self, processed: ProcessedContainer, node_id: str | None
    ) -> None:
        argv = [
            "run",
            "-d",
            "--replace",
            *processed.cli_flags(),
            "--entrypoint",
            "sleep",
            processed.image,
            "infinity",
        ]
        code, _out, err = await self._podman(*argv)
        if code != 0:
            raise RunError(
                f"failed to create container {processed.name}: "
                f"{err.strip()[-500:]}"
            )
        if node_id is not None:
            self._emit(
                "line",
                node_id,
                f"[container {processed.name} ({processed.image}) started]",
            )

    async def _ensure_container(
        self,
        spec: dict,
        node_name: str,
        node_id: str | None = None,
    ) -> ProcessedContainer:
        """Acquire the shared instance for *spec* (refcounted)."""
        processed = self._processed_for(spec, node_name)
        existing = self._container_instances.get(processed.name)
        if existing is not None:
            if existing.spec_key() != processed.spec_key():
                raise RunError(
                    f"container name {processed.name} is already in "
                    "use with a different spec"
                )
            self._container_refs[processed.name] = (
                self._container_refs.get(processed.name, 0) + 1
            )
            status = await self._container_status(processed.name)
            if status == "missing":
                await self._create_container(processed, node_id)
            elif status != "running":
                code, _out, err = await self._podman(
                    "start", processed.name, timeout=60
                )
                if code != 0:
                    raise RunError(
                        f"failed to start container "
                        f"{processed.name}: {err.strip()[-500:]}"
                    )
            return existing
        await self._create_container(processed, node_id)
        self._container_instances[processed.name] = processed
        self._container_refs[processed.name] = 1
        return processed

    async def _release_container(self, name: str) -> None:
        """Drop one reference; generated stop at refcount zero."""
        refs = self._container_refs.get(name, 0) - 1
        if refs > 0:
            self._container_refs[name] = refs
            return
        self._container_refs.pop(name, None)
        processed = self._container_instances.pop(name, None)
        if processed is None:
            return
        if processed.ephemeral:
            await self._podman("rm", "-f", name, timeout=60)
        else:
            await self._podman("stop", name, timeout=60)

    async def _force_remove_container(self, name: str) -> None:
        self._container_refs.pop(name, None)
        self._container_instances.pop(name, None)
        try:
            await self._podman("rm", "-f", name, timeout=60)
        except RunError:
            pass

    async def _stop_all_containers(self) -> None:
        for name in list(self._container_instances):
            processed = self._container_instances[name]
            try:
                if processed.ephemeral:
                    await self._podman("rm", "-f", name, timeout=60)
                else:
                    await self._podman("stop", name, timeout=60)
            except RunError:
                pass
        self._container_instances.clear()
        self._container_refs.clear()

    async def _spawn(
        self,
        command: str,
        node_id: str,
        env: dict[str, str] | None,
        sudo: bool,
        announce: bool = True,
        container: ProcessedContainer | None = None,
    ) -> asyncio.subprocess.Process:
        merged = self._base_env()
        if env:
            merged.update(env)
        if announce:
            self._emit(
                "line",
                node_id,
                f"$ {command}" + ("  [sudo]" if sudo else ""),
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
            if announce and self._sudo_password is None:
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
            effective = command
            if container is not None:
                effective = self._container_exec_text(container, command, env)
            argv = ["/bin/bash", "-c", effective]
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
        self,
        proc: asyncio.subprocess.Process,
        node_id: str,
        sink: Callable[[str], None] | None = None,
    ) -> None:
        """Stream child output line by line (chunked reads).

        Lines go to the node log via ``_emit``, or to ``sink``
        when capturing (precondition output is withheld unless
        that precondition fails).

        Deliberately NOT readline(): asyncio caps lines at 64KiB
        (LimitOverrunError kills this task mid-run and the child then
        blocks on a full pipe while the UI spins — the classic
        "100% CPU, docker child at 0%" hang). Chunked reads have no
        line-length limit; we split on newlines ourselves and flush
        any partial tail at EOF.
        """

        def send(line: str) -> None:
            if sink is not None:
                sink(line)
            else:
                self._emit("line", node_id, line)

        assert proc.stdout is not None
        buffer = ""
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            buffer += chunk.decode(errors="replace")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                send(line.rstrip("\r"))
        if buffer:
            send(buffer.rstrip("\r"))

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
        track: bool = True,
        container: ProcessedContainer | None = None,
    ) -> int:
        """Run one foreground command, streaming output. Returns exit."""
        last_code = 1
        for attempt in range(attempts):
            proc = await self._spawn(
                command, node_id, env, sudo, container=container
            )
            self._child = proc
            self._child_owner = node_id
            if track:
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
                    self._child_owner = None
            if (
                last_code == 0
                or not sudo
                or self._stopped
                or node_id in self._stop_requested
            ):
                return last_code
            # sudo auth failure (1 with "[sudo] incorrect password"
            # is not visible to us; bash/sudo exit 1): offer retry.
            self._emit("line", node_id, "[sudo] command failed; asking again")
            self._sudo_password = None
            if attempt + 1 < attempts:
                await self._get_sudo_password()
        return last_code

    async def _kill_group(
        self,
        proc: asyncio.subprocess.Process,
        immediate: bool = False,
    ) -> None:
        """TERM/SIGKILL the proc's whole tree+group, leader or not.

        A leader that already exited (or dies on TERM) can leave
        group/descendant stragglers behind; they are swept with
        SIGKILL instead of being orphaned untracked.
        """
        first = signal.SIGKILL if immediate else signal.SIGTERM
        self._signal_tree(proc.pid, first)
        if proc.returncode is None:
            if await self._wait_for_exit(proc, STOP_GRACE) is not None:
                self._signal_tree(proc.pid, signal.SIGKILL)
                return
            self._signal_tree(proc.pid, signal.SIGKILL)
            return
        if not immediate:
            await asyncio.sleep(0.2)
        self._signal_tree(proc.pid, signal.SIGKILL)

    async def stop(self) -> None:
        """Stop the currently running foreground command, if any."""
        self._stopped = True
        for node in self.nodes.values():
            if node.status in (Status.PENDING, Status.WAITING):
                node.status = Status.STOPPED
                node.pending_reason = None
        proc = self._child
        if proc is not None:
            owner = self._child_owner
            if owner is not None and owner in self.nodes:
                self._stop_requested.add(owner)
                self._mark_stopping(
                    self.nodes[owner], "stop requested (SIGTERM sent)"
                )
            await self._kill_group(proc)

    # -- lock-free stop / force-stop by direct pid ----------------------
    # A fixture bring-up holds _lock for its whole duration, so
    # stop_fixture()/teardown (which take _lock) can never rescue
    # a hung STARTING fixture. These paths never take _lock: they
    # mark the node STOPPING, signal the direct process group,
    # and let the owning loop -- which observes the exit -- settle
    # the node STOPPED. Only nodes with a direct subprocess can
    # be signalled this way; detect-only fixtures have nothing to
    # kill by pid and must go through their teardown= instead.

    async def request_stop_fixture(self, name: str) -> bool:
        """SIGTERM a fixture's direct process without the lock."""
        if name not in self.config.fixtures:
            raise RunError(f"unknown fixture: {name}")
        return await self._signal_node(
            f"fixture:{name}", signal.SIGTERM, force=False
        )

    async def force_stop_fixture(self, name: str) -> bool:
        """SIGKILL a fixture's direct process without the lock."""
        if name not in self.config.fixtures:
            raise RunError(f"unknown fixture: {name}")
        return await self._signal_node(
            f"fixture:{name}", signal.SIGKILL, force=True
        )

    async def force_stop_node(self, node_id: str) -> bool:
        """SIGKILL the direct process owned by any node."""
        return await self._signal_node(node_id, signal.SIGKILL, force=True)

    async def _signal_node(
        self, node_id: str, sig: signal.Signals, force: bool
    ) -> bool:
        node = self.nodes.get(node_id)
        if node is None:
            return False
        if node_id.startswith("session:"):
            return self._signal_session(node, node_id, sig, force)
        pid = self.direct_pid(node_id)
        if pid is None:
            return False
        self._stop_requested.add(node_id)
        if not node_id.startswith("session:"):
            # Stopping a fixture/test run aborts the wider run
            # (groups settle STOPPED, not FAILED); sessions stop
            # independently and never set the global flag.
            self._stopped = True
        verb = "force stop requested" if force else "stop requested"
        self._mark_stopping(node, f"{verb} ({sig.name} sent)")
        self._emit("line", node_id, f"[{verb}: {sig.name} to pid {pid}]")
        if force and node_id.startswith("fixture:"):
            container_name = self._fixture_containers.get(
                node_id.split(":", 1)[1]
            )
            if container_name:
                asyncio.ensure_future(
                    self._force_remove_container(container_name)
                )
        sent, _tree = self._signal_tree(pid, sig)
        return sent

    def _signal_session(
        self,
        node: NodeState,
        node_id: str,
        sig: signal.Signals,
        force: bool,
    ) -> bool:
        """Signal every live step of a session (composite-aware).

        Force-stop additionally cancels the runner task so no
        further steps start; the runner settles the session
        with ``session.cancel_code``. PTY sessions have no
        runner task: killing the PTY pid ends them via their
        waiter as before.
        """
        session = self.sessions.get(node_id)
        if session is None or session.ended_at is not None:
            return False
        pids: list[int] = []
        if session.master_fd is not None:
            pty_pid = self._pty_procs.get(node_id)
            if pty_pid is not None:
                pids.append(pty_pid)
        for proc in list(session.procs):
            if proc.returncode is None:
                pids.append(proc.pid)
        if (
            session.proc is not None
            and session.proc.returncode is None
            and session.proc.pid not in pids
        ):
            pids.append(session.proc.pid)
        task_alive = session.task is not None and not session.task.done()
        if not pids and not task_alive:
            return False
        self._stop_requested.add(node_id)
        if force:
            session.cancel_code = -int(sig)
        verb = "force stop requested" if force else "stop requested"
        self._mark_stopping(node, f"{verb} ({sig.name} sent)")
        sent = False
        for pid in pids:
            ok, tree = self._signal_tree(pid, sig, session.tree_pids)
            session.tree_pids |= tree
            sent = ok or sent
        self._emit(
            "line",
            node_id,
            f"[{verb}: {sig.name} to {len(pids)} process group(s)]",
        )
        if force and task_alive and session.task is not None:
            session.task.cancel()
        return sent or task_alive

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
        if fixture.get("container"):
            # No detect= with a container: readiness is the shared
            # container running (plus ready_wait=, owned elsewhere).
            bg = self._bg.get(name)
            if bg is not None and bg.returncode is None:
                return True
            try:
                processed = self._processed_for(
                    cast("dict", fixture["container"]), name
                )
            except RunError:
                return False
            return await self._container_status(processed.name) == "running"
        detect = fixture.get("detect")
        if detect is None:
            return name in self._bg

        proc = await asyncio.create_subprocess_shell(
            command_text(detect),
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

    def _is_background(self, name: str) -> bool:
        return "background" in self.config.fixtures[name]

    async def _probe_detect(self, name: str) -> Status:
        """Run detect= once; RUNNING if it passes else STOPPED.

        Any fixture kind may carry detect= (inline run= fixtures
        included; the probe then says whether what run= left
        behind — or an externally started instance — is up).
        A sudo detect is run without a password prompt (probes
        must never block on a modal); it is treated as non-sudo
        text.

        Without detect= there is nothing to probe until we have
        brought the fixture up ourselves: an inline fixture we
        started and have not torn down (``_bg_fresh``) is
        considered started (RUNNING) — from the moment its
        bring-up completes and any ready_wait= gate is awaited.
        Before that it is UNKNOWN, never STOPPED: we cannot
        know it is down, only that we did not start it.
        """
        fixture = self.config.fixtures[name]
        if fixture.get("container"):
            if await self._detect_passes(name):
                return Status.RUNNING
            # We may have started the container ourselves and
            # stopped it (known stopped); a never-seen missing
            # container might exist outside our knowledge.
            if name in self._fixture_containers or name in self._bg_fresh:
                return Status.STOPPED
            try:
                processed = self._processed_for(
                    cast("dict", fixture["container"]), name
                )
            except RunError:
                return Status.UNKNOWN
            status = await self._container_status(processed.name)
            return Status.STOPPED if status != "missing" else Status.UNKNOWN
        if "detect" in fixture or self._is_background(name):
            if await self._detect_passes(name):
                return Status.RUNNING
            return Status.STOPPED
        if name in self._bg_fresh:
            return Status.RUNNING
        return Status.UNKNOWN

    async def scan_fixtures(
        self, names: list[str] | None = None
    ) -> dict[str, Status]:
        """Probe every fixture (or the given ones) with detect=.

        This is the boot/live truth source: it reflects whatever is
        actually answering, including servers started outside us.
        Does not take the run lock, so the TUI can refresh freely.
        A node owned by an in-flight operation (starting, queued)
        is left alone: the probe would only contradict it.
        """
        wanted = names or list(self.config.fixtures)
        results: dict[str, Status] = {}
        for name in wanted:
            node = self.nodes[f"fixture:{name}"]
            # A dead owned process is gone even if nobody settled
            # it yet; drop the stale handle so direct_pid()/stats
            # stop reporting a corpse.
            stale = self._bg.get(name)
            if stale is not None and stale.returncode is not None:
                self._bg.pop(name, None)
                self._bg_fresh.discard(name)
            if node.status in TRANSIENT_STATUSES:
                # Owned by an in-flight operation: leave it alone
                # while that operation holds the lock or a live
                # direct process exists. With neither (the owner
                # died without settling -- e.g. a spawn failure),
                # the node is stranded: settle it from detect=
                # instead of leaving it STARTING/STOPPING forever.
                if self.busy or self.direct_pid(node.node_id) is not None:
                    results[name] = node.status
                    continue
                probed = await self._probe_detect(name)
                self._stop_requested.discard(node.node_id)
                self._finish_fixture(
                    node,
                    time.monotonic() - (node.duration or 0.0),
                    node.exit_code or 0,
                    probed,
                    stamp=False,
                )
                results[name] = node.status
                continue
            probed = await self._probe_detect(name)
            if node.status is not probed:
                node.status = probed
                node.pending_reason = None
                self._emit("state", node.node_id, f"[{probed}]")
            results[name] = node.status
        return results

    async def _fixture_teardown_locked(self, name: str) -> bool:
        fixture = self.config.fixtures[name]
        node = self.nodes[f"fixture:{name}"]
        started = self._begin(node)
        node_id = node.node_id
        ok = True
        teardown = fixture.get("teardown")
        is_container = bool(fixture.get("container"))
        # Teardown is a stop in progress, not a run: STOPPING (with
        # the teardown= command or bg process as the direct proc
        # a force-stop can target) until we settle below.
        if teardown is not None or name in self._bg or is_container:
            self._mark_stopping(node, "teardown running")
        if teardown is not None:
            self._emit("line", node_id, "[stopping]")
            try:
                code = await self._run_command(
                    _cmd_text(teardown),
                    node_id,
                    self._fixture_env(name),
                    command_sudo(teardown),
                    float(fixture.get("timeout", DEFAULT_TIMEOUT)),
                    track=False,
                )
            except Exception:
                # e.g. sudo refused: settle instead of stranding
                # the fixture STOPPING forever (mirrors the
                # bring-up settle in _ensure_fixture_locked).
                proc = self._bg.pop(name, None)
                if proc is not None and proc.returncode is None:
                    await self._kill_group(proc)
                    await proc.wait()
                self._bg_fresh.discard(name)
                self._stop_requested.discard(node_id)
                self._finish_fixture(
                    node, started, 1, Status.FAILED, stamp=False
                )
                raise
            ok = code == 0
        proc = self._bg.pop(name, None)
        if proc is not None and proc.returncode is None:
            await self._kill_group(proc)
            await proc.wait()
        self._bg_fresh.discard(name)
        if is_container:
            container_name = self._fixture_containers.pop(name, None)
            if container_name is not None:
                await self._release_container(container_name)
                self._emit(
                    "line",
                    node_id,
                    f"[container {container_name} stopped (generated)]",
                )
        if self._is_background(name) or "detect" in fixture or is_container:
            # Verify with detect=: still answering means it did not stop.
            if await self._probe_detect(name) is Status.RUNNING:
                self._emit("line", node_id, "[still answering after teardown]")
                ok = False
                self._finish_fixture(
                    node, started, 0 if ok else 1, Status.FAILED, stamp=False
                )
            else:
                self._finish_fixture(
                    node, started, 0 if ok else 1, Status.STOPPED, stamp=False
                )
        else:
            # Inline fixture without detect=: nothing to verify
            # against; teardown is only zombie cleanup.
            self._finish_fixture(
                node, started, 0 if ok else 1, Status.UNKNOWN, stamp=False
            )
        self._stop_requested.discard(node_id)
        return ok

    async def _poll_ready(
        self,
        name: str,
        command: str,
        timeout: float,
        fail_fast: asyncio.Task | None,
        container: ProcessedContainer | None = None,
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
            shell_text = command
            if container is not None:
                shell_text = self._container_exec_text(
                    container, command, self._fixture_env(name)
                )
            proc = await asyncio.create_subprocess_shell(
                shell_text,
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
        run/start work (``wget --retry-connrefused`` semantics):
        the fixture is ready when *both* the work has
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
        if reuse_running and detected is Status.RUNNING:
            # Keep sampling: it is already up and we may own its tree.
            node.status = Status.RUNNING
            node.pending_reason = None
            self._emit("state", node_id, f"[{Status.RUNNING}]")
            self._emit("line", node_id, "[fixture already running; reusing]")
            self._bg_fresh.add(name)
            return
        if detected is Status.RUNNING:
            self._emit(
                "line",
                node_id,
                "[fixture already up; tearing down for a fresh start]",
            )
            await self._fixture_teardown_locked(name)
        started = self._begin_fixture(node, "bringing up")
        work_task = asyncio.create_task(
            self._bring_up_fixture(name, fixture, node, started)
        )
        if ready_wait_cmd:
            detect_timeout = float(
                fixture.get("detect_timeout", DEFAULT_DETECT_TIMEOUT)
            )
            ready_container: ProcessedContainer | None = None
            if fixture.get("container"):
                try:
                    ready_container = self._processed_for(
                        cast("dict", fixture["container"]), name
                    )
                except RunError:
                    ready_container = None
            ready_task = asyncio.create_task(
                self._poll_ready(
                    name,
                    command_text(ready_wait_cmd),  # type: ignore[arg-type]
                    detect_timeout,
                    work_task,
                    container=ready_container,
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
            # Settle a stranded node: a bring-up that raised
            # without finishing (spawn failure, sudo refusal)
            # must not leave the fixture STARTING forever --
            # scans skip transient nodes that look owned.
            if node.status in TRANSIENT_STATUSES:
                stopped = node_id in self._stop_requested or self._stopped
                self._finish_fixture(
                    node,
                    started,
                    1,
                    Status.STOPPED if stopped else Status.FAILED,
                )
                self._stop_requested.discard(node_id)
            raise
        if ready_task is not None:
            ready = await ready_task
            if not ready:
                self._finish_fixture(node, started, 1, Status.FAILED)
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

        Inline fixtures run to completion and are then considered
        started (RUNNING, or as detect= probes if they carry one).
        Background fixtures spawn a long-lived process whose output
        streams straight into the fixture node log (no redirection
        through intermediate files); we then wait for detect=.
        ready_wait= (handled by the caller) races in parallel for
        either kind.
        """
        node_id = node.node_id
        processed: ProcessedContainer | None = None
        if fixture.get("container"):
            processed = await self._ensure_container(
                cast("dict", fixture["container"]), name, node_id
            )
            self._fixture_containers[name] = processed.name
        run = fixture.get("run")
        if run is not None:
            code = await self._run_command(
                _cmd_text(run),
                node_id,
                self._fixture_env(name),
                command_sudo(run),
                float(fixture.get("timeout", DEFAULT_TIMEOUT)),
                attempts=SUDO_MAX_ATTEMPTS if command_sudo(run) else 1,
                container=processed,
            )
            if code != 0:
                # A requested stop is not a failure: settle
                # STOPPED and abort the wider run as stopped.
                if node_id in self._stop_requested or self._stopped:
                    self._finish_fixture(node, started, code, Status.STOPPED)
                    self._stop_requested.discard(node_id)
                    raise RunError(f"fixture {name} stopped")
                self._finish_fixture(node, started, code, Status.FAILED)
                raise RunError(f"fixture {name} run= failed ({code})")
            # One-shot fixture: it has run to completion (the
            # caller's ready_wait= gate is awaited from here on).
            # With detect=, the probe says whether what run= left
            # behind is answering. Without one, the fixture is
            # considered started now; a ready_wait= timeout in
            # the caller still settles it FAILED.
            if "detect" in fixture:
                settled = await self._probe_detect(name)
            else:
                settled = Status.RUNNING
            self._finish_fixture(node, started, code, settled)
            self._bg_fresh.add(name)
            return
        background = fixture.get("background")
        if background is not None:
            proc = await self._spawn(
                _cmd_text(background),
                node_id,
                self._fixture_env(name),
                command_sudo(background),
                container=processed,
            )
            self._bg[name] = proc
            self._note_process(node_id, proc.pid)
            asyncio.create_task(self._drain(proc, node_id))
            # Watch for death after we become ready (see
            # _watch_bg_proc); while STARTING this loop settles.
            self._bg_watchers[name] = asyncio.create_task(
                self._watch_bg_proc(name, proc)
            )
            detect_timeout = float(
                fixture.get("detect_timeout", DEFAULT_DETECT_TIMEOUT)
            )
            deadline = time.monotonic() + detect_timeout
            ready = False
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    code = await proc.wait()
                    if self._bg.get(name) is proc:
                        self._bg.pop(name, None)
                    if node_id in self._stop_requested or self._stopped:
                        self._finish_fixture(
                            node, started, code, Status.STOPPED
                        )
                        self._stop_requested.discard(node_id)
                        raise RunError(f"fixture {name} stopped")
                    self._finish_fixture(
                        node, started, code or 1, Status.FAILED
                    )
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
                if self._bg.get(name) is proc:
                    self._bg.pop(name, None)
                self._finish_fixture(node, started, 1, Status.FAILED)
                raise RunError(
                    f"fixture {name} did not become ready within "
                    f"{detect_timeout:.0f}s"
                )
            # Up and answering: keep its tree tracked for live metrics.
            node.status = Status.RUNNING
            node.pending_reason = None
            node.exit_code = 0
            node.duration = time.monotonic() - started
            node.last_ran = time.time()
            node.last_passed = node.last_ran
            self._emit("state", node_id, f"[{Status.RUNNING}]")
        else:
            self._finish_fixture(
                node, started, 0, await self._probe_detect(name)
            )
        self._bg_fresh.add(name)

    async def _watch_bg_proc(
        self, name: str, proc: asyncio.subprocess.Process
    ) -> None:
        """Settle a ready background fixture whose process dies.

        The bring-up loop owns the node while STARTING (it polls
        ``returncode`` and settles FAILED/STOPPED itself), and
        teardown owns it while STOPPING. But once ready, nothing
        else watches the process: an external kill (or a crash
        moments after detect= passed) would leave the node
        RUNNING forever. This watcher closes that gap for
        processes we spawned; detect-only fixtures are covered
        by periodic scans instead.
        """
        node_id = f"fixture:{name}"
        try:
            code = await proc.wait()
            if self._bg.get(name) is not proc:
                return  # torn down or replaced; that path settles
            node = self.nodes[node_id]
            if node.status is Status.STOPPING and not self.busy:
                # Stop/force-stop requested while idle (no owner
                # loop holds the lock): settle here. While busy,
                # the bring-up/teardown loop owns the settle.
                self._bg.pop(name, None)
                self._bg_fresh.discard(name)
                self._emit("line", node_id, "[stop requested; exited]")
                self._finish_fixture(
                    node,
                    time.monotonic() - (node.duration or 0.0),
                    code,
                    Status.STOPPED,
                    stamp=False,
                )
                self._stop_requested.discard(node_id)
                return
            if node.status is not Status.RUNNING:
                return  # STARTING/STOPPING: the owner loop settles
            self._bg.pop(name, None)
            self._bg_fresh.discard(name)
            stopped = node_id in self._stop_requested or self._stopped
            reason = (
                "stop requested; process exited"
                if stopped
                else f"process exited ({code})"
            )
            self._emit("line", node_id, f"[{reason}]")
            self._finish_fixture(
                node,
                time.monotonic() - (node.duration or 0.0),
                code,
                Status.STOPPED if stopped else Status.FAILED,
                stamp=False,
            )
            self._stop_requested.discard(node_id)
        finally:
            if self._bg_watchers.get(name) is asyncio.current_task():
                self._bg_watchers.pop(name, None)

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
                    if node.status in (Status.PENDING, Status.STARTING):
                        self._mark_failed(node, "start failed")
                    # A user-requested stop is not a start failure:
                    # the node already settled STOPPED/UNKNOWN and
                    # the TUI must not surface it as a worker error.
                    if not self._stopped:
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
        node.status = Status.RUNNING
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
        self,
        group_name: str,
        sessionid: str,
        container: ProcessedContainer | None = None,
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
            container=container,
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
        processed: ProcessedContainer | None = None
        if group.get("container"):
            processed = await self._ensure_container(
                cast("dict", group["container"]),
                group_name,
                group_node.node_id,
            )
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
                group_name,
                all_files,
                files,
                timeout,
                env,
                sessionid,
                container=processed,
            )
        finally:
            if watcher is not None:
                watch_done.set()
                try:
                    await asyncio.wait_for(watcher, timeout=5)
                except (TimeoutError, asyncio.CancelledError):
                    watcher.cancel()
            try:
                await self._run_cleanup_locked(
                    group_name, sessionid, container=processed
                )
            except Exception as error:  # noqa: BLE001 - settle below regardless
                self._emit(
                    "line",
                    f"group:{group_name}",
                    f"[cleanup failed] {error}",
                )
            if processed is not None:
                await self._release_container(processed.name)
            # Files the reporter never mentioned (no reportlog_file,
            # or the run died early) keep their queued/begin state;
            # clear leftovers so the tree never sticks on "pending".
            for fname in all_files:
                node = self.nodes.get(f"test:{group_name}:{fname}")
                if node is None:
                    continue
                if node.status in (Status.PENDING, Status.WAITING):
                    self._clear_queued(node)
                elif node.status is Status.RUNNING:
                    # Never reported: inherit the group's verdict.
                    node.status = group_node.status
                    node.pending_reason = None
            self._clear_queued(group_node)
        return ok

    async def _run_group_body(
        self,
        group_name: str,
        all_files: list[str],
        files: list[str] | None,
        timeout: float,
        env: dict[str, str],
        sessionid: str,
        container: ProcessedContainer | None = None,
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
            try:
                code = await self._run_command(
                    command,
                    group_node.node_id,
                    env,
                    command_sudo(run_many),
                    timeout,
                    attempts=SUDO_MAX_ATTEMPTS if command_sudo(run_many) else 1,
                    container=container,
                )
            except Exception:
                # e.g. sudo refused: settle instead of stranding
                # the group RUNNING (its buttons would never return).
                self._finish(group_node, started, 1)
                raise
            self._finish(group_node, started, code)
            ok = code == 0
            self._attribute_run_many(group_name, code)
        else:
            run_one = group.get("run_one", group.get("run"))
            if run_one is None:
                self._finish(group_node, started, 1)
                raise RunError(f"group {group_name} has no run command")
            if not all_files and group.get("pattern") is not None:
                self._emit(
                    "line", group_node.node_id, "[no files matched pattern]"
                )
                self._finish(group_node, started, 0)
                return True
            try:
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
                    try:
                        code = await self._run_command(
                            command,
                            tid,
                            env,
                            command_sudo(run_one),
                            timeout,
                            container=container,
                        )
                    except Exception:
                        # Settle the file (and below, the group)
                        # instead of stranding them RUNNING.
                        self._finish(node, file_started, 1)
                        raise
                    self._finish(node, file_started, code)
                    ok = ok and code == 0
                    if self._stopped:
                        break
            except Exception:
                if group_node.status is Status.RUNNING:
                    self._finish(group_node, started, 1)
                raise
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

        Honors each group's teardown_after between groups, but
        only after a passed group with more groups to follow;
        otherwise the fixtures are left up for debugging.  Returns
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
                if self._stopped:
                    # The user stopped a fixture mid bring-up:
                    # the run is stopped, not fixture-failed.
                    self._emit("line", "dashboard", f"[stopped] {error}")
                    self._mark_groups_stopped(group_names, selected_files)
                    return False
                reason = f"fixture failed: {error}"
                self._emit("line", "dashboard", f"[failed] {reason}")
                self._mark_run_failed(group_names, selected_files, reason)
                return False
            for index, group_name in enumerate(group_names):
                self._promote_group(group_name, selected_files)
                subset = (files or {}).get(group_name)
                try:
                    passed = await self._run_tests_locked(group_name, subset)
                except RunError as error:
                    self._emit("line", "dashboard", f"[error] {error}")
                    gnode = self.nodes.get(f"group:{group_name}")
                    if gnode is not None:
                        self._mark_failed(gnode, str(error))
                    passed = False
                ok = ok and passed
                after = self.config.groups[group_name].get("teardown_after", [])
                if after:
                    deps = list(
                        reversed(self.config.fixture_order(list(after)))
                    )
                    # teardown_after releases fixtures *between*
                    # phases of a run-all sequence: only after a
                    # passed group with more groups to follow.  On
                    # failure (or at the end of the run) leave them
                    # up for debugging, as after any other run.
                    if passed and index + 1 < len(group_names):
                        for dep in deps:
                            await self._fixture_teardown_locked(dep)
                    else:
                        reason = (
                            "group failed or was stopped"
                            if not passed
                            else "end of run"
                        )
                        for dep in deps:
                            self._emit(
                                "line",
                                f"fixture:{dep}",
                                f"[left up for debugging; "
                                f"teardown_after skipped ({reason})]",
                            )
                if self._stopped or (fail_fast and not passed):
                    # Remaining groups will never run: say so in place.
                    remaining = group_names[index + 1 :]
                    if remaining:
                        if self._stopped:
                            self._mark_groups_stopped(remaining, selected_files)
                        else:
                            self._mark_groups_failed(
                                remaining,
                                selected_files,
                                f"earlier group failed: {group_name}",
                            )
                    break
            self._clear_leftover_queued(group_names, selected_files)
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
        await self._stop_all_containers()
        self.clear_sudo_password()
        if self._sampler_task is not None:
            self._sampler_task.cancel()
            self._sampler_task = None
        self._metrics.clear()
        self._stat_roots.clear()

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

    @staticmethod
    def _action_env(action: ActionDef) -> dict[str, str]:
        env = dict(action.get("env", {}))
        env.setdefault("KAITHEM_UID", str(os.getuid()))
        env.setdefault("KAITHEM_GROUP", str(os.getgid()))
        env.setdefault("IMAGE_PREFIX", "localhost:5000/")
        return env

    def _action_depends_closure(self, root: ActionDef) -> list[str]:
        """Fixture depends of an action and its whole ref subtree."""
        names: list[str] = []
        seen: set[int] = set()
        stack = [root]
        while stack:
            action = stack.pop()
            if id(action) in seen:
                continue
            seen.add(id(action))
            for dep in action.get("depends", []):
                if dep not in names:
                    names.append(dep)
            for key in ("includes", "preconditions"):
                for ref in action.get(key, []):
                    try:
                        stack.append(self.config.resolve_action_ref(ref))
                    except Exception:  # noqa: BLE001 - validated at load
                        continue
        return names

    def _resolved_refs(
        self, action: ActionDef, key: str, dedupe: bool
    ) -> list[ActionDef]:
        resolved: list[ActionDef] = []
        seen: set[int] = set()
        for ref in action.get(key, []):  # type: ignore[arg-type]
            target = self.config.resolve_action_ref(ref)
            if dedupe and id(target) in seen:
                continue
            seen.add(id(target))
            resolved.append(target)
        return resolved

    async def _run_pipe_session(
        self, session: ActionSession, action: ActionDef
    ) -> None:
        """Runner task for pipe/composite sessions; settles the session."""
        try:
            code = await self._run_action_composite(session, action, None)
        except asyncio.CancelledError:
            code = session.cancel_code
        except Exception as error:  # noqa: BLE001 - settle, don't leak
            self._emit("line", session.session_id, f"[error] {error}")
            code = 1
        finally:
            # Steps clean up their own procs; sweep any stragglers
            # (e.g. a sibling cancelled mid-gather, a grandchild
            # that outlived its leader's group) by tree pid and
            # by stored group id, which survives the leader.
            roots = {proc.pid for proc in session.procs}
            if session.proc is not None:
                roots.add(session.proc.pid)
            for root_pid in roots:
                _sent, found = self._signal_tree(
                    root_pid, signal.SIGKILL, session.tree_pids
                )
                session.tree_pids |= found
            for pid in list(session.tree_pids):
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            session.procs.clear()
        if session.session_id in self._stop_requested:
            code = session.cancel_code
        self._finish_session(session, code)
        session.task = None

    async def _run_action_composite(
        self,
        session: ActionSession,
        action: ActionDef,
        sink_lines: list[str] | None,
    ) -> int:
        """Run one action: preconditions, includes, then own cmd.

        ``sink_lines=None`` streams to the session log live (the
        main action and its includes); a list captures every line
        (the action is running as a precondition, whose output is
        only merged in if it fails). Returns the first failing
        exit code, or the cmd's exit code.
        """

        def send(line: str) -> None:
            if sink_lines is not None:
                sink_lines.append(line)
            else:
                self._emit("line", session.session_id, line)

        # A stop requested between steps (or during a step that
        # exits 0 on TERM, e.g. a tool trapping SIGTERM) must not
        # fall through to the next precondition/include/cmd.
        if session.session_id in self._stop_requested:
            return session.cancel_code

        preconditions = self._resolved_refs(
            action, "preconditions", dedupe=True
        )
        if preconditions:
            for target in preconditions:
                label = Config.action_suffix(target)
                send(f"[precondition {label}] started")

            async def run_one(
                target: ActionDef,
            ) -> tuple[ActionDef, int, list[str]]:
                captured: list[str] = []
                code = await self._run_action_composite(
                    session, target, captured
                )
                label = Config.action_suffix(target)
                send(f"[precondition {label}] completed (exit {code})")
                return target, code, captured

            results = await asyncio.gather(
                *(run_one(target) for target in preconditions)
            )
            if session.session_id in self._stop_requested:
                return session.cancel_code
            failed = [r for r in results if r[1] != 0]
            if failed:
                for target, code, captured in failed:
                    label = Config.action_suffix(target)
                    send(f"[precondition {label}] output (exit {code}):")
                    for line in captured:
                        send(line)
                return failed[0][1]
        for target in self._resolved_refs(action, "includes", dedupe=False):
            code = await self._run_action_composite(session, target, sink_lines)
            if code != 0:
                return code
        return await self._run_session_step(session, action, sink_lines)

    async def _run_session_step(
        self,
        session: ActionSession,
        action: ActionDef,
        capture_lines: list[str] | None,
    ) -> int:
        """Run one action's own cmd as a tracked pipe step.

        Live steps stream into the session log; captured steps
        (preconditions) collect lines and stay silent unless the
        caller merges them in after a failure.
        """
        if session.session_id in self._stop_requested:
            return session.cancel_code
        command = action.get("cmd")
        if command is None:
            return 0
        text = command_text(command)
        sudo = command_sudo(command)
        processed: ProcessedContainer | None = None
        if action.get("container"):
            try:
                processed = await self._ensure_container(
                    cast("dict", action["container"]),
                    Config.action_suffix(action),
                    session.session_id,
                )
            except (RunError, OSError) as error:
                line = f"[error] {error}"
                if capture_lines is not None:
                    capture_lines.append(line)
                else:
                    self._emit("line", session.session_id, line)
                return 1
        proc: asyncio.subprocess.Process | None = None
        drain: asyncio.Task[None] | None = None
        try:
            proc = await self._spawn(
                text,
                session.session_id,
                self._action_env(action),
                sudo,
                announce=capture_lines is None,
                container=processed,
            )
        except (RunError, OSError) as error:
            line = f"[error] {error}"
            if capture_lines is not None:
                capture_lines.append(line)
            else:
                self._emit("line", session.session_id, line)
            return 1
        session.procs.add(proc)
        session.proc = proc
        self._note_process(session.session_id, proc.pid)
        sink = capture_lines.append if capture_lines is not None else None
        code: int | None = None
        try:
            drain = asyncio.create_task(
                self._drain(proc, session.session_id, sink)
            )
            # Poll returncode instead of waiting for pipe EOF: a
            # background grandchild holding stdout would otherwise
            # mask this process's death indefinitely.
            stop_signalled = False
            while proc.returncode is None:
                # Snapshot the live tree while the leader can still
                # vouch for its children (after it dies they are
                # reparented and only the group scan can find the
                # same-group ones; setsid escapes need this record).
                walked = _tree_pids(proc.pid)
                if walked is not None:
                    session.tree_pids |= walked
                if (
                    not stop_signalled
                    and session.session_id in self._stop_requested
                ):
                    # Stop landed after stop_session snapshot the
                    # (then empty) proc set, e.g. between steps.
                    stop_signalled = True
                    _sent, found = self._signal_tree(
                        proc.pid, signal.SIGTERM, session.tree_pids
                    )
                    session.tree_pids |= found
                await asyncio.sleep(0.05)
            code = proc.returncode
            try:
                await asyncio.wait_for(drain, timeout=2.0)
            except TimeoutError:
                drain.cancel()
        except asyncio.CancelledError:
            _sent, found = self._signal_tree(
                proc.pid, signal.SIGKILL, session.tree_pids
            )
            session.tree_pids |= found
            raise
        finally:
            if drain is not None and not drain.done():
                drain.cancel()
            session.procs.discard(proc)
            # Sweep stragglers the leader left behind: on stop/
            # cancel the whole snapshotted tree gets SIGKILL
            # (grandchildren that ignored TERM or escaped the
            # group); on normal exit only same-group stragglers
            # are killed, so a deliberate setsid daemon survives.
            if session.session_id in self._stop_requested:
                _sent, found = self._signal_tree(
                    proc.pid, signal.SIGKILL, session.tree_pids
                )
                session.tree_pids |= found
            else:
                self._signal_group(proc.pid, signal.SIGKILL)
            if processed is not None:
                try:
                    await self._release_container(processed.name)
                except Exception:  # noqa: BLE001 - shutdown sweeps any leak
                    pass
        assert code is not None
        if session.session_id in self._stop_requested:
            return session.cancel_code
        return code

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
        if ensure_fixtures:
            names = self._action_depends_closure(action)
            if names:
                await self.ensure_fixtures(names, reuse_running=True)
        session = self._new_session(action)
        node_id = session.session_id
        if session.interactive:
            # Validation forbids includes/preconditions here, so a
            # plain cmd in a real PTY is all that reaches this path.
            command_obj = action["cmd"]
            command = command_text(command_obj)
            sudo = command_sudo(command_obj)
            env = self._action_env(action)
            self._emit(
                "line", node_id, f"$ {command}" + ("  [sudo]" if sudo else "")
            )
            pty_container: ProcessedContainer | None = None
            if action.get("container"):
                pty_container = await self._ensure_container(
                    cast("dict", action["container"]),
                    Config.action_suffix(action),
                    node_id,
                )
                session.container_name = pty_container.name
            try:
                await self._start_pty_session(
                    session, command, env, sudo, container=pty_container
                )
            except Exception:
                if pty_container is not None:
                    session.container_name = None
                    await self._release_container(pty_container.name)
                raise
        else:
            session.task = asyncio.create_task(
                self._run_pipe_session(session, action)
            )
        return session

    async def _start_pty_session(
        self,
        session: ActionSession,
        command: str,
        env: dict[str, str],
        sudo: bool,
        container: ProcessedContainer | None = None,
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
            effective = command
            if container is not None:
                effective = self._container_exec_text(
                    container, command, env, interactive=True
                )
            argv = ["/bin/bash", "-c", effective]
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

    def _finish_session(self, session: ActionSession, code: int) -> None:
        if session.ended_at is not None:
            return
        if session.container_name is not None:
            container_name = session.container_name
            session.container_name = None
            try:
                asyncio.get_running_loop().create_task(
                    self._release_container(container_name)
                )
            except RuntimeError:
                pass
        self._stop_requested.discard(session.session_id)
        session.ended_at = time.monotonic()
        session.exit_code = code
        metrics = self._metrics.pop(session.session_id, None)
        self._stat_roots.pop(session.session_id, None)
        for store in (
            self.nodes.get(session.session_id),
            self.nodes.get(session.action_id),
        ):
            if store is None:
                continue
            if metrics is not None:
                store.last_disk_write = metrics.disk
                store.last_net_total = metrics.net_total
                store.last_net_external = metrics.net_external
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
        node = self.nodes.get(session_id)
        if node is not None:
            self._stop_requested.add(session_id)
            self._mark_stopping(node, "stop requested (SIGTERM sent)")
        if session.master_fd is not None:
            pid = self._pty_procs.get(session_id)
            if pid is not None:
                # Tree, not just group: job-control shells put
                # each job in its own pgrp under the leader.
                _sent, found = self._signal_tree(
                    pid, signal.SIGTERM, session.tree_pids
                )
                session.tree_pids |= found
                await asyncio.sleep(0.3)
                _sent, found = self._signal_tree(
                    pid, signal.SIGKILL, session.tree_pids
                )
                session.tree_pids |= found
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
            for tree_pid in list(session.tree_pids):
                try:
                    os.kill(tree_pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if session.master_fd is not None:
                try:
                    os.close(session.master_fd)
                except OSError:
                    pass
                session.master_fd = None
            self._finish_session(session, code)
            return True
        if session.task is not None:
            # Composite/pipe runner: TERM every live step tree,
            # let the runner settle (it checks the stop flag
            # between steps); escalate to KILL + task cancellation
            # if a step ignores TERM.
            for proc in list(session.procs):
                _sent, found = self._signal_tree(
                    proc.pid, signal.SIGTERM, session.tree_pids
                )
                session.tree_pids |= found
            task = session.task
            try:
                await asyncio.wait_for(
                    asyncio.shield(task), timeout=STOP_GRACE + 2
                )
            except (TimeoutError, asyncio.CancelledError):
                for proc in list(session.procs):
                    _sent, found = self._signal_tree(
                        proc.pid, signal.SIGKILL, session.tree_pids
                    )
                    session.tree_pids |= found
                for tree_pid in list(session.tree_pids):
                    try:
                        os.kill(tree_pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
                except (TimeoutError, asyncio.CancelledError):
                    pass
            if session.ended_at is None:
                self._finish_session(session, session.cancel_code)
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
        self._metrics.pop(session_id, None)
        self._stat_roots.pop(session_id, None)
        self.sessions.pop(session_id, None)
        self.nodes.pop(session_id, None)
        return True

    def session_elapsed(self, session_id: str) -> float | None:
        session = self.sessions.get(session_id)
        return session.elapsed() if session is not None else None


def _cmd_text(command: str | CommandSpec) -> str:
    return command_text(command)
