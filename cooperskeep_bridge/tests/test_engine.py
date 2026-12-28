# SPDX-License-Identifier: GPL-3.0-or-later
"""Headless tests for config + engine (fake TOML, no containers)."""

import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cooperskeep_bridge.config import Config, ConfigError  # noqa: E402
from cooperskeep_bridge.engine import Engine, Status  # noqa: E402

FAKE_TOML = """
[fixtures.base]
detect = "test -f base.flag"
background = "echo base-setup; touch base.flag; sleep 30"
teardown = "rm -f base.flag"

[fixtures.top]
depends = "base"

[testgroups.echo]
pattern = "t_*.py"
run_one = "echo ran %f"
run_many = "echo ran-groups %f"
depends = "top"

[testgroups.loop]
pattern = "t_*.py"
run_one = "echo loop %f && test -f base.flag"

[testgroups.fail]
run = "echo failing; exit 3"

[[actions]]
name = "Cat"
category = "Foo/Bar Baz"
description = "Echo input back"
cmd = "cat"
interactive = true

[[actions]]
name = "Hello"
category = "Foo/Quick"
cmd = "echo hello-action"
"""


def _write(tmp_path: Path, text: str = FAKE_TOML) -> Config:
    (tmp_path / "t_one.py").write_text("")
    (tmp_path / "t_two.py").write_text("")
    path = tmp_path / "tests.toml"
    path.write_text(text)
    return Config(path)


def _collect(lines: list[str]):  # noqa: ANN202 - test helper
    def _listener(kind: str, node_id: str, line: object) -> None:
        lines.append(
            line.decode(errors="replace")
            if isinstance(line, bytes)
            else str(line)
        )

    return _listener


def test_validation_unknown_key(tmp_path: Path) -> None:
    path = tmp_path / "tests.toml"
    path.write_text('[fixtures.a]\nbogus = "x"\n')
    with pytest.raises(ConfigError, match="unknown key"):
        Config(path)


def test_validation_cycle(tmp_path: Path) -> None:
    path = tmp_path / "tests.toml"
    path.write_text(
        '[fixtures.a]\ndepends = "b"\n[fixtures.b]\ndepends = "a"\n'
    )
    with pytest.raises(ConfigError, match="cycle"):
        Config(path)


def test_expand_runner_and_files(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[testgroups.g]
runner = "docker compose exec -T dev"
pattern = "t_*.py"
run_one = "run %f"
run_many = "all"
""",
    )
    group = config.groups["g"]
    assert (
        config.expand(group["run_one"], group, ["t_one.py"])
        == "docker compose exec -T dev run t_one.py"
    )
    assert (
        config.expand(group["run_many"], group)
        == "docker compose exec -T dev all"
    )
    assert (
        config.expand("echo %%", group) == "docker compose exec -T dev echo %"
    )


def test_fixture_order(tmp_path: Path) -> None:
    config = _write(tmp_path)
    assert config.needed_fixtures(["echo"]) == ["base", "top"]
    assert config.fixture_order(["top", "base"]) == ["base", "top"]


@pytest.mark.asyncio
async def test_run_many_and_loop_fallback(tmp_path: Path) -> None:
    config = _write(tmp_path)
    lines: list[str] = []
    engine = Engine(config, listener=_collect(lines))
    assert await engine.run_groups(["echo"]) is True
    assert any("ran-groups" in line for line in lines)
    assert (tmp_path / "base.flag").exists()
    lines.clear()
    # Loop fallback: no run_many -> run_one per file, fixture reused
    # via fresh-start semantics (detect passes -> teardown -> start).
    assert await engine.run_groups(["loop"]) is True
    assert (
        sum(
            line == "loop t_one.py" or line == "loop t_two.py" for line in lines
        )
        == 2
    )
    await engine.teardown_all()
    await engine.shutdown()
    assert not (tmp_path / "base.flag").exists()


@pytest.mark.asyncio
async def test_failure_status(tmp_path: Path) -> None:
    config = _write(tmp_path)
    engine = Engine(config)
    assert await engine.run_groups(["fail"]) is False
    assert engine.nodes["group:fail"].status == Status.FAILED
    assert engine.nodes["group:fail"].exit_code == 3


@pytest.mark.asyncio
async def test_teardown_after_skipped_on_failure(tmp_path: Path) -> None:
    """A failed group leaves its teardown_after fixtures up.

    Regression: teardown_after fired unconditionally, so a failure
    tore the fixture down instead of leaving it for debugging.
    """
    config = _write(
        tmp_path,
        """
[fixtures.base]
detect = "test -f base.flag"
background = "touch base.flag; sleep 30"
teardown = "rm -f base.flag"

[testgroups.failtd]
run = "exit 3"
depends = "base"
teardown_after = ["base"]

[testgroups.after]
run = "echo after"
""",
    )
    engine = Engine(config)
    try:
        assert await engine.run_groups(["failtd", "after"]) is False
        assert (tmp_path / "base.flag").exists()
        assert engine.nodes["fixture:base"].status is Status.RUNNING
        assert engine.nodes["group:after"].status is Status.PASSED
        assert engine.busy is False
    finally:
        await engine.teardown_all()
        await engine.shutdown()


@pytest.mark.asyncio
async def test_teardown_after_pass_between_groups(tmp_path: Path) -> None:
    """Passed group mid-sequence still tears down; last group doesn't."""
    config = _write(
        tmp_path,
        """
[fixtures.base]
detect = "test -f base.flag"
background = "touch base.flag; sleep 30"
teardown = "rm -f base.flag"

[testgroups.passtd]
run = "echo ok"
depends = "base"
teardown_after = ["base"]

[testgroups.plain]
run = "echo plain"
""",
    )
    engine = Engine(config)
    try:
        assert await engine.run_groups(["passtd", "plain"]) is True
        assert not (tmp_path / "base.flag").exists()
        assert engine.nodes["fixture:base"].status is Status.STOPPED
        # As the last (only) group, teardown_after is skipped too:
        # fixtures stay up after the run, as after any other run.
        assert await engine.run_groups(["passtd"]) is True
        assert (tmp_path / "base.flag").exists()
        assert engine.nodes["fixture:base"].status is Status.RUNNING
    finally:
        await engine.teardown_all()
        await engine.shutdown()


@pytest.mark.asyncio
async def test_sudo_refused_settles_nodes(tmp_path: Path) -> None:
    """_run_command raising (sudo refused) must not strand RUNNING.

    Regression: the test node stayed RUNNING forever after such a
    failure, so the TUI kept showing only a Stop button for it.
    """
    config = _write(
        tmp_path,
        """
[testgroups.priv]
pattern = "t_*.py"
run_one = { cmd = "echo as-root %f", sudo = "root" }
""",
    )
    engine = Engine(config)  # no sudo provider -> RunError on spawn
    assert await engine.run_groups(["priv"]) is False
    assert engine.busy is False
    assert engine.nodes["group:priv"].status is Status.FAILED
    assert engine.nodes["test:priv:t_one.py"].status is Status.FAILED
    assert engine.nodes["test:priv:t_two.py"].status is not Status.RUNNING
    await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_stranded_running_node_offers_run(tmp_path: Path) -> None:
    """Safety net: RUNNING test/group node + idle engine -> Run buttons."""
    from cooperskeep_bridge.app import BridgeApp

    config = _write(tmp_path)
    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert await engine.run_groups(["echo"]) is True
        assert engine.busy is False
        for node_id in ("test:echo:t_one.py", "group:echo"):
            engine.nodes[node_id].status = Status.RUNNING  # stranded
            app._select_node(node_id)
            await pilot.pause()
            names = {bid for bid, _label, _v in app._context_buttons()}
            assert "dyn-primary" in names, node_id
            assert "dyn-stop-run" not in names, node_id
        await engine.shutdown()


@pytest.mark.asyncio
async def test_stop_kills_run(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[testgroups.sleep]
run = "sleep 30"
""",
    )
    engine = Engine(config)
    task = asyncio.create_task(engine.run_groups(["sleep"]))
    await asyncio.sleep(0.5)
    await engine.stop()
    assert await asyncio.wait_for(task, timeout=10) is False
    assert engine.nodes["group:sleep"].status == Status.STOPPED


@pytest.mark.asyncio
async def test_single_run_lock(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[testgroups.sleep]
run = "sleep 2"
""",
    )
    engine = Engine(config)
    task = asyncio.create_task(engine.run_groups(["sleep"]))
    await asyncio.sleep(0.3)
    assert engine.busy is True
    await task
    assert engine.busy is False


@pytest.mark.asyncio
async def test_sudo_password_never_logged(tmp_path: Path, monkeypatch) -> None:
    stub = tmp_path / "sudo"
    stub.write_text(
        "#!/bin/bash\n"
        "shift 4\n"
        "read -r pw\n"
        'if [ "$pw" = "hunter2" ]; then exec "$@"; fi\n'
        "echo sorry >&2; exit 1\n"
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{Path('/usr/bin')}:/bin")

    async def provider() -> str:
        return "hunter2"

    config = _write(
        tmp_path,
        """
[testgroups.priv]
run = { cmd = "echo as-root", sudo = "root" }
""",
    )
    lines: list[str] = []
    engine = Engine(
        config,
        sudo_provider=provider,
        listener=_collect(lines),
    )
    assert await engine.run_groups(["priv"]) is True
    assert any("as-root" in line for line in lines)
    assert all("hunter2" not in line for line in lines)
    assert all(
        "hunter2" not in line
        for node in engine.nodes.values()
        for line in node.log
    )
    await engine.shutdown()
    assert engine.has_sudo_password is False


@pytest.mark.asyncio
async def test_tui_pilot(tmp_path: Path) -> None:
    from cooperskeep_bridge.app import BridgeApp

    config = _write(tmp_path)
    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert app.query_one("#tree") is not None
        assert app._selected == "dashboard"
        # Filter narrows the tree, clear restores it.
        from textual.widgets import Input

        box = app.query_one("#filter-input", Input)
        box.value = "loop"
        await pilot.pause()
        await pilot.press("/")
        await pilot.pause()
        box.value = ""
        await pilot.pause()
        # No R/t/p single-letter bindings and no Footer any more:
        # those actions are reached via their inspector buttons.
        keys = {key for key, _action, _desc in BridgeApp.BINDINGS}
        assert keys.isdisjoint({"R", "t", "p"})
        with pytest.raises(Exception):
            app.query_one("Footer")
        # Sudo modal (via the dashboard button's action) opens and
        # dismisses without a password.
        app.action_password()
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert engine.has_sudo_password is False
        # Regression: running from the app thread must not raise
        # "call_from_thread must be run from a different thread".
        # (Via the Run all button's action; there is no R key.)
        app.action_run_all()
        await asyncio.sleep(1.5)
        await pilot.pause()
        assert app._selected == "dashboard"
        # Regression: tick/log updates must not rebuild the tree or
        # collapse the user's expansion.
        group_node = app._tree_nodes.get("group:loop")
        assert group_node is not None
        assert group_node.is_expanded is False  # subtrees start closed
        group_node.expand()
        app._tick()
        await pilot.pause()
        assert app._tree_nodes["group:loop"] is group_node
        assert group_node.is_expanded is True
        await engine.shutdown()


def test_action_validation(tmp_path: Path) -> None:
    path = tmp_path / "tests.toml"
    path.write_text(
        '[[actions]]\nname = "X"\ncmd = "true"\n'
        '[[actions]]\nname = "X"\ncmd = "true"\n'
    )
    with pytest.raises(ConfigError, match="duplicate action"):
        Config(path)
    path.write_text('[[actions]]\nname = "X"\n')
    with pytest.raises(ConfigError, match="cmd= or run="):
        Config(path)


@pytest.mark.asyncio
async def test_scan_and_fixture_states(tmp_path: Path) -> None:
    config = _write(tmp_path)
    engine = Engine(config)
    results = await engine.scan_fixtures(["base"])
    assert results["base"] is Status.STOPPED
    assert engine.nodes["fixture:base"].status is Status.STOPPED
    await engine.ensure_fixtures(["base"])
    assert engine.nodes["fixture:base"].status is Status.RUNNING
    # Teardown whose detect still passes -> failed to stop.
    config2 = _write(
        tmp_path,
        """
[fixtures.stuck]
background = "sleep 30"
detect = "true"
teardown = "true"
""",
    )
    engine2 = Engine(config2)
    await engine2.ensure_fixtures(["stuck"])
    assert await engine2.teardown_fixtures(["stuck"]) is False
    assert engine2.nodes["fixture:stuck"].status is Status.FAILED
    await engine.shutdown()
    await engine2.shutdown()


@pytest.mark.asyncio
async def test_interactive_sessions_simultaneous(tmp_path: Path) -> None:
    config = _write(tmp_path)
    engine = Engine(config)
    cat_id = "action:Foo/Bar Baz/Cat"
    s1 = await engine.launch_action(cat_id)
    s2 = await engine.launch_action(cat_id)
    s3 = await engine.launch_action("action:Foo/Quick/Hello")
    assert len({s1.session_id, s2.session_id, s3.session_id}) == 3
    assert engine.write_session(s1.session_id, "hello-pty\n") is True
    await asyncio.sleep(0.6)
    node1 = engine.nodes[s1.session_id]
    assert any("hello-pty" in line for line in node1.log) or s1.ended_at is None
    assert s1.elapsed() >= 0
    # Pipe session finishes on its own; PTY sessions stop together.
    for _ in range(50):
        if s3.ended_at is not None:
            break
        await asyncio.sleep(0.1)
    assert s3.ended_at is not None
    assert s3.exit_code == 0
    assert await engine.stop_session(s1.session_id) is True
    assert await engine.stop_session(s2.session_id) is True
    await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_actions_and_closed_trees(tmp_path: Path) -> None:
    from cooperskeep_bridge.app import BridgeApp

    config = _write(tmp_path)
    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.pause()
        # Subtrees start closed.
        for nid in ("group:echo", "group:loop"):
            node = app._tree_nodes.get(nid)
            assert node is not None, nid
            assert node.is_expanded is False, nid
        # Nested action category exists.
        assert "action:Foo/Bar Baz/Cat" in app._tree_nodes
        assert "action:Foo/Quick/Hello" in app._tree_nodes
        # Launch the nested interactive action via selection + r.
        app._select_node("action:Foo/Bar Baz/Cat")
        await pilot.press("r")
        for _ in range(50):
            await asyncio.sleep(0.1)
            await pilot.pause()
            if app._selected.startswith("session:"):
                break
        assert app._selected.startswith("session:"), (
            f"launch did not select a session; status={app._selected!r} "
            f"sessions={list(engine.sessions)}"
        )
        session_id = app._selected
        session = engine.sessions[session_id]
        assert session.interactive is True
        # Click the terminal (it captures the keyboard while focused)
        # and type; the echo shows in the pane/node log.
        from textual.widgets import RichLog

        await pilot.click("#console-log")
        await pilot.pause()
        assert app.focused is not None and app.focused.id == "console-log"
        for char in "hello-console":
            await pilot.press(char)
        await pilot.press("enter")
        await asyncio.sleep(0.6)
        await pilot.pause()
        app._tick()
        await pilot.pause()
        screen = app._vt_screens.get(session_id)
        assert screen is not None
        assert "hello-console" in "\n".join(screen.display)
        assert b"hello-console" in bytes(session.raw_output)
        # The rendered RichLog lines carry the text too (regression:
        # pyte buffer iteration + Content.assemble tuple order).
        console = app.query_one("#console-log", RichLog)
        rendered = "\n".join(
            str(console.render_line(y)) for y in range(console.size.height + 5)
        )
        assert "hello-console" in rendered
        # Stop the session with s (tree must have focus, not the
        # terminal capturing its keyboard).
        from textual.widgets import Tree

        app.query_one("#tree", Tree).focus()
        await pilot.pause()
        await pilot.press("s")
        for _ in range(30):
            await asyncio.sleep(0.2)
            await pilot.pause()
            if session.ended_at is not None:
                break
        assert session.ended_at is not None
        await engine.shutdown()


def test_base_env_defaults(tmp_path: Path, monkeypatch) -> None:
    for key in (
        "KAITHEM_VERSION",
        "IMAGE_PREFIX",
        "KAITHEM_USER",
        "KAITHEM_UID",
        "KAITHEM_GROUP",
    ):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "9.9.9"\n'
    )
    config = _write(tmp_path)
    engine = Engine(config)
    env = engine._base_env()  # noqa: SLF001
    assert env["KAITHEM_VERSION"] == "9.9.9"
    assert env["IMAGE_PREFIX"] == "localhost:5000/"
    assert env["KAITHEM_UID"].isdigit()
    assert env["KAITHEM_USER"]
    # Explicit values win, including empty IMAGE_PREFIX (= Docker Hub).
    monkeypatch.setenv("IMAGE_PREFIX", "")
    monkeypatch.setenv("KAITHEM_VERSION", "1.2.3")
    env2 = engine._base_env()  # noqa: SLF001
    assert env2["IMAGE_PREFIX"] == ""
    assert env2["KAITHEM_VERSION"] == "1.2.3"


@pytest.mark.asyncio
async def test_pending_instant_and_failed(tmp_path: Path) -> None:
    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[fixtures.slow]
run = "sleep 2"

[testgroups.g]
pattern = "t_*.py"
run_one = "echo %f"
depends = "slow"
""",
    )
    engine = Engine(config)
    task = asyncio.create_task(engine.run_groups(["g"]))
    await asyncio.sleep(0.4)
    # Instant feedback while the fixture is still coming up: the
    # fixture is starting, the tests are waiting on it.
    assert engine.nodes["fixture:slow"].status is Status.STARTING
    assert engine.nodes["group:g"].status is Status.WAITING
    assert "fixtures" in (engine.nodes["group:g"].pending_reason or "")
    assert engine.nodes["test:g:t_one.py"].status is Status.WAITING
    assert await asyncio.wait_for(task, timeout=15) is True
    assert engine.nodes["group:g"].pending_reason is None

    config2 = _write(
        tmp_path,
        """
[fixtures.bad]
run = "exit 3"

[testgroups.g]
pattern = "t_*.py"
run_one = "echo %f"
depends = "bad"
""",
    )
    engine2 = Engine(config2)
    assert await engine2.run_groups(["g"]) is False
    assert engine2.nodes["group:g"].status is Status.FAILED
    assert "fixture failed" in (engine2.nodes["group:g"].pending_reason or "")
    assert engine2.nodes["test:g:t_one.py"].status is Status.FAILED
    await engine.shutdown()
    await engine2.shutdown()


@pytest.mark.asyncio
async def test_tui_pending_label(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[fixtures.slow]
run = "sleep 2"

[testgroups.g]
pattern = "t_*.py"
run_one = "echo %f"
depends = "slow"
""",
    )
    from cooperskeep_bridge.app import BridgeApp
    from cooperskeep_bridge.engine import Status

    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        app._select_node("group:g")
        await pilot.press("r")
        await asyncio.sleep(0.4)
        await pilot.pause()
        assert engine.nodes["group:g"].status is Status.WAITING
        label = app._label("group:g")
        assert "waiting" in label
        assert "fixtures" in label
        await engine.stop()
        await asyncio.sleep(0.5)
        await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_pending_button_modal(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[fixtures.slow]
run = "sleep 30"

[testgroups.g]
pattern = "t_*.py"
run_one = "echo %f"
depends = "slow"
""",
    )
    from textual.widgets import Button, Static

    from cooperskeep_bridge.app import BridgeApp, PendingModal
    from cooperskeep_bridge.engine import Status

    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        button = app.query_one("#btn-pending", Button)
        assert not button.has_class("visible")
        app._select_node("group:g")
        await pilot.press("r")
        for _ in range(25):
            await asyncio.sleep(0.2)
            await pilot.pause()
            app._tick()  # noqa: SLF001 - flush the 0.5s interval now
            await pilot.pause()
            if button.has_class("visible"):
                break
        assert button.has_class("visible")
        waiting_count = sum(
            n.status is Status.WAITING for n in engine.nodes.values()
        )
        assert waiting_count >= 2
        assert f"{waiting_count} waiting" in str(button.label)
        # The vague running indicator is gone from both widgets.
        assert "running…" not in str(button.label)
        insp_status = app.query_one("#insp-status", Static)
        assert "running…" not in str(insp_status.render())
        assert "waiting" not in str(insp_status.render())
        await pilot.click("#btn-pending")
        await pilot.pause()
        assert isinstance(app.screen, PendingModal)
        body = str(app.screen.query_one("#pending-body", Static).render())
        assert f"Waiting ({waiting_count})" in body
        assert "group:g" in body
        assert "t_one.py" in body
        assert "t_two.py" in body
        assert "waiting for fixtures" in body
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, PendingModal)
        await engine.stop()
        await asyncio.sleep(0.5)
        await engine.shutdown()


@pytest.mark.asyncio
async def test_chunked_drain_and_stdin(tmp_path: Path) -> None:
    (tmp_path / "big.py").write_text(
        "print('x' * 200000)\nprint('after-long-line')\n"
    )
    config = _write(
        tmp_path,
        """
[testgroups.big]
run = "python3 big.py"
""",
    )
    engine = Engine(config)
    lines: list[str] = []
    engine.listener = lambda k, n, line: lines.append(line)
    assert await engine.run_groups(["big"]) is True
    assert any(line.startswith("x" * 100) for line in lines), (
        "long line must survive chunked draining"
    )
    assert any("after-long-line" in line for line in lines)
    await engine.shutdown()


@pytest.mark.asyncio
async def test_report_watcher_and_cleanup(tmp_path: Path) -> None:
    from cooperskeep_bridge.engine import Status

    (tmp_path / "emit_report.py").write_text(
        "import json, os, time\n"
        "p = os.environ['KAITHEM_REPORTLOG_FILE']\n"
        "open(p, 'a').write(json.dumps("
        "{'file': 't_one.py', 'outcome': 'passed'}) + '\\n')\n"
        "time.sleep(0.3)\n"
        "open(p, 'a').write(json.dumps("
        "{'file': 't_two.py', 'outcome': 'failed'}) + '\\n')\n"
    )
    report = tmp_path / "reports" / "r-%sessionid.jsonl"
    config = _write(
        tmp_path,
        f"""
[testgroups.rep]
pattern = "t_*.py"
run_many = "python3 emit_report.py"
reportlog_file = "{report}"
cleanup = "touch cleanup-ran.txt"
""",
    )
    (tmp_path / "cleanup-ran.txt").unlink(missing_ok=True)
    engine = Engine(config)
    assert await engine.run_groups(["rep"]) is True  # exit 0, file failed
    assert engine.nodes["test:rep:t_one.py"].status is Status.PASSED
    assert engine.nodes["test:rep:t_two.py"].status is Status.FAILED
    assert (tmp_path / "cleanup-ran.txt").exists()
    await engine.shutdown()


@pytest.mark.asyncio
async def test_cleanup_on_failure_and_stop(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[testgroups.boom]
run = "exit 2"
cleanup = "touch cleanup-boom.txt"

[testgroups.sleeper]
run = "sleep 30"
cleanup = "touch cleanup-sleep.txt"
""",
    )
    engine = Engine(config)
    assert await engine.run_groups(["boom"]) is False
    assert (tmp_path / "cleanup-boom.txt").exists()
    task = asyncio.create_task(engine.run_groups(["sleeper"]))
    await asyncio.sleep(0.5)
    await engine.stop()
    assert await asyncio.wait_for(task, timeout=15) is False
    assert (tmp_path / "cleanup-sleep.txt").exists()
    await engine.shutdown()


def test_sessionid_expansion(tmp_path: Path) -> None:
    from cooperskeep_bridge.config import Config as _Config

    config = _write(
        tmp_path,
        """
[testgroups.g]
run_many = "echo %sessionid %s %%"
""",
    )
    group = config.groups["g"]
    expanded = config.expand(group["run_many"], group, sessionid="abc123")
    assert expanded == "echo abc123 abc123 %"
    assert (
        _Config.expand_file("/dev/shm/r-%sessionid.jsonl", "xyz")
        == "/dev/shm/r-xyz.jsonl"
    )


def test_reportlog_flag_spelling() -> None:
    """pytest-reportlog's option is --report-log, not --reportlog."""
    text = (Path(__file__).resolve().parents[2] / "bridge.toml").read_text()
    assert (
        "--report-log /dev/shm/kaithem-reports/pytest-%sessionid.jsonl" in text
    )
    assert "--reportlog " not in text
    assert "UV_LINK_MODE" not in text  # engine-level default, see engine.py


def test_pages_validation(tmp_path: Path) -> None:
    path = tmp_path / "tests.toml"
    path.write_text(
        '[[pages]]\npage = "a/B"\npath = "x.md"\n'
        '[[pages]]\npage = "a/B"\npath = "y.md"\n'
    )
    with pytest.raises(ConfigError, match="duplicate page"):
        Config(path)
    path.write_text('[[pages]]\npage = "a/B"\n')
    with pytest.raises(ConfigError, match="path= is required"):
        Config(path)


def test_page_link_resolution(tmp_path: Path) -> None:
    (tmp_path / "guide").mkdir()
    (tmp_path / "guide" / "index.md").write_text("# Guide\n")
    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "notes.md").write_text("# Notes\n")
    (tmp_path / "tests.toml").write_text("")
    config = Config(tmp_path / "tests.toml")
    from cooperskeep_bridge.config import PageDef

    page: PageDef = {"page": "Totally/Different/Shortcut", "path": "guide"}
    # Dir without regard to shortcut: index.md wins.
    assert config.resolve_page_file(page) == tmp_path / "guide" / "index.md"
    page2: PageDef = {"page": "Shortcut", "path": "code/notes.md"}
    assert config.resolve_page_file(page2) == tmp_path / "code" / "notes.md"
    # Links resolve from the real file's directory, not the shortcut.
    from cooperskeep_bridge.app import BridgeApp

    engine = Engine(config)
    app = BridgeApp(engine)
    app._current_page_file = tmp_path / "guide" / "index.md"
    assert (
        app._resolve_markdown_link("../code/notes.md")
        == tmp_path / "code" / "notes.md"
    )
    assert app._resolve_markdown_link("https://example.com/x") is None


def test_proc_stats_aggregation() -> None:
    from cooperskeep_bridge.engine import (
        descendant_pids,
        pid_stats,
        stats_for_root,
    )

    mine = pid_stats(os.getpid())
    assert mine.processes == 1
    assert mine.rss_bytes > 0
    tree = stats_for_root(os.getpid())
    assert tree.processes >= 1
    assert os.getpid() in descendant_pids(os.getpid())


@pytest.mark.asyncio
async def test_last_disk_write_recorded(tmp_path: Path) -> None:
    """Accumulated disk write survives a short-lived process tree."""
    (tmp_path / "writer.py").write_text(
        "import time\n"
        "open('wrote.bin', 'wb').write(b'x' * 100000)\n"
        "time.sleep(1.5)\n"
    )
    config = _write(
        tmp_path,
        """
[testgroups.writer]
run = "python3 writer.py"
""",
    )
    engine = Engine(config)
    assert await engine.run_groups(["writer"]) is True
    node = engine.nodes["group:writer"]
    assert node.last_disk_write is not None
    assert node.last_disk_write > 0
    # No sockets opened: net totals are known-zero, not unknown.
    assert node.last_net_total == 0
    assert node.last_net_external == 0
    await engine.shutdown()


def test_parse_ss_loopback_split() -> None:
    from cooperskeep_bridge.engine import parse_ss

    def conn(
        local: str, peer: str, pid: int | None, sent: int, recv: int
    ) -> str:
        line = f"ESTAB 0 0 {local} {peer}"
        if pid is not None:
            line += f' users:(("svc",pid={pid},fd=3))'
        return f"{line}\n\t bytes_sent:{sent} bytes_received:{recv}\n"

    text = (
        "State Recv-Q Send-Q Local:Port Peer:Port\n"
        + conn("127.0.0.1:5432", "127.0.0.1:41000", None, 1200, 800)
        + conn("10.0.0.5:443", "93.184.216.34:51234", None, 5000, 9000)
        + "LISTEN 0 128 0.0.0.0:8080 0.0.0.0:*\n"
        + "\t bytes_sent:0 bytes_received:0\n"
        + conn("[::1]:9000", "[::1]:41001", None, 70, 30)
        + conn("192.168.1.9:22", "192.168.1.20:60000", 4242, 11, 22)
    )
    # Only sockets with an owning pid are attributed.
    assert [s.pid for s in parse_ss(text)] == [4242]

    owned = (
        conn("127.0.0.1:5432", "127.0.0.1:41000", 11, 1200, 800)
        + conn("10.0.0.5:443", "93.184.216.34:51234", 12, 5000, 9000)
        + conn("192.168.1.9:22", "192.168.1.20:60000", 4242, 11, 22)
    )
    stats = parse_ss(owned)
    assert len(stats) == 3
    loop, wan, lan = stats
    assert (loop.pid, loop.bytes_sent, loop.bytes_received) == (11, 1200, 800)
    assert loop.external is False
    assert (wan.pid, wan.bytes_sent, wan.bytes_received) == (12, 5000, 9000)
    assert wan.external is True
    assert (lan.pid, lan.bytes_sent, lan.bytes_received) == (4242, 11, 22)
    assert lan.external is True


def test_sample_node_accumulates(tmp_path: Path) -> None:
    """First tick counts full counters; later ticks add only deltas."""
    from cooperskeep_bridge.engine import SocketStat, _Metrics

    engine = Engine(_write(tmp_path))
    node_id = "group:sample"
    engine._metrics[node_id] = _Metrics()
    pid = os.getpid()
    parents = {pid: 0}
    loop = SocketStat(pid=pid, local="127.0.0.1:1", peer="127.0.0.1:2")
    wan = SocketStat(pid=pid, local="10.0.0.5:3", peer="1.1.1.1:4")
    wan.external = True
    loop.bytes_sent, loop.bytes_received = 100, 50
    wan.bytes_sent, wan.bytes_received = 10, 5
    engine._sample_node(node_id, pid, parents, [loop, wan])
    metrics = engine._metrics[node_id]
    assert metrics.net_total == 165
    assert metrics.net_external == 15
    disk_first = metrics.disk
    # Same counters again: no new bytes.
    engine._sample_node(node_id, pid, parents, [loop, wan])
    assert metrics.net_total == 165
    assert metrics.net_external == 15
    assert metrics.disk >= disk_first
    # Counters advance: only the delta is added.
    loop.bytes_sent += 40
    wan.bytes_received += 60
    engine._sample_node(node_id, pid, parents, [loop, wan])
    assert metrics.net_total == 265
    assert metrics.net_external == 75
    assert metrics.procs == 1
    engine._metrics.pop(node_id)


@pytest.mark.asyncio
async def test_no_detect_inline_fixture_considered_started(
    tmp_path: Path,
) -> None:
    """No detect=: RUNNING once run= completes, across scans."""
    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[fixtures.setup]
run = "echo ran >> runs.txt; touch setup.done"
ready_wait = "test -f setup.done"
teardown = "rm -f setup.done"

[testgroups.g]
run = "echo ok"
depends = "setup"
""",
    )
    engine = Engine(config)
    assert await engine.run_groups(["g"]) is True
    # run= completed and the ready_wait gate passed: started.
    assert engine.nodes["fixture:setup"].status is Status.RUNNING
    # A scan has nothing to probe and must not clobber RUNNING
    # back to UNKNOWN.
    results = await engine.scan_fixtures(["setup"])
    assert results["setup"] is Status.RUNNING
    assert len((tmp_path / "runs.txt").read_text().splitlines()) == 1
    # Reuse: already started, so run= is not re-executed.
    assert await engine.run_groups(["g"], reuse_fixtures=True) is True
    assert len((tmp_path / "runs.txt").read_text().splitlines()) == 1
    # Teardown ends the started state.
    assert await engine.teardown_fixtures(["setup"]) is True
    assert engine.nodes["fixture:setup"].status is Status.UNKNOWN
    results = await engine.scan_fixtures(["setup"])
    assert results["setup"] is Status.UNKNOWN
    await engine.shutdown()


@pytest.mark.asyncio
async def test_inline_detect_scan_and_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inline fixture with detect= (bt-style bluetoothctl probe)."""
    from cooperskeep_bridge.engine import Status

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "bluetoothctl"
    stub.write_text("#!/bin/sh\ncat controllers.txt 2>/dev/null || true\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    (tmp_path / "env.json").write_text(
        '{"host_address": "AA:BB:CC:DD:EE:01",'
        ' "target_address": "AA:BB:CC:DD:EE:02"}\n'
    )
    (tmp_path / "detect.sh").write_text(
        """#!/bin/bash
controllers="$(bluetoothctl list 2>/dev/null)" || exit 1
addresses="$(python3 - <<'PYEOF'
import json
d = json.load(open("env.json"))
print(d["host_address"])
print(d["target_address"])
PYEOF
)" || exit 1
host_address="$(sed -n 1p <<<"$addresses")"
target_address="$(sed -n 2p <<<"$addresses")"
grep -qi "$host_address" <<<"$controllers" &&
    grep -qi "$target_address" <<<"$controllers"
"""
    )
    config = _write(
        tmp_path,
        """
[fixtures.fakebt]
run = "echo ran >> runs.txt"
detect = "bash detect.sh"
teardown = "rm -f controllers.txt"

[testgroups.g]
run = "echo ok"
depends = "fakebt"
""",
    )
    engine = Engine(config)
    # No controllers listed yet: detect probes STOPPED (not UNKNOWN).
    results = await engine.scan_fixtures(["fakebt"])
    assert results["fakebt"] is Status.STOPPED
    # Both fake controllers appear in bluetoothctl list: started.
    (tmp_path / "controllers.txt").write_text(
        "Controller AA:BB:CC:DD:EE:01 host\n"
        "Controller aa:bb:cc:dd:ee:02 target\n"
    )
    results = await engine.scan_fixtures(["fakebt"])
    assert results["fakebt"] is Status.RUNNING
    # Reuse recognises it as started without re-running setup.
    await engine.ensure_fixtures(["fakebt"], reuse_running=True)
    assert not (tmp_path / "runs.txt").exists()
    # Teardown removes the controllers and is verified by detect=.
    assert await engine.teardown_fixtures(["fakebt"]) is True
    assert engine.nodes["fixture:fakebt"].status is Status.STOPPED
    await engine.shutdown()


def test_real_bt_fixture_detect_uses_bluetoothctl() -> None:
    text = (Path(__file__).resolve().parents[2] / "bridge.toml").read_text()
    bt_section = text.split("[fixtures.bt]")[1].split("[fixtures.")[0]
    assert "detect =" in bt_section
    assert "bluetoothctl list" in bt_section
    assert "host_address" in bt_section
    assert "target_address" in bt_section


@pytest.mark.asyncio
async def test_run_many_test_node_live_stats(tmp_path: Path) -> None:
    """run_many: a RUNNING test file shares the group child's stats."""
    from cooperskeep_bridge.engine import Status

    (tmp_path / "busy.py").write_text(
        "import time\nt = time.time()\nwhile time.time() - t < 20:\n    pass\n"
    )
    config = _write(
        tmp_path,
        """
[testgroups.g]
pattern = "t_*.py"
run_many = "python3 busy.py"
run_one = "python3 busy.py"
""",
    )
    engine = Engine(config)
    task = asyncio.create_task(engine.run_groups(["g"]))
    for _ in range(100):
        if engine._child_owner == "group:g":  # noqa: SLF001
            break
        await asyncio.sleep(0.05)
    assert engine._child_owner == "group:g"  # noqa: SLF001
    tid = "test:g:t_one.py"
    # Not RUNNING yet (no report watcher here): no stats.
    assert engine.node_stats(tid) is None
    # As the report watcher would mark it mid-run:
    engine.nodes[tid].status = Status.RUNNING
    first = engine.node_stats(tid)
    assert first is not None and first.processes >= 1
    await asyncio.sleep(1.2)
    second = engine.node_stats(tid)
    assert second is not None
    assert second.cpu_seconds >= first.cpu_seconds
    await engine.stop()
    assert await asyncio.wait_for(task, timeout=10) is False
    await engine.shutdown()


@pytest.mark.asyncio
async def test_group_stats_not_attributed_fixture_child(
    tmp_path: Path,
) -> None:
    """A waiting group gets no stats from a fixture's run= child."""
    (tmp_path / "busy.py").write_text(
        "import time\nt = time.time()\nwhile time.time() - t < 20:\n    pass\n"
    )
    config = _write(
        tmp_path,
        """
[fixtures.slow]
run = "python3 busy.py"

[testgroups.g]
run = "echo ok"
depends = "slow"
""",
    )
    engine = Engine(config)
    task = asyncio.create_task(engine.run_groups(["g"]))
    for _ in range(100):
        if engine._child_owner == "fixture:slow":  # noqa: SLF001
            break
        await asyncio.sleep(0.05)
    assert engine._child_owner == "fixture:slow"  # noqa: SLF001
    # Inline fixture: live stats via its own foreground child.
    assert engine.node_stats("fixture:slow") is not None
    # Group is only waiting on the fixture: no stats attributed.
    assert engine.node_stats("group:g") is None
    await engine.stop()
    assert await asyncio.wait_for(task, timeout=10) is False
    await engine.shutdown()


@pytest.mark.asyncio
async def test_sampler_proc_metrics_not_gated_by_ss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CPU/RAM update on the /proc tick even if ss is slow."""
    import cooperskeep_bridge.engine as engine_module
    from cooperskeep_bridge.engine import _Metrics

    engine = Engine(_write(tmp_path))
    node_id = "group:echo"
    engine._metrics[node_id] = _Metrics()  # noqa: SLF001
    engine._stat_roots[node_id] = os.getpid()  # noqa: SLF001

    async def slow_sockets() -> list[object]:
        await asyncio.sleep(3)
        return []

    monkeypatch.setattr(engine_module, "sample_sockets", slow_sockets)
    engine._ensure_sampler()  # noqa: SLF001
    # Poll inside the ss stub's 3s: /proc metrics must go live on
    # the sampler's first tick, without waiting for ss.
    for _ in range(40):
        if engine._metrics[node_id].procs >= 1:  # noqa: SLF001
            break
        await asyncio.sleep(0.05)
    metrics = engine._metrics[node_id]  # noqa: SLF001
    assert metrics.procs >= 1
    assert metrics.rss > 0
    await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_pages_and_clear(tmp_path: Path) -> None:
    (tmp_path / "help").mkdir()
    (tmp_path / "help" / "index.md").write_text("# Hi\n\n[notes](notes.md)\n")
    (tmp_path / "help" / "notes.md").write_text("# Notes\n")
    config = _write(
        tmp_path,
        """
[[pages]]
page = "Guide"
path = "help"

[[pages]]
page = "Guide/Notes shortcut"
path = "help/notes.md"
""",
    )
    from cooperskeep_bridge.app import BridgeApp

    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert "page:Guide" in app._tree_nodes
        assert "page:Guide/Notes shortcut" in app._tree_nodes
        app._select_node("page:Guide")
        await pilot.pause()
        assert app.query_one("#pages-pane").has_class("visible")
        # Real tree-click path: NodeSelected with the leaf's data must
        # resolve to the page (regression: page nodes were missing
        # from engine.nodes, so clicks fell back to the dashboard).
        from textual.widgets import Tree

        tree = app.query_one("#tree", Tree)
        leaf = app._tree_nodes["page:Guide"]
        app._selected = "dashboard"
        # Expand ancestors as a user clicking through would, then
        # deliver the real selection event for the leaf.
        node = leaf
        while node.parent is not None:
            node.parent.expand()
            node = node.parent
        tree.move_cursor(leaf)
        await pilot.pause()
        app._on_tree_selected(Tree.NodeSelected(leaf))
        await pilot.pause()
        assert app._selected == "page:Guide"
        assert app.query_one("#pages-pane").has_class("visible")
        # Category parent click is a no-op (no dashboard jump).
        app._selected = "dashboard"

        def _find_data_none(node: object) -> object | None:
            if getattr(node, "data", "x") is None:
                return node
            for child in getattr(node, "children", []):
                found = _find_data_none(child)
                if found is not None:
                    return found
            return None

        event_node = _find_data_none(tree.root)
        assert event_node is not None  # a category parent exists

        class _FakeEvent:
            node = event_node

        app._on_tree_selected(Tree.NodeSelected(event_node))
        assert app._selected == "dashboard"
        # Real-FS relative link: help/index.md -> notes.md beside it.
        target = app._resolve_markdown_link("notes.md")
        assert target is not None and target.name == "notes.md"
        # Console toolbar title + clear button exist.
        from textual.widgets import Button, Static

        assert app.query_one("#btn-clear-console", Button) is not None
        app._select_node("dashboard")
        await pilot.pause()
        assert "Console" in str(
            app.query_one("#console-title", Static).render()
        )
        await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_dashboard_live_log_flush(tmp_path: Path) -> None:
    """Batched flush shows live lines on the dashboard pane.

    Regression: _refresh_panes only wrote when the selected id
    equalled the emitting node, so the combined dashboard log
    never updated live.
    """
    config = _write(tmp_path)
    from textual.widgets import Log

    from cooperskeep_bridge.app import BridgeApp

    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert app._selected == "dashboard"
        engine._emit("line", "dashboard", "hello-dashboard")
        app._flush_log()
        await pilot.pause()
        pane = app.query_one("#log-pane", Log)
        lines = [str(line) for line in pane.lines]
        assert any("hello-dashboard" in line for line in lines)
        # A flush with nothing new must not duplicate lines.
        app._flush_log()
        await pilot.pause()
        again = [str(line) for line in pane.lines]
        assert again == lines
        await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_clear_console_stays_cleared(
    tmp_path: Path,
) -> None:
    """Clearing a node's console stays cleared on reselection.

    Regression: clear emptied the widget, but _load_log replayed
    the whole engine log on every selection, so cleared output
    came back after switching away and back. Only lines emitted
    after the clear may reappear; engine history is untouched.
    """
    config = _write(tmp_path)
    from textual.widgets import Log

    from cooperskeep_bridge.app import BridgeApp, ConfirmModal

    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        node_id = "test:echo:t_one.py"
        node = engine.nodes[node_id]
        node.log.append("before-clear")
        app._select_node(node_id)
        await pilot.pause()
        pane = app.query_one("#log-pane", Log)
        assert any("before-clear" in str(line) for line in pane.lines)
        app.action_clear_console()
        await pilot.pause()
        assert isinstance(app.screen, ConfirmModal)
        await pilot.click("#confirm-yes")
        await pilot.pause()
        assert list(pane.lines) == []
        # New output after the clear is shown live...
        node.log.append("after-clear")
        app._emitted[node_id] = app._emitted.get(node_id, 0) + 1
        app._log_dirty = True
        app._flush_log()
        await pilot.pause()
        assert any("after-clear" in str(line) for line in pane.lines)
        # ...while pre-clear output stays gone after switching
        # away and back.
        app._select_node("dashboard")
        await pilot.pause()
        app._select_node(node_id)
        await pilot.pause()
        texts = [str(line) for line in pane.lines]
        assert not any("before-clear" in text for text in texts)
        assert any("after-clear" in text for text in texts)
        assert any("before-clear" in line for line in node.log)
        await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_pages_scroll(tmp_path: Path) -> None:
    """Long pages scroll: Markdown sits in a VerticalScroll.

    Regression: Markdown (height:auto, overflow hidden) was a
    direct child of the pages Vertical, so content past the pane
    was clipped with no scrollable ancestor.
    """
    (tmp_path / "help.md").write_text(
        "# Help\n\n" + "\n\n".join(f"Paragraph {i}." for i in range(200))
    )
    config = _write(
        tmp_path,
        """
[[pages]]
page = "Guide"
path = "help.md"
""",
    )
    from textual.containers import VerticalScroll

    from cooperskeep_bridge.app import BridgeApp

    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        app._select_node("page:Guide")
        await pilot.pause()
        await pilot.pause()
        scroller = app.query_one("#pages-scroll", VerticalScroll)
        assert scroller.max_scroll_y > 0
        scroller.scroll_to(y=100, animate=False)
        await pilot.pause()
        await pilot.pause()
        assert scroller.scroll_y == 100
        await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_console_scrollback(tmp_path: Path) -> None:
    """Interactive console keeps scrollback and reading position.

    Regression: only the live pyte screenful was rendered, so
    scrolled-off lines were gone and there was nothing to scroll.
    """
    config = _write(tmp_path)
    from textual.widgets import RichLog

    from cooperskeep_bridge.app import BridgeApp

    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        app._select_node("action:Foo/Bar Baz/Cat")
        await pilot.press("r")
        for _ in range(30):
            await asyncio.sleep(0.2)
            await pilot.pause()
            if app._selected.startswith("session:"):
                break
        assert app._selected.startswith("session:")
        session_id = app._selected
        console = app.query_one("#console-log", RichLog)
        app._feed_pty(
            session_id,
            "".join(f"line-{i:03d}\r\n" for i in range(100)).encode(),
        )
        app._render_vt(session_id)
        await pilot.pause()
        await pilot.pause()
        await pilot.pause()
        # Fast path: screen-only render fits the pane (no scroll
        # yet); wheel-up expansion renders the full scrollback.
        assert console.max_scroll_y == 0
        assert app.expand_console_history() is True
        # Already expanded: a second expand is a no-op.
        assert app.expand_console_history() is False
        for _ in range(20):
            await asyncio.sleep(0.05)
            await pilot.pause()
            if console.max_scroll_y > 0:
                break
        # Scrollback exists and the view starts at the bottom.
        assert console.max_scroll_y > 0
        assert console.scroll_y == console.max_scroll_y
        # Earliest lines are reachable at the top of the scrollback.
        console.scroll_home(animate=False)
        await pilot.pause()
        await pilot.pause()
        assert console.scroll_y == 0
        assert "line-000" in str(console.render_line(0))
        # New output must not yank a scrolled-up view to the bottom.
        console.scroll_to(y=10, animate=False)
        await pilot.pause()
        await pilot.pause()
        assert console.scroll_y == 10
        app._feed_pty(
            session_id,
            "".join(f"more-{i:03d}\r\n" for i in range(10)).encode(),
        )
        await asyncio.sleep(0.2)
        app._render_vt(session_id)
        await pilot.pause()
        await pilot.pause()
        await pilot.pause()
        assert console.scroll_y == 10
        await engine.shutdown()


def _pytest_event(
    nodeid: str, when: str, outcome: str, message: str = ""
) -> str:
    import json as _json

    file = nodeid.split("::")[0]
    event = {
        "$report_type": "TestReport",
        "nodeid": nodeid,
        "location": [file, 0, nodeid.split("::")[-1]],
        "outcome": outcome,
        "when": when,
    }
    if outcome == "failed":
        event["longrepr"] = {
            "reprcrash": {"message": message, "path": file, "lineno": 1}
        }
    return _json.dumps(event)


@pytest.mark.asyncio
async def test_sticky_failure_teardown_pass(tmp_path: Path) -> None:
    """Regression: teardown=passed must not erase call=failed."""
    from cooperskeep_bridge.engine import ReportTally, Status

    config = _write(tmp_path)
    engine = Engine(config)
    tallies: dict[str, ReportTally] = {}
    seen: set[str] = set()
    prefix = "test:echo:"
    for node in list(engine.nodes.values()):
        if node.node_id.startswith(prefix):
            node.status = Status.RUNNING
    events = [
        _pytest_event("t_one.py::test_ok", "call", "passed"),
        _pytest_event(
            "t_one.py::test_boom",
            "call",
            "failed",
            "AssertionError: kaboom-marker",
        ),
        _pytest_event("t_one.py::test_boom", "teardown", "passed"),
        _pytest_event("t_one.py::test_ok", "teardown", "passed"),
        _pytest_event("t_two.py::test_fine", "call", "passed"),
        _pytest_event("t_two.py::test_fine", "teardown", "passed"),
    ]
    for line in events:
        engine._handle_report_line("echo", line, seen, tallies)
    # Mid-run: failing file is FAILED (sticky), clean file is RUNNING
    # (never prematurely PASSED).
    assert engine.nodes["test:echo:t_one.py"].status is Status.FAILED
    assert engine.nodes["test:echo:t_two.py"].status is Status.RUNNING
    # Log names the failing test.
    log_text = "\n".join(engine.nodes["test:echo:t_one.py"].log)
    assert "test_boom" in log_text
    assert "kaboom-marker" in log_text
    # Reconcile: failing file stays FAILED, clean file becomes PASSED.
    engine._reconcile_report_tally("echo", "t_one.py", tallies["t_one.py"])
    engine._reconcile_report_tally("echo", "t_two.py", tallies["t_two.py"])
    assert engine.nodes["test:echo:t_one.py"].status is Status.FAILED
    assert engine.nodes["test:echo:t_one.py"].failures
    assert "test_boom" in engine.nodes["test:echo:t_one.py"].failures[0]
    assert engine.nodes["test:echo:t_two.py"].status is Status.PASSED
    await engine.shutdown()


@pytest.mark.asyncio
async def test_report_watcher_e2e_sticky(tmp_path: Path) -> None:
    """Watcher path: emitted events for a failing pytest file."""
    from cooperskeep_bridge.engine import Status

    (tmp_path / "emit2.py").write_text(
        "import os\n"
        "p = os.environ['KAITHEM_REPORTLOG_FILE']\n"
        "lines = [\n"
        '  \'{"nodeid": "t_one.py::test_a", "location": '
        '["t_one.py", 0, "test_a"], "outcome": "passed", '
        '"when": "call"}\',\n'
        '  \'{"nodeid": "t_one.py::test_b", "location": '
        '["t_one.py", 1, "test_b"], "outcome": "failed", '
        '"when": "call", "longrepr": {"reprcrash": '
        '{"message": "AssertionError: nope"}}}\',\n'
        '  \'{"nodeid": "t_one.py::test_b", "location": '
        '["t_one.py", 1, "test_b"], "outcome": "passed", '
        '"when": "teardown"}\',\n'
        "]\n"
        "open(p, 'a').write('\\n'.join(lines) + '\\n')\n"
    )
    report = tmp_path / "reports" / "r-%sessionid.jsonl"
    config = _write(
        tmp_path,
        f"""
[testgroups.rep]
pattern = "t_*.py"
run_many = "python3 emit2.py"
reportlog_file = "{report}"
""",
    )
    engine = Engine(config)
    assert await engine.run_groups(["rep"]) is True
    assert engine.nodes["test:rep:t_one.py"].status is Status.FAILED
    assert any(
        "test_b" in failure
        for failure in engine.nodes["test:rep:t_one.py"].failures
    )
    await engine.shutdown()


@pytest.mark.asyncio
async def test_single_fixture_start_stop(tmp_path: Path) -> None:
    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[fixtures.only]
background = "touch only.flag; sleep 30"
detect = "test -f only.flag"
teardown = "rm -f only.flag"
""",
    )
    engine = Engine(config)
    await engine.start_fixture("only")
    assert engine.nodes["fixture:only"].status is Status.RUNNING
    assert (tmp_path / "only.flag").exists()
    assert await engine.stop_fixture("only") is True
    assert engine.nodes["fixture:only"].status is Status.STOPPED
    assert not (tmp_path / "only.flag").exists()
    await engine.shutdown()


@pytest.mark.asyncio
async def test_dynamic_buttons_pilot(tmp_path: Path) -> None:
    (tmp_path / "help").mkdir()
    (tmp_path / "help" / "index.md").write_text("# Guide\n")
    config = _write(
        tmp_path,
        """
[fixtures.only]
background = "touch only.flag; sleep 30"
detect = "test -f only.flag"
teardown = "rm -f only.flag"

[testgroups.g]
pattern = "t_*.py"
run_one = "echo %f"

[[actions]]
name = "Hello act"
cmd = "echo hi"

[[pages]]
page = "Guide"
path = "help"
""",
    )
    from cooperskeep_bridge.app import BridgeApp

    engine = Engine(config)
    app = BridgeApp(engine)

    def labels() -> list[str]:
        from textual.widgets import Button

        return [
            str(b.label)
            for b in app.query("#dyn-buttons Button").results(Button)
        ]

    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.pause()
        # Dashboard: run-all + teardown-all, no fixture buttons.
        dash = labels()
        assert any("Run all tests" in s for s in dash)
        assert any("Teardown all fixtures" in s for s in dash)
        assert not any("Stop fixture" in s for s in dash)
        # Test file: primary names the file.
        app._select_node("test:g:t_one.py")
        await pilot.pause()
        assert any("Run test t_one.py" in s for s in labels())
        assert not any("Teardown all" in s for s in labels())
        # Fixture stopped: Start fixture only (no stop).
        app._select_node("fixture:only")
        await pilot.pause()
        for _ in range(20):
            fl = labels()
            if any("Start fixture only" in s for s in fl):
                break
            await asyncio.sleep(0.15)
            await pilot.pause()
            app._refresh_buttons()
        fl = labels()
        assert any("Start fixture only" in s for s in fl)
        assert not any("Stop fixture" in s for s in fl)
        # Start it via the button handler, then buttons flip.
        app.action_fixture_start()
        for _ in range(30):
            await asyncio.sleep(0.2)
            await pilot.pause()
            if "Stop fixture only" in " ".join(labels()):
                break
        assert any("Stop fixture only" in s for s in labels())
        assert any("Restart fixture only" in s for s in labels())
        # Stop it via engine API (confirm modal path is covered by
        # handler wiring; avoid modal friction here).
        assert await engine.stop_fixture("only") is True
        app._refresh_buttons()
        await pilot.pause()
        assert any("Start fixture only" in s for s in labels())
        # Action: launch button names the action; page: no buttons.
        app._select_node("action:Hello act")
        await pilot.pause()
        assert any("Launch Hello act" in s for s in labels())
        app._select_node("page:Guide")
        await pilot.pause()
        assert labels() == []
        await engine.shutdown()


@pytest.mark.asyncio
async def test_drain_grace_daemon_holds_pipe(tmp_path: Path) -> None:
    """Regression: command exits, daemon grandchild holds stdout.

    The run must proceed after a short grace instead of hanging
    forever waiting for pipe EOF (the bluetooth-style hang).
    """
    (tmp_path / "setup.sh").write_text(
        "#!/bin/bash\nsleep 30 &\necho setup-done\ntouch env.json\n"
    )
    config = _write(
        tmp_path,
        """
[fixtures.bt]
run = "bash setup.sh"

[testgroups.g]
pattern = "t_*.py"
run_one = "echo ok"
depends = "bt"
""",
    )
    engine = Engine(config)
    ok = await asyncio.wait_for(engine.run_groups(["g"]), timeout=20)
    assert ok is True
    assert engine.nodes["group:g"].status.value == "passed"
    assert any("not waiting" in line for line in engine.nodes["fixture:bt"].log)
    await engine.shutdown()


@pytest.mark.asyncio
async def test_button_visibility_while_running(
    tmp_path: Path,
) -> None:
    config = _write(
        tmp_path,
        """
[testgroups.slow]
run = "sleep 30"
""",
    )
    from textual.widgets import Button

    from cooperskeep_bridge.app import BridgeApp

    engine = Engine(config)
    app = BridgeApp(engine)

    def labels() -> list[str]:
        return [
            str(b.label)
            for b in app.query("#dyn-buttons Button").results(Button)
        ]

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        # Dashboard idle: Run all tests, no Stop.
        assert any("Run all tests" in s for s in labels())
        assert not any("Stop test run" in s for s in labels())
        # Start a slow run via the Run all button action, then
        # buttons flip.
        app._select_node("dashboard")
        app.action_run_all()
        for _ in range(20):
            await asyncio.sleep(0.2)
            await pilot.pause()
            if any("Stop test run" in s for s in labels()):
                break
        assert any("Stop test run" in s for s in labels())
        assert not any("Run all tests" in s for s in labels())
        # Group selected while running: Stop group shown, Run hidden.
        app._select_node("group:slow")
        await pilot.pause()
        for _ in range(20):
            if any("Stop group slow" in s for s in labels()):
                break
            await asyncio.sleep(0.15)
            await pilot.pause()
            app._refresh_buttons()
        gl = labels()
        assert any("Stop group slow" in s for s in gl)
        assert not any("Run group slow" in s for s in gl)
        await engine.stop()
        await asyncio.sleep(0.5)
        await pilot.pause()
        app._refresh_buttons()
        await pilot.pause()
        assert any("Run group slow" in s for s in labels())
        await engine.shutdown()


@pytest.mark.asyncio
async def test_ready_wait_parallel_gate(tmp_path: Path) -> None:
    """ready_wait polls in parallel with start; tests wait for both."""
    import time as _time

    from cooperskeep_bridge.engine import Status

    (tmp_path / "serve.py").write_text(
        "import time\n"
        "time.sleep(1.5)\n"
        "open('ready.flag', 'w').write('ok')\n"
        "time.sleep(30)\n"
    )
    config = _write(
        tmp_path,
        """
[fixtures.svc]
background = "python3 serve.py"
detect = "test -f ready.flag"
ready_wait = "test -f ready.flag"
detect_timeout = 20

[testgroups.g]
pattern = "t_*.py"
run_one = "test -f ready.flag && echo ready-ok"
depends = "svc"
""",
    )
    engine = Engine(config)
    began = _time.monotonic()
    ok = await asyncio.wait_for(engine.run_groups(["g"]), timeout=30)
    elapsed = _time.monotonic() - began
    assert ok is True
    # Gate waited for the flag (~1.5s) but not the full 30s sleep.
    assert elapsed < 15
    assert engine.nodes["fixture:svc"].status is Status.RUNNING
    await engine.shutdown()


@pytest.mark.asyncio
async def test_ready_wait_runonly_and_timeout(tmp_path: Path) -> None:
    """Run-only fixture: ready_wait gates after run; timeout fails."""
    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[fixtures.slowsetup]
run = "sleep 1; touch done.flag"
ready_wait = "test -f done.flag"
detect_timeout = 20

[testgroups.g]
run = "echo ok"
depends = "slowsetup"

[fixtures.never]
background = "sleep 30"
detect = "false"
ready_wait = "false"
detect_timeout = 2

[testgroups.h]
run = "echo ok"
depends = "never"
""",
    )
    engine = Engine(config)
    assert await asyncio.wait_for(engine.run_groups(["g"]), timeout=20) is True
    assert await asyncio.wait_for(engine.run_groups(["h"]), timeout=20) is False
    assert engine.nodes["group:h"].status is Status.FAILED
    await engine.shutdown()


def test_vt_row_text_styles() -> None:
    from typing import cast

    import pyte
    from rich.style import Style
    from textual.content import Content
    from textual.events import Key

    from cooperskeep_bridge.app import BridgeApp, _key_to_ansi, _rich_color

    screen = pyte.Screen(60, 3)
    stream = pyte.ByteStream(screen)
    stream.feed(
        b"plain \x1b[1mbold\x1b[0m "
        b"\x1b[31mred\x1b[0m "
        b"\x1b[91mbright\x1b[0m "
        b"\x1b[38;5;196m256\x1b[0m "
        b"\x1b[38;2;10;20;30mrgb\x1b[0m "
        b"\x1b[3mital\x1b[0m "
        b"\x1b[48;5;240mbg\x1b[0m end"
    )
    text = cast(Content, BridgeApp._vt_row_text(screen.buffer[0]))  # noqa: SLF001
    plain = str(text)
    # Regression: assemble tuples are (text, style) — the visible
    # text is the program output, never the style specs.
    assert plain.rstrip() == screen.display[0].rstrip()
    assert "color(" not in plain
    styles = {span.style for span in text.spans}
    for style in styles:
        Style.parse(str(style))  # every emitted spec must parse
    assert {
        "bold",
        "red",
        "bright_red",
        "#ff0000",
        "#0a141e",
        "italic",
        "on #585858",
    } <= styles

    def _span_at(content: Content, index: int) -> str:
        for span in content.spans:
            if span.start <= index < span.end:
                return str(span.style)
        return ""

    # Cursor overlay: reverse-video at the cursor column, padding
    # with a reversed space when past the last written cell.
    cursor_text = cast(
        Content,
        BridgeApp._vt_row_text(screen.buffer[0], cursor_x=6),  # noqa: SLF001
    )
    assert str(cursor_text).rstrip() == plain.rstrip()
    assert str(cursor_text)[6] == "b"
    assert "reverse" in _span_at(cursor_text, 6)
    past_text = cast(
        Content,
        BridgeApp._vt_row_text(screen.buffer[0], cursor_x=45),  # noqa: SLF001
    )
    past_plain = str(past_text)
    assert len(past_plain) == 46 and past_plain[45] == " "
    assert "reverse" in _span_at(past_text, 45)
    # Cursor addressing / overwrite semantics come from pyte itself.
    stream.feed(b"\x1b[HOVER")
    assert screen.display[0].startswith("OVER")
    # pyte color translation + key mapping.
    assert _rich_color("brightred") == "bright_red"
    assert _rich_color("ff0000") == "#ff0000"
    assert _rich_color("red") == "red"
    assert _key_to_ansi(Key("enter", None)) == "\r"
    assert _key_to_ansi(Key("backspace", None)) == "\x7f"
    assert _key_to_ansi(Key("ctrl+c", None)) == "\x03"
    assert _key_to_ansi(Key("ctrl+d", None)) == "\x04"
    assert _key_to_ansi(Key("up", None)) == "\x1b[A"
    assert _key_to_ansi(Key("f5", None)) == "\x1b[15~"
    assert _key_to_ansi(Key("shift+tab", None)) == "\x1b[Z"
    assert _key_to_ansi(Key("a", "a")) == "a"
    assert _key_to_ansi(Key("R", "R")) == "R"
    assert _key_to_ansi(Key("space", " ")) == " "
    assert _key_to_ansi(Key("alt+x", "x")) == "\x1bx"


@pytest.mark.asyncio
async def test_vt_pilot_interactive(tmp_path: Path) -> None:
    """Interactive session renders through pyte (ANSI-aware)."""
    (tmp_path / "echoer.py").write_text(
        "import sys\n"
        "for line in sys.stdin:\n"
        "    print('got:' + line.strip(), flush=True)\n"
    )
    config = _write(
        tmp_path,
        """
[[actions]]
name = "Echoer"
cmd = "python3 -u echoer.py"
interactive = true
""",
    )
    from textual.widgets import RichLog

    from cooperskeep_bridge.app import BridgeApp

    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        app._select_node("action:Echoer")
        await pilot.press("r")
        for _ in range(30):
            await asyncio.sleep(0.2)
            await pilot.pause()
            if app._selected.startswith("session:"):
                break
        assert app._selected.startswith("session:")
        session_id = app._selected
        # No Input bar: click the terminal so it captures the
        # keyboard, then type into the session.
        await pilot.click("#console-log")
        await pilot.pause()
        assert app.focused is not None and app.focused.id == "console-log"
        for char in "hello-vt":
            await pilot.press(char)
        await pilot.press("enter")
        screen = app._vt_screens.get(session_id)
        assert screen is not None
        console = app.query_one("#console-log", RichLog)

        def rendered_text() -> str:
            return "\n".join(
                str(console.render_line(y))
                for y in range(console.size.height + 5)
            )

        # Fast path: the RichLog repaints on its own ~16ms timer as
        # output arrives — no _tick() call needed (regression: this
        # waited for the 0.5s inspector tick).
        for _ in range(60):
            await asyncio.sleep(0.05)
            await pilot.pause()
            if "got:hello-vt" in rendered_text():
                break
        assert "got:hello-vt" in rendered_text()
        joined = "\n".join(screen.display)
        assert "got:hello-vt" in joined
        # Cursor overlay sits on pyte's cursor row (regression: the
        # cursor glyph was appended as a line below all rows).
        cursor = screen.cursor
        assert not cursor.hidden
        cursor_row = console.render_line(cursor.y)
        assert any(getattr(seg.style, "reverse", False) for seg in cursor_row)
        # While the terminal has focus, app keys go to the session:
        # "s" is typed (echoer replies got:s), not Stop-session.
        await pilot.press("s")
        await pilot.press("enter")
        await asyncio.sleep(0.8)
        await pilot.pause()
        app._tick()
        await pilot.pause()
        joined = "\n".join(screen.display)
        assert "got:s" in joined
        assert engine.sessions[session_id].ended_at is None
        assert list(engine.sessions) == [session_id]
        await engine.stop_session(session_id)
        await engine.shutdown()


@pytest.mark.asyncio
async def test_fixture_log_tail_on_early_exit(tmp_path: Path) -> None:
    """Dead-on-start fixture: its log_file tail lands in the node log."""
    from cooperskeep_bridge.engine import Status

    (tmp_path / "crash.py").write_text(
        "import sys\n"
        "print('Traceback (most recent call last):', flush=True)\n"
        "print('ImportError: boom-marker', flush=True)\n"
        "sys.exit(3)\n"
    )
    config = _write(
        tmp_path,
        """
[fixtures.svc]
background = "python3 crash.py"
detect = "false"
detect_timeout = 10

[testgroups.g]
run = "echo ok"
depends = "svc"
""",
    )
    engine = Engine(config)
    assert await engine.run_groups(["g"]) is False
    node = engine.nodes["fixture:svc"]
    assert node.status is Status.FAILED
    log_text = "\n".join(node.log)
    assert "boom-marker" in log_text
    assert engine.nodes["group:g"].status is Status.FAILED
    await engine.shutdown()


def test_playwright_reporter_wiring() -> None:
    """TOML must use the real reporter path + comma reporter form.

    Regression: --reporter=./status-reporter.ts did not resolve
    (MODULE_NOT_FOUND), and repeated --reporter flags keep only
    the last one — so no file_done events for live status.
    """
    text = (Path(__file__).resolve().parents[2] / "bridge.toml").read_text()
    assert "--reporter=./playwright/status-reporter.ts" in text
    assert "--reporter=./status-reporter.ts" not in text
    assert "--reporter=./playwright/status-reporter.ts,html" in text
    assert "--reporter=html" not in text
    # Reporter file must exist at the path the TOML names.
    reporter = (
        Path(__file__).resolve().parents[2]
        / "playwright"
        / "status-reporter.ts"
    )
    assert reporter.is_file()


@pytest.mark.asyncio
async def test_playwright_file_done_live_e2e(tmp_path: Path) -> None:
    """Watcher flips a playwright file node mid-run from file_done."""
    from cooperskeep_bridge.engine import Status

    (tmp_path / "playwright").mkdir()
    (tmp_path / "playwright" / "a.spec.ts").write_text("// a")
    (tmp_path / "playwright" / "b.spec.ts").write_text("// b")
    (tmp_path / "emit_pw.py").write_text(
        "import json, os, time\n"
        "p = os.environ['KAITHEM_REPORTLOG_FILE']\n"
        "for name, passed in [('a.spec.ts', True), ('b.spec.ts', False)]:\n"
        "    ev = {'type': 'file_done',\n"
        "          'file': os.path.join(os.getcwd(), 'playwright', name),\n"
        "          'passed': passed,\n"
        "          'outcome': 'passed' if passed else 'failed'}\n"
        "    open(p, 'a').write(json.dumps(ev) + '\\n')\n"
        "    time.sleep(0.6)\n"
    )
    report = tmp_path / "reports" / "pw-%sessionid.jsonl"
    config = _write(
        tmp_path,
        f"""
[testgroups.playwright]
pattern = "playwright/*.spec.ts"
run_many = "python3 emit_pw.py"
reportlog_file = "{report}"
""",
    )
    engine = Engine(config)
    task = asyncio.create_task(engine.run_groups(["playwright"]))
    await asyncio.sleep(0.9)
    # First file already flipped live, before the run finished.
    assert (
        engine.nodes["test:playwright:playwright/a.spec.ts"].status
        is Status.PASSED
    )
    assert await asyncio.wait_for(task, timeout=20) is True
    assert (
        engine.nodes["test:playwright:playwright/b.spec.ts"].status
        is Status.FAILED
    )
    await engine.shutdown()


def test_fixture_run_xor_background(tmp_path: Path) -> None:
    path = tmp_path / "tests.toml"
    path.write_text(
        '[fixtures.a]\nrun = "true"\nbackground = "sleep 1"\ndetect = "true"\n'
    )
    with pytest.raises(ConfigError, match="not both"):
        Config(path)
    path.write_text('[fixtures.a]\nbackground = "sleep 1"\n')
    with pytest.raises(ConfigError, match="background= requires detect="):
        Config(path)
    path.write_text('[fixtures.a]\nstart = "sleep 1"\n')
    with pytest.raises(ConfigError, match="unknown key"):
        Config(path)


def test_detect_allowed_on_inline(tmp_path: Path) -> None:
    path = tmp_path / "tests.toml"
    # detect= on an inline fixture probes whatever run= left
    # behind (e.g. the Bluetooth fixture's fake controllers).
    path.write_text('[fixtures.a]\nrun = "true"\ndetect = "true"\n')
    Config(path)  # no error
    # teardown without detect on an inline fixture stays legal.
    path.write_text('[fixtures.a]\nrun = "true"\nteardown = "true"\n')
    Config(path)  # no error


@pytest.mark.asyncio
async def test_start_stop_rescans_all(tmp_path: Path) -> None:
    """Stopping one fixture re-probes others that depend on it."""
    from cooperskeep_bridge.engine import Status

    linked = tmp_path / "linked.flag"
    config = _write(
        tmp_path,
        """
[fixtures.base]
background = "touch base.flag; sleep 30"
detect = "test -f base.flag"
teardown = "rm -f base.flag"

[fixtures.child]
background = "sleep 30"
detect = "test -f base.flag && test -f child.flag"
teardown = "true"

[testgroups.g]
run = "true"
depends = "child"
""",
    )
    engine = Engine(config)
    await engine.start_fixture("base")
    assert engine.nodes["fixture:base"].status is Status.RUNNING
    # Child was never started by hand; mark its flag externally and
    # confirm a later rescan (triggered by stopping base) flips it.
    (tmp_path / "child.flag").touch()
    await engine.scan_fixtures(["child"])
    assert engine.nodes["fixture:child"].status is Status.RUNNING
    await engine.stop_fixture("base")
    assert engine.nodes["fixture:base"].status is Status.STOPPED
    # Rescan-after-stop saw base.flag gone -> child now stopped too.
    assert engine.nodes["fixture:child"].status is Status.STOPPED
    assert linked.exists() is False
    await engine.shutdown()


@pytest.mark.asyncio
async def test_engine_remove_session(tmp_path: Path) -> None:
    (tmp_path / "echoer.py").write_text(
        "import sys\n"
        "for line in sys.stdin:\n"
        "    print(line.strip(), flush=True)\n"
    )
    config = _write(
        tmp_path,
        """
[[actions]]
name = "Echoer"
cmd = "python3 -u echoer.py"
interactive = true
""",
    )
    engine = Engine(config)
    session = await engine.launch_action("action:Echoer")
    sid = session.session_id
    # Live sessions refuse removal.
    assert engine.remove_session(sid) is False
    assert sid in engine.sessions and sid in engine.nodes
    assert await engine.stop_session(sid) is True
    assert engine.sessions[sid].ended_at is not None
    assert engine.remove_session(sid) is True
    assert sid not in engine.sessions
    assert sid not in engine.nodes
    # Already-removed / unknown sessions refuse too.
    assert engine.remove_session(sid) is False
    assert engine.remove_session("session:999") is False
    await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_stats_cache_throttle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "echoer.py").write_text(
        "import sys\n"
        "for line in sys.stdin:\n"
        "    print(line.strip(), flush=True)\n"
    )
    config = _write(
        tmp_path,
        """
[[actions]]
name = "Echoer"
cmd = "python3 -u echoer.py"
interactive = true
""",
    )
    engine = Engine(config)
    session = await engine.launch_action("action:Echoer")
    sid = session.session_id
    calls = 0
    orig = engine.node_stats

    def counting(node_id: str) -> object:
        nonlocal calls
        calls += 1
        return orig(node_id)

    monkeypatch.setattr(engine, "node_stats", counting)
    from cooperskeep_bridge.app import BridgeApp

    app = BridgeApp(engine)
    first = app._cached_stats(sid)  # noqa: SLF001
    assert first is not None
    assert app._cached_stats(sid) is first  # noqa: SLF001
    assert calls == 1
    # Backdate beyond the ~5s TTL -> recompute.
    stamp, cached = app._stats_cache[sid]  # noqa: SLF001
    app._stats_cache[sid] = (stamp - 6.0, cached)  # noqa: SLF001
    app._cached_stats(sid)  # noqa: SLF001
    assert calls == 2
    # State-change invalidation -> recompute immediately.
    app._refresh_state_only(sid)  # noqa: SLF001
    app._cached_stats(sid)  # noqa: SLF001
    assert calls == 3
    engine.listener = None
    await engine.stop_session(sid)
    await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_remove_stopped_session(tmp_path: Path) -> None:
    (tmp_path / "echoer.py").write_text(
        "import sys\n"
        "for line in sys.stdin:\n"
        "    print(line.strip(), flush=True)\n"
    )
    config = _write(
        tmp_path,
        """
[[actions]]
name = "Echoer"
cmd = "python3 -u echoer.py"
interactive = true
""",
    )
    from textual.widgets import Button

    from cooperskeep_bridge.app import BridgeApp, ConfirmModal

    engine = Engine(config)
    app = BridgeApp(engine)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        app._select_node("action:Echoer")
        await pilot.press("r")
        for _ in range(40):
            await asyncio.sleep(0.2)
            await pilot.pause()
            if app._selected.startswith("session:"):
                break
        assert app._selected.startswith("session:")
        sid = app._selected

        def button_named(name: str) -> Button | None:
            for button in app.query("#dyn-buttons Button").results(Button):
                if button.name == name:
                    return button
            return None

        app._tick()  # noqa: SLF001
        await pilot.pause()
        # Live: Stop shown, no Remove; engine refuses live removal.
        assert button_named("dyn-stop-session") is not None
        assert button_named("dyn-remove-session") is None
        assert engine.remove_session(sid) is False
        await engine.stop_session(sid)
        app._tick()  # noqa: SLF001
        await pilot.pause()
        remove_button = button_named("dyn-remove-session")
        assert remove_button is not None
        await pilot.click(remove_button)
        await pilot.pause()
        assert isinstance(app.screen, ConfirmModal)
        await pilot.click("#confirm-yes")
        await pilot.pause()
        assert sid not in engine.sessions
        assert sid not in engine.nodes
        assert sid not in app._tree_nodes  # noqa: SLF001
        assert sid not in app._session_nodes  # noqa: SLF001
        assert app._selected == "action:Echoer"
        # The leaf must not resurrect on later ticks.
        app._tick()  # noqa: SLF001
        await pilot.pause()
        await asyncio.sleep(0.6)
        app._tick()  # noqa: SLF001
        await pilot.pause()
        assert sid not in app._tree_nodes  # noqa: SLF001
        await engine.shutdown()


# -- [env] / include ----------------------------------------------------


def test_env_eval_applies_to_commands(tmp_path: Path, monkeypatch) -> None:
    """[env] values are shell-evaluated into os.environ at load."""
    for key in ("RR_FOO", "RR_BAR"):
        monkeypatch.delenv(key, raising=False)
    config = _write(
        tmp_path,
        """
[env]
RR_FOO = "echo val-$(echo inner)"
RR_BAR = "echo $RR_FOO-suffix"

[testgroups.g]
run = "echo got=$RR_FOO/$RR_BAR"

[testgroups.local]
run = "echo got=$RR_FOO"
env = { RR_FOO = "localonly" }
""",
    )
    assert config.global_env == {
        "RR_FOO": "val-inner",
        "RR_BAR": "val-inner-suffix",
    }
    assert os.environ["RR_FOO"] == "val-inner"
    assert os.environ["RR_BAR"] == "val-inner-suffix"


@pytest.mark.asyncio
async def test_env_reaches_spawns_and_local_env_wins(
    tmp_path: Path, monkeypatch
) -> None:
    for key in ("RR_FOO", "RR_BAR"):
        monkeypatch.delenv(key, raising=False)
    config = _write(
        tmp_path,
        """
[env]
RR_FOO = "echo val-$(echo inner)"
RR_BAR = "echo $RR_FOO-suffix"

[testgroups.g]
run = "echo got=$RR_FOO/$RR_BAR"

[testgroups.local]
run = "echo got=$RR_FOO"
env = { RR_FOO = "localonly" }
""",
    )
    lines: list[str] = []
    engine = Engine(config, listener=_collect(lines))
    assert await engine.run_groups(["g"]) is True
    assert "got=val-inner/val-inner-suffix" in lines
    lines.clear()
    # Per-group env still overrides the global [env] value.
    assert await engine.run_groups(["local"]) is True
    assert "got=localonly" in lines
    await engine.shutdown()


def test_env_failures(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("RR_BAD", raising=False)
    path = tmp_path / "tests.toml"
    path.write_text('[env]\nRR_BAD = "echo oops >&2; exit 3"\n')
    with pytest.raises(ConfigError, match="command failed"):
        Config(path)
    path.write_text('[env]\n"9BAD" = "echo x"\n')
    with pytest.raises(ConfigError, match="invalid variable name"):
        Config(path)
    path.write_text("[env]\nRR_NUM = 3\n")
    with pytest.raises(ConfigError, match="shell command"):
        Config(path)


def test_include_glob_deep_merge(tmp_path: Path, monkeypatch) -> None:
    """Globs merge deep in sorted order; list concat; main wins."""
    for key in ("RR_MAIN", "RR_DEPTH"):
        monkeypatch.delenv(key, raising=False)
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "c.toml").write_text(
        '[fixtures.a]\ntimeout = 9\n[env]\nRR_DEPTH = "echo deep"\n'
    )
    (sub / "a.toml").write_text(
        'include = ["c.toml"]\n'
        '[fixtures.a]\nrun = "echo a"\ndetect_timeout = 5\n'
        '[[actions]]\nname = "A"\ncmd = "true"\n'
    )
    (sub / "b.toml").write_text(
        'run_all = ["gb"]\n'
        '[fixtures.b]\nrun = "echo b"\n'
        '[testgroups.gb]\nrun = "true"\n'
        '[[actions]]\nname = "B"\ncmd = "true"\n'
    )
    path = tmp_path / "tests.toml"
    path.write_text(
        'include = ["sub/*.toml"]\n'
        'run_all = ["ga"]\n'
        '[env]\nRR_MAIN = "echo mainval"\n'
        '[fixtures.a]\ndepends = "b"\ntimeout = 42\n'
        '[testgroups.ga]\nrun = "true"\n'
    )
    config = Config(path)
    # Deep merge: included nested include (c) + a.toml + main wins.
    fixture_a = config.fixtures["a"]
    assert fixture_a["run"] == "echo a"
    assert fixture_a["detect_timeout"] == 5
    assert fixture_a["timeout"] == 42
    assert fixture_a["depends"] == ["b"]
    assert config.fixtures["b"]["run"] == "echo b"
    # Lists concatenate, glob order a/b; run_all included-then-main.
    assert [a["name"] for a in config.actions] == ["A", "B"]
    assert config.run_all == ["gb", "ga"]
    assert config.global_env["RR_DEPTH"] == "deep"
    assert config.global_env["RR_MAIN"] == "mainval"


def test_include_cycle_and_no_match(tmp_path: Path) -> None:
    (tmp_path / "x.toml").write_text('include = ["y.toml"]\n')
    (tmp_path / "y.toml").write_text('include = ["x.toml"]\n')
    with pytest.raises(ConfigError, match="include cycle"):
        Config(tmp_path / "x.toml")
    path = tmp_path / "tests.toml"
    path.write_text('include = ["nope/*.toml"]\n')
    with pytest.raises(ConfigError, match="matched no files"):
        Config(path)
    path.write_text("include = 3\n")
    with pytest.raises(ConfigError, match="include must be"):
        Config(path)


# -- STOPPING / force-stop / death detection -----------------------------


async def _wait_status(
    engine: Engine, node_id: str, wanted: object, timeout: float = 10.0
) -> None:
    """Poll until node reaches wanted status (or any if None)."""
    import time as _time

    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if engine.nodes[node_id].status is wanted:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(
        f"{node_id} stuck at {engine.nodes[node_id].status}, want {wanted}"
    )


@pytest.mark.asyncio
async def test_hung_inline_fixture_request_then_force_stop(
    tmp_path: Path,
) -> None:
    """STARTING inline fixture: TERM ignored -> STOPPING -> KILL."""
    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[fixtures.hung]
run = "trap '' TERM; while true; do sleep 1; done"

[testgroups.g]
run = "echo never"
depends = "hung"
""",
    )
    engine = Engine(config)
    try:
        task = asyncio.create_task(engine.run_groups(["g"]))
        await _wait_status(engine, "fixture:hung", Status.STARTING)
        assert engine.direct_pid("fixture:hung") is not None
        assert await engine.request_stop_fixture("hung") is True
        # signal sent, process still alive ignoring TERM
        assert engine.nodes["fixture:hung"].status is Status.STOPPING
        await asyncio.sleep(0.5)
        assert engine.nodes["fixture:hung"].status is Status.STOPPING
        assert await engine.force_stop_fixture("hung") is True
        assert await asyncio.wait_for(task, timeout=10) is False
        # A requested stop settles STOPPED, never FAILED, and the
        # lock is free for the next operation.
        assert engine.nodes["fixture:hung"].status is Status.STOPPED
        assert engine.nodes["group:g"].status is Status.STOPPED
        assert engine.busy is False
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_hung_background_fixture_force_stop(tmp_path: Path) -> None:
    """STARTING background fixture (detect never passes): kill -9."""
    from cooperskeep_bridge.engine import RunError, Status

    config = _write(
        tmp_path,
        """
[fixtures.hungbg]
background = "trap '' TERM; while true; do sleep 1; done"
detect = "false"
detect_timeout = 60

[testgroups.g]
run = "echo never"
depends = "hungbg"
""",
    )
    engine = Engine(config)
    try:
        task = asyncio.create_task(engine.ensure_fixtures(["hungbg"]))
        await _wait_status(engine, "fixture:hungbg", Status.STARTING)
        assert "hungbg" in engine._bg  # noqa: SLF001
        assert await engine.force_stop_fixture("hungbg") is True
        assert engine.nodes["fixture:hungbg"].status is Status.STOPPING
        with pytest.raises(RunError, match="stopped"):
            await asyncio.wait_for(task, timeout=10)
        assert engine.nodes["fixture:hungbg"].status is Status.STOPPED
        assert "hungbg" not in engine._bg  # noqa: SLF001
        assert engine.busy is False
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_ready_background_death_detected_by_watcher(
    tmp_path: Path,
) -> None:
    """A ready bg process killed externally must not stay RUNNING."""
    import signal as _signal

    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[fixtures.svc]
background = "sleep 30"
detect = "true"
""",
    )
    engine = Engine(config)
    try:
        await engine.ensure_fixtures(["svc"])
        assert engine.nodes["fixture:svc"].status is Status.RUNNING
        proc = engine._bg["svc"]  # noqa: SLF001
        os.killpg(os.getpgid(proc.pid), _signal.SIGKILL)
        await _wait_status(engine, "fixture:svc", Status.FAILED)
        assert "svc" not in engine._bg  # noqa: SLF001
        log_text = "\n".join(engine.nodes["fixture:svc"].log)
        assert "process exited" in log_text
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_spawn_failure_does_not_strand_starting(
    tmp_path: Path, monkeypatch
) -> None:
    """A bring-up raising before spawn settles FAILED, not STARTING."""
    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[fixtures.svc]
background = "sleep 30"
detect = "false"
""",
    )
    engine = Engine(config)

    async def _boom(*args: object, **kwargs: object) -> None:
        raise OSError("no bash")

    monkeypatch.setattr(engine, "_spawn", _boom)
    with pytest.raises(OSError, match="no bash"):
        await engine.ensure_fixtures(["svc"])
    assert engine.nodes["fixture:svc"].status is Status.FAILED
    await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_hung_fixture_stop_and_force_buttons(
    tmp_path: Path,
) -> None:
    """STARTING fixture with a direct proc: Stop + Force-stop buttons.

    In STOPPING only Force-stop remains; label shows stopping.
    """
    from cooperskeep_bridge.app import BridgeApp
    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[fixtures.hung]
run = "trap '' TERM; while true; do sleep 1; done"

[testgroups.g]
run = "echo never"
depends = "hung"
""",
    )
    engine = Engine(config)
    app = BridgeApp(engine)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app._select_node("fixture:hung")
            await pilot.press("r")
            await _wait_status(engine, "fixture:hung", Status.STARTING)
            await pilot.pause()
            names = {bid for bid, _label, _v in app._context_buttons()}
            assert "dyn-fixture-stop-request" in names
            assert "dyn-fixture-force-stop" in names
            app.action_fixture_request_stop()
            await _wait_status(engine, "fixture:hung", Status.STOPPING)
            await pilot.pause()
            assert "stopping" in app._label("fixture:hung")
            names = {bid for bid, _label, _v in app._context_buttons()}
            assert "dyn-fixture-force-stop" in names
            assert "dyn-fixture-stop-request" not in names
            assert await engine.force_stop_fixture("hung") is True
            # Settled by the bring-up owner (STOPPED), then the
            # post-start rescan settles this no-detect inline
            # fixture to UNKNOWN.
            for _ in range(50):
                if engine.nodes["fixture:hung"].status is Status.UNKNOWN:
                    break
                await asyncio.sleep(0.1)
            assert engine.nodes["fixture:hung"].status is Status.UNKNOWN
            await engine.shutdown()
    finally:
        await engine.shutdown()


def test_root_config_env_and_included_actions(monkeypatch) -> None:
    """Root bridge.toml: [env] exports + included build actions."""
    root = Path(__file__).resolve().parents[2]
    for key in ("ROOT_DIR", "DOCKER_BUILD_DIR", "KAITHEM_VERSION"):
        monkeypatch.delenv(key, raising=False)
    config = Config(root / "bridge.toml")
    assert config.global_env["ROOT_DIR"] == str(root)
    assert config.global_env["DOCKER_BUILD_DIR"] == str(root / "docker-build")
    assert config.global_env["KAITHEM_VERSION"]
    by_name = {a["name"]: a for a in config.actions}
    for expected in (
        "Build docs",
        "Build project",
        "Build production docker images",
        "Check route security",
        "Set up virtual Bluetooth",
        "Run Kaithem sandbox",
        "Kiosk in docker",
        "Update working tree",
        "Import 16x9 buttons",
    ):
        assert expected in by_name, expected
    production = by_name["Build production docker images"]
    assert "${DOCKER_BUILD_DIR}" in str(production["cmd"])
    assert "${KAITHEM_VERSION}" in str(production["cmd"])
    assert by_name["Run Kaithem sandbox"].get("interactive") is True
    assert by_name["Kiosk in docker"].get("interactive") is True
    # Build project is DRY: parallel preconditions own the steps,
    # its cmd is only the remaining sequential tail.
    build_project = by_name["Build project"]
    assert build_project.get("preconditions") == [
        "Build docs",
        "Build builtin kegs",
        "Build Vite",
    ]
    build_cmd = str(build_project.get("cmd", ""))
    assert "uv_pinned_build.sh" in build_cmd
    assert "sphinx-build" not in build_cmd


# -- action includes=/preconditions= composition -------------------------


def test_action_ref_resolution(tmp_path: Path) -> None:
    path = tmp_path / "tests.toml"
    path.write_text(
        '[[actions]]\nname = "Step"\ncmd = "true"\n'
        '[[actions]]\nname = "Main"\ncategory = "Build"\n'
        'includes = ["Step", "action:Step"]\n'
        'preconditions = ["Step"]\n'
    )
    config = Config(path)
    step = config.resolve_action_ref("Step")
    assert step["name"] == "Step"
    assert config.resolve_action_ref("action:Step") is step
    main = config.actions[1]
    assert "cmd" not in main  # includes-only: no own command needed
    # Category/Name form disambiguates.
    path.write_text(
        '[[actions]]\nname = "Step"\ncategory = "A"\ncmd = "true"\n'
        '[[actions]]\nname = "Step"\ncategory = "B"\ncmd = "true"\n'
        '[[actions]]\nname = "Main"\nincludes = ["B/Step"]\n'
    )
    config = Config(path)
    assert config.resolve_action_ref("B/Step")["category"] == "B"
    with pytest.raises(ConfigError, match="ambiguous action ref"):
        config.resolve_action_ref("Step")


def test_action_ref_validation(tmp_path: Path) -> None:
    path = tmp_path / "tests.toml"
    cases = (
        # (toml, match)
        (
            '[[actions]]\nname = "M"\nincludes = ["Nope"]\n',
            "unknown action ref",
        ),
        (
            '[[actions]]\nname = "A"\nincludes = ["B"]\n'
            '[[actions]]\nname = "B"\npreconditions = ["A"]\ncmd = "true"\n',
            "action dependency cycle",
        ),
        (
            '[[actions]]\nname = "A"\ncmd = "true"\nincludes = ["A"]\n',
            "action dependency cycle",
        ),
        (
            '[[actions]]\nname = "A"\ncmd = "true"\ninteractive = true\n'
            'includes = ["B"]\n[[actions]]\nname = "B"\ncmd = "true"\n',
            "interactive= cannot be combined",
        ),
        (
            '[[actions]]\nname = "A"\npreconditions = ["B"]\n'
            '[[actions]]\nname = "B"\ncmd = "true"\n',
            "cmd= or run= is required",
        ),
    )
    for text, match in cases:
        path.write_text(text)
        with pytest.raises(ConfigError, match=match):
            Config(path)


async def _wait_session_ended(session, timeout: float = 15.0) -> None:
    import time as _time

    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if session.ended_at is not None:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"session {session.session_id} never ended")


@pytest.mark.asyncio
async def test_includes_sequential_streamed_and_abort(tmp_path: Path) -> None:
    """includes= steps stream into the one session log, in order."""
    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[[actions]]
name = "Step A"
cmd = "echo out-a1; sleep 0.2; echo out-a2"

[[actions]]
name = "Main"
includes = ["Step A"]
cmd = "echo out-main"

[[actions]]
name = "Fail Step"
cmd = "echo step-out; exit 3"

[[actions]]
name = "Main Fail"
includes = ["Fail Step"]
cmd = "touch main-ran.txt"
""",
    )
    engine = Engine(config)
    try:
        session = await engine.launch_action("action:Main")
        await _wait_session_ended(session)
        assert session.exit_code == 0
        log = list(engine.nodes[session.session_id].log)
        positions = [log.index(x) for x in ("out-a1", "out-a2", "out-main")]
        assert positions == sorted(positions)
        assert engine.nodes[session.session_id].status is Status.PASSED

        failed = await engine.launch_action("action:Main Fail")
        await _wait_session_ended(failed)
        assert failed.exit_code == 3
        assert engine.nodes[failed.session_id].status is Status.FAILED
        assert not (tmp_path / "main-ran.txt").exists()
        assert "step-out" in engine.nodes[failed.session_id].log
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_preconditions_parallel_capture_and_failure_dump(
    tmp_path: Path,
) -> None:
    """preconditions= run concurrently; output hidden unless failed."""
    (tmp_path / "rendezvous.py").write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "me, other = sys.argv[1], sys.argv[2]\n"
        "Path(me).touch()\n"
        "for _ in range(100):\n"
        "    if Path(other).exists(): break\n"
        "    time.sleep(0.05)\n"
        "else:\n"
        "    raise SystemExit(9)\n"
        "print(f'{me}-output')\n"
    )
    (tmp_path / "bad.py").write_text(
        "print('secret-fail-output')\nraise SystemExit(4)\n"
    )
    config = _write(
        tmp_path,
        """
[[actions]]
name = "Pre One"
cmd = "python3 rendezvous.py p1.started p2.started"

[[actions]]
name = "Pre Two"
cmd = "python3 rendezvous.py p2.started p1.started"

[[actions]]
name = "Main"
preconditions = ["Pre One", "Pre Two"]
cmd = "echo main-out"

[[actions]]
name = "Bad Pre"
cmd = "python3 bad.py"

[[actions]]
name = "Slow Pre"
cmd = "sleep 0.7; echo slow-output-hidden; touch slow.done"

[[actions]]
name = "Main Bad"
preconditions = ["Bad Pre", "Slow Pre"]
cmd = "touch main-bad-ran.txt"
""",
    )
    engine = Engine(config)
    try:
        # Rendezvous: each precondition waits for the other's start
        # file, which only completes when both run concurrently.
        session = await engine.launch_action("action:Main")
        await _wait_session_ended(session, timeout=20)
        assert session.exit_code == 0
        log = list(engine.nodes[session.session_id].log)
        for label in ("Pre One", "Pre Two"):
            assert f"[precondition {label}] started" in log
            assert f"[precondition {label}] completed (exit 0)" in log
        # Captured output stays out of the log on success.
        assert "p1.started-output" not in log
        assert "p2.started-output" not in log
        assert "main-out" in log

        failed = await engine.launch_action("action:Main Bad")
        await _wait_session_ended(failed, timeout=20)
        assert failed.exit_code == 4
        flog = list(engine.nodes[failed.session_id].log)
        # The failing precondition's whole output is merged in...
        assert "secret-fail-output" in flog
        assert "[precondition Bad Pre] output (exit 4):" in flog
        # ...the slow sibling was still awaited to completion...
        assert "[precondition Slow Pre] completed (exit 0)" in flog
        assert (tmp_path / "slow.done").exists()
        # ...but its captured output stays hidden, main never ran.
        assert "slow-output-hidden" not in flog
        assert not (tmp_path / "main-bad-ran.txt").exists()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_nested_composition(tmp_path: Path) -> None:
    """An included action's own preconditions/includes compose too."""
    config = _write(
        tmp_path,
        """
[[actions]]
name = "Inner Pre"
cmd = "echo inner-pre-output"

[[actions]]
name = "Inner Step"
cmd = "echo inner-out"

[[actions]]
name = "Mid"
preconditions = ["Inner Pre"]
includes = ["Inner Step"]
cmd = "echo mid-out"

[[actions]]
name = "Outer"
includes = ["Mid"]
cmd = "echo outer-out"
""",
    )
    engine = Engine(config)
    try:
        session = await engine.launch_action("action:Outer")
        await _wait_session_ended(session)
        assert session.exit_code == 0
        log = list(engine.nodes[session.session_id].log)
        assert "[precondition Inner Pre] completed (exit 0)" in log
        assert "inner-pre-output" not in log  # captured, succeeded
        positions = [
            log.index(x) for x in ("inner-out", "mid-out", "outer-out")
        ]
        assert positions == sorted(positions)
        assert (
            log.index("[precondition Inner Pre] completed (exit 0)")
            < (positions[0])
        )
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_stop_and_force_cancel_all_session_steps(
    tmp_path: Path,
) -> None:
    """stop_session/force-stop cancel every parallel step task."""
    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[[actions]]
name = "Sleep One"
cmd = "sleep 30"

[[actions]]
name = "Sleep Two"
cmd = "sleep 30"

[[actions]]
name = "Trap One"
cmd = "trap '' TERM; while true; do sleep 1; done"

[[actions]]
name = "Trap Two"
cmd = "trap '' TERM; while true; do sleep 1; done"

[[actions]]
name = "Gentle Main"
preconditions = ["Sleep One", "Sleep Two"]
cmd = "echo never-gentle"

[[actions]]
name = "Force Main"
preconditions = ["Trap One", "Trap Two"]
cmd = "echo never-force"
""",
    )
    engine = Engine(config)
    try:
        # Gentle stop: SIGTERM to every step group ends the session.
        gentle = await engine.launch_action("action:Gentle Main")
        for _ in range(100):
            if len(gentle.procs) >= 2:
                break
            await asyncio.sleep(0.05)
        assert len(gentle.procs) >= 2
        assert engine.has_direct_proc(gentle.session_id) is True
        assert await engine.stop_session(gentle.session_id) is True
        await _wait_session_ended(gentle, timeout=10)
        assert gentle.exit_code is not None and gentle.exit_code < 0
        assert gentle.procs == set()
        assert engine.nodes[gentle.session_id].status is Status.STOPPED
        assert "never-gentle" not in engine.nodes[gentle.session_id].log

        # Force-stop: TERM-ignoring steps are SIGKILLed, task cancelled.
        forced = await engine.launch_action("action:Force Main")
        for _ in range(100):
            if len(forced.procs) >= 2:
                break
            await asyncio.sleep(0.05)
        assert len(forced.procs) >= 2
        assert await engine.force_stop_node(forced.session_id) is True
        await _wait_session_ended(forced, timeout=10)
        assert forced.exit_code == -9
        assert forced.procs == set()
        assert engine.nodes[forced.session_id].status is Status.STOPPED
        assert "never-force" not in engine.nodes[forced.session_id].log
    finally:
        await engine.shutdown()


def _pid_running(pid: int) -> bool:
    """True if pid exists and is not a zombie awaiting reaping."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    close = stat.rfind(")")
    if close < 0:
        return True
    tail = stat[close + 2 :].split()
    return not tail or tail[0] != "Z"


async def _wait_log_line(engine: Engine, session_id: str, needle: str) -> None:
    for _ in range(200):
        if needle in engine.nodes[session_id].log:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{needle!r} never logged for {session_id}")


@pytest.mark.asyncio
async def test_stop_prevents_later_steps_when_step_exits_zero_on_term(
    tmp_path: Path,
) -> None:
    """A step exiting 0 after SIGTERM must not fall through to the
    next include/cmd: stop settles STOPPED and later steps never run
    (the 'stop only stops one step' leak)."""
    import signal

    from cooperskeep_bridge.engine import Status

    config = _write(
        tmp_path,
        """
[[actions]]
name = "Step One"
cmd = "trap 'exit 0' TERM; echo step1-ready; while true; do sleep 0.05; done"

[[actions]]
name = "Main"
includes = ["Step One"]
cmd = "touch marker-main; echo main-ran"
""",
    )
    engine = Engine(config)
    try:
        session = await engine.launch_action("action:Main")
        await _wait_log_line(engine, session.session_id, "step1-ready")
        assert await engine.stop_session(session.session_id) is True
        await _wait_session_ended(session, timeout=10)
        assert session.exit_code == -signal.SIGTERM
        assert engine.nodes[session.session_id].status is Status.STOPPED
        assert not (tmp_path / "marker-main").exists()
        assert "main-ran" not in engine.nodes[session.session_id].log
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_stop_kills_background_grandchildren(tmp_path: Path) -> None:
    """Stop kills grandchildren that ignore TERM and outlive their
    leader -- same-group ones and setsid escapes alike -- instead
    of orphaning them in the background."""
    config = _write(
        tmp_path,
        r"""
[[actions]]
name = "Leaky"
cmd = "(trap '' TERM; sleep 30) & echo $! > bg.pid; trap 'exit 0' TERM; echo leaky-ready; while true; do sleep 0.05; done"

[[actions]]
name = "Setsid Leaky"
cmd = "setsid bash -c 'trap \"\" TERM; sleep 30' & echo $! > bg.pid; trap 'exit 0' TERM; echo setsid-ready; while true; do sleep 0.05; done"
""",
    )
    engine = Engine(config)
    bg_pid: int | None = None
    try:
        for action, ready in (
            ("Leaky", "leaky-ready"),
            ("Setsid Leaky", "setsid-ready"),
        ):
            bg_pid = None
            (tmp_path / "bg.pid").unlink(missing_ok=True)
            session = await engine.launch_action(f"action:{action}")
            await _wait_log_line(engine, session.session_id, ready)
            bg_pid = int((tmp_path / "bg.pid").read_text().strip())
            assert _pid_running(bg_pid)
            assert await engine.stop_session(session.session_id) is True
            await _wait_session_ended(session, timeout=10)
            assert session.exit_code is not None and session.exit_code < 0
            for _ in range(100):
                if not _pid_running(bg_pid):
                    break
                await asyncio.sleep(0.05)
            assert not _pid_running(bg_pid), (
                f"background grandchild {bg_pid} leaked past stop"
            )
            bg_pid = None
    finally:
        if bg_pid is not None and _pid_running(bg_pid):
            os.kill(bg_pid, 9)
        await engine.shutdown()


@pytest.mark.asyncio
async def test_tui_composite_action_summary(tmp_path: Path) -> None:
    """Inspector handles cmd-less composites and lists their refs."""
    from cooperskeep_bridge.app import BridgeApp

    config = _write(
        tmp_path,
        """
[[actions]]
name = "Step"
cmd = "echo step"

[[actions]]
name = "Main"
includes = ["Step"]
preconditions = ["Step"]
""",
    )
    engine = Engine(config)
    app = BridgeApp(engine)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app._select_node("action:Main")
            await pilot.pause()
            summary = app._node_summary(engine.nodes["action:Main"])
            assert "includes" in summary
            assert "preconditions" in summary
            assert "composite only" in summary
            await engine.shutdown()
    finally:
        await engine.shutdown()
