# SPDX-License-Identifier: GPL-3.0-or-later
"""Command-line interface (``ckbridge``).

With no arguments the bridge opens its TUI.  A node path runs one
node non-interactively, streaming its output to stdout::

    ckbridge tests/pytest
    ckbridge actions/docker/create-buildx-builder
    ckbridge fixtures/foo          # brought up inline, left running
    ckbridge --stop fixtures/foo   # teardown= via a fresh engine

The legacy subcommands (``tui``, ``list``, ``run``, ``run-all``,
``teardown``, ``fixtures``) keep working unchanged.
"""

import argparse
import asyncio
import getpass
import signal
import sys
from pathlib import Path

from .config import Config, ConfigError, command_sudo, command_text
from .engine import Engine, RunError

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_CONFIG = 2
EXIT_STOPPED = 130


async def _prompt_password() -> str | None:
    """Ask for the sudo password on the terminal (never echoed)."""
    loop = asyncio.get_running_loop()
    try:
        password = await loop.run_in_executor(
            None,
            getpass.getpass,
            "sudo password (kept in RAM only, Enter to skip): ",
        )
    except (EOFError, KeyboardInterrupt):
        return None
    return password or None


def _print_listener(kind: str, node_id: str, line: str | bytes) -> None:
    if kind == "line":
        text = line if isinstance(line, str) else line.decode(errors="replace")
        print(f"[{node_id}] {text}", flush=True)
    elif kind == "pty" and isinstance(line, bytes):
        # Interactive session attached from a terminal: raw PTY
        # bytes go straight to our stdout (the PTY echoes input).
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()


def _load_config(path: str | None) -> Config:
    if path:
        return Config(Path(path))
    return Config.find_config()


def _cmd_list(engine: Engine) -> int:
    config = engine.config
    print("Fixtures:")
    for name, fixture in config.fixtures.items():
        deps = ", ".join(fixture.get("depends", [])) or "-"
        print(f"  {name}  (depends: {deps})")
        if fixture.get("container"):
            print(f"    container: {(fixture['container'] or {}).get('image')}")
        for key in ("run", "background", "detect", "teardown", "ready_wait"):
            if key in fixture:
                mark = " [sudo]" if command_sudo(fixture[key]) else ""
                print(f"    {key}: {command_text(fixture[key])}{mark}")
    print("\nTest groups:")
    for name, group in config.groups.items():
        files = config.group_files(group)
        template = group.get("run_many", group.get("run_one", group.get("run")))
        command = config.expand(template, group) if template else "?"
        mode = (
            "run_many"
            if "run_many" in group or "run" in group
            else "loop run_one"
        )
        deps = ", ".join(group.get("depends", [])) or "-"
        print(f"  {name}  [{len(files)} files, {mode}, depends: {deps}]")
        if group.get("container"):
            print(f"    container: {(group['container'] or {}).get('image')}")
        print(f"    $ {command}")
    if config.actions:
        print("\nActions:")
        for action in config.actions:
            category = action.get("category", "")
            where = (
                f"{category}/{action['name']}" if category else action["name"]
            )
            mode = "interactive" if action.get("interactive") else "pipe"
            command = action.get("cmd")
            if command is not None:
                mark = " [sudo]" if command_sudo(command) else ""
                print(f"  {where}  [{mode}]  $ {command_text(command)}{mark}")
            else:
                print(f"  {where}  [{mode}]  (composite, no own cmd)")
            print(f"      ckbridge {Config.cli_action_path(action)}")
            for key in ("preconditions", "includes"):
                refs = action.get(key, [])
                if refs:
                    print(f"      {key}: {', '.join(refs)}")
            if action.get("description"):
                print(f"      {action['description']}")
    if config.mains:
        print("\nMains:")
        for main in config.mains:
            print(
                f"  {main['type']}"
                f" fixture={main.get('fixture', '-')}"
                f" port={main.get('port', '-')}"
                f" for={main.get('for', '-')}"
            )
    if config.pages:
        print("\nPages:")
        for page in config.pages:
            print(f"  {page['page']}  ->  {page['path']}")
    if config.global_env:
        # Names only: evaluated values may be derived from secrets.
        print(
            "Environment ([env], shell-evaluated at load): "
            + ", ".join(config.global_env)
        )
    print(f"\nrun_all: {', '.join(config.run_all) or '(all groups)'}")
    return EXIT_OK


async def _run_with_engine(
    engine: Engine,
    args: argparse.Namespace,
) -> int:
    ok = True
    try:
        if args.command == "run-all":
            ok = await engine.run_all(fail_fast=args.fail_fast)
        elif args.command == "run":
            groups = args.groups or []
            files_map: dict[str, list[str]] = {}
            if args.files:
                if len(groups) != 1:
                    print(
                        "run with FILE... needs exactly one group",
                        file=sys.stderr,
                    )
                    return EXIT_CONFIG
                files_map[groups[0]] = list(args.files)
            ok = await engine.run_groups(
                groups, files=files_map or None, fail_fast=args.fail_fast
            )
    except RunError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    finally_teardown = (
        args.command in ("run", "run-all") and not args.leave_fixtures
    )
    if finally_teardown:
        await engine.teardown_all()
    await engine.shutdown()
    return EXIT_OK if ok else EXIT_FAIL


def _parse_node_path(path: str) -> tuple[str, str] | None:
    """Split ``tests/...`` / ``actions/...`` / ``fixtures/...``.

    Returns ``(kind, rest)`` or None for anything else.  ``test``
    is accepted as an alias of ``tests``.
    """
    cleaned = path.strip().strip("/")
    if "/" not in cleaned:
        return None
    head, rest = cleaned.split("/", 1)
    if head in ("tests", "test"):
        return ("tests", rest)
    if head in ("actions", "fixtures"):
        return (head, rest)
    return None


def _is_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


async def _forward_stdin(engine: Engine, session_id: str) -> None:
    """Pump our stdin lines into an attached PTY session."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            line = await loop.run_in_executor(None, sys.stdin.readline)
        except (OSError, ValueError):
            return
        if not line:
            return
        if not engine.write_session(session_id, line):
            return


async def _run_node_action(engine: Engine, args: argparse.Namespace) -> int:
    config = engine.config
    if args.stop:
        print(
            "--stop only applies to fixtures (sessions/runs live in "
            "the process that started them)",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    try:
        action = Config.resolve_cli_action(config.actions, args.node)
    except ConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    if action.get("interactive") and not _is_tty():
        print(
            f"action {Config.cli_action_path(action)} is interactive; "
            "run it from the TUI (cooperskeep-bridge) or a terminal",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    try:
        session = await engine.launch_action(
            Config.action_id(action), ensure_fixtures=True
        )
    except RunError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    forward: asyncio.Task[None] | None = None
    if session.interactive and _is_tty():
        forward = asyncio.create_task(
            _forward_stdin(engine, session.session_id)
        )
    try:
        while session.ended_at is None:
            await asyncio.sleep(0.05)
    except KeyboardInterrupt:
        # Ctrl-C: stop the session tree instead of abandoning the
        # runner task (and its background grandchildren) to leak.
        await engine.stop_session(session.session_id)
        await engine.shutdown()
        return EXIT_STOPPED
    finally:
        if forward is not None:
            forward.cancel()
    await engine.shutdown()
    code = session.exit_code
    if code is None or code != 0:
        return EXIT_FAIL
    return EXIT_OK


async def _run_node_fixture(engine: Engine, args: argparse.Namespace) -> int:
    name = args.node.split("/", 1)[1].strip("/")
    config = engine.config
    if name not in config.fixtures:
        print(f"unknown fixture: {name}", file=sys.stderr)
        return EXIT_CONFIG
    fixture = config.fixtures[name]
    is_background = "background" in fixture
    if args.stop:
        ok = await engine.stop_fixture(name)
        await engine.shutdown()
        if ok:
            print(f"[fixture:{name}] stopped")
            return EXIT_OK
        print(
            f"[fixture:{name}] teardown did not verify stopped", file=sys.stderr
        )
        return EXIT_FAIL
    try:
        # start_fixture streams the bring-up (and deps) via the
        # listener: inline run= output lands on stdout directly.
        await engine.start_fixture(name)
    except RunError as error:
        print(f"error: {error}", file=sys.stderr)
        await engine.shutdown()
        return EXIT_FAIL
    if is_background:
        # Detach: drop engine ownership so exit does not kill the
        # daemonized/server process we just brought up. A later
        # `ckbridge --stop fixtures/<name>` runs teardown= (or
        # kills via detect=) from a fresh engine.
        engine._bg.pop(name, None)  # noqa: SLF001 - same package
        watcher = engine._bg_watchers.pop(name, None)
        if watcher is not None:
            watcher.cancel()
        print(
            f"[fixture:{name}] left running; stop with "
            f"`ckbridge --stop fixtures/{name}`"
        )
        return EXIT_OK
    await engine.shutdown()
    return EXIT_OK


async def _run_node_tests(engine: Engine, args: argparse.Namespace) -> int:
    group = args.node.split("/", 1)[1].strip("/")
    if group not in engine.config.groups:
        print(f"unknown test group: {group}", file=sys.stderr)
        return EXIT_CONFIG
    if args.stop:
        print(
            "--stop only applies to fixtures (test runs live in the "
            "process that started them)",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    # Same semantics as `run <group>`: fixtures torn down at the
    # end unless --leave-fixtures.
    args.command = "run"
    args.groups = [group]
    args.files = []
    return await _run_with_engine(engine, args)


async def _amain(args: argparse.Namespace) -> int:
    try:
        config = _load_config(args.config)
    except (ConfigError, FileNotFoundError, OSError) as error:
        print(f"config error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    node_kind: str | None = None
    # The legacy parser has no .node; the stop flag lives on both.
    stop_requested = getattr(args, "stop", False)
    if getattr(args, "node", None):
        parsed = _parse_node_path(args.node)
        if parsed is None:
            print(
                f"unrecognized node path {args.node!r}; expected "
                "tests/<group>, actions/<...>, fixtures/<name> "
                "(subcommands: tui, list, run, run-all, teardown, "
                "fixtures, or no args for the TUI)",
                file=sys.stderr,
            )
            return EXIT_CONFIG
        node_kind = parsed[0]
    elif stop_requested:
        print(
            "--stop needs a node path, e.g. ckbridge --stop fixtures/<name>",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    engine = Engine(
        config,
        sudo_provider=_prompt_password,
        listener=_print_listener if args.command != "tui" else None,
    )
    if node_kind == "tests":
        return await _run_node_tests(engine, args)
    if node_kind == "actions":
        return await _run_node_action(engine, args)
    if node_kind == "fixtures":
        return await _run_node_fixture(engine, args)
    if args.command == "list":
        return _cmd_list(engine)
    if args.command == "tui":
        # Deferred: TUI deps (Textual) load only for the tui command.
        from .app import run_tui  # pragma: deadlock-ok

        await run_tui(engine)
        return EXIT_OK
    if args.command == "teardown":
        ok = await engine.teardown_all()
        await engine.shutdown()
        return EXIT_OK if ok else EXIT_FAIL
    if args.command == "fixtures":
        names = [a for a in args.names if a in config.fixtures]
        unknown = [a for a in args.names if a not in config.fixtures]
        for name in unknown:
            print(f"unknown fixture: {name}", file=sys.stderr)
        if unknown:
            return EXIT_CONFIG
        async with engine._lock:  # noqa: SLF001 - same package
            engine._stopped = False
            for name in config.fixture_order(names):
                try:
                    await engine._ensure_fixture_locked(name, False)
                except Exception as error:  # noqa: BLE001
                    print(f"[error] {error}", file=sys.stderr)
                    return EXIT_FAIL
        if not args.leave_fixtures:
            await engine.teardown_fixtures(names)
        await engine.shutdown()
        return EXIT_OK
    # run / run-all: Ctrl-C stops the current run, exit 130.
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _on_sigint() -> None:
        stop_event.set()
        asyncio.ensure_future(engine.stop())

    loop.add_signal_handler(signal.SIGINT, _on_sigint)
    try:
        run_task = asyncio.create_task(_run_with_engine(engine, args))
        done, _pending = await asyncio.wait(
            {run_task, asyncio.create_task(stop_event.wait())},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_event.is_set() and not run_task.done():
            await engine.stop()
            await run_task
            return EXIT_STOPPED
        return await run_task
    except KeyboardInterrupt:
        await engine.stop()
        return EXIT_STOPPED
    finally:
        loop.remove_signal_handler(signal.SIGINT)


SUBCOMMANDS = ("tui", "list", "run", "run-all", "teardown", "fixtures")
_NODE_VALUE_FLAGS = {"--config"}


def _node_args(argv: list[str]) -> argparse.Namespace | None:
    """Parse a node-path invocation, or return None for legacy forms.

    A node path is the first positional that is not a legacy
    subcommand.  Scanning must skip values of flags that take them
    (``--config PATH``), or the config path would be mistaken for
    the node.
    """
    node: str | None = None
    skip_next = False
    for arg in argv:
        if skip_next:
            skip_next = False
            continue
        if arg in _NODE_VALUE_FLAGS:
            skip_next = True
            continue
        if arg.startswith("-"):
            continue
        node = arg
        break
    if node is None or node in SUBCOMMANDS:
        return None
    parser = argparse.ArgumentParser(prog="ckbridge")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--config", default=None, help="path to bridge.toml")
    parser.add_argument(
        "--leave-fixtures",
        action="store_true",
        help="node tests only: keep fixtures up afterwards",
    )
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("node")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    node_args = _node_args(argv)
    if node_args is not None:
        node_args.command = "node"
        return asyncio.run(_amain(node_args))
    parser = argparse.ArgumentParser(
        prog="ckbridge",
        description="TOML-driven bridge runner (TUI by default).",
    )
    parser.add_argument("--config", help="path to bridge.toml")
    parser.add_argument(
        "--stop",
        action="store_true",
        help="tear down a fixture node (needs a node path)",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("tui", help="open the Textual dashboard (default)")
    sub.add_parser("list", help="show fixtures, groups and commands")

    p_run = sub.add_parser("run", help="run one or more groups")
    p_run.add_argument("groups", nargs="+", help="group names")
    p_run.add_argument("files", nargs="*", help="files (one group only)")
    p_run.add_argument(
        "--leave-fixtures",
        action="store_true",
        help="keep fixtures up afterwards for debugging",
    )
    p_run.add_argument("--fail-fast", action="store_true")

    p_all = sub.add_parser("run-all", help="run the run_all sequence")
    p_all.add_argument("--leave-fixtures", action="store_true")
    p_all.add_argument("--fail-fast", action="store_true")

    sub.add_parser("teardown", help="tear down every fixture")

    p_fix = sub.add_parser("fixtures", help="bring fixtures up fresh")
    p_fix.add_argument("names", nargs="+")
    p_fix.add_argument("--leave-fixtures", action="store_true")

    args = parser.parse_args(argv)
    if args.command is None:
        args.command = "tui"
        args.leave_fixtures = True
        args.fail_fast = False
    return asyncio.run(_amain(args))


if __name__ == "__main__":
    sys.exit(main())
