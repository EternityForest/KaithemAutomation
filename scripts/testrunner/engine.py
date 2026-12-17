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
import os
import signal
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from .config import CommandSpec, Config, command_sudo, command_text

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
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    STOPPED = "stopped"
    SKIPPED = "skipped"


@dataclass
class NodeState:
    """Observable state of one fixture or test file/group node."""

    node_id: str  # "dashboard", "fixture:<name>", "test:<group>:<file>",
    #               "group:<name>"
    label: str
    status: Status = Status.IDLE
    last_ran: float | None = None
    last_passed: float | None = None
    duration: float | None = None
    exit_code: int | None = None
    log: deque[str] = field(default_factory=lambda: deque(maxlen=MAX_LOG_LINES))


Listener = Callable[[str, str, str], None]  # (kind, node_id, line)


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

    def _emit(self, kind: str, node_id: str, line: str) -> None:
        node = self.nodes.get(node_id)
        if node is not None:
            node.log.append(line)
        self.nodes["dashboard"].log.append(f"[{node_id}] {line}")
        if self.listener is not None:
            self.listener(kind, node_id, line)

    def _begin(self, node: NodeState) -> float:
        node.status = Status.RUNNING
        node.exit_code = None
        return time.monotonic()

    def _finish(self, node: NodeState, started: float, exit_code: int) -> None:
        node.duration = time.monotonic() - started
        node.last_ran = time.time()
        node.exit_code = exit_code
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
        merged = dict(os.environ)
        if env:
            merged.update(env)
        self._emit(
            "line", node_id, f"$ {command}" + ("  [sudo]" if sudo else "")
        )
        argv: list[str]
        if sudo:
            # sudo -S reads the password from stdin; the command runs
            # under bash -c so pipes/redirects in the TOML string work.
            # The password is written to the child's stdin pipe only,
            # never through argv and never logged.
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
            password = await self._get_sudo_password()
            if password is None or proc.stdin is None:
                await self._kill_group(proc)
                raise RunError("sudo password not supplied")
            try:
                proc.stdin.write((password + "\n").encode())
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
        return proc

    async def _drain(
        self, proc: asyncio.subprocess.Process, node_id: str
    ) -> None:
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            self._emit(
                "line", node_id, raw.decode(errors="replace").rstrip("\n")
            )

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
            try:
                drain = asyncio.create_task(self._drain(proc, node_id))
                try:
                    last_code = await asyncio.wait_for(proc.wait(), timeout)
                except TimeoutError:
                    self._emit(
                        "line", node_id, f"[timeout after {timeout:.0f}s]"
                    )
                    await self._kill_group(proc)
                    last_code = await proc.wait()
                    if last_code == 0:
                        last_code = 124
                await drain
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
        try:
            await asyncio.wait_for(proc.wait(), STOP_GRACE)
        except TimeoutError:
            pass
        else:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    async def stop(self) -> None:
        """Stop the currently running foreground command, if any."""
        self._stopped = True
        proc = self._child
        if proc is not None:
            await self._kill_group(proc)

    # -- fixture lifecycle --------------------------------------------------

    def _fixture_env(self, name: str) -> dict[str, str]:
        fixture = self.config.fixtures[name]
        env = dict(fixture.get("env", {}))
        env.setdefault("KAITHEM_UID", str(os.getuid()))
        env.setdefault("KAITHEM_GROUP", str(os.getgid()))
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
            env={**os.environ, **self._fixture_env(name)},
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
        self._finish(node, started, 0 if ok else 1)
        return ok

    async def _ensure_fixture_locked(
        self, name: str, reuse_running: bool
    ) -> None:
        """Make one fixture fresh (or reuse it if allowed+running)."""
        fixture = self.config.fixtures[name]
        node = self.nodes[f"fixture:{name}"]
        node_id = node.node_id
        if reuse_running and await self._detect_passes(name):
            self._emit("line", node_id, "[fixture already running; reusing]")
            self._bg_fresh.add(name)
            return
        if await self._detect_passes(name):
            self._emit(
                "line",
                node_id,
                "[fixture already up; tearing down for a fresh start]",
            )
            await self._fixture_teardown_locked(name)
        started = self._begin(node)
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
                raise RunError(f"fixture {name} run= failed ({code})")
            if "start" not in fixture:
                self._bg_fresh.add(name)
                return
            started = self._begin(node)
        start = fixture.get("start")
        if start is not None:
            proc = await self._spawn(
                _cmd_text(start),
                node_id,
                self._fixture_env(name),
                command_sudo(start),
            )
            self._bg[name] = proc
            asyncio.create_task(self._drain(proc, node_id))
            detect_timeout = float(
                fixture.get("detect_timeout", DEFAULT_DETECT_TIMEOUT)
            )
            deadline = time.monotonic() + detect_timeout
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    code = await proc.wait()
                    self._finish(node, started, code or 1)
                    raise RunError(
                        f"fixture {name} exited early ({code}); see fixture log"
                    )
                if await self._detect_passes(name):
                    break
                await asyncio.sleep(DETECT_INTERVAL)
            else:
                await self._kill_group(proc)
                self._finish(node, started, 1)
                raise RunError(
                    f"fixture {name} did not become ready within "
                    f"{detect_timeout:.0f}s"
                )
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

    # -- running tests ------------------------------------------------------

    def _group_env(self, group_name: str) -> dict[str, str]:
        group = self.config.groups[group_name]
        return dict(group.get("env", {}))

    async def _run_tests_locked(
        self, group_name: str, files: list[str] | None
    ) -> bool:
        """Run one group (all files, or the given subset)."""
        group = self.config.groups[group_name]
        group_node = self.nodes[f"group:{group_name}"]
        timeout = float(group.get("timeout", DEFAULT_TIMEOUT))
        env = self._group_env(group_name)
        all_files = (
            files if files is not None else self.config.group_files(group)
        )
        ok = True
        run_many = group.get("run_many", group.get("run"))
        started = self._begin(group_node)
        if files is None and run_many is not None:
            command = self.config.expand(run_many, group)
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
            self._attribute_run_many(group_name, group, ok, code)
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
                file_started = self._begin(node)
                command = self.config.expand(run_one, group, [name])
                code = await self._run_command(
                    command, tid, env, command_sudo(run_one), timeout
                )
                self._finish(node, file_started, code)
                ok = ok and code == 0
                if self._stopped:
                    break
            self._finish(group_node, started, 0 if ok else 1)
        return ok

    def _attribute_run_many(
        self, group_name: str, group: object, ok: bool, code: int
    ) -> None:
        status = Status.PASSED if ok else Status.FAILED
        if self._stopped:
            status = Status.STOPPED
        prefix = f"test:{group_name}:"
        for node_id, node in self.nodes.items():
            if node_id.startswith(prefix):
                node.status = status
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
            ok = True
            try:
                needed = self.config.needed_fixtures(group_names)
                for name in self.config.fixture_order(needed):
                    await self._ensure_fixture_locked(
                        name, reuse_running=reuse_fixtures
                    )
            except RunError as error:
                self._emit("line", "dashboard", f"[error] {error}")
                return False
            for group_name in group_names:
                subset = (files or {}).get(group_name)
                try:
                    passed = await self._run_tests_locked(group_name, subset)
                except RunError as error:
                    self._emit("line", "dashboard", f"[error] {error}")
                    passed = False
                ok = ok and passed
                after = self.config.groups[group_name].get("teardown_after", [])
                if after:
                    for dep in reversed(self.config.fixture_order(list(after))):
                        await self._fixture_teardown_locked(dep)
                if self._stopped or (fail_fast and not passed):
                    break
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
        """Kill any surviving background fixtures (app exit)."""
        self._stopped = True
        if self._child is not None:
            await self._kill_group(self._child)
        for proc in list(self._bg.values()):
            await self._kill_group(proc)
        self._bg.clear()
        self.clear_sudo_password()


def _cmd_text(command: str | CommandSpec) -> str:
    return command_text(command)
