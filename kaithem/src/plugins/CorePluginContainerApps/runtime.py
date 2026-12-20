# SPDX-License-Identifier: GPL-3.0-or-later
"""Container-backed runtimes for container apps.

One runtime owns one parsed bridge config (see
:mod:`cooperskeep_bridge.config`, mode ``container_apps``) and runs
its nodes:

* *fixtures* -- setup/background units, started on demand or as the
  backing for a ``[[main]]`` entry;
* *actions* -- manually triggered commands (the former scripts),
  foreground-exclusive unless ``background = true``;
* *mains* -- the auto-started entries replacing the old ``[app]``:
  ``webserver`` (fixture + port proxy), ``staticfiles`` (directory
  served by Kaithem), ``daemon`` (fixture only).

Every command runs inside a container: specs are processed by
:mod:`cooperskeep_bridge.container` and created through
``podman_util``.  Nodes sharing a processed container name share one
keepalive instance (commands ``podman exec``'d in); shutdown is
generated from the spec (stop, or remove when ephemeral).  The
``/ipc`` bind and the Kaithem environment variables are always
injected here -- they are container-apps features, not config.
There is no bare-metal execution and no sudo in this runtime.
"""

from __future__ import annotations

import codecs
import hashlib
import os
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Final, Literal

import structlog

from cooperskeep_bridge.config import Config as BridgeConfig
from cooperskeep_bridge.container import (
    ContainerError,
    ProcessedContainer,
    process_container,
)
from kaithem.api.util import get_vardir
from kaithem.src import podman_util

from . import dap_bridge
from .appconfig import expand_env, load_config
from .dap_bridge import DapBridge
from .env_config import resolve_env_config

logger = structlog.get_logger(__name__)

#: The runtime status reported to the UI.
ContainerStatus = Literal["stopped", "loading", "running", "dev"]

_STATUS_VALUES: Final[tuple[ContainerStatus, ...]] = (
    "stopped",
    "loading",
    "running",
    "dev",
)

#: How many characters of output to keep per command.  Output is streamed
#: as raw text chunks (it carries ANSI escape codes), so the buffer is
#: measured in characters rather than lines.
LOG_BUFFER_CHARS: Final = 200_000

#: Bytes to read from a command's output pipe at a time.
OUTPUT_CHUNK_SIZE: Final = 4096

#: Prefix for generated container names.  ``podman_util`` adds its own
#: ``kaithem-temp-`` prefix on top of this.
NAME_PREFIX: Final = "capp-"

#: Path, inside the container, where the app is expected to serve
#: its socket.  Injected by this runtime, never by user config.
SERVER_SOCKET: Final = "/ipc/server.sock"

#: Seconds to wait before restarting a main fixture that exited.
RESTART_DELAY: Final = 2.0

#: PID 1 of a keepalive container.  Overriding the entrypoint means a
#: container is kept alive no matter what the image's default is.
KEEPALIVE_ENTRYPOINT: Final = "sleep"
KEEPALIVE_ARGS: Final = ["infinity"]

CONTAINER_NETWORK: Final = "host"

#: Host environment variable the data directory bind expands from.
DATA_ENV_VAR: Final = "KAITHEM_CONTAINER_DATA_DIR"

StatusCallback = Callable[[ContainerStatus], None]
MessageCallback = Callable[[str, str], None]
CommandCallback = Callable[[str, str, int | None], None]

#: Run status of a manually triggered action.
CommandStatus = Literal["stopped", "running", "exited", "failed"]


def _owner_digest(owner_id: str) -> str:
    return hashlib.sha256(owner_id.encode("utf-8")).hexdigest()


def runtime_dir(owner_id: str) -> str:
    """Return the per-owner scratch directory (holds the app's socket)."""
    return os.path.join(
        get_vardir(), "container_apps", _owner_digest(owner_id)[:12]
    )


def sandbox_dir(owner_id: str) -> str:
    """Return an ephemeral ``/data`` directory for the app's dev runtime."""
    if not owner_id:
        raise ValueError("owner_id is required")
    return os.path.join(
        get_vardir(),
        "sandbox",
        "container_apps",
        _owner_digest(owner_id)[:12],
        "data",
    )


class _LogState:
    """Log buffer + process handles shared by actions and fixtures."""

    def __init__(self, node_id: str, label: str):
        self.node_id = node_id
        self.label = label
        self.status: str = "stopped"
        self.exit_code: int | None = None
        self.proc: subprocess.Popen[bytes] | None = None
        self.procs: set[subprocess.Popen[bytes]] = set()
        self.cancel = threading.Event()
        self.thread: threading.Thread | None = None
        self.log: deque[str] = deque()
        self._log_size = 0
        self.io_lock = threading.Lock()
        self.container_name: str | None = None
        self.container_image: str | None = None

    def append_output(self, chunk: str) -> None:
        if not chunk:
            return
        self.log.append(chunk)
        self._log_size += len(chunk)
        while self._log_size > LOG_BUFFER_CHARS and len(self.log) > 1:
            self._log_size -= len(self.log.popleft())

    def clear_output(self) -> None:
        self.log.clear()
        self._log_size = 0

    def log_text(self) -> str:
        return "".join(self.log)


class CommandState(_LogState):
    """Everything known about one runnable action."""

    def __init__(self, key: str, definition: dict):
        super().__init__(f"action:{key}", str(definition.get("name", key)))
        self.name = key
        self.definition = definition
        self.background = bool(definition.get("background", False))
        self.interactive = bool(definition.get("interactive", False))
        self.dap = bool(definition.get("dap", False))
        self.dap_id: str | None = None
        self.dap_bridge: DapBridge | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "kind": "action",
            "node_id": self.node_id,
            "background": self.background,
            "interactive": self.interactive,
            "status": self.status,
            "exit_code": self.exit_code,
            "log": self.log_text(),
            "dap": self.dap,
            "dap_id": self.dap_id,
            "container_name": self.container_name,
            "container_image": self.container_image,
        }


class FixtureState(_LogState):
    """Everything known about one fixture."""

    def __init__(self, name: str, definition: dict):
        super().__init__(f"fixture:{name}", name)
        self.name = name
        self.definition = definition
        self.auto_restart = False

    @property
    def background(self) -> bool:
        return "background" in self.definition

    def snapshot(self) -> dict[str, Any]:
        command = self.definition.get("run", self.definition.get("background"))
        return {
            "name": self.name,
            "label": self.label,
            "kind": "fixture",
            "node_id": self.node_id,
            "background": self.background,
            "interactive": False,
            "status": self.status,
            "exit_code": self.exit_code,
            "log": self.log_text(),
            "dap": False,
            "dap_id": None,
            "container_name": self.container_name,
            "container_image": self.container_image,
            "command": "run"
            if "run" in self.definition
            else ("background" if self.background else None),
            "has_command": command is not None,
        }


class MainState:
    """One ``[[main]]`` entry and its observable status."""

    def __init__(self, index: int, definition: dict):
        self.index = index
        self.node_id = f"main:{index}"
        self.definition = definition
        self.type = str(definition.get("type", ""))
        self.label = self.type
        self.status: str = "stopped"
        self.exit_code: int | None = None

    def snapshot(self, fixture: FixtureState | None) -> dict[str, Any]:
        return {
            "name": self.node_id,
            "label": self.label,
            "kind": "main",
            "node_id": self.node_id,
            "index": self.index,
            "type": self.type,
            "fixture": self.definition.get("fixture"),
            "port": self.definition.get("port"),
            "for": self.definition.get("for"),
            "status": self.status,
            "exit_code": self.exit_code,
            "log": fixture.log_text() if fixture is not None else "",
            "container_name": (
                fixture.container_name if fixture is not None else None
            ),
            "background": True,
            "interactive": False,
            "dap": False,
            "dap_id": None,
        }


def kaithem_local_address() -> str:
    """Return the ``http://127.0.0.1:<port>`` Kaithem itself serves on."""
    from kaithem.src.config import config

    port = config.get("http_port", 8000)
    return f"http://127.0.0.1:{port}"


class ContainerSession:
    """One long lived container that commands are exec'd into.

    The container runs ``sleep infinity`` as PID 1 and every command is
    run with ``podman exec``.  It is created once from the processed
    spec and then only ever stopped and started (or removed, when the
    spec is ephemeral), so its writable layer survives a restart.
    """

    def __init__(
        self,
        processed: ProcessedContainer,
        create_env: dict[str, str] | None = None,
    ):
        self.processed = processed
        self.owner_id = ""
        self.image = processed.image
        self.name = processed.name
        self.workdir = processed.working_dir or "/app"
        self._create_env = dict(create_env or {})
        self._lock = threading.RLock()

    def ensure_running(self) -> None:
        """Make sure the keepalive container is up, creating it if needed."""
        with self._lock:
            status = podman_util.container_status(self.name)
            if status == "running":
                return
            if status == "missing":
                self._create()
            else:
                podman_util.start_container(self.name)

    def _create(self) -> None:
        for host in self.processed.bind_sources:
            os.makedirs(host, exist_ok=True)
        options = self.processed.podman_util_options(default_workdir="/app")
        options["env"] = dict(self._create_env)
        proc = podman_util.run_container(
            **options,
            args=list(KEEPALIVE_ARGS),
            entrypoint=KEEPALIVE_ENTRYPOINT,
            detach=True,
            track=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc is not None
        _out, err = proc.communicate(timeout=120)
        if proc.returncode != 0:
            detail = err.decode("utf-8", "replace").strip()
            raise RuntimeError(
                f"Failed to start container {self.name}: {detail}"
            )

    def exec(
        self,
        args: list[str],
        env: dict[str, str] | None = None,
        workdir: str | None = None,
        stdin: int | None = None,
        stdout: int | None = None,
        stderr: int | None = None,
        tty: bool = False,
    ) -> subprocess.Popen[bytes]:
        """Run a command in the container, starting it first if needed."""
        if not args:
            raise ValueError("args is required")
        with self._lock:
            self.ensure_running()
        return podman_util.exec_container(
            self.name,
            args,
            env=env,
            workdir=workdir if workdir is not None else self.workdir,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            tty=tty,
        )

    def stop(self) -> None:
        """Generated shutdown: stop, or remove when ephemeral."""
        with self._lock:
            if self.processed.ephemeral:
                podman_util.remove_container(self.name)
            else:
                podman_util.stop_keep(self.name)

    def remove(self) -> None:
        """Delete the container entirely."""
        with self._lock:
            podman_util.remove_container(self.name)

    def running(self) -> bool:
        return podman_util.container_running(self.name)


class ContainerRuntime:
    """Run one project folder through ``podman_util``.

    ``project_folder`` is where the config and code live (bind it
    explicitly, e.g. ``./:/app``); ``data_dir`` is the instance data
    directory, offered to specs as ``${KAITHEM_CONTAINER_DATA_DIR}``.
    ``base_path`` is the URL prefix the app is reachable at.
    ``project_name`` always overrides the detected project name --
    the owning instance/app knows it programmatically.
    """

    def __init__(
        self,
        owner_id: str,
        project_folder: str,
        data_dir: str,
        base_path: str,
        env_base_dir: str | None = None,
        env_values: dict[str, str] | None = None,
        project_name: str | None = None,
    ):
        if not owner_id:
            raise ValueError("owner_id is required")
        if not project_folder:
            raise ValueError("project_folder is required")
        if not data_dir:
            raise ValueError("data_dir is required")
        if not base_path:
            raise ValueError("base_path is required")

        self.owner_id = owner_id
        self.project_folder = os.path.abspath(project_folder)
        self.data_dir = os.path.abspath(data_dir)
        self.base_path = base_path
        self._project_name = project_name
        self._ipc_dir = os.path.join(runtime_dir(owner_id), "ipc")

        self._env_lock = threading.RLock()
        self._env_base_dir = os.path.abspath(
            env_base_dir or self.project_folder
        )
        self._env_values = dict(env_values or {})

        self._state_lock = threading.RLock()
        self._status: ContainerStatus = "stopped"
        self._error: str | None = None
        self._want_running = False
        self._dev = False

        self._sessions: dict[str, ContainerSession] = {}
        self._session_users: dict[str, set[str]] = {}
        self._session_lock = threading.Lock()
        self._foreground_lock = threading.Lock()

        self._command_lock = threading.RLock()
        self._actions: dict[str, CommandState] = {}
        self._fixtures: dict[str, FixtureState] = {}
        self._mains: list[MainState] = []

        self._message_callbacks: list[MessageCallback] = []
        self._command_callbacks: list[CommandCallback] = []
        self._status_callbacks: list[StatusCallback] = []
        self._notify_lock = threading.Lock()

        self.config: BridgeConfig
        self.reload_config()

        self.api_key: str | None = None

    # -- Introspection --------------------------------------------------

    @property
    def status(self) -> ContainerStatus:
        with self._state_lock:
            return self._status

    @property
    def error(self) -> str | None:
        with self._state_lock:
            return self._error

    @property
    def is_dev_mode(self) -> bool:
        with self._state_lock:
            return self._dev

    @property
    def mains(self) -> list[dict]:
        return [dict(m.definition) for m in self._mains]

    def web_main(self) -> dict | None:
        """The web-exposed main (webserver/staticfiles), if any."""
        for main in self._mains:
            if main.type in ("webserver", "staticfiles"):
                return dict(main.definition)
        return None

    @property
    def supports_run(self) -> bool:
        return any(m.type in ("webserver", "daemon") for m in self._mains)

    @property
    def app_kind(self) -> str | None:
        web = self.web_main()
        if web is not None:
            return str(web["type"])
        if self._mains:
            return "daemon"
        return None

    @property
    def web_enabled(self) -> bool:
        return self.web_main() is not None

    @property
    def run_images(self) -> list[str]:
        images: list[str] = []
        specs: list[dict] = []
        for main in self._mains:
            fixture = self.config.fixtures.get(
                str(main.definition.get("fixture", ""))
            )
            if fixture and fixture.get("container"):
                specs.append(cast_spec(fixture["container"]))
        for action in self.config.actions:
            if action.get("container"):
                specs.append(cast_spec(action["container"]))
        for spec in specs:
            try:
                processed = self._processed_for_spec(spec, "probe", "probe")
            except Exception:
                continue
            if processed.image not in images:
                images.append(processed.image)
        return images

    @property
    def scripts(self) -> dict[str, Any]:
        """Legacy-shaped view: action states keyed by action name."""
        with self._command_lock:
            return dict(self._actions)  # type: ignore[return-value]

    @property
    def actions(self) -> list[dict]:
        return [dict(a) for a in self.config.actions]

    def _all_states(self) -> list[_LogState]:
        with self._command_lock:
            return [*self._actions.values(), *self._fixtures.values()]

    def _state_for_node(self, node_id: str) -> _LogState | None:
        with self._command_lock:
            if node_id.startswith("action:"):
                return self._actions.get(node_id[len("action:") :])
            if node_id.startswith("fixture:"):
                return self._fixtures.get(node_id[len("fixture:") :])
            if node_id.startswith("main:"):
                try:
                    index = int(node_id.split(":", 1)[1])
                except ValueError:
                    return None
                if 0 <= index < len(self._mains):
                    fixture_name = self._mains[index].definition.get("fixture")
                    if isinstance(fixture_name, str):
                        return self._fixtures.get(fixture_name)
                return None
            if node_id in self._actions:
                return self._actions[node_id]
            return self._fixtures.get(node_id)

    def get_commands(self) -> list[dict[str, Any]]:
        """Snapshot every action (legacy ``commands`` list)."""
        with self._command_lock:
            return [s.snapshot() for s in self._actions.values()]

    def get_actions(self) -> list[dict[str, Any]]:
        return self.get_commands()

    def get_fixtures(self) -> list[dict[str, Any]]:
        with self._command_lock:
            return [s.snapshot() for s in self._fixtures.values()]

    def get_mains(self) -> list[dict[str, Any]]:
        with self._command_lock:
            result = []
            for main in self._mains:
                fixture_name = main.definition.get("fixture")
                fixture = (
                    self._fixtures.get(str(fixture_name))
                    if fixture_name
                    else None
                )
                result.append(main.snapshot(fixture))
            return result

    def get_nodes(self) -> list[dict[str, Any]]:
        return self.get_mains() + self.get_fixtures() + self.get_actions()

    def get_pages(self) -> list[dict[str, Any]]:
        """Declared ``[[pages]]`` entries (markdown help pages)."""
        return [dict(page) for page in self.config.pages]

    def resolve_page_file(self, page_name: str) -> str:
        """Absolute markdown file for a page's shortcut name."""
        for page in self.config.pages:
            if page["page"] == page_name:
                resolved = self.config.resolve_page_file(page)
                if resolved is None:
                    raise KeyError(f"Page {page_name!r} has no markdown file")
                return str(resolved)
        raise KeyError(f"Unknown page {page_name!r}")

    def page_file_path(self, relative: str) -> str:
        """Absolute path of a file under the project folder (pages)."""
        root = os.path.realpath(self.project_folder)
        candidate = os.path.realpath(os.path.join(root, relative))
        if candidate != root and not candidate.startswith(root + os.sep):
            raise KeyError(f"Path {relative!r} escapes the project folder")
        if not os.path.isfile(candidate):
            raise KeyError(f"No such project file {relative!r}")
        return candidate

    def get_command_log(self, name: str) -> str:
        state = self._state_for_node(name)
        if state is not None:
            return state.log_text()
        if name == "app":
            for snapshot in self.get_mains():
                return str(snapshot["log"])
        return ""

    def get_command_dap_id(self, name: str) -> str | None:
        state = self._state_for_node(name)
        if isinstance(state, CommandState):
            return state.dap_id
        return None

    @property
    def ipc_dir(self) -> str:
        return self._ipc_dir

    def unix_target(self) -> str:
        return f"unix://{os.path.join(self._ipc_dir, 'server.sock')}"

    def static_source_dir(self, main: dict | None = None) -> str:
        """Absolute path of the staticfiles main's directory."""
        candidates = (
            [main]
            if main is not None
            else [m.definition for m in self._mains if m.type == "staticfiles"]
        )
        for candidate in candidates:
            if candidate and candidate.get("type") == "staticfiles":
                return str(candidate["for"])
        raise RuntimeError("This project has no static files main")

    def container_names(self) -> list[str]:
        with self._session_lock:
            return list(self._sessions)

    def get_environment(self, image: str | None = None) -> dict[str, str]:
        """Adapter + ``[env]`` + env-config environment (pre-container).

        ``[env]`` entries may reference ``${IMAGE_ARCH}``; pass the
        spec's image to expand them.  Container-spec environment and
        per-node env are layered on top at exec time.
        """
        env: dict[str, str] = {
            "SERVER_ADDRESS": SERVER_SOCKET,
            "BASE_PATH": self.base_path,
            "KAITHEM_ADDRESS": kaithem_local_address(),
        }
        if self.api_key:
            env["KAITHEM_API_KEY"] = self.api_key
        for key, template in self.config.env.items():
            if image is None:
                env[key] = template
            else:
                env[key] = expand_env(
                    template,
                    {"IMAGE_ARCH": podman_util.get_image_arch(image)},
                )
        with self._env_lock:
            env_values = dict(self._env_values)
            env_base_dir = self._env_base_dir
        env.update(
            resolve_env_config(
                list(self.config.env_config), env_values, env_base_dir
            )
        )
        return env

    def _exec_env(
        self,
        processed: ProcessedContainer,
        node_env: dict[str, str] | None,
    ) -> dict[str, str]:
        env = self.get_environment(processed.image)
        env.update(processed.environment)
        if node_env:
            env.update(node_env)
        return env

    # -- Log and command plumbing ---------------------------------------

    def _emit(self, node_id: str, chunk: str) -> None:
        if not isinstance(chunk, str):
            raise TypeError("chunk must be a string")
        with self._command_lock:
            state = self._state_for_node(node_id)
            if state is None:
                return
            state.append_output(chunk)
        with self._notify_lock:
            callbacks = list(self._message_callbacks)
        for callback in callbacks:
            try:
                callback(node_id, chunk)
            except Exception:
                logger.exception("Container app log callback failed")

    def _emit_line(self, node_id: str, text: str) -> None:
        self._emit(node_id, text + "\r\n")

    def _stream_output_to(
        self,
        proc: subprocess.Popen[bytes],
        emit_chunk: Callable[[str], None],
    ) -> None:
        stdout = proc.stdout
        assert stdout is not None
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        fd = stdout.fileno()
        while True:
            try:
                data = os.read(fd, OUTPUT_CHUNK_SIZE)
            except OSError:
                break
            if not data:
                break
            text = decoder.decode(data)
            if text:
                emit_chunk(text)
        tail = decoder.decode(b"", True)
        if tail:
            emit_chunk(tail)

    def _stream_output(
        self, node_id: str, proc: subprocess.Popen[bytes]
    ) -> None:
        self._stream_output_to(proc, lambda chunk: self._emit(node_id, chunk))

    def _notify_command(
        self, node_id: str, status: str, exit_code: int | None
    ) -> None:
        with self._notify_lock:
            callbacks = list(self._command_callbacks)
        for callback in callbacks:
            try:
                callback(node_id, status, exit_code)
            except Exception:
                logger.exception("Container app command callback failed")

    def _set_state_status(
        self,
        state: _LogState,
        status: str,
        exit_code: int | None = None,
    ) -> None:
        with self._command_lock:
            state.status = status
            state.exit_code = exit_code
        self._notify_command(state.node_id, status, exit_code)

    def add_message_callback(self, callback: MessageCallback) -> None:
        with self._notify_lock:
            self._message_callbacks.append(callback)

    def remove_message_callback(self, callback: MessageCallback) -> None:
        with self._notify_lock:
            if callback in self._message_callbacks:
                self._message_callbacks.remove(callback)

    def add_command_callback(self, callback: CommandCallback) -> None:
        with self._notify_lock:
            self._command_callbacks.append(callback)

    def remove_command_callback(self, callback: CommandCallback) -> None:
        with self._notify_lock:
            if callback in self._command_callbacks:
                self._command_callbacks.remove(callback)

    def add_status_callback(self, callback: StatusCallback) -> None:
        with self._notify_lock:
            self._status_callbacks.append(callback)

    def remove_status_callback(self, callback: StatusCallback) -> None:
        with self._notify_lock:
            if callback in self._status_callbacks:
                self._status_callbacks.remove(callback)

    def set_error_state(self, error: str | None) -> None:
        if error is not None and not isinstance(error, str):
            raise TypeError("error must be a string or None")
        with self._state_lock:
            self._error = error

    def _set_status(self, status: ContainerStatus) -> None:
        if status not in _STATUS_VALUES:
            raise ValueError(f"Invalid status {status!r}")
        with self._state_lock:
            if self._status == status:
                return
            self._status = status
        with self._notify_lock:
            callbacks = list(self._status_callbacks)
        for callback in callbacks:
            try:
                callback(status)
            except Exception:
                logger.exception("Container app status callback failed")

    def write_input(self, node_id: str, data: str | bytes) -> bool:
        """Write keyboard input to a node's running process (2-way)."""
        state = self._state_for_node(node_id)
        if state is None:
            return False
        with self._command_lock:
            proc = state.proc
        if proc is None or proc.stdin is None:
            return False
        payload = data.encode() if isinstance(data, str) else data
        try:
            with state.io_lock:
                proc.stdin.write(payload)
                proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            return False
        return True

    # -- Config state ---------------------------------------------------

    def is_built(self) -> bool:
        """Whether a usable app exists on disk.

        Building is a manual developer action, so webserver/daemon
        mains are always startable; a staticfiles main is only
        usable once its output directory exists.
        """
        if not self._mains:
            return False
        for main in self._mains:
            if main.type == "staticfiles" and not os.path.isdir(
                self.static_source_dir(main.definition)
            ):
                return False
        return True

    def set_env_config(
        self,
        values: dict[str, str] | None,
        base_dir: str | None = None,
    ) -> None:
        with self._env_lock:
            self._env_values = dict(values or {})
            if base_dir is not None:
                self._env_base_dir = os.path.abspath(base_dir)

    def reload_config(self) -> None:
        config = load_config(
            self.project_folder, project_name=self._project_name
        )
        self._sync_states(config)
        self.config = config

    def _sync_states(self, config: BridgeConfig) -> None:
        """Match node states to a fresh config; stop stale nodes."""
        desired_actions: dict[str, dict] = {}
        for action in config.actions:
            desired_actions[BridgeConfig.action_suffix(action)] = dict(action)
        desired_fixtures = {
            name: dict(defn) for name, defn in config.fixtures.items()
        }

        stale_mains: list[MainState] = []
        with self._command_lock:
            old_mains = self._mains
            self._mains = [
                MainState(i, dict(m)) for i, m in enumerate(config.mains)
            ]
            for old in old_mains:
                if old.index >= len(self._mains) or (
                    self._mains[old.index].definition != old.definition
                ):
                    stale_mains.append(old)
            # Preserve main statuses across a pure reload.
            for new, old in zip(self._mains, old_mains):
                if new.definition == old.definition:
                    new.status = old.status

            stale_actions: list[CommandState] = []
            for key, state in self._actions.items():
                if key in desired_actions:
                    state.definition = desired_actions[key]
                    state.background = bool(
                        desired_actions[key].get("background", False)
                    )
                    state.interactive = bool(
                        desired_actions[key].get("interactive", False)
                    )
                    state.dap = bool(desired_actions[key].get("dap", False))
                else:
                    stale_actions.append(state)
            for state in stale_actions:
                self._actions.pop(state.name, None)
            for key, defn in desired_actions.items():
                self._actions.setdefault(key, CommandState(key, defn))

            stale_fixtures: list[FixtureState] = []
            for name, state in self._fixtures.items():
                if name in desired_fixtures:
                    state.definition = desired_fixtures[name]
                else:
                    stale_fixtures.append(state)
            for state in stale_fixtures:
                self._fixtures.pop(state.name, None)
            for name, defn in desired_fixtures.items():
                self._fixtures.setdefault(name, FixtureState(name, defn))

        for main in stale_mains:
            fixture_name = main.definition.get("fixture")
            if (
                isinstance(fixture_name, str)
                and fixture_name in self._fixtures
                and main.status != "stopped"
            ):
                try:
                    self.stop_fixture(fixture_name)
                except Exception:
                    logger.debug(
                        "Stale main fixture stop failed", exc_info=True
                    )
        for state in stale_actions:
            self._cancel_state(state)
            self._release_user(state)
        for state in stale_fixtures:
            state.auto_restart = False
            self._cancel_state(state)
            self._release_user(state)

    def _cancel_state(self, state: _LogState) -> None:
        state.cancel.set()
        with self._command_lock:
            procs = list(state.procs)
            if state.proc is not None:
                procs.append(state.proc)
            bridge = (
                state.dap_bridge if isinstance(state, CommandState) else None
            )
        if bridge is not None:
            try:
                bridge.stop()
            except Exception:
                logger.debug("Failed to stop DAP bridge", exc_info=True)
        for proc in procs:
            try:
                proc.kill()
            except Exception:
                logger.debug("Failed to kill command client", exc_info=True)

    # -- Container sessions ----------------------------------------------

    def _prepare_dirs(self) -> None:
        os.makedirs(self.project_folder, exist_ok=True)
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self._ipc_dir, exist_ok=True)

    def _processed_for_spec(
        self, spec: dict, node_name: str, node_key: str
    ) -> ProcessedContainer:
        volumes = spec.get("volumes") or []
        for entry in volumes:
            if isinstance(entry, str):
                parts = entry.split(":")
                target = parts[1] if len(parts) > 1 else parts[0]
            elif isinstance(entry, dict):
                target = str(entry.get("target", ""))
            else:
                continue
            if target == "/ipc":
                raise RuntimeError(
                    f"container for {node_key} binds /ipc, which is "
                    "reserved by container apps"
                )
        host_env = dict(os.environ)
        host_env[DATA_ENV_VAR] = self.data_dir
        try:
            return process_container(
                spec,
                project_name=self.config.project_name,
                node_name=node_name,
                host_env=host_env,
                base_dir=self.project_folder,
                passthrough_env=False,
                extra_volumes=[f"{self._ipc_dir}:/ipc"],
                default_network=CONTAINER_NETWORK,
                default_workdir="/app",
            )
        except ContainerError as error:
            raise RuntimeError(str(error)) from error

    def _acquire_session(
        self, spec: dict, node_name: str, node_key: str
    ) -> tuple[ContainerSession, ProcessedContainer]:
        processed = self._processed_for_spec(spec, node_name, node_key)
        with self._session_lock:
            session = self._sessions.get(processed.name)
            if session is not None:
                if session.processed.spec_key() != processed.spec_key():
                    raise RuntimeError(
                        f"container name {processed.name} is already "
                        "in use with a different spec"
                    )
                self._session_users.setdefault(processed.name, set()).add(
                    node_key
                )
            else:
                session = ContainerSession(
                    processed,
                    create_env=self._exec_env(processed, None),
                )
                self._sessions[processed.name] = session
                self._session_users[processed.name] = {node_key}
        try:
            session.ensure_running()
        except Exception:
            self._release_user_key(processed.name, node_key, stop=False)
            raise
        return session, session.processed

    def _release_user_key(
        self, container_name: str, node_key: str, stop: bool = True
    ) -> None:
        session: ContainerSession | None = None
        with self._session_lock:
            users = self._session_users.get(container_name)
            if users is not None:
                users.discard(node_key)
                if users:
                    return
                del self._session_users[container_name]
            if stop:
                session = self._sessions.pop(container_name, None)
        if session is not None:
            try:
                session.stop()
            except Exception:
                logger.exception("Failed to stop container session")

    def _release_user(self, state: _LogState) -> None:
        if state.container_name:
            self._release_user_key(state.container_name, state.node_id)

    def _force_remove_container(self, container_name: str) -> None:
        session: ContainerSession | None = None
        with self._session_lock:
            session = self._sessions.pop(container_name, None)
            self._session_users.pop(container_name, None)
        if session is not None:
            try:
                session.remove()
            except Exception:
                logger.exception("Failed to remove container session")
        # Every other node sharing this container is now stopped.
        for state in self._all_states():
            if state.container_name == container_name:
                state.cancel.set()
                self._kill_state_procs(state)
                self._set_state_status(state, "stopped", None)

    def _kill_state_procs(self, state: _LogState) -> None:
        with self._command_lock:
            procs = list(state.procs)
            if state.proc is not None:
                procs.append(state.proc)
        for proc in procs:
            try:
                proc.kill()
            except Exception:
                logger.debug("Failed to kill command client", exc_info=True)

    def _start_exec(
        self,
        state: _LogState,
        session: ContainerSession,
        processed: ProcessedContainer,
        command_text: str,
        node_env: dict[str, str] | None,
        interactive_stdin: bool = True,
    ) -> subprocess.Popen[bytes]:
        proc = session.exec(
            ["/bin/bash", "-c", command_text],
            env=self._exec_env(processed, node_env),
            workdir=processed.working_dir or "/app",
            stdin=subprocess.PIPE if interactive_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            tty=True,
        )
        assert proc.stdout is not None
        with self._command_lock:
            state.proc = proc
            state.procs.add(proc)
            if state.cancel.is_set():
                proc.kill()
        return proc

    def _finish_exec(
        self, state: _LogState, proc: subprocess.Popen[bytes]
    ) -> int:
        code = proc.wait()
        with self._command_lock:
            if state.proc is proc:
                state.proc = None
            state.procs.discard(proc)
        return code

    def _exec_capture(
        self,
        session: ContainerSession,
        processed: ProcessedContainer,
        command_text: str,
        node_env: dict[str, str] | None,
        timeout: float,
    ) -> tuple[int, str]:
        proc = session.exec(
            ["/bin/bash", "-c", command_text],
            env=self._exec_env(processed, node_env),
            workdir=processed.working_dir or "/app",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            tty=False,
        )
        try:
            out, _err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _err = proc.communicate()
            return 124, out.decode(errors="replace")
        return proc.returncode or 0, out.decode(errors="replace")

    # -- Fixtures ----------------------------------------------------------

    def _fixture_state(self, name: str) -> FixtureState:
        with self._command_lock:
            state = self._fixtures.get(name)
        if state is None:
            raise KeyError(f"No fixture named {name!r}")
        return state

    def start_fixture(self, name: str, auto_restart: bool = False) -> None:
        """Bring one fixture up (dependencies first), ready-gated."""
        self._fixture_state(name)  # validate early
        for dep in self.config.fixture_order([name]):
            self._start_one_fixture(
                dep, auto_restart=auto_restart and dep == name
            )

    def _start_one_fixture(self, name: str, auto_restart: bool) -> None:
        state = self._fixture_state(name)
        with self._command_lock:
            if state.status == "running":
                if auto_restart:
                    state.auto_restart = True
                return
            if state.status == "starting":
                return
        definition = state.definition
        spec = definition.get("container")
        if not isinstance(spec, dict):
            raise RuntimeError(
                f"fixture {name} has no container (config error)"
            )
        state.cancel.clear()
        state.auto_restart = auto_restart
        state.exit_code = None
        state.clear_output()
        self._set_state_status(state, "starting", None)
        try:
            self._prepare_dirs()
            session, processed = self._acquire_session(
                spec, name, state.node_id
            )
            state.container_name = processed.name
            state.container_image = processed.image
            node_env = definition.get("env")
            node_env = dict(node_env) if isinstance(node_env, dict) else None
            run_cmd = definition.get("run")
            if run_cmd is not None:
                from cooperskeep_bridge.config import command_text

                self._emit_line(state.node_id, f"$ {command_text(run_cmd)}")
                proc = self._start_exec(
                    state,
                    session,
                    processed,
                    command_text(run_cmd),
                    node_env,
                )
                self._stream_output(state.node_id, proc)
                code = self._finish_exec(state, proc)
                if code != 0 or state.cancel.is_set():
                    raise RuntimeError(
                        f"fixture {name} failed with exit code {code}"
                    )
            elif definition.get("background") is not None:
                from cooperskeep_bridge.config import command_text

                text = command_text(definition["background"])
                self._emit_line(state.node_id, f"$ {text}")
                proc = self._start_exec(
                    state, session, processed, text, node_env
                )
                thread = threading.Thread(
                    target=self._monitor_fixture,
                    args=(state, session, processed, text, node_env, proc),
                    daemon=True,
                    name=f"capp-fixture-{name}",
                )
                with self._command_lock:
                    state.thread = thread
                thread.start()
            # No run or background: just the container itself.
            ready = definition.get("ready_wait")
            if ready is not None:
                from cooperskeep_bridge.config import command_text

                timeout = float(
                    definition.get(
                        "detect_timeout",
                        definition.get("timeout", 120),
                    )
                )
                if not self._poll_ready(
                    state,
                    session,
                    processed,
                    command_text(ready),
                    node_env,
                    timeout,
                ):
                    raise RuntimeError(
                        f"fixture {name} ready_wait did not pass "
                        f"within {timeout:.0f}s"
                    )
        except Exception as exc:
            self._set_state_status(state, "failed", state.exit_code)
            self._emit_line(state.node_id, f"Fixture {name} failed: {exc}")
            raise
        self._set_state_status(state, "running", 0)

    def _poll_ready(
        self,
        state: FixtureState,
        session: ContainerSession,
        processed: ProcessedContainer,
        command_text: str,
        node_env: dict[str, str] | None,
        timeout: float,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if state.cancel.is_set():
                return False
            remaining = max(1.0, deadline - time.monotonic())
            code, _out = self._exec_capture(
                session,
                processed,
                command_text,
                node_env,
                timeout=min(10.0, remaining),
            )
            if code == 0:
                return True
            time.sleep(0.2)
        return False

    def _monitor_fixture(
        self,
        state: FixtureState,
        session: ContainerSession,
        processed: ProcessedContainer,
        text: str,
        node_env: dict[str, str] | None,
        proc: subprocess.Popen[bytes],
    ) -> None:
        current = proc
        while True:
            self._stream_output(state.node_id, current)
            code = self._finish_exec(state, current)
            if state.cancel.is_set() or not state.auto_restart:
                self._set_state_status(
                    state,
                    "stopped" if state.cancel.is_set() else "failed",
                    code,
                )
                return
            self.set_error_state(
                f"Fixture {state.name} exited with code {code}"
            )
            self._emit_line(
                state.node_id,
                f"Fixture {state.name} exited with code {code}; restarting",
            )
            self._set_state_status(state, "failed", code)
            time.sleep(RESTART_DELAY)
            if state.cancel.is_set() or not state.auto_restart:
                self._set_state_status(state, "stopped", code)
                return
            try:
                current = self._start_exec(
                    state, session, processed, text, node_env
                )
            except Exception as exc:
                logger.exception("Failed to restart fixture")
                self.set_error_state(str(exc))
                self._set_state_status(state, "failed", code)
                return
            self._set_state_status(state, "running", None)

    def stop_fixture(self, name: str, force: bool = False) -> None:
        """Generated shutdown of one fixture (kill its exec client,
        release the shared container; force removes the container)."""
        state = self._fixture_state(name)
        state.auto_restart = False
        state.cancel.set()
        self._kill_state_procs(state)
        container_name = state.container_name
        if force and container_name:
            self._force_remove_container(container_name)
        thread = state.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10)
        if not force:
            self._release_user(state)
        self._set_state_status(state, "stopped", state.exit_code)

    def _stop_all_fixtures(self) -> None:
        with self._command_lock:
            names = list(self._fixtures)
        for name in names:
            with self._command_lock:
                state = self._fixtures.get(name)
                active = state is not None and state.status not in (
                    "stopped",
                    "failed",
                )
            if active:
                try:
                    self.stop_fixture(name)
                except Exception:
                    logger.debug("Fixture stop failed", exc_info=True)

    # -- Actions -----------------------------------------------------------

    def _action_state(self, key: str) -> CommandState:
        plain = key.removeprefix("action:")
        with self._command_lock:
            state = self._actions.get(plain)
        if state is None:
            raise KeyError(f"No action named {key!r}")
        return state

    def run_action(self, key: str) -> None:
        """Start one action; returns immediately (thread streams)."""
        state = self._action_state(key)
        with self._command_lock:
            if state.status == "running":
                raise RuntimeError(f"Action {key!r} is already running")
            background = state.background
        if not background:
            if not self._foreground_lock.acquire(blocking=False):
                raise RuntimeError(
                    "Another foreground command is already running"
                )
        try:
            self._prepare_dirs()
            with self._command_lock:
                if state.status == "running":
                    raise RuntimeError(f"Action {key!r} is already running")
                state.cancel.clear()
                state.exit_code = None
                state.clear_output()
            self._set_state_status(state, "running", None)
            thread = threading.Thread(
                target=self._run_action_thread,
                args=(state, background),
                daemon=True,
                name=f"capp-action-{state.name}",
            )
            with self._command_lock:
                state.thread = thread
            thread.start()
        except Exception:
            if not background:
                self._foreground_lock.release()
            raise

    # Legacy names used by the resource layer.
    def run_script(self, name: str) -> None:
        self.run_action(name)

    def _run_action_thread(self, state: CommandState, background: bool) -> None:
        name = state.name
        try:
            self._emit_line(state.node_id, f"Running action {name}")
            code = self._execute_action(state, state.definition, None)
            if state.cancel.is_set():
                self._emit_line(state.node_id, f"Action {name} canceled")
                self._set_state_status(state, "stopped", None)
            elif code == 0:
                self._emit_line(
                    state.node_id, f"Action {name} exited with code 0"
                )
                self._set_state_status(state, "exited", 0)
            else:
                self._emit_line(
                    state.node_id, f"Action {name} exited with code {code}"
                )
                self._set_state_status(state, "failed", code)
        except Exception as exc:
            logger.exception("Container app action failed")
            self._emit_line(state.node_id, f"Action {name} failed: {exc}")
            self._set_state_status(state, "failed", None)
        finally:
            with self._command_lock:
                state.proc = None
                state.thread = None
            if not background:
                self._foreground_lock.release()

    def _execute_action(
        self,
        state: CommandState,
        definition: dict,
        capture: list[str] | None,
    ) -> int:
        """Run preconditions (parallel, captured), includes, then cmd.

        ``capture=None`` streams to the action's log; a list collects
        output (precondition semantics: shown only on failure).
        """

        def emit_chunk(chunk: str) -> None:
            if capture is not None:
                capture.append(chunk)
            else:
                self._emit(state.node_id, chunk)

        def emit_line(text: str) -> None:
            emit_chunk(text + "\r\n")

        if state.cancel.is_set():
            return -1

        preconditions: list[str] = list(definition.get("preconditions", []))
        if preconditions:
            results: list[tuple[str, int, list[str]]] = []
            results_lock = threading.Lock()

            def run_pre(ref: str) -> None:
                target = self.config.resolve_action_ref(ref)
                captured: list[str] = []
                code = self._execute_action(state, dict(target), captured)
                with results_lock:
                    results.append((ref, code, captured))

            threads = [
                threading.Thread(target=run_pre, args=(ref,), daemon=True)
                for ref in preconditions
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            failed = [r for r in results if r[1] != 0]
            for ref, code, _captured in results:
                emit_line(f"[precondition {ref}] exit {code}")
            if failed:
                for ref, code, captured in failed:
                    emit_line(f"[precondition {ref}] output (exit {code}):")
                    for chunk in captured:
                        emit_chunk(chunk)
                return failed[0][1]

        for ref in definition.get("includes", []):
            target = self.config.resolve_action_ref(str(ref))
            code = self._execute_action(state, dict(target), capture)
            if code != 0 or state.cancel.is_set():
                return code

        command = definition.get("cmd")
        if command is None:
            return 0
        from cooperskeep_bridge.config import command_text

        text = command_text(command)  # type: ignore[arg-type]
        spec = definition.get("container")
        if not isinstance(spec, dict):
            raise RuntimeError("action has no container (config error)")
        category = str(definition.get("category", "")).strip(" /")
        action_name = str(definition.get("name", ""))
        suffix = f"{category}/{action_name}" if category else action_name
        session, processed = self._acquire_session(spec, suffix, state.node_id)
        state.container_name = processed.name
        state.container_image = processed.image
        node_env = definition.get("env")
        node_env = dict(node_env) if isinstance(node_env, dict) else None
        try:
            if definition.get("dap"):
                return self._run_dap_action(
                    state,
                    definition,
                    session,
                    processed,
                    text,
                    node_env,
                    emit_chunk,
                    emit_line,
                )
            emit_line(f"$ {text}")
            if capture is not None:
                proc = self._start_exec(
                    state,
                    session,
                    processed,
                    text,
                    node_env,
                    interactive_stdin=False,
                )
                self._stream_output_to(proc, emit_chunk)
                return self._finish_exec(state, proc)
            proc = self._start_exec(state, session, processed, text, node_env)
            self._stream_output(state.node_id, proc)
            return self._finish_exec(state, proc)
        finally:
            self._release_user_key(processed.name, state.node_id)

    def _run_dap_action(
        self,
        state: CommandState,
        definition: dict,
        session: ContainerSession,
        processed: ProcessedContainer,
        text: str,
        node_env: dict[str, str] | None,
        emit_chunk: Callable[[str], None],
        emit_line: Callable[[str], None],
    ) -> int:
        bridge = DapBridge(
            session,
            ["/bin/bash", "-c", text],
            self._exec_env(processed, node_env),
            workdir=processed.working_dir or "/app",
            launch=definition.get("launch"),
        )
        bridge.start()
        bridge_id = dap_bridge.register(bridge)
        with self._command_lock:
            state.dap_bridge = bridge
            state.dap_id = bridge_id
        emit_line("Debug adapter listening")
        self._notify_command(state.node_id, state.status, state.exit_code)
        try:
            while not state.cancel.is_set() and bridge.is_running():
                time.sleep(0.1)
        finally:
            bridge.stop()
            dap_bridge.unregister(bridge_id)
            with self._command_lock:
                if state.dap_bridge is bridge:
                    state.dap_bridge = None
                    state.dap_id = None
        if state.cancel.is_set():
            return -1
        return 0

    def stop_action(self, key: str, force: bool = False) -> None:
        if key in ("app", "main"):
            self.stop()
            return
        state = self._action_state(key)
        state.cancel.set()
        self._kill_state_procs(state)
        bridge = state.dap_bridge
        if bridge is not None:
            try:
                bridge.stop()
            except Exception:
                logger.debug("Failed to stop DAP bridge", exc_info=True)
        if force and state.container_name:
            self._force_remove_container(state.container_name)

    def stop_script(self, name: str) -> None:
        self.stop_action(name)

    # -- Mains / lifecycle ---------------------------------------------------

    def _main_by_index(self, index: int) -> MainState:
        if not (0 <= index < len(self._mains)):
            raise KeyError(f"No main at index {index}")
        return self._mains[index]

    def start_main(self, index: int) -> None:
        main = self._main_by_index(index)
        if main.type == "staticfiles":
            main.status = (
                "running"
                if os.path.isdir(self.static_source_dir(main.definition))
                else "stopped"
            )
            self._notify_command(main.node_id, main.status, None)
            return
        fixture_name = main.definition.get("fixture")
        if not isinstance(fixture_name, str):
            raise RuntimeError("main has no fixture (config error)")
        main.status = "starting"
        self._notify_command(main.node_id, "starting", None)
        self.start_fixture(fixture_name, auto_restart=True)
        fixture = self._fixture_state(fixture_name)
        main.status = fixture.status
        main.exit_code = fixture.exit_code
        self._notify_command(main.node_id, main.status, main.exit_code)

    def stop_main(self, index: int, force: bool = False) -> None:
        main = self._main_by_index(index)
        fixture_name = main.definition.get("fixture")
        if isinstance(fixture_name, str):
            self.stop_fixture(fixture_name, force=force)
        main.status = "stopped"
        main.exit_code = None
        self._notify_command(main.node_id, "stopped", None)

    def start(self, dev: bool = False) -> None:
        """Start every main entry, in order.  Never builds."""
        if not self._mains:
            raise RuntimeError("This project has no main entries")
        with self._state_lock:
            self._want_running = True
            self._dev = dev
        self._set_status("loading")
        try:
            self._prepare_dirs()
            for index in range(len(self._mains)):
                self.start_main(index)
        except Exception as exc:
            with self._state_lock:
                self._want_running = False
            self.set_error_state(str(exc))
            self._set_status("stopped")
            raise
        self.set_error_state(None)
        self._set_status("dev" if dev else "running")

    def stop(self) -> None:
        """Stop mains, fixtures and actions; containers are stopped
        (generated) but kept for reuse unless ephemeral."""
        with self._state_lock:
            self._want_running = False
        for index in range(len(self._mains)):
            try:
                self.stop_main(index)
            except Exception:
                logger.debug("Main stop failed", exc_info=True)
        self._stop_all_fixtures()
        # Cancel actions and wait briefly for their threads (their
        # steps release container users as they unwind).
        for state in list(self._actions.values()):
            if state.status == "running":
                state.cancel.set()
                self._kill_state_procs(state)
        for state in list(self._actions.values()):
            thread = state.thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=10)
        self._release_user_state_cleanup()
        self._set_status("stopped")

    def _release_user_state_cleanup(self) -> None:
        """Release every session user once all nodes are stopped."""
        with self._session_lock:
            sessions = list(self._sessions.values())
            self._session_users.clear()
        for session in sessions:
            try:
                session.stop()
            except Exception:
                logger.exception("Failed to stop container session")
        with self._session_lock:
            for session in sessions:
                if session.processed.ephemeral:
                    self._sessions.pop(session.name, None)

    def _sessions_snapshot(self) -> list[ContainerSession]:
        with self._session_lock:
            return list(self._sessions.values())

    def delete_runtime(self) -> None:
        """Stop everything and delete this runtime's containers."""
        self.stop()
        for session in self._sessions_snapshot():
            try:
                session.remove()
            except Exception:
                logger.exception("Failed to remove container session")
        with self._session_lock:
            self._sessions.clear()
            self._session_users.clear()

    def close(self) -> None:
        """Stop everything this runtime started and remove its containers."""
        try:
            self.delete_runtime()
        except Exception:
            logger.exception("Failed to close container runtime")


def cast_spec(spec: object) -> dict:
    return dict(spec) if isinstance(spec, dict) else {}
