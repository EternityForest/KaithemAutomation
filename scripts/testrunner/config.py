# SPDX-License-Identifier: GPL-3.0-or-later
"""TOML config for the test runner: fixtures, test groups, schema.

The TOML file is *trusted input*: command strings are executed with
``bash -c``.  Nothing here sanitizes commands; the file is meant to be
committed next to the tests it runs.

A command is either a plain string, or an object for privileged steps::

    run = { cmd = "bash scripts/setup.sh", sudo = "root" }

``sudo = "root"`` runs the command via ``sudo -S``; the password is fed on
stdin from a provider callback (see engine.SudoPasswordProvider) and kept
only in RAM.  It is never written to a file or echoed to a log.

Template substitution in group commands: ``%r`` = runner wrapper,
``%f`` = file(s) (``shlex.quote``d), ``%%`` = literal ``%``.

Two top-level composition features, resolved before validation:

* ``include = ["more/*.toml", ...]`` -- files (globbed relative to
  the including file) deep-merged under the including file: dicts
  merge recursively, lists concatenate, scalars are overridden by
  the including file / later includes.
* ``[env] NAME = "shell command"`` -- each value is run with
  ``bash -c`` at load (cwd = config dir, env = os.environ plus the
  entries evaluated so far, so ``$()`` and earlier names work);
  its stdout becomes the value and is put in ``os.environ``, so it
  applies to every command the runner spawns. Per-fixture/group/
  action ``env`` still overrides it for that command.
"""

import copy
import glob
import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path
from typing import TypedDict, cast

CONFIG_FILENAME = "tests.toml"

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
}
COMMAND_KEYS = {"cmd", "sudo"}
ACTION_KEYS = {
    "name",
    "category",
    "description",
    "cmd",
    "run",
    "interactive",
    "depends",
    "includes",
    "preconditions",
    "env",
    "timeout",
}
PAGE_KEYS = {"page", "path"}
MAX_QUOTED = 60  # max chars of a file path shown quote-free in templates
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_EVAL_TIMEOUT = 10.0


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


class GroupDef(TypedDict, total=False):
    runner: str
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


class ActionDef(TypedDict, total=False):
    name: str
    category: str  # "Foo/Bar Baz" nests Foo > Bar Baz in the tree
    description: str
    cmd: str | CommandSpec  # optional when includes= is present
    run: str | CommandSpec  # alias for cmd
    interactive: bool
    depends: list[str]
    # Other actions (by name, or "Category/Name") run before cmd:
    # includes= sequentially with streamed output, preconditions=
    # in parallel with captured output (summary lines only).
    includes: list[str]
    preconditions: list[str]
    env: dict[str, str]
    timeout: float


class PageDef(TypedDict, total=False):
    page: str  # shortcut path in the tree, e.g. "foo/Bar"
    path: str  # real filesystem path (file or directory) in the repo


def command_text(command: str | CommandSpec) -> str:
    """Return the shell text of a command (string or object form)."""
    if isinstance(command, str):
        return command
    return command["cmd"]


def command_sudo(command: str | CommandSpec | None) -> bool:
    """True if the command is an object form requesting sudo."""
    return isinstance(command, dict) and "sudo" in command


class Config:
    """Validated test-runner config loaded from a TOML file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.root = path.resolve().parent
        raw = self._load_with_includes(path.resolve(), (), set())
        self.raw = raw
        # [env] shell commands are evaluated at load and written to
        # os.environ (see module docstring); evaluated values are
        # also kept here for listing/inspection.
        self.global_env: dict[str, str] = self._apply_env(raw.get("env"))
        self.fixtures: dict[str, FixtureDef] = {}
        self.groups: dict[str, GroupDef] = {}
        self.actions: list[ActionDef] = []
        self.pages: list[PageDef] = []
        self.run_all: list[str] = []
        self._load(raw)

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
        """
        if path in stack:
            chain = " -> ".join(str(p) for p in (*stack, path))
            raise ConfigError(f"include cycle: {chain}")
        if path in seen:
            return {}
        seen.add(path)
        with path.open("rb") as handle:
            raw: dict = tomllib.load(handle)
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
        truth, like Makefile ``:=`` assignments).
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

    # -- loading / validation -------------------------------------------

    def _load(self, raw: dict) -> None:
        for key in raw:
            if key not in (
                "fixtures",
                "testgroups",
                "run_all",
                "actions",
                "pages",
                "env",
            ):
                raise ConfigError(f"unknown top-level key: {key!r}")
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

        edges = {i: targets(a) for i, a in enumerate(actions)}
        visiting: set[int] = set()
        done: set[int] = set()

        def visit(index: int, trail: list[str]) -> None:
            if index in done:
                return
            label = self.action_suffix(actions[index])
            if index in visiting:
                cycle = " -> ".join([*trail, label])
                raise ConfigError(f"action dependency cycle: {cycle}")
            visiting.add(index)
            for target in edges[index]:
                visit(index_of[id(target)], [*trail, label])
            visiting.discard(index)
            done.add(index)

        for i in range(len(actions)):
            visit(i, [])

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
        # detect= is allowed on either kind: on an inline fixture
        # it probes whatever run= left behind (e.g. controllers
        # the setup script daemonised), so scans/reuse can tell
        # whether the fixture is already up.
        if has_bg and "detect" not in fixture:
            raise ConfigError(
                f"[fixtures.{name}] background= requires detect= "
                "(how would we know it is ready?)"
            )
        if "env" in fixture and not _str_dict(fixture["env"]):
            raise ConfigError(f"[fixtures.{name}] env must be strings")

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

    def _check_cycles(self) -> None:
        visiting: set[str] = set()
        done: set[str] = set()

        def visit(name: str, trail: list[str]) -> None:
            if name in done:
                return
            if name in visiting:
                cycle = " -> ".join(trail + [name])
                raise ConfigError(f"dependency cycle: {cycle}")
            visiting.add(name)
            for dep in self.fixtures[name].get("depends", []):
                visit(dep, trail + [name])
            visiting.discard(name)
            done.add(name)

        for name in self.fixtures:
            visit(name, [])

    # -- queries ----------------------------------------------------------

    @staticmethod
    def find_config(start: Path | None = None) -> "Config":
        """Load tests.toml from start dir or cwd, walking up parents."""
        here = (start or Path.cwd()).resolve()
        for directory in (here, *here.parents):
            candidate = directory / CONFIG_FILENAME
            if candidate.is_file():
                return Config(candidate)
        raise ConfigError(f"no {CONFIG_FILENAME} found from {here} upward")

    def fixture_order(self, names: list[str]) -> list[str]:
        """Topological order (dependencies first) of fixture names."""
        ordered: list[str] = []
        seen: set[str] = set()

        def visit(name: str) -> None:
            if name in seen:
                return
            seen.add(name)
            for dep in self.fixtures[name].get("depends", []):
                visit(dep)
            ordered.append(name)

        for name in names:
            visit(name)
        return ordered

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
        """Expand %r/%f/%s/%sessionid/%% in a command template.

        If the template has no %r, the runner (if any) is prepended.
        %f expands to the shlex-quoted file list (empty if files=None
        and the template is a run_many-style command). %s and
        %sessionid expand to the per-run session id (unique report
        file names, log tags, ...).
        """
        text = command_text(template)
        runner = group.get("runner", "")
        files = files or []
        quoted = " ".join(shlex.quote(name) for name in files)
        out: list[str] = []
        index = 0
        used_runner = False
        while index < len(text):
            char = text[index]
            if char == "%" and index + 1 < len(text):
                nxt = text[index + 1]
                if nxt == "%":
                    out.append("%")
                    index += 2
                    continue
                if nxt == "r":
                    out.append(runner)
                    used_runner = True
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
        if runner and not used_runner:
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
