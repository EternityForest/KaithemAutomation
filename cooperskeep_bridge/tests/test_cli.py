# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the ``ckbridge`` node-path CLI (fake TOML, no containers)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cooperskeep_bridge.cli import (  # noqa: E402
    EXIT_CONFIG,
    EXIT_FAIL,
    EXIT_OK,
    main,
)
from cooperskeep_bridge.config import Config, ConfigError  # noqa: E402

CLI_TOML = """
[fixtures.base]
detect = "test -f base.flag"
background = "echo base-setup; touch base.flag; sleep 10"
teardown = "rm -f base.flag"

[fixtures.top]
depends = "base"

[fixtures.inline]
run = "echo inline-bringup; touch inline.flag"
detect = "test -f inline.flag"
teardown = "rm -f inline.flag"

[testgroups.echo]
pattern = "t_*.py"
run_one = "echo ran %f"
run_many = "echo ran-groups %f"
depends = "top"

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

[[actions]]
name = "Boom"
category = "Foo/Quick"
cmd = "echo boom-out; exit 2"
"""

AMBIGUOUS_TOML = """
[[actions]]
name = "Hello"
category = "Foo/Quick"
cmd = "true"

[[actions]]
name = "Hello"
category = "Other/Quick"
cmd = "true"
"""


def _write(tmp_path: Path, text: str = CLI_TOML) -> Path:
    (tmp_path / "t_one.py").write_text("")
    (tmp_path / "t_two.py").write_text("")
    path = tmp_path / "tests.toml"
    path.write_text(text)
    return path


def test_cli_action_path_and_resolution(tmp_path: Path) -> None:
    config = Config(_write(tmp_path))
    by_name = {a["name"]: a for a in config.actions}
    hello = by_name["Hello"]
    cat = by_name["Cat"]
    assert Config.cli_action_path(hello) == "actions/foo/quick/hello"
    assert Config.cli_action_path(cat) == "actions/foo/bar-baz/cat"
    # Canonical, shortened suffix, and bare name all resolve.
    assert (
        Config.resolve_cli_action(config.actions, "actions/Foo/Quick/Hello")
        is hello
    )
    assert (
        Config.resolve_cli_action(config.actions, "actions/quick/hello")
        is hello
    )
    assert Config.resolve_cli_action(config.actions, "actions/hello") is hello
    with pytest.raises(ConfigError):
        Config.resolve_cli_action(config.actions, "actions/nope")


def test_cli_action_resolution_ambiguous(tmp_path: Path) -> None:
    config = Config(_write(tmp_path, AMBIGUOUS_TOML))
    with pytest.raises(ConfigError, match="ambiguous"):
        Config.resolve_cli_action(config.actions, "actions/quick/hello")
    exact = Config.resolve_cli_action(config.actions, "actions/foo/quick/hello")
    assert exact["category"] == "Foo/Quick"


def test_node_tests_stream_and_exit_codes(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path)
    assert main(["tests/echo", "--config", str(path)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "ran-groups" in out
    # Run semantics: fixtures are torn down at the end.
    assert not (tmp_path / "base.flag").exists()
    assert main(["tests/fail", "--config", str(path)]) == EXIT_FAIL
    assert "failing" in capsys.readouterr().out
    assert main(["tests/nope", "--config", str(path)]) == EXIT_CONFIG


def test_node_action_streams_and_exit_codes(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path)
    assert main(["actions/quick/hello", "--config", str(path)]) == EXIT_OK
    assert "hello-action" in capsys.readouterr().out
    assert main(["actions/foo/quick/boom", "--config", str(path)]) == EXIT_FAIL
    assert "boom-out" in capsys.readouterr().out


def test_node_action_interactive_refused_without_tty(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path)
    code = main(["actions/foo/bar-baz/cat", "--config", str(path)])
    assert code == EXIT_CONFIG
    assert "interactive" in capsys.readouterr().err


def test_node_fixture_inline_then_stop(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path)
    assert main(["fixtures/inline", "--config", str(path)]) == EXIT_OK
    assert "inline-bringup" in capsys.readouterr().out
    assert (tmp_path / "inline.flag").exists()
    assert main(["--stop", "fixtures/inline", "--config", str(path)]) == EXIT_OK
    assert not (tmp_path / "inline.flag").exists()


def test_node_fixture_background_detach_and_stop(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path)
    assert main(["fixtures/base", "--config", str(path)]) == EXIT_OK
    assert "left running" in capsys.readouterr().out
    assert (tmp_path / "base.flag").exists()
    # A fresh engine runs teardown= and verifies via detect=; the
    # detached `sleep 10` itself is left to expire on its own.
    assert main(["--stop", "fixtures/base", "--config", str(path)]) == EXIT_OK
    assert "stopped" in capsys.readouterr().out
    assert not (tmp_path / "base.flag").exists()
    assert (
        main(["--stop", "fixtures/nope", "--config", str(path)]) == EXIT_CONFIG
    )


def test_node_usage_errors(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path)
    assert main(["bogus/x", "--config", str(path)]) == EXIT_CONFIG
    assert main(["--stop", "--config", str(path)]) == EXIT_CONFIG
    assert main(["--stop", "tests/echo", "--config", str(path)]) == EXIT_CONFIG
    assert (
        main(["--stop", "actions/quick/hello", "--config", str(path)])
        == EXIT_CONFIG
    )


async def test_inspector_shows_cli_equivalent(tmp_path: Path) -> None:
    """The inspector shows the ckbridge path for the selected node."""
    from cooperskeep_bridge.app import BridgeApp
    from cooperskeep_bridge.engine import Engine

    config = Config(_write(tmp_path))
    engine = Engine(config)
    app = BridgeApp(engine)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app._select_node("action:Foo/Quick/Hello")
            await pilot.pause()
            summary = app._node_summary(engine.nodes["action:Foo/Quick/Hello"])
            assert "ckbridge     actions/foo/quick/hello" in summary
            app._select_node("fixture:base")
            await pilot.pause()
            summary = app._node_summary(engine.nodes["fixture:base"])
            assert "ckbridge     fixtures/base" in summary
            assert "ckbridge --stop fixtures/base" in summary
            app._select_node("group:echo")
            await pilot.pause()
            summary = app._node_summary(engine.nodes["group:echo"])
            assert "ckbridge     tests/echo" in summary
    finally:
        await engine.shutdown()
