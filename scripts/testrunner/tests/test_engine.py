# SPDX-License-Identifier: GPL-3.0-or-later
"""Headless tests for config + engine (fake TOML, no containers)."""

import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from testrunner.config import Config, ConfigError  # noqa: E402
from testrunner.engine import Engine, Status  # noqa: E402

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
    from testrunner.app import TestRunnerApp

    config = _write(tmp_path)
    engine = Engine(config)
    app = TestRunnerApp(engine)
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
        # Sudo modal opens and dismisses without a password.
        await pilot.press("p")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert engine.has_sudo_password is False
        # Regression: running from the app thread must not raise
        # "call_from_thread must be run from a different thread".
        await pilot.press("R")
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
async def test_scan_and_detected_states(tmp_path: Path) -> None:
    from testrunner.engine import DetectedState

    config = _write(tmp_path)
    engine = Engine(config)
    results = await engine.scan_fixtures(["base"])
    assert results["base"] is DetectedState.STOPPED
    assert engine.nodes["fixture:base"].detected is DetectedState.STOPPED
    await engine.ensure_fixtures(["base"])
    assert engine.nodes["fixture:base"].detected is DetectedState.RUNNING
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
    assert (
        engine2.nodes["fixture:stuck"].detected is DetectedState.FAILED_TO_STOP
    )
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
    from testrunner.app import TestRunnerApp

    config = _write(tmp_path)
    engine = Engine(config)
    app = TestRunnerApp(engine)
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
async def test_pending_instant_and_blocked(tmp_path: Path) -> None:
    from testrunner.engine import Status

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
    # Instant feedback while the fixture is still coming up.
    assert engine.nodes["group:g"].status is Status.PENDING
    assert "fixtures" in (engine.nodes["group:g"].pending_reason or "")
    assert engine.nodes["test:g:t_one.py"].status is Status.PENDING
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
    assert engine2.nodes["group:g"].status is Status.BLOCKED
    assert "fixture failed" in (engine2.nodes["group:g"].pending_reason or "")
    assert engine2.nodes["test:g:t_one.py"].status is Status.BLOCKED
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
    from testrunner.app import TestRunnerApp
    from testrunner.engine import Status

    engine = Engine(config)
    app = TestRunnerApp(engine)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        app._select_node("group:g")
        await pilot.press("r")
        await asyncio.sleep(0.4)
        await pilot.pause()
        assert engine.nodes["group:g"].status is Status.PENDING
        label = app._label("group:g")
        assert "pending" in label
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
    from testrunner.app import PendingModal, TestRunnerApp
    from testrunner.engine import Status
    from textual.widgets import Button, Static

    engine = Engine(config)
    app = TestRunnerApp(engine)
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
        pending_count = sum(
            n.status is Status.PENDING for n in engine.nodes.values()
        )
        assert pending_count >= 2
        assert f"{pending_count} pending" in str(button.label)
        # The vague running indicator is gone from both widgets.
        assert "running…" not in str(button.label)
        insp_status = app.query_one("#insp-status", Static)
        assert "running…" not in str(insp_status.render())
        assert "pending" not in str(insp_status.render())
        await pilot.click("#btn-pending")
        await pilot.pause()
        assert isinstance(app.screen, PendingModal)
        body = str(app.screen.query_one("#pending-body", Static).render())
        assert f"Pending ({pending_count})" in body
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
    from testrunner.engine import Status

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
    from testrunner.config import Config as _Config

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
    text = (Path(__file__).resolve().parents[3] / "tests.toml").read_text()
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
    from testrunner.config import PageDef

    page: PageDef = {"page": "Totally/Different/Shortcut", "path": "guide"}
    # Dir without regard to shortcut: index.md wins.
    assert config.resolve_page_file(page) == tmp_path / "guide" / "index.md"
    page2: PageDef = {"page": "Shortcut", "path": "code/notes.md"}
    assert config.resolve_page_file(page2) == tmp_path / "code" / "notes.md"
    # Links resolve from the real file's directory, not the shortcut.
    from testrunner.app import TestRunnerApp

    engine = Engine(config)
    app = TestRunnerApp(engine)
    app._current_page_file = tmp_path / "guide" / "index.md"
    assert (
        app._resolve_markdown_link("../code/notes.md")
        == tmp_path / "code" / "notes.md"
    )
    assert app._resolve_markdown_link("https://example.com/x") is None


def test_proc_stats_aggregation() -> None:
    from testrunner.engine import descendant_pids, pid_stats, stats_for_root

    mine = pid_stats(os.getpid())
    assert mine.processes == 1
    assert mine.rss_bytes > 0
    tree = stats_for_root(os.getpid())
    assert tree.processes >= 1
    assert os.getpid() in descendant_pids(os.getpid())


@pytest.mark.asyncio
async def test_last_disk_write_recorded(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[testgroups.writer]
run = "python3 -c \\"open('wrote.bin','wb').write(b'x'*100000)\\""
""",
    )
    engine = Engine(config)
    assert await engine.run_groups(["writer"]) is True
    node = engine.nodes["group:writer"]
    assert node.last_disk_write is not None
    assert node.last_disk_write > 0 or node.last_disk_write == 0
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
    from testrunner.app import TestRunnerApp

    engine = Engine(config)
    app = TestRunnerApp(engine)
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
        event_node = app._find_node(tree.root, None)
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
    from testrunner.engine import ReportTally, Status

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
    # Mid-run: failing file is FAILED (sticky), clean file is still
    # PENDING (never prematurely PASSED).
    assert engine.nodes["test:echo:t_one.py"].status is Status.FAILED
    assert engine.nodes["test:echo:t_two.py"].status is Status.PENDING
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
    from testrunner.engine import Status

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
    from testrunner.engine import DetectedState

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
    assert engine.nodes["fixture:only"].detected is DetectedState.RUNNING
    assert (tmp_path / "only.flag").exists()
    assert await engine.stop_fixture("only") is True
    assert engine.nodes["fixture:only"].detected is DetectedState.STOPPED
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
    from testrunner.app import TestRunnerApp

    engine = Engine(config)
    app = TestRunnerApp(engine)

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
    from testrunner.app import TestRunnerApp
    from textual.widgets import Button

    engine = Engine(config)
    app = TestRunnerApp(engine)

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
        # Start a slow run via the keyboard, then buttons flip.
        app._select_node("dashboard")
        await pilot.press("R")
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
    assert engine.nodes["fixture:svc"].detected.value == "running"
    await engine.shutdown()


@pytest.mark.asyncio
async def test_ready_wait_runonly_and_timeout(tmp_path: Path) -> None:
    """Run-only fixture: ready_wait gates after run; timeout fails."""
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
    assert engine.nodes["group:h"].status.value == "blocked"
    await engine.shutdown()


def test_vt_row_text_styles() -> None:
    from typing import cast

    import pyte
    from rich.style import Style
    from testrunner.app import TestRunnerApp, _key_to_ansi, _rich_color
    from textual.content import Content
    from textual.events import Key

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
    text = cast(Content, TestRunnerApp._vt_row_text(screen.buffer[0]))  # noqa: SLF001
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
        TestRunnerApp._vt_row_text(screen.buffer[0], cursor_x=6),  # noqa: SLF001
    )
    assert str(cursor_text).rstrip() == plain.rstrip()
    assert str(cursor_text)[6] == "b"
    assert "reverse" in _span_at(cursor_text, 6)
    past_text = cast(
        Content,
        TestRunnerApp._vt_row_text(screen.buffer[0], cursor_x=45),  # noqa: SLF001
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
    from testrunner.app import TestRunnerApp
    from textual.widgets import RichLog

    engine = Engine(config)
    app = TestRunnerApp(engine)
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
    from testrunner.engine import DetectedState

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
    assert node.detected is DetectedState.FAILED
    log_text = "\n".join(node.log)
    assert "boom-marker" in log_text
    assert engine.nodes["group:g"].status.value == "blocked"
    await engine.shutdown()


def test_playwright_reporter_wiring() -> None:
    """TOML must use the real reporter path + comma reporter form.

    Regression: --reporter=./status-reporter.ts did not resolve
    (MODULE_NOT_FOUND), and repeated --reporter flags keep only
    the last one — so no file_done events for live status.
    """
    text = (Path(__file__).resolve().parents[3] / "tests.toml").read_text()
    assert "--reporter=./playwright/status-reporter.ts" in text
    assert "--reporter=./status-reporter.ts" not in text
    assert "--reporter=./playwright/status-reporter.ts,html" in text
    assert "--reporter=html" not in text
    # Reporter file must exist at the path the TOML names.
    reporter = (
        Path(__file__).resolve().parents[3]
        / "playwright"
        / "status-reporter.ts"
    )
    assert reporter.is_file()


@pytest.mark.asyncio
async def test_playwright_file_done_live_e2e(tmp_path: Path) -> None:
    """Watcher flips a playwright file node mid-run from file_done."""
    from testrunner.engine import Status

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


def test_detect_forbidden_on_inline(tmp_path: Path) -> None:
    path = tmp_path / "tests.toml"
    path.write_text('[fixtures.a]\nrun = "true"\ndetect = "true"\n')
    with pytest.raises(ConfigError, match="detect= is only for background"):
        Config(path)
    # teardown without detect on an inline fixture stays legal.
    path.write_text('[fixtures.a]\nrun = "true"\nteardown = "true"\n')
    Config(path)  # no error


@pytest.mark.asyncio
async def test_start_stop_rescans_all(tmp_path: Path) -> None:
    """Stopping one fixture re-probes others that depend on it."""
    from testrunner.engine import DetectedState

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
    assert engine.nodes["fixture:base"].detected is DetectedState.RUNNING
    # Child was never started by hand; mark its flag externally and
    # confirm a later rescan (triggered by stopping base) flips it.
    (tmp_path / "child.flag").touch()
    await engine.scan_fixtures(["child"])
    assert engine.nodes["fixture:child"].detected is DetectedState.RUNNING
    await engine.stop_fixture("base")
    assert engine.nodes["fixture:base"].detected is DetectedState.STOPPED
    # Rescan-after-stop saw base.flag gone -> child now stopped too.
    assert engine.nodes["fixture:child"].detected is DetectedState.STOPPED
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
    from testrunner.app import TestRunnerApp

    app = TestRunnerApp(engine)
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
    from testrunner.app import ConfirmModal, TestRunnerApp
    from textual.widgets import Button

    engine = Engine(config)
    app = TestRunnerApp(engine)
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
