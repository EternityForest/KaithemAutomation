# SPDX-License-Identifier: GPL-3.0-or-later
"""Headless tests for config + engine (fake TOML, no containers)."""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from testrunner.config import Config, ConfigError  # noqa: E402
from testrunner.engine import Engine, Status  # noqa: E402

FAKE_TOML = """
[fixtures.base]
run = "echo base-setup"
detect = "test -f base.flag"
start = "touch base.flag; sleep 30"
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
"""


def _write(tmp_path: Path, text: str = FAKE_TOML) -> Config:
    (tmp_path / "t_one.py").write_text("")
    (tmp_path / "t_two.py").write_text("")
    path = tmp_path / "tests.toml"
    path.write_text(text)
    return Config(path)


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
    engine = Engine(config, listener=lambda k, n, line: lines.append(line))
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
        listener=lambda k, n, line: lines.append(line),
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
        assert group_node.is_expanded is True
        app._tick()
        await pilot.pause()
        assert app._tree_nodes["group:loop"] is group_node
        assert group_node.is_expanded is True
        await engine.shutdown()
