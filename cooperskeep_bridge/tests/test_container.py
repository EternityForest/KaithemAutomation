# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for container specs: processing, config rules, engine runs.

Podman itself is faked with a small script on PATH (run/inspect/
start/stop/rm keep state files; exec runs the command locally), so
the engine's container lifecycle is exercised end to end without a
real container runtime.  Flag generation is asserted exactly.
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cooperskeep_bridge.config import Config, ConfigError  # noqa: E402
from cooperskeep_bridge.container import (  # noqa: E402
    ContainerError,
    process_container,
)

FAKE_PODMAN = r"""
import os
import sys
from pathlib import Path

state = Path(os.environ["FAKE_PODMAN_STATE"])
args = sys.argv[1:]


def name_of(argv):
    return argv[argv.index("--name") + 1]


if args[0] == "run":
    name = name_of(args)
    entry = args.index("--entrypoint")
    image = args[entry + 2]
    (state / name).mkdir(parents=True, exist_ok=True)
    (state / name / "status").write_text("running")
    (state / name / "image").write_text(image)
    print("fake-id-" + name)
    sys.exit(0)
if args[:2] == ["container", "inspect"]:
    name = args[-1]
    status_file = state / name / "status"
    if status_file.is_file():
        print(status_file.read_text())
        sys.exit(0)
    sys.exit(1)
if args[0] == "start":
    (state / args[-1] / "status").write_text("running")
    sys.exit(0)
if args[0] == "stop":
    (state / args[-1] / "status").write_text("exited")
    sys.exit(0)
if args[0] == "rm":
    import shutil
    shutil.rmtree(state / args[-1], ignore_errors=True)
    sys.exit(0)
if args[0] == "exec":
    rest = args[1:]
    env = dict(os.environ)
    idx = 0
    while idx < len(rest):
        tok = rest[idx]
        if tok in ("-i", "-t", "--interactive", "--tty"):
            idx += 1
        elif tok in ("-e", "--env"):
            key, _, value = rest[idx + 1].partition("=")
            env[key] = value
            idx += 2
        else:
            break
    name = rest[idx]
    if not (state / name / "status").is_file():
        print(f"no such container {name}", file=sys.stderr)
        sys.exit(125)
    cmd = rest[idx + 3:]  # /bin/bash -c CMD
    os.execvpe("/bin/bash", ["/bin/bash", "-c", cmd[-1]], env)
sys.exit(2)
"""


def _fake_podman(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "podman"
    script.write_text(f"#!{sys.executable}\n" + FAKE_PODMAN)
    script.chmod(0o755)
    state = tmp_path / "podman-state"
    state.mkdir()
    monkeypatch.setenv("FAKE_PODMAN_STATE", str(state))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return state


def _write(tmp_path: Path, text: str, name: str = "bridge.toml") -> Config:
    path = tmp_path / name
    path.write_text(text)
    return Config(path)


# -- process_container ------------------------------------------------------


def test_process_flags_and_options(tmp_path: Path) -> None:
    processed = process_container(
        {
            "image": "docker.io/library/alpine:3.20",
            "ephemeral": True,
            "network_mode": "host",
            "volumes": ["./data:/data:ro", "cache:/cache", "/vol"],
            "ports": ["8080:80", "127.0.0.1:9000:90/udp"],
            "cap_add": ["SYS_PTRACE"],
            "ulimit": {"nofile": 4096, "nproc": {"soft": 10, "hard": 20}},
            "group_add": ["video", 44],
            "working_dir": "/app",
            "environment": {"WHO": "${HOSTUSER}", "PASSED": None},
        },
        project_name="myproj",
        node_name="web",
        host_env={"HOSTUSER": "daniel", "PASSED": "yes"},
        base_dir=str(tmp_path),
        groups={"video": 44},
    )
    assert processed.name.startswith("myproj-")
    assert processed.name != "myproj-web"
    assert processed.environment == {"WHO": "daniel", "PASSED": "yes"}
    assert processed.group_add == ["44", "44"]
    flags = processed.cli_flags(uid=1000, gid=1000)
    assert flags[:2] == ["--name", processed.name]
    assert "--rm" in flags
    assert "--network" in flags and "host" in flags
    assert (
        f"type=bind,src={(tmp_path / 'data').resolve()},dst=/data,readonly"
        in flags
    )
    assert "type=volume,src=cache,dst=/cache" in flags
    assert "type=volume,dst=/vol" in flags
    assert "8080:80" in flags
    assert "127.0.0.1:9000:90/udp" in flags
    assert "nofile=4096" in flags
    assert "nproc=10:20" in flags
    assert "--userns=keep-id" in flags and "1000:1000" in flags
    options = processed.podman_util_options(default_workdir="/work")
    assert options["image"].endswith("alpine:3.20")
    assert options["remove_on_exit"] is True
    assert options["keep_user"] is True
    assert options["cap_add"] == ["SYS_PTRACE"]
    assert options["group_add"] == ["44", "44"]
    assert options["workdir"] == "/app"


def test_process_name_and_project(tmp_path: Path) -> None:
    processed = process_container(
        {"image": "alpine", "name": "custom_1"},
        project_name="p",
        node_name="web",
        host_env={},
    )
    assert processed.name == "custom_1"
    derived = process_container(
        {"image": "alpine"},
        project_name="My App!",
        node_name="Foo/Bar Baz",
        host_env={},
    )
    # Default name keys on project+image, not the requesting node.
    assert derived.name.startswith("My-App-")
    assert "Foo" not in derived.name and "Bar" not in derived.name
    with pytest.raises(ContainerError, match="invalid container name"):
        process_container(
            {"image": "alpine", "name": "-bad"},
            project_name="p",
            node_name="web",
            host_env={},
        )


def test_process_env_expansion_errors() -> None:
    with pytest.raises(ContainerError, match="unknown host variable"):
        process_container(
            {
                "image": "alpine",
                "environment": {"X": "${NOPE}"},
            },
            project_name="p",
            node_name="web",
            host_env={},
        )
    with pytest.raises(ContainerError, match="unknown host group"):
        process_container(
            {"image": "alpine", "group_add": ["nosuchgroup"]},
            project_name="p",
            node_name="web",
            host_env={},
            groups={},
        )
    literal = process_container(
        {"image": "alpine", "environment": {"X": "$$HOME"}},
        project_name="p",
        node_name="web",
        host_env={},
    )
    assert literal.environment == {"X": "$HOME"}


def test_default_name_shared_per_project_and_image() -> None:
    # Nodes in one project using the same image share one container:
    # the name must not depend on which node asked.  An explicit
    # name still wins, and a different image gets a different name.
    image = "docker.io/jfxs/devcontainer-uv:0.13.8-001"
    sync = process_container(
        {"image": image},
        project_name="pyapp_default",
        node_name="sync",
        host_env={},
    )
    app = process_container(
        {"image": image},
        project_name="pyapp_default",
        node_name="app",
        host_env={},
    )
    assert sync.name == app.name
    assert sync.name.startswith("pyapp_default-")

    other_image = process_container(
        {"image": "docker.io/library/alpine:3.20"},
        project_name="pyapp_default",
        node_name="sync",
        host_env={},
    )
    assert other_image.name != sync.name

    other_project = process_container(
        {"image": image},
        project_name="otherproj",
        node_name="sync",
        host_env={},
    )
    assert other_project.name != sync.name

    explicit = process_container(
        {"image": image, "name": "pinned"},
        project_name="pyapp_default",
        node_name="sync",
        host_env={},
    )
    assert explicit.name == "pinned"


def test_process_passthrough_env() -> None:
    processed = process_container(
        {"image": "alpine", "environment": {"A": ".override"}},
        project_name="p",
        node_name="web",
        host_env={"A": "host", "B": "keep"},
        passthrough_env=True,
    )
    assert processed.environment == {"A": ".override", "B": "keep"}


# -- config container rules ---------------------------------------------------


def test_container_default_merge(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[container.default]
image = "alpine:3.20"
ephemeral = true
volumes = ["./shared:/shared"]
[container.default.environment]
SHARED = "1"

[fixtures.web]
background = "sleep 5"
container = { volumes = ["./own:/own"], environment = {OWN = "2"} }
""",
    )
    spec = config.fixtures["web"]["container"]
    assert spec is not None
    assert spec["image"] == "alpine:3.20"
    assert spec["ephemeral"] is True
    joined = ":".join(str(v) for v in spec["volumes"])
    assert "/shared" in joined and "/own" in joined
    assert spec["environment"] == {"SHARED": "1", "OWN": "2"}
    # Relative binds resolved against the declaring file (tmp_path).
    assert str(tmp_path / "shared") in joined


def test_container_string_ref(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[container.build]
image = "alpine:3.20"

[fixtures.web]
run = "true"
container = "build"
""",
    )
    spec = config.fixtures["web"]["container"]
    assert spec is not None and spec["image"] == "alpine:3.20"
    with pytest.raises(ConfigError, match="unknown container reference"):
        _write(
            tmp_path,
            '[fixtures.web]\nrun = "true"\ncontainer = "nope"\n',
        )


def test_container_rejects_privileged_and_user(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="unknown container key"):
        _write(
            tmp_path,
            """
[fixtures.web]
run = "true"
container = { image = "alpine", privileged = true }
""",
        )
    with pytest.raises(ConfigError, match="unknown container key"):
        _write(
            tmp_path,
            """
[fixtures.web]
run = "true"
container = { image = "alpine", user = "root" }
""",
        )


def test_container_detect_and_teardown_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="detect="):
        _write(
            tmp_path,
            """
[fixtures.web]
background = "sleep 5"
detect = "true"
container = { image = "alpine" }
""",
        )
    with pytest.raises(ConfigError, match="teardown="):
        _write(
            tmp_path,
            """
[fixtures.web]
run = "true"
teardown = "true"
container = { image = "alpine" }
""",
        )
    with pytest.raises(ConfigError, match="sudo cannot"):
        _write(
            tmp_path,
            """
[fixtures.web]
run = { cmd = "true", sudo = "root" }
container = { image = "alpine" }
""",
        )


def test_runner_by_name(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[runners.wrap]
cmd = "docker compose exec -T dev %c"

[testgroups.g]
pattern = "t_*.py"
runner = "wrap"
run = "pytest %f"
""",
    )
    group = config.groups["g"]
    assert (
        config.expand(group["run"], group, ["a.py"])
        == "docker compose exec -T dev pytest a.py"
    )
    with pytest.raises(ConfigError, match="unknown runner"):
        _write(
            tmp_path,
            '[testgroups.g]\nrunner = "nope"\nrun = "true"\n',
        )


def test_include_relative_bind_resolves_per_file(tmp_path: Path) -> None:
    sub = tmp_path / "frag"
    sub.mkdir()
    (sub / "part.toml").write_text(
        """
[fixtures.web]
run = "true"
container = { image = "alpine", volumes = ["./data:/data"] }
"""
    )
    (tmp_path / "bridge.toml").write_text('include = ["frag/part.toml"]\n')
    config = Config(tmp_path / "bridge.toml")
    spec = config.fixtures["web"]["container"]
    assert spec is not None
    volume = str(spec["volumes"][0])
    assert volume.startswith(str((sub / "data").resolve()))
    assert volume.endswith(":/data")


def test_project_name_from_folder(tmp_path: Path) -> None:
    folder = tmp_path / "myapp.d"
    folder.mkdir()
    config = _write(
        folder,
        '[fixtures.web]\nrun = "true"\n',
    )
    assert config.project_name == "myapp"
    config = _write(
        folder,
        '[fixtures.web]\nrun = "true"\n',
        name="other.toml",
    )
    assert config.project_name == "myapp"


def test_mains_validation(tmp_path: Path) -> None:
    config = _write(
        tmp_path,
        """
[fixtures.web]
background = "sleep 5"
detect = "true"

[[main]]
type = "webserver"
fixture = "web"
port = 3838

[[main]]
type = "daemon"
fixture = "web"
""",
    )
    assert [m["type"] for m in config.mains] == ["webserver", "daemon"]
    assert config.mains[0]["port"] == 3838
    with pytest.raises(ConfigError, match="at most one web-exposed"):
        _write(
            tmp_path,
            """
[fixtures.web]
background = "sleep 5"
detect = "true"

[[main]]
type = "webserver"
fixture = "web"
port = 3838

[[main]]
type = "staticfiles"
for = "dist"
""",
        )
    with pytest.raises(ConfigError, match="port="):
        _write(
            tmp_path,
            """
[fixtures.web]
background = "sleep 5"
detect = "true"

[[main]]
type = "webserver"
fixture = "web"
""",
        )


def test_container_apps_mode_rules(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="container= is required"):
        Config.from_raw(
            {"fixtures": {"web": {"run": "true"}}},
            tmp_path,
            mode="container_apps",
        )
    with pytest.raises(ConfigError, match="sudo cannot"):
        Config.from_raw(
            {
                "fixtures": {
                    "web": {
                        "run": {"cmd": "true", "sudo": "root"},
                        "container": {"image": "alpine"},
                    }
                }
            },
            tmp_path,
            mode="container_apps",
        )
    with pytest.raises(ConfigError, match="not supported in container"):
        Config.from_raw(
            {"testgroups": {"g": {"run": "true"}}},
            tmp_path,
            mode="container_apps",
        )
    config = Config.from_raw(
        {
            "env": {"UV_PROJECT_ENVIRONMENT": ".venv-${IMAGE_ARCH}"},
            "fixtures": {
                "web": {
                    "background": "sleep 5",
                    "container": {"image": "alpine"},
                }
            },
        },
        tmp_path,
        mode="container_apps",
    )
    assert config.env == {"UV_PROJECT_ENVIRONMENT": ".venv-${IMAGE_ARCH}"}
    with pytest.raises(ConfigError, match="unknown variable"):
        Config.from_raw(
            {"env": {"X": "${HOME}"}}, tmp_path, mode="container_apps"
        )


# -- engine: fake podman lifecycle -------------------------------------------


@pytest.mark.asyncio
async def test_engine_container_fixture_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cooperskeep_bridge.engine import Engine, Status

    state = _fake_podman(tmp_path, monkeypatch)
    (tmp_path / "t_one.py").write_text("")
    config = _write(
        tmp_path,
        """
[fixtures.web]
background = "touch hello.flag; sleep 30"
ready_wait = "test -f hello.flag"
container = { image = "alpine:3.20", ephemeral = true }
""",
    )
    engine = Engine(config)
    await engine.start_fixture("web")
    node = engine.nodes["fixture:web"]
    assert node.status is Status.RUNNING
    assert (tmp_path / "hello.flag").exists()
    containers = list(state.iterdir())
    assert len(containers) == 1
    name = containers[0].name
    assert (containers[0] / "image").read_text() == "alpine:3.20"
    await engine.stop_fixture("web")
    # Ephemeral: generated shutdown removes the container.
    assert not (state / name).exists()
    await engine.shutdown()


@pytest.mark.asyncio
async def test_engine_container_group_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cooperskeep_bridge.engine import Engine

    state = _fake_podman(tmp_path, monkeypatch)
    (tmp_path / "t_one.py").write_text("")
    config = _write(
        tmp_path,
        """
[testgroups.g]
run = "touch ran.flag; echo grouped"
container = { image = "alpine:3.20" }
""",
    )
    engine = Engine(config)
    assert await engine.run_groups(["g"]) is True
    assert (tmp_path / "ran.flag").exists()
    # Non-ephemeral shared container is stopped (kept), not removed.
    containers = list(state.iterdir())
    assert len(containers) == 1
    assert (containers[0] / "status").read_text() == "exited"
    await engine.shutdown()
