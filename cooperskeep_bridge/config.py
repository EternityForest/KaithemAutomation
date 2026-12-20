# SPDX-License-Identifier: GPL-3.0-or-later
"""TOML config shared by the bridge and container apps.

One parser, two modes:

* ``bridge`` (the former test runner): fixtures, test groups,
  actions, pages, runners.  ``[env]`` values are shell commands
  evaluated at load into ``os.environ``.  Commands are trusted input
  executed with ``bash -c``.
* ``container_apps``: fixtures, actions, mains, pages, env-config.
  No shell is ever evaluated: ``[env]`` is a literal table (only
  ``${IMAGE_ARCH}`` may be referenced), global shell env is ignored,
  ``sudo`` is rejected, and every command must resolve to a
  container -- bare-metal execution is not supported there.

Anything may carry a ``container =`` spec: a table, or a string
referencing ``[container.<name>]`` (``"default"`` is the shared
fallback every table merges over).  See
:mod:`cooperskeep_bridge.container` for the spec syntax.

Loading order per file: TOML parse, then relative-path resolution
(container bind sources, page paths, static main dirs) against the
file that declared them, *then* ``include`` deep-merge.  After the
merge: env handling, container-default resolution, runner
resolution and validation, with static dependency (DAG) checks --
so a loaded :class:`Config` needs no further resolution to run.

Commands are strings or ``{cmd = ..., sudo = "root"}`` objects
(bridge only).  Runner templates reference the growing command
with ``%c`` (``[runners.x] cmd = "... %c"``); group commands carry
the ``%f`` file list and ``%sessionid``.
"""

from __future__ import annotations

import copy
import glob
import os
import re
import shlex
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Literal, TypedDict, cast

from .container import (
    CONTAINER_KEYS,
    ContainerError,
    project_name_for,
    validate_container_name,
)

CONFIG_FILENAME = "bridge.toml"
LEGACY_CONFIG_FILENAME = "tests.toml"

ConfigMode = Literal["bridge", "container_apps"]

FIXTURE_KEYS = {
    "depends",
    "run",
    "background",
    "detect",
    "teardown",
    "timeout",
    "detect_timeout",
    "env",
    "ready_wait",
    "container",
}
GROUP_KEYS = {
    "runner",
    "pattern",
    "patterns",
    "run_one",
    "run_many",
    "run",
    "depends",
    "parallel",
    "exclusive",
    "teardown_after",
    "timeout",
    "env",
    "reportlog_file",
    "cleanup",
    "container",
}
COMMAND_KEYS = {"cmd", "sudo"}
ACTION_KEYS = {
    "name",
    "category",
    "description",
    "cmd",
    "run",
    "interactive",
    "background",
    "depends",
    "includes",
    "preconditions",
    "env",
    "timeout",
    "container",
    "dap",
    "launch",
}
PAGE_KEYS = {"page", "path"}
RUNNER_KEYS = {"cmd"}
MAIN_KEYS = {"type", "fixture", "port", "for", "source"}
ENV_CONFIG_KEYS = {"title", "variable", "format", "default", "options"}
MAX_QUOTED = 60  # max chars of a file path shown quote-free in templates
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_EVAL_TIMEOUT = 10.0
_IMAGE_ARCH_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ConfigError(Exception):
    """The TOML config is invalid."""


class CommandSpec(TypedDict, total=False):
    cmd: str
    sudo: str  # only "root" is supported for now


class FixtureDef(TypedDict, total=False):
    depends: list[str]
    run: str | CommandSpec  # inline: runs to completion
    background: str | CommandSpec  # long-lived: kept running
    detect: str | CommandSpec
    teardown: str | CommandSpec
    timeout: float
    detect_timeout: float
    env: dict[str, str]
    ready_wait: str  # shell probe polled in parallel until ready
    container: dict | None  # resolved spec table (None = bare metal)


class GroupDef(TypedDict, total=False):
    runner: str  # resolved template containing %c ("" = no runner)
    pattern: str
    patterns: list[str]
    run_one: str | CommandSpec
    run_many: str | CommandSpec
    run: str | CommandSpec
    depends: list[str]
    parallel: bool
    exclusive: bool
    teardown_after: list[str]
    timeout: float
    env: dict[str, str]
    reportlog_file: str  # JSONL status file; %sessionid expands here
    cleanup: str | CommandSpec  # runs at end of every group session
    container: dict | None


class ActionDef(TypedDict, total=False):
    name: str
    category: str  # "Foo/Bar Baz" nests Foo > Bar Baz in the tree
    description: str
    cmd: str | CommandSpec  # optional when includes= is present
    run: str | CommandSpec  # alias for cmd
    interactive: bool
    background: bool
    depends: list[str]
    # Other actions (by name, or "Category/Name") run before cmd:
    # includes= sequentially with streamed output, preconditions=
    # in parallel with captured output (summary lines only).
    includes: list[str]
    preconditions: list[str]
    env: dict[str, str]
    timeout: float
    container: dict | None
    dap: bool
    launch: dict


class PageDef(TypedDict, total=False):
    page: str  # shortcut path in the tree, e.g. "foo/Bar"
    path: str  # real filesystem path (file or directory) in the repo


MainDef = TypedDict(
    "MainDef",
    {
        "type": str,  # "webserver" | "staticfiles" | "daemon"
        "fixture": str,  # webserver/daemon: fixture to start
        "port": int,  # webserver: host port to proxy to
        "for": str,  # staticfiles: directory to serve
    },
    total=False,
)


class EnvConfigEntryDef(TypedDict, total=False):
    title: str
    variable: str
    format: str
    default: str
    options: list[str]


def command_text(command: str | CommandSpec) -> str:
    """Return the shell text of a command (string or object form)."""
    if isinstance(command, str):
        return command
    return command["cmd"]


def command_sudo(command: str | CommandSpec | None) -> bool:
    """True if the command is an object form requesting sudo."""
    return isinstance(command, dict) and "sudo" in command


# -- DAG helpers (reusable static dependency resolution) ------------------


def topo_order(
    names: list[str],
    deps_of: Callable[[str], list[str]],
    what: str = "dependency",
) -> list[str]:
    """Dependencies-first order of *names*; ConfigError on a cycle."""
    ordered: list[str] = []
    seen: set[str] = set()
    visiting: set[str] = set()

    def visit(name: str, trail: list[str]) -> None:
        if name in seen:
            return
        if name in visiting:
            cycle = " -> ".join([*trail, name])
            raise ConfigError(f"{what} cycle: {cycle}")
        visiting.add(name)
        for dep in deps_of(name):
            visit(dep, [*trail, name])
        visiting.discard(name)
        seen.add(name)
        ordered.append(name)

    for name in names:
        visit(name, [])
    return ordered


def check_cycles(
    names: list[str],
    deps_of: Callable[[str], list[str]],
    what: str = "dependency",
) -> None:
    """Reject dependency cycles among *names* (see :func:`topo_order`)."""
    topo_order(names, deps_of, what)


# -- per-file relative path resolution (before merge) ---------------------


def _is_path_source(source: str) -> bool:
    return source.startswith((".", "~", "/")) or "/" in source


def _absolutize(source: str, base: Path) -> str:
    expanded = Path(source).expanduser()
    if expanded.is_absolute():
        return str(expanded)
    return str((base / expanded).resolve())


def _resolve_volume_source(entry: object, base: Path) -> object:
    if isinstance(entry, str):
        parts = entry.split(":")
        if len(parts) < 2:
            return entry
        source = parts[0]
        if source.startswith("$") or not _is_path_source(source):
            return entry
        parts[0] = _absolutize(source, base)
        return ":".join(parts)
    if isinstance(entry, dict):
        source = entry.get("source")
        if (
            isinstance(source, str)
            and not source.startswith("$")
            and _is_path_source(source)
        ):
            entry = dict(entry)
            entry["source"] = _absolutize(source, base)
        return entry
    return entry


def _resolve_container_paths(spec: object, base: Path) -> None:
    if not isinstance(spec, dict):
        return
    volumes = spec.get("volumes")
    if isinstance(volumes, list):
        spec["volumes"] = [
            _resolve_volume_source(entry, base) for entry in volumes
        ]


def _resolve_file_paths(raw: dict, base: Path) -> None:
    """Absolutize declared paths in one file's raw table (in place)."""
    container = raw.get("container")
    if isinstance(container, dict):
        for spec in container.values():
            _resolve_container_paths(spec, base)
    for section in ("fixtures", "testgroups"):
        table = raw.get(section)
        if isinstance(table, dict):
            for body in table.values():
                if isinstance(body, dict):
                    _resolve_container_paths(body.get("container"), base)
    actions = raw.get("actions")
    if isinstance(actions, list):
        for action in actions:
            if isinstance(action, dict):
                _resolve_container_paths(action.get("container"), base)
    pages = raw.get("pages")
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, dict) and isinstance(page.get("path"), str):
                page["path"] = _absolutize(page["path"], base)
    mains = raw.get("main")
    if isinstance(mains, list):
        for main in mains:
            if not isinstance(main, dict):
                continue
            _resolve_container_paths(main.get("container"), base)
            for key in ("for", "source"):
                value = main.get(key)
                if isinstance(value, str) and value.strip():
                    main[key] = _absolutize(value, base)


class Config:
    """Validated bridge/container-apps config loaded from a TOML file."""

    def __init__(
        self,
        path: Path,
        mode: ConfigMode = "bridge",
        project_name: str | None = None,
    ) -> None:
        self.path = path
        self.root = path.resolve().parent
        self.mode: ConfigMode = mode
        raw = self._load_with_includes(path.resolve(), (), set())
        self._init_from_raw(raw, mode=mode, project_name=project_name)

    @classmethod
    def from_raw(
        cls,
        raw: dict,
        root: Path,
        mode: ConfigMode = "bridge",
        project_name: str | None = None,
    ) -> Config:
        """Build a Config from an already-parsed TOML table (tests)."""
        obj = cls.__new__(cls)
        obj.path = Path(root) / CONFIG_FILENAME
        obj.root = Path(root).resolve()
        obj.mode = mode
        obj._init_from_raw(
            copy.deepcopy(raw), mode=mode, project_name=project_name
        )
        return obj

    def _init_from_raw(
        self,
        raw: dict,
        mode: ConfigMode,
        project_name: str | None,
    ) -> None:
        self.mode = mode
        raw = copy.deepcopy(raw)
        _resolve_file_paths(raw, self.root)
        self.raw = raw
        self.project_name = project_name_for(self.root, project_name)
        self.containers = self._load_containers(raw.get("container"))
        self.runners = self._load_runners(raw.get("runners"))
        # [env]: bridge evaluates shell commands into os.environ;
        # container apps keep literal templates and never evaluate.
        if mode == "bridge":
            self.env: dict[str, str] = self._apply_env(raw.get("env"))
        else:
            self.env = self._literal_env(raw.get("env"))
        self.global_env = self.env
        self.fixtures: dict[str, FixtureDef] = {}
        self.groups: dict[str, GroupDef] = {}
        self.actions: list[ActionDef] = []
        self.pages: list[PageDef] = []
        self.mains: list[MainDef] = []
        self.env_config: list[EnvConfigEntryDef] = []
        self.run_all: list[str] = []
        self._load(raw)

    # -- containers / runners ---------------------------------------------

    def _load_containers(self, value: object) -> dict[str, dict]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ConfigError("[container] must be a table of named specs")
        containers: dict[str, dict] = {}
        for name, spec in value.items():
            if not isinstance(spec, dict):
                raise ConfigError(f"[container.{name}] must be a table")
            _validate_container_spec(spec, f"container.{name}", False)
            containers[name] = spec
        return containers

    def _effective_container(
        self, value: object, where: str, implicit_default: bool = False
    ) -> dict | None:
        """Resolve a string ref / merge over [container.default].

        With ``implicit_default`` (container apps), a missing
        container= falls back to ``[container.default]`` when one
        is declared -- there is no bare-metal execution there.
        """
        if value is None:
            if implicit_default and "default" in self.containers:
                merged = copy.deepcopy(self.containers["default"])
                _validate_container_spec(merged, where, True)
                return merged
            return None
        if isinstance(value, str):
            ref = value.strip()
            named = self.containers.get(ref)
            if named is None:
                raise ConfigError(
                    f"{where}: unknown container reference {value!r} "
                    f"(no [container.{ref}])"
                )
            merged = copy.deepcopy(named)
        elif isinstance(value, dict):
            base = copy.deepcopy(self.containers.get("default", {}))
            merged = _deep_merge(base, copy.deepcopy(value))
        else:
            raise ConfigError(
                f"{where}: container= must be a table or a "
                "[container.<name>] reference string"
            )
        _validate_container_spec(merged, where, True)
        return merged

    def _load_runners(self, value: object) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ConfigError("[runners] must be a table of named templates")
        runners: dict[str, str] = {}
        for name, spec in value.items():
            where = f"runners.{name}"
            if not isinstance(spec, dict):
                raise ConfigError(f"[{where}] must be a table")
            for key in spec:
                if key not in RUNNER_KEYS:
                    raise ConfigError(f"{where}: unknown key: {key!r}")
            cmd = spec.get("cmd")
            if not isinstance(cmd, str) or not cmd.strip():
                raise ConfigError(f"{where}: cmd= is required")
            if "%c" not in cmd:
                raise ConfigError(
                    f"{where}: cmd= must reference the command with %c"
                )
            runners[name] = cmd.strip()
        return runners

    def _resolve_runner(self, value: object, where: str) -> str:
        """Group runner= -> template containing %c ('' = no runner)."""
        if value is None:
            return ""
        if isinstance(value, dict):
            for key in value:
                if key not in RUNNER_KEYS:
                    raise ConfigError(f"{where}.runner: unknown key {key!r}")
            cmd = value.get("cmd")
            if not isinstance(cmd, str) or not cmd.strip():
                raise ConfigError(f"{where}.runner: cmd= is required")
            template = cmd.strip()
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                return ""
            if "%c" in text:
                template = text
            elif text in self.runners:
                template = self.runners[text]
            elif any(ch.isspace() for ch in text):
                # Legacy literal prefix: the command is appended.
                template = text
            else:
                raise ConfigError(
                    f"{where}: unknown runner {value!r} (no [runners.{value}])"
                )
        else:
            raise ConfigError(f"{where}: runner= must be a string or table")
        if "%c" not in template:
            template = f"{template} %c"
        return template

    # -- includes / env ---------------------------------------------------

    @classmethod
    def _load_with_includes(
        cls, path: Path, stack: tuple[Path, ...], seen: set[Path]
    ) -> dict:
        """Load one TOML file, deep-merging its includes under it.

        ``stack`` is the inclusion chain (cycle detection); ``seen``
        holds every file already merged in this load, so a diamond
        (same file reached twice) merges only once. A glob that
        matches the including file itself is skipped, not a cycle.
        Relative paths are resolved per file before merging.
        """
        if path in stack:
            chain = " -> ".join(str(p) for p in (*stack, path))
            raise ConfigError(f"include cycle: {chain}")
        if seen is not None and path in seen:
            return {}
        seen.add(path)
        with path.open("rb") as handle:
            raw: dict = tomllib.load(handle)
        _resolve_file_paths(raw, path.parent)
        includes = raw.pop("include", None)
        merged: dict = {}
        if includes is not None:
            if isinstance(includes, str):
                patterns = [includes]
            elif _str_list(includes):
                patterns = list(includes)
            else:
                raise ConfigError(
                    f"{path}: include must be a string or list of strings"
                )
            for pattern in patterns:
                matches = glob.glob(
                    pattern, root_dir=str(path.parent), recursive=True
                )
                files = []
                for match in sorted(matches):
                    candidate = Path(match)
                    if not candidate.is_absolute():
                        candidate = path.parent / candidate
                    candidate = candidate.resolve()
                    if candidate != path and candidate.is_file():
                        files.append(candidate)
                if not files:
                    raise ConfigError(
                        f"{path}: include pattern matched no files: {pattern!r}"
                    )
                for candidate in files:
                    merged = _deep_merge(
                        merged,
                        cls._load_with_includes(
                            candidate, (*stack, path), seen
                        ),
                    )
        return _deep_merge(merged, raw)

    def _apply_env(self, spec: object) -> dict[str, str]:
        """Evaluate ``[env]`` shell commands into ``os.environ``.

        Sequential: each command runs via ``bash -c`` with the
        config dir as cwd and an env of os.environ plus the values
        evaluated so far, so ``$(...)`` and earlier [env] names
        interpolate. The evaluated values overwrite inherited
        os.environ entries (the config is the trusted source of
        truth, like ``:=`` assignments in the old build files).
        """
        if spec is None:
            return {}
        if not isinstance(spec, dict):
            raise ConfigError("[env] must be a table of NAME = command")
        evaluated: dict[str, str] = {}
        for name, command in spec.items():
            if not _ENV_NAME.match(name):
                raise ConfigError(f"[env] invalid variable name: {name!r}")
            if not isinstance(command, str) or not command.strip():
                raise ConfigError(
                    f"[env] {name}: value must be a non-empty "
                    "shell command string"
                )
            env = dict(os.environ)
            env.update(evaluated)
            try:
                done = subprocess.run(
                    ["/bin/bash", "-c", command],
                    cwd=str(self.root),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=_ENV_EVAL_TIMEOUT,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                raise ConfigError(
                    f"[env] {name}: could not run {command!r}: {error}"
                ) from error
            if done.returncode != 0:
                stderr = done.stderr.decode(errors="replace").strip()
                raise ConfigError(
                    f"[env] {name}: command failed "
                    f"({done.returncode}): {command!r}\n{stderr[-500:]}"
                )
            value = done.stdout.decode(errors="replace").rstrip("\r\n")
            evaluated[name] = value
            os.environ[name] = value
        return evaluated

    def _literal_env(self, spec: object) -> dict[str, str]:
        """Container-apps ``[env]``: literal strings, no evaluation.

        Only ``${IMAGE_ARCH}`` may be referenced; expansion happens
        per container image at runtime.
        """
        if spec is None:
            return {}
        if not isinstance(spec, dict):
            raise ConfigError("[env] must be a table of NAME = value")
        env: dict[str, str] = {}
        for name, value in spec.items():
            if not _ENV_NAME.match(name):
                raise ConfigError(f"[env] invalid variable name: {name!r}")
            if not isinstance(value, str):
                raise ConfigError(f"[env] {name}: value must be a string")
            for match in _IMAGE_ARCH_VAR_RE.finditer(value):
                if match.group(1) != "IMAGE_ARCH":
                    raise ConfigError(
                        f"[env] {name}: unknown variable "
                        f"'${{{match.group(1)}}}' (only IMAGE_ARCH "
                        "is predefined; host variables belong in "
                        "container.environment)"
                    )
            env[name] = value
        return env

    # -- loading / validation -------------------------------------------

    def _load(self, raw: dict) -> None:
        allowed = {
            "fixtures",
            "testgroups",
            "run_all",
            "actions",
            "pages",
            "env",
            "env-config",
            "runners",
            "container",
            "main",
        }
        for key in raw:
            if key not in allowed:
                raise ConfigError(f"unknown top-level key: {key!r}")
            if self.mode == "container_apps" and key in (
                "testgroups",
                "run_all",
            ):
                raise ConfigError(
                    f"top-level key {key!r} is not supported in container apps"
                )
        self.fixtures = cast(
            "dict[str, FixtureDef]",
            self._section(raw.get("fixtures", {}), FIXTURE_KEYS, "fixtures"),
        )
        self.groups = cast(
            "dict[str, GroupDef]",
            self._section(raw.get("testgroups", {}), GROUP_KEYS, "testgroups"),
        )
        run_all = raw.get("run_all", [])
        if not isinstance(run_all, list) or not _str_list(run_all):
            raise ConfigError("run_all must be a list of group names")
        self.run_all = list(run_all)
        for name in self.run_all:
            if name not in self.groups:
                raise ConfigError(f"run_all references unknown group: {name!r}")
        for name, fixture in self.fixtures.items():
            self._validate_fixture(name, fixture)
        for name, group in self.groups.items():
            self._validate_group(name, group)
        self.actions = self._load_actions(raw.get("actions", []))
        self.pages = self._load_pages(raw.get("pages", []))
        self.mains = self._load_mains(raw.get("main", []))
        self.env_config = self._load_env_config(raw.get("env-config", []))
        self._check_cycles()

    def _validate_action(self, index: int, action: ActionDef) -> None:
        where = f"actions[{index}]"
        for key in action:
            if key not in ACTION_KEYS:
                raise ConfigError(f"{where}: unknown key: {key!r}")
        name = action.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{where}: name= is required")
        includes = _as_list(action.get("includes"), "includes")
        action["includes"] = includes
        preconditions = _as_list(action.get("preconditions"), "preconditions")
        action["preconditions"] = preconditions
        command = action.get("cmd", action.get("run"))
        if command is None:
            if not includes:
                raise ConfigError(
                    f"{where} ({name}): cmd= or run= is required "
                    "(unless includes= composes other actions)"
                )
        else:
            _validate_command(command, f"{where} ({name}).cmd")
            action["cmd"] = command
            action.pop("run", None)
        category = action.get("category", "")
        if not isinstance(category, str):
            raise ConfigError(
                f"{where} ({name}): category= must be a "
                "string like 'Foo/Bar Baz'"
            )
        action["category"] = category.strip(" /")
        description = action.get("description", "")
        if not isinstance(description, str):
            raise ConfigError(
                f"{where} ({name}): description= must be a string"
            )
        action["description"] = description
        interactive = action.get("interactive", False)
        if not isinstance(interactive, bool):
            raise ConfigError(f"{where} ({name}): interactive= must be a bool")
        action["interactive"] = interactive
        background = action.get("background", False)
        if not isinstance(background, bool):
            raise ConfigError(f"{where} ({name}): background= must be a bool")
        action["background"] = background
        dap = action.get("dap", False)
        if not isinstance(dap, bool):
            raise ConfigError(f"{where} ({name}): dap= must be a bool")
        action["dap"] = dap
        launch = action.get("launch")
        if launch is not None:
            if not dap:
                raise ConfigError(
                    f"{where} ({name}): launch= only applies with dap= true"
                )
            if not isinstance(launch, dict):
                raise ConfigError(f"{where} ({name}): launch= must be a table")
        if interactive and (includes or preconditions):
            raise ConfigError(
                f"{where} ({name}): interactive= cannot be combined "
                "with includes=/preconditions= (composition runs "
                "as pipes; split the steps into separate actions)"
            )
        depends = _as_list(action.get("depends"), "depends")
        action["depends"] = depends
        for dep in depends:
            if dep not in self.fixtures:
                raise ConfigError(f"{where} ({name}): unknown fixture: {dep!r}")
        if "env" in action and not _str_dict(action["env"]):
            raise ConfigError(f"{where} ({name}): env must be strings")
        container = self._effective_container(
            action.get("container"),
            f"{where} ({name})",
            implicit_default=self.mode == "container_apps",
        )
        action["container"] = container
        _check_sudo_container(
            [action.get("cmd")] if command is not None else [],
            container,
            f"{where} ({name})",
        )
        if (
            self.mode == "container_apps"
            and container is None
            and command is not None
        ):
            raise ConfigError(
                f"{where} ({name}): container= is required in "
                "container apps (bare-metal commands are not supported)"
            )

    def _load_actions(self, value: object) -> list[ActionDef]:
        if not isinstance(value, list):
            raise ConfigError("[[actions]] must be a list of tables")
        actions: list[ActionDef] = []
        seen: set[tuple[str, str]] = set()
        for index, raw_action in enumerate(value):
            if not isinstance(raw_action, dict):
                raise ConfigError(f"actions[{index}] must be a table")
            action = cast("ActionDef", raw_action)
            self._validate_action(index, action)
            key = (action.get("category", ""), action["name"])
            if key in seen:
                raise ConfigError(f"duplicate action: {key[0]}/{key[1]}")
            seen.add(key)
            actions.append(action)
        self._validate_action_refs(actions)
        return actions

    @staticmethod
    def action_suffix(action: ActionDef) -> str:
        """``Category/Name`` (or bare name) identifying an action.

        This is the form ``includes=``/``preconditions=`` refs use
        to disambiguate same-named actions in different categories.
        """
        category = action.get("category", "")
        name = action["name"]
        return f"{category}/{name}" if category else name

    def resolve_action_ref(self, ref: str) -> ActionDef:
        """Resolve an includes=/preconditions= reference to its action.

        An exact ``Category/Name`` suffix matches first (the bare
        name for an uncategorized action); otherwise a bare name
        must match exactly one action. ``action:…`` ids also work.
        """
        return self._resolve_action_ref(self.actions, ref)

    @staticmethod
    def _resolve_action_ref(actions: list[ActionDef], ref: str) -> ActionDef:
        key = ref.removeprefix("action:")
        full = [a for a in actions if Config.action_suffix(a) == key]
        if len(full) == 1:
            return full[0]
        bare = [a for a in actions if a["name"] == key]
        if len(bare) == 1:
            return bare[0]
        if len(bare) > 1:
            matches = ", ".join(Config.action_suffix(a) for a in bare)
            raise ConfigError(
                f"ambiguous action ref {ref!r} (matches: {matches}); "
                "use the Category/Name form"
            )
        raise ConfigError(f"unknown action ref: {ref!r}")

    def _validate_action_refs(self, actions: list[ActionDef]) -> None:
        """Resolve every includes/preconditions ref; reject cycles."""
        index_of = {id(a): i for i, a in enumerate(actions)}

        def targets(action: ActionDef) -> list[ActionDef]:
            where = f"action {self.action_suffix(action)!r}"
            resolved: list[ActionDef] = []
            for key in ("includes", "preconditions"):
                for ref in action.get(key, []):
                    try:
                        resolved.append(self._resolve_action_ref(actions, ref))
                    except ConfigError as error:
                        raise ConfigError(f"{where} {key}=: {error}") from error
            return resolved

        edges = {
            str(i): [str(index_of[id(t)]) for t in targets(a)]
            for i, a in enumerate(actions)
        }
        try:
            topo_order(
                [str(i) for i in range(len(actions))],
                lambda name: edges[name],
                "action dependency",
            )
        except ConfigError as error:
            labels = {
                str(i): self.action_suffix(a) for i, a in enumerate(actions)
            }
            message = str(error)
            for number, label in labels.items():
                message = re.sub(rf"\b{number}\b", label, message)
            raise ConfigError(message) from error

    @staticmethod
    def action_id(action: ActionDef) -> str:
        """Stable node id for an action definition."""
        category = action.get("category", "")
        name = action["name"]
        suffix = f"{category}/{name}" if category else name
        return f"action:{suffix}"

    @staticmethod
    def action_parts(action: ActionDef) -> list[str]:
        """Category path parts plus the action name."""
        category = action.get("category", "").strip(" /")
        parts = [p.strip() for p in category.split("/") if p.strip()]
        return [*parts, action["name"]]

    @staticmethod
    def slugify(text: str) -> str:
        """Slug one path segment: ``[a-z0-9]`` words joined by ``-``."""
        words = re.findall(r"[a-z0-9]+", text.lower())
        return "-".join(words)

    @classmethod
    def cli_action_path(cls, action: ActionDef) -> str:
        """Canonical ``ckbridge`` path for an action (full category)."""
        slug = "/".join(cls.slugify(p) for p in cls.action_parts(action))
        return f"actions/{slug}" if slug else "actions"

    @classmethod
    def resolve_cli_action(
        cls, actions: list[ActionDef], ref: str
    ) -> ActionDef:
        """Resolve a ``ckbridge actions/<...>`` path to an action.

        Accepts the canonical full-category slug path, a shortened
        form (any unique suffix of the canonical path, e.g.
        ``docker/create-buildx-builder``), or a bare slug/name.
        Raises ConfigError on unknown or ambiguous refs.
        """
        path = ref.removeprefix("actions/").strip("/")
        if not path:
            raise ConfigError("actions/ path needs an action name")
        folded = "/".join(
            cls.slugify(seg) for seg in path.split("/") if seg.strip()
        )
        slug_of = {
            id(a): "/".join(cls.slugify(p) for p in cls.action_parts(a))
            for a in actions
        }
        exact = [a for a in actions if slug_of[id(a)] == folded]
        if len(exact) == 1:
            return exact[0]
        suffix = [
            a
            for a in actions
            if slug_of[id(a)] == folded or slug_of[id(a)].endswith("/" + folded)
        ]
        if len(suffix) == 1:
            return suffix[0]
        if len(suffix) > 1:
            matches = ", ".join(cls.cli_action_path(a) for a in suffix)
            raise ConfigError(
                f"ambiguous actions/ path {ref!r} (matches: {matches}); "
                "use the full canonical path"
            )
        raise ConfigError(f"unknown actions/ path: {ref!r}")

    def _load_pages(self, value: object) -> list[PageDef]:
        if not isinstance(value, list):
            raise ConfigError("[[pages]] must be a list of tables")
        pages: list[PageDef] = []
        seen: set[str] = set()
        for index, raw_page in enumerate(value):
            where = f"pages[{index}]"
            if not isinstance(raw_page, dict):
                raise ConfigError(f"{where} must be a table")
            for key in raw_page:
                if key not in PAGE_KEYS:
                    raise ConfigError(f"{where}: unknown key: {key!r}")
            page_path = raw_page.get("page")
            fs_path = raw_page.get("path")
            if not isinstance(page_path, str) or not page_path.strip():
                raise ConfigError(f"{where}: page= is required")
            if not isinstance(fs_path, str) or not fs_path.strip():
                raise ConfigError(f"{where} ({page_path}): path= is required")
            normalized = "/".join(
                part.strip()
                for part in page_path.strip(" /").split("/")
                if part.strip()
            )
            if not normalized:
                raise ConfigError(f"{where}: page= must name a page")
            if normalized in seen:
                raise ConfigError(f"duplicate page: {normalized!r}")
            seen.add(normalized)
            pages.append(
                {
                    "page": normalized,
                    "path": fs_path.strip(),
                }
            )
        return pages

    def _load_mains(self, value: object) -> list[MainDef]:
        if not isinstance(value, list):
            raise ConfigError("[[main]] must be a list of tables")
        mains: list[MainDef] = []
        web_exposed = 0
        for index, raw_main in enumerate(value):
            where = f"main[{index}]"
            if not isinstance(raw_main, dict):
                raise ConfigError(f"{where} must be a table")
            for key in raw_main:
                if key not in MAIN_KEYS:
                    raise ConfigError(f"{where}: unknown key: {key!r}")
            main_type = raw_main.get("type")
            if not isinstance(main_type, str) or not main_type.strip():
                raise ConfigError(f"{where}: type= is required")
            main_type = main_type.strip()
            if main_type == "static":
                main_type = "staticfiles"
            if main_type not in ("webserver", "staticfiles", "daemon"):
                raise ConfigError(
                    f"{where}: type must be 'webserver', "
                    f"'staticfiles' or 'daemon', got {main_type!r}"
                )
            fixture = raw_main.get("fixture")
            port = raw_main.get("port")
            for_dir = raw_main.get("for", raw_main.get("source"))
            if (
                "for" in raw_main
                and "source" in raw_main
                and raw_main["for"] != raw_main["source"]
            ):
                raise ConfigError(f"{where}: for= and source= disagree")
            main: dict = {"type": main_type}
            if main_type in ("webserver", "daemon"):
                if not isinstance(fixture, str) or not fixture.strip():
                    raise ConfigError(
                        f"{where} ({main_type}): fixture= is required"
                    )
                if fixture.strip() not in self.fixtures:
                    raise ConfigError(
                        f"{where} ({main_type}): unknown fixture: {fixture!r}"
                    )
                main["fixture"] = fixture.strip()
                if for_dir is not None:
                    raise ConfigError(
                        f"{where} ({main_type}): for= is only valid "
                        "for staticfiles mains"
                    )
            else:
                if fixture is not None or port is not None:
                    raise ConfigError(
                        f"{where} (staticfiles): fixture=/port= apply "
                        "to webserver mains, not staticfiles"
                    )
                if not isinstance(for_dir, str) or not for_dir.strip():
                    raise ConfigError(
                        f"{where} (staticfiles): for= is required"
                    )
                main["for"] = for_dir.strip()
            if main_type == "webserver":
                if (
                    isinstance(port, bool)
                    or not isinstance(port, int)
                    or not (1 <= port <= 65535)
                ):
                    raise ConfigError(
                        f"{where} (webserver): port= must be an "
                        "integer in 1..65535"
                    )
                main["port"] = port
            elif port is not None:
                raise ConfigError(
                    f"{where} ({main_type}): port= is only valid "
                    "for webserver mains"
                )
            if main_type in ("webserver", "staticfiles"):
                web_exposed += 1
            mains.append(cast("MainDef", main))
        if web_exposed > 1:
            raise ConfigError(
                "at most one web-exposed [[main]] (webserver or "
                "staticfiles) is allowed"
            )
        return mains

    def _load_env_config(self, value: object) -> list[EnvConfigEntryDef]:
        if not isinstance(value, list):
            raise ConfigError(
                "'env-config' must be an array of [[env-config]] tables"
            )
        entries: list[EnvConfigEntryDef] = []
        seen: set[str] = set()
        for index, item in enumerate(value):
            where = f"env-config[{index}]"
            if not isinstance(item, dict):
                raise ConfigError(f"{where} must be a table")
            for key in item:
                if key not in ENV_CONFIG_KEYS:
                    raise ConfigError(f"{where}: unknown key: {key!r}")
            title = item.get("title")
            variable = item.get("variable")
            env_format = item.get("format")
            for field, field_value in (
                ("title", title),
                ("variable", variable),
                ("format", env_format),
            ):
                if not isinstance(field_value, str) or not field_value.strip():
                    raise ConfigError(f"{where}.{field} is required")
            variable = str(variable).strip()
            if not _ENV_NAME.match(variable):
                raise ConfigError(
                    f"{where}.variable {variable!r} is not a valid "
                    "environment variable name"
                )
            if variable in seen:
                raise ConfigError(
                    f"{where}.variable duplicates the variable {variable!r}"
                )
            seen.add(variable)
            default = item.get("default", "")
            if not isinstance(default, str):
                raise ConfigError(f"{where}.default must be a string")
            options: list[str] = []
            if "options" in item:
                raw_options = item["options"]
                if not _str_list(raw_options):
                    raise ConfigError(
                        f"{where}.options must be a list of strings"
                    )
                options = [str(o).strip() for o in raw_options]
            if str(env_format).strip() == "enum":
                if not options:
                    raise ConfigError(
                        f"{where}.options is only populated for "
                        "format 'enum' and is required there"
                    )
            elif "options" in item:
                raise ConfigError(
                    f"{where}.options is only valid for format 'enum'"
                )
            entries.append(
                {
                    "title": str(title).strip(),
                    "variable": variable,
                    "format": str(env_format).strip(),
                    "default": default,
                    "options": options,
                }
            )
        return entries

    @staticmethod
    def page_id(page: PageDef) -> str:
        """Stable node id for a help page definition."""
        return f"page:{page['page']}"

    @staticmethod
    def page_parts(page: PageDef) -> list[str]:
        """Shortcut path parts plus nothing else (leaf is last part)."""
        return [p for p in page["page"].split("/") if p]

    def page_fs_path(self, page: PageDef) -> Path:
        """Real filesystem path for a page (file or directory)."""
        candidate = Path(page["path"])
        if not candidate.is_absolute():
            candidate = self.root / candidate
        return candidate

    def resolve_page_file(self, page: PageDef) -> Path | None:
        """Markdown file to show: the file itself, or index.md in a dir.

        Returns None when the path is a directory without index.md
        (clicking does nothing) or does not exist.
        """
        fs_path = self.page_fs_path(page)
        if fs_path.is_file():
            return fs_path
        if fs_path.is_dir():
            index = fs_path / "index.md"
            return index if index.is_file() else None
        return None

    @staticmethod
    def _section(
        value: object, allowed: set[str], section: str
    ) -> dict[str, dict]:
        if not isinstance(value, dict):
            raise ConfigError(f"[{section}] must be a table")
        for name, body in value.items():
            if not isinstance(body, dict):
                raise ConfigError(f"[{section}.{name}] must be a table")
            for key in body:
                if key not in allowed:
                    raise ConfigError(
                        f"[{section}.{name}] unknown key: {key!r}"
                    )
        return value

    def _validate_fixture(self, name: str, fixture: FixtureDef) -> None:
        depends = _as_list(fixture.get("depends"), "depends")
        fixture["depends"] = depends
        for dep in depends:
            if dep not in self.fixtures:
                raise ConfigError(
                    f"[fixtures.{name}] unknown dependency: {dep!r}"
                )
        for key in ("run", "background", "detect", "teardown"):
            if key in fixture:
                _validate_command(fixture[key], f"fixtures.{name}.{key}")
        if "ready_wait" in fixture:
            _validate_command(
                fixture["ready_wait"], f"fixtures.{name}.ready_wait"
            )
        has_run = "run" in fixture
        has_bg = "background" in fixture
        if has_run and has_bg:
            raise ConfigError(
                f"[fixtures.{name}] give run= (inline) OR "
                "background= (long-lived), not both"
            )
        if (
            has_bg
            and "detect" not in fixture
            and "container" not in fixture
            and not (
                self.mode == "container_apps" and "default" in self.containers
            )
        ):
            # A container/ready_wait fixture knows readiness without
            # detect= (container running / probe inside it).
            raise ConfigError(
                f"[fixtures.{name}] background= requires detect= "
                "(how would we know it is ready?)"
            )
        if "env" in fixture and not _str_dict(fixture["env"]):
            raise ConfigError(f"[fixtures.{name}] env must be strings")
        container = self._effective_container(
            fixture.get("container"),
            f"[fixtures.{name}]",
            implicit_default=self.mode == "container_apps",
        )
        fixture["container"] = container
        if container is not None:
            if "detect" in fixture:
                raise ConfigError(
                    f"[fixtures.{name}] detect= cannot be combined "
                    "with container= (there is no host process to "
                    "probe; use ready_wait= inside the container)"
                )
            if "teardown" in fixture:
                raise ConfigError(
                    f"[fixtures.{name}] teardown= cannot be combined "
                    "with container= (shutdown is generated from "
                    "the container spec)"
                )
            _check_sudo_container(
                [
                    fixture[key]
                    for key in ("run", "background", "ready_wait")
                    if key in fixture
                ],
                container,
                f"[fixtures.{name}]",
            )
        elif self.mode == "container_apps":
            raise ConfigError(
                f"[fixtures.{name}] container= is required in "
                "container apps (bare-metal commands are not supported)"
            )

    def _validate_group(self, name: str, group: GroupDef) -> None:
        depends = _as_list(group.get("depends"), "depends")
        group["depends"] = depends
        for dep in depends:
            if dep not in self.fixtures:
                raise ConfigError(
                    f"[testgroups.{name}] unknown fixture: {dep!r}"
                )
        after = _as_list(group.get("teardown_after"), "teardown_after")
        group["teardown_after"] = after
        for dep in after:
            if dep not in self.fixtures:
                raise ConfigError(
                    f"[testgroups.{name}] teardown_after unknown "
                    f"fixture: {dep!r}"
                )
        pattern = group.get("pattern")
        patterns = group.get("patterns")
        if pattern is not None and patterns is not None:
            raise ConfigError(
                f"[testgroups.{name}] give pattern= or patterns=, not both"
            )
        if patterns is not None and not _str_list(patterns):
            raise ConfigError(
                f"[testgroups.{name}] patterns= must be a list of strings"
            )
        for key in ("run_one", "run_many", "run", "cleanup"):
            if key in group:
                _validate_command(group[key], f"testgroups.{name}.{key}")
        reportlog = group.get("reportlog_file")
        if reportlog is not None and (
            not isinstance(reportlog, str) or not reportlog.strip()
        ):
            raise ConfigError(
                f"[testgroups.{name}] reportlog_file= must be a "
                "non-empty path string"
            )
        if (
            "run" not in group
            and "run_one" not in group
            and "run_many" not in group
        ):
            raise ConfigError(
                f"[testgroups.{name}] needs run_one=, run_many= or run="
            )
        if "env" in group and not _str_dict(group["env"]):
            raise ConfigError(f"[testgroups.{name}] env must be strings")
        group["runner"] = self._resolve_runner(
            group.get("runner"), f"[testgroups.{name}]"
        )
        container = self._effective_container(
            group.get("container"), f"[testgroups.{name}]"
        )
        group["container"] = container
        _check_sudo_container(
            [
                group[key]
                for key in ("run_one", "run_many", "run", "cleanup")
                if key in group
            ],
            container,
            f"[testgroups.{name}]",
        )

    def _check_cycles(self) -> None:
        check_cycles(
            list(self.fixtures),
            lambda name: list(self.fixtures[name].get("depends", [])),
            "dependency",
        )

    # -- queries ----------------------------------------------------------

    @staticmethod
    def find_config(start: Path | None = None) -> Config:
        """Load bridge.toml from start dir or cwd, walking up parents.

        A legacy ``tests.toml`` in the same directory is accepted
        when no ``bridge.toml`` is present there.
        """
        here = (start or Path.cwd()).resolve()
        for directory in (here, *here.parents):
            for filename in (CONFIG_FILENAME, LEGACY_CONFIG_FILENAME):
                candidate = directory / filename
                if candidate.is_file():
                    return Config(candidate)
        raise ConfigError(f"no {CONFIG_FILENAME} found from {here} upward")

    def fixture_order(self, names: list[str]) -> list[str]:
        """Topological order (dependencies first) of fixture names."""
        return topo_order(
            names,
            lambda name: list(self.fixtures[name].get("depends", [])),
            "dependency",
        )

    def needed_fixtures(self, group_names: list[str]) -> list[str]:
        """All fixtures the given groups (transitively) depend on."""
        wanted: list[str] = []
        for group in group_names:
            wanted.extend(self.groups[group].get("depends", []))
        return self.fixture_order(wanted)

    def group_files(self, group: GroupDef) -> list[str]:
        """Repo-relative files matched by the group's pattern(s)."""
        patterns: list[str] = []
        if "pattern" in group:
            patterns = [group["pattern"]]
        elif "patterns" in group:
            patterns = list(group["patterns"])
        files: list[str] = []
        for pattern in patterns:
            matches = glob.glob(pattern, root_dir=self.root, recursive=True)
            for match in sorted(matches):
                rel = Path(match).as_posix()
                if rel not in files:
                    files.append(rel)
        return files

    def expand(
        self,
        template: str | CommandSpec,
        group: GroupDef,
        files: list[str] | None = None,
        sessionid: str = "",
    ) -> str:
        """Expand a group command through its runner template.

        ``%f`` expands to the shlex-quoted file list, ``%s`` and
        ``%sessionid`` to the per-run session id, ``%%`` to a
        literal ``%``.  The expanded command is then substituted
        for ``%c`` in the group's runner template (see
        :meth:`_resolve_runner`); with no runner the command stands
        alone.
        """
        text = command_text(template)
        files = files or []
        quoted = " ".join(shlex.quote(name) for name in files)
        out: list[str] = []
        index = 0
        while index < len(text):
            char = text[index]
            if char == "%" and index + 1 < len(text):
                nxt = text[index + 1]
                if nxt == "%":
                    out.append("%")
                    index += 2
                    continue
                if nxt == "f":
                    out.append(quoted)
                    index += 2
                    continue
                if text.startswith("sessionid", index + 1):
                    out.append(sessionid)
                    index += 1 + len("sessionid")
                    continue
                if nxt == "s":
                    out.append(sessionid)
                    index += 2
                    continue
            out.append(char)
            index += 1
        result = "".join(out).strip()
        runner = group.get("runner", "")
        if runner:
            before, sep, after = runner.partition("%c")
            if sep:
                result = f"{before}{result}{after}".strip()
            else:  # pragma: no cover - templates always carry %c
                result = f"{runner} {result}".strip()
        return result

    @staticmethod
    def expand_file(path: str, sessionid: str) -> str:
        """Expand %sessionid/%s in a plain path (reportlog_file)."""
        return path.replace("%sessionid", sessionid).replace("%s", sessionid)


def _deep_merge(base: dict, overlay: dict) -> dict:
    """Merge ``overlay`` onto ``base`` for include composition.

    Dicts merge recursively, lists concatenate, and any other
    value in ``overlay`` (the including/later file) wins. Neither
    input is mutated.
    """
    merged = copy.deepcopy(base)
    for key, value in overlay.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(existing, value)
        elif isinstance(existing, list) and isinstance(value, list):
            merged[key] = existing + copy.deepcopy(value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _str_list(value: object) -> bool:
    return isinstance(value, list) and all(
        isinstance(item, str) for item in value
    )


def _str_dict(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, str)
        for key, item in value.items()
    )


def _as_list(value: object, key: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if _str_list(value):
        return [str(item) for item in cast("list[object]", value)]
    raise ConfigError(f"{key}= must be a string or list of strings")


def _validate_command(command: object, where: str) -> None:
    if isinstance(command, str):
        if not command.strip():
            raise ConfigError(f"{where}: empty command")
        return
    if isinstance(command, dict):
        for key in command:
            if key not in COMMAND_KEYS:
                raise ConfigError(f"{where}: unknown key {key!r}")
        text = command.get("cmd")
        if not isinstance(text, str) or not text.strip():
            raise ConfigError(f"{where}: object command needs cmd=")
        sudo = command.get("sudo")
        if sudo is not None and sudo != "root":
            raise ConfigError(f"{where}: sudo must be 'root', got {sudo!r}")
        return
    raise ConfigError(f"{where}: command must be a string or object")


def _check_sudo_container(
    commands: list, container: dict | None, where: str
) -> None:
    if container is None:
        return
    for command in commands:
        if command_sudo(command):
            raise ConfigError(
                f"{where}: sudo cannot be combined with container= "
                "(containers run as the host user, without sudo)"
            )


def _validate_container_spec(
    spec: dict, where: str, require_image: bool
) -> None:
    for key in spec:
        if key not in CONTAINER_KEYS:
            raise ConfigError(f"{where}: unknown container key: {key!r}")
    image = spec.get("image")
    if require_image and (not isinstance(image, str) or not image.strip()):
        raise ConfigError(f"{where}: container image= is required")
    if image is not None and (not isinstance(image, str) or not image.strip()):
        raise ConfigError(f"{where}: container image= must be a string")
    name = spec.get("name")
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{where}: container name= must be a string")
        # Names containing ${VAR} are validated after expansion.
        if "${" not in name and "$" not in name:
            try:
                validate_container_name(name)
            except ContainerError as error:
                raise ConfigError(f"{where}: {error}") from error
    ephemeral = spec.get("ephemeral")
    if ephemeral is not None and not isinstance(ephemeral, bool):
        raise ConfigError(f"{where}: container ephemeral= must be a bool")
    modes = {
        str(spec[key]).strip()
        for key in ("network_mode", "network")
        if spec.get(key) is not None
    }
    if len(modes) > 1:
        raise ConfigError(f"{where}: network_mode= and network= disagree")
    for key in ("network_mode", "network"):
        value = spec.get(key)
        if value is not None and (
            not isinstance(value, str) or not value.strip()
        ):
            raise ConfigError(f"{where}: container {key}= must be a string")
    volumes = spec.get("volumes")
    if volumes is not None:
        if not isinstance(volumes, list):
            raise ConfigError(f"{where}: container volumes= must be a list")
        for entry in volumes:
            if isinstance(entry, str):
                if not entry.strip():
                    raise ConfigError(f"{where}: empty volume entry")
            elif isinstance(entry, dict):
                unknown = set(entry) - {"type", "source", "target", "read_only"}
                if unknown:
                    raise ConfigError(
                        f"{where}: unknown volume keys {sorted(unknown)}"
                    )
                vtype = entry.get("type", "volume")
                if vtype not in ("bind", "volume", "tmpfs"):
                    raise ConfigError(
                        f"{where}: unsupported volume type {vtype!r}"
                    )
                if not isinstance(entry.get("target"), str):
                    raise ConfigError(f"{where}: volume needs a target")
                if "read_only" in entry and not isinstance(
                    entry["read_only"], bool
                ):
                    raise ConfigError(
                        f"{where}: volume read_only= must be a bool"
                    )
            else:
                raise ConfigError(f"{where}: invalid volume {entry!r}")
    ports = spec.get("ports")
    if ports is not None:
        if not isinstance(ports, list):
            raise ConfigError(f"{where}: container ports= must be a list")
        for entry in ports:
            if isinstance(entry, bool) or not isinstance(
                entry, (str, int, dict)
            ):
                raise ConfigError(f"{where}: invalid port {entry!r}")
            if isinstance(entry, dict):
                unknown = set(entry) - {
                    "target",
                    "published",
                    "host_ip",
                    "protocol",
                }
                if unknown:
                    raise ConfigError(
                        f"{where}: unknown port keys {sorted(unknown)}"
                    )
                if "target" not in entry:
                    raise ConfigError(f"{where}: port needs a target")
    cap_add = spec.get("cap_add")
    if cap_add is not None and not _str_list(cap_add):
        raise ConfigError(f"{where}: container cap_add= must be strings")
    group_add = spec.get("group_add")
    if group_add is not None and (
        not isinstance(group_add, list)
        or any(
            isinstance(g, bool) or not isinstance(g, (str, int))
            for g in group_add
        )
    ):
        raise ConfigError(
            f"{where}: container group_add= must be strings or ints"
        )
    ulimit = spec.get("ulimit")
    if ulimit is not None:
        if isinstance(ulimit, dict):
            for key, value in ulimit.items():
                if not isinstance(key, str):
                    raise ConfigError(f"{where}: invalid ulimit {key!r}")
                if isinstance(value, dict):
                    unknown = set(value) - {"soft", "hard"}
                    if unknown:
                        raise ConfigError(
                            f"{where}: ulimit {key} unknown keys "
                            f"{sorted(unknown)}"
                        )
                elif not isinstance(value, int) or isinstance(value, bool):
                    raise ConfigError(
                        f"{where}: ulimit {key} must be an int or "
                        "{soft=, hard=} table"
                    )
        elif isinstance(ulimit, list):
            if not _str_list(ulimit) or any("=" not in u for u in ulimit):
                raise ConfigError(
                    f"{where}: ulimit list entries must look like "
                    "'nofile=1024:1024'"
                )
        else:
            raise ConfigError(
                f"{where}: container ulimit= must be a table or list"
            )
    environment = spec.get("environment")
    if environment is not None:
        if not isinstance(environment, dict):
            raise ConfigError(
                f"{where}: container environment= must be a table"
            )
        for key, value in environment.items():
            if not isinstance(key, str) or not _ENV_NAME.match(key):
                raise ConfigError(f"{where}: invalid environment name {key!r}")
            if value is None:
                continue
            if isinstance(value, bool):
                environment[key] = "true" if value else "false"
            elif isinstance(value, int):
                environment[key] = str(value)
            elif not isinstance(value, str):
                raise ConfigError(
                    f"{where}: environment {key} must be a string"
                )
    working_dir = spec.get("working_dir")
    if working_dir is not None and (
        not isinstance(working_dir, str)
        or not working_dir.strip().startswith("/")
    ):
        raise ConfigError(
            f"{where}: container working_dir= must be an absolute path"
        )
