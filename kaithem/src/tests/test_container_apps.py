# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the container app resources on the bridge config format.

Covered here: resource registration/schemas, the shared bridge
parser in ``container_apps`` mode (mains, fixtures, actions,
containers, env/env-config rules), shipped-template parsing, and
the threaded runtime's node lifecycle against a fake ``podman_util``
whose exec runs real bash locally.  The full stack (real podman) is
covered by the Playwright end-to-end tests.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from kaithem.api import resource_types
from kaithem.src import modules_state
from kaithem.src.plugins import CorePluginContainerApps as plugin
from kaithem.src.plugins.CorePluginContainerApps import (
    appconfig,
    dap_bridge,
    env_config,
    provisioning,
    runtime,
)

APP_TYPE = "container_app"
INSTANCE_TYPE = "container_app_instance"


@pytest.fixture
def shm_tmp():
    """A temp directory the test harness permits writing to."""
    path = Path(tempfile.mkdtemp(dir="/dev/shm/kaithem_tests"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _app_type():
    assert APP_TYPE in resource_types.resource_types
    return resource_types.resource_types[APP_TYPE]


def _instance_type():
    assert INSTANCE_TYPE in resource_types.resource_types
    return resource_types.resource_types[INSTANCE_TYPE]


def _create(resource_type, data: dict) -> dict:
    created = resource_type.on_create_request(
        "testmodule",
        "myapp",
        {"name": "myapp", "data": json.dumps(data)},
    )
    assert created["resource"]["type"] == resource_type.type
    return created


# -- Resource types -----------------------------------------------------


def test_container_app_type_registered():
    assert _app_type().title == "Container App"


def test_container_app_instance_type_registered():
    assert _instance_type().title == "Container App Instance"


def test_app_loads_before_instance():
    """Apps must load first so an instance can find its app."""
    assert _app_type().priority < _instance_type().priority


def test_app_default_is_valid():
    created = _create(_app_type(), plugin.resource_types.APP_DEFAULT)
    assert created["data"]["service_user"] == "__guest__"
    assert created["data"]["permissions"] == ["view_status"]


def test_instance_default_is_valid():
    created = _create(_instance_type(), plugin.resource_types.INSTANCE_DEFAULT)
    assert created["data"]["boot"] is True
    assert created["data"]["app"] == ""


def test_instance_requires_app():
    data = dict(plugin.resource_types.INSTANCE_DEFAULT)
    del data["app"]
    with pytest.raises(Exception):
        _create(_instance_type(), data)


def test_instance_name_must_be_slug():
    data = dict(plugin.resource_types.INSTANCE_DEFAULT)
    data["name"] = "Not A Slug"
    with pytest.raises(Exception):
        _create(_instance_type(), data)


def test_app_rejects_unknown_key():
    data = dict(plugin.resource_types.APP_DEFAULT)
    data["subdomain"] = "legacy"
    with pytest.raises(Exception):
        _create(_app_type(), data)


# -- Config parser (bridge format, container_apps mode) ------------------

STATIC_PROJECT = {
    "container": {
        "default": {
            "image": "docker.io/oven/bun:1-slim",
            "volumes": ["./:/app"],
        }
    },
    "actions": [{"name": "build", "cmd": "bun run ci"}],
    "main": [{"type": "staticfiles", "for": "dist"}],
}


def test_parse_staticfiles_main(tmp_path: Path):
    config = appconfig.parse_config(
        STATIC_PROJECT, project_folder=str(tmp_path)
    )
    assert config.mains[0]["type"] == "staticfiles"
    assert str(config.mains[0]["for"]).endswith("dist")
    build = config.actions[0]
    assert build["name"] == "build"
    # [container.default] is implicit in container apps.
    assert build["container"]["image"] == "docker.io/oven/bun:1-slim"


def test_parse_daemon_main_and_fixture(tmp_path: Path):
    config = appconfig.parse_config(
        {
            "container": {"default": {"image": "alpine:3.20"}},
            "fixtures": {
                "app": {"background": "python main.py", "ready_wait": "true"}
            },
            "main": [{"type": "daemon", "fixture": "app"}],
        },
        project_folder=str(tmp_path),
    )
    assert config.mains == [{"type": "daemon", "fixture": "app"}]
    fixture = config.fixtures["app"]
    assert fixture["container"]["image"] == "alpine:3.20"


def test_parse_webserver_main(tmp_path: Path):
    config = appconfig.parse_config(
        {
            "fixtures": {
                "web": {
                    "background": "serve",
                    "container": {"image": "alpine", "ports": ["3838:3838"]},
                }
            },
            "main": [{"type": "webserver", "fixture": "web", "port": 3838}],
        },
        project_folder=str(tmp_path),
    )
    assert config.mains[0]["type"] == "webserver"
    assert config.mains[0]["port"] == 3838


def test_two_web_mains_rejected(tmp_path: Path):
    with pytest.raises(appconfig.ConfigError, match="at most one"):
        appconfig.parse_config(
            {
                "fixtures": {
                    "web": {
                        "background": "serve",
                        "container": {"image": "alpine"},
                    }
                },
                "main": [
                    {"type": "webserver", "fixture": "web", "port": 80},
                    {"type": "staticfiles", "for": "dist"},
                ],
            },
            project_folder=str(tmp_path),
        )


def test_legacy_app_format_rejected(tmp_path: Path):
    """Greenfield alpha: the old [app]/[scripts] format is gone."""
    with pytest.raises(appconfig.ConfigError, match="unknown top-level"):
        appconfig.parse_config(
            {"app": {"type": "staticfiles", "source": "dist"}},
            project_folder=str(tmp_path),
        )
    with pytest.raises(appconfig.ConfigError, match="unknown top-level"):
        appconfig.parse_config(
            {"scripts": {"build": [{"command": ["make"]}]}},
            project_folder=str(tmp_path),
        )


def test_bare_metal_action_rejected(tmp_path: Path):
    with pytest.raises(appconfig.ConfigError, match="container= is required"):
        appconfig.parse_config(
            {"actions": [{"name": "x", "cmd": "echo hi"}]},
            project_folder=str(tmp_path),
        )


def test_sudo_rejected(tmp_path: Path):
    with pytest.raises(appconfig.ConfigError, match="sudo"):
        appconfig.parse_config(
            {
                "actions": [
                    {
                        "name": "x",
                        "cmd": {"cmd": "echo hi", "sudo": "root"},
                        "container": {"image": "alpine"},
                    }
                ]
            },
            project_folder=str(tmp_path),
        )


def test_privileged_container_key_rejected(tmp_path: Path):
    with pytest.raises(appconfig.ConfigError, match="unknown container key"):
        appconfig.parse_config(
            {
                "actions": [
                    {
                        "name": "x",
                        "cmd": "true",
                        "container": {
                            "image": "alpine",
                            "privileged": True,
                        },
                    }
                ]
            },
            project_folder=str(tmp_path),
        )


def test_container_string_reference(tmp_path: Path):
    config = appconfig.parse_config(
        {
            "container": {"build": {"image": "alpine:1"}},
            "actions": [{"name": "x", "cmd": "true", "container": "build"}],
        },
        project_folder=str(tmp_path),
    )
    assert config.actions[0]["container"]["image"] == "alpine:1"


def test_env_literal_and_image_arch(tmp_path: Path):
    config = appconfig.parse_config(
        {
            "env": {"UV_PROJECT_ENVIRONMENT": ".venv-${IMAGE_ARCH}"},
            "actions": [
                {"name": "x", "cmd": "true", "container": {"image": "alpine"}}
            ],
        },
        project_folder=str(tmp_path),
    )
    assert config.env == {"UV_PROJECT_ENVIRONMENT": ".venv-${IMAGE_ARCH}"}
    assert (
        appconfig.expand_env("a-${IMAGE_ARCH}", {"IMAGE_ARCH": "arm64"})
        == "a-arm64"
    )
    with pytest.raises(appconfig.ConfigError, match="unknown variable"):
        appconfig.parse_config(
            {"env": {"X": "${HOME}"}}, project_folder=str(tmp_path)
        )
    with pytest.raises(Exception):
        appconfig.expand_env("${HOME}", {})


def test_env_config_parsing(tmp_path: Path):
    config = appconfig.parse_config(
        {
            "env-config": [
                {
                    "title": "Mode",
                    "variable": "MODE",
                    "format": "enum",
                    "default": "a",
                    "options": ["a", "b"],
                }
            ],
            "actions": [
                {"name": "x", "cmd": "true", "container": {"image": "alpine"}}
            ],
        },
        project_folder=str(tmp_path),
    )
    assert config.env_config[0]["variable"] == "MODE"
    assert config.env_config[0]["options"] == ["a", "b"]
    with pytest.raises(appconfig.ConfigError, match="unknown format"):
        appconfig.parse_config(
            {
                "env-config": [
                    {"title": "X", "variable": "X", "format": "bogus"}
                ]
            },
            project_folder=str(tmp_path),
        )


def test_dap_action_parsing(tmp_path: Path):
    config = appconfig.parse_config(
        {
            "actions": [
                {
                    "name": "debug",
                    "cmd": "python -m debugpy.adapter",
                    "dap": True,
                    "launch": {"program": "main.py"},
                    "container": {"image": "alpine"},
                }
            ]
        },
        project_folder=str(tmp_path),
    )
    action = config.actions[0]
    assert action["dap"] is True
    assert action["launch"] == {"program": "main.py"}
    with pytest.raises(appconfig.ConfigError, match="launch="):
        appconfig.parse_config(
            {
                "actions": [
                    {
                        "name": "x",
                        "cmd": "true",
                        "launch": {"program": "main.py"},
                        "container": {"image": "alpine"},
                    }
                ]
            },
            project_folder=str(tmp_path),
        )


def test_shipped_templates_parse():
    assert set(provisioning.TEMPLATES) >= {"bun-lit-static", "uv-python"}
    for folder in provisioning.TEMPLATES.values():
        config = appconfig.load_config(folder, project_name="demo")
        assert config.mains, folder
    bun = appconfig.load_config(
        provisioning.TEMPLATES["bun-lit-static"], project_name="demo"
    )
    assert bun.mains[0]["type"] == "staticfiles"
    uv = appconfig.load_config(
        provisioning.TEMPLATES["uv-python"], project_name="demo"
    )
    assert uv.mains[0]["type"] == "daemon"
    assert {a["name"] for a in uv.actions} == {
        "sync",
        "sync-offline",
        "debug",
        "terminal",
    }
    # Both templates ship an interactive terminal for the console.
    # background= keeps it from blocking foreground actions.
    for config in (bun, uv):
        terminal = next(a for a in config.actions if a["name"] == "terminal")
        assert terminal["cmd"] == "bash"
        assert terminal["interactive"] is True
        assert terminal["background"] is True


def test_builtin_provision_copies_template(shm_tmp):
    project = shm_tmp / "proj"
    seed = provisioning.provision_builtin("bun-lit-static", str(project))
    assert seed is not None
    assert (project / "container-app.toml").is_file()
    config = appconfig.load_config(str(project), project_name="demo")
    assert config.mains[0]["type"] == "staticfiles"


def test_builtin_provision_unknown_template(shm_tmp):
    with pytest.raises(ValueError, match="Unknown template"):
        provisioning.provision_builtin("nope", str(shm_tmp / "proj"))


def test_builtin_provision_uv_python_seed(shm_tmp):
    # uv-python ships an (empty) instance-template folder, so it counts
    # as instanced: the seed path comes back even though it has no files.
    project = shm_tmp / "proj"
    seed = provisioning.provision_builtin("uv-python", str(project))
    assert seed is not None
    assert os.path.basename(seed) == provisioning.INSTANCE_TEMPLATE
    assert (project / "container-app.toml").is_file()
    assert (project / "main.py").is_file()
    # The seed is left behind, not copied into the project.
    assert not (project / provisioning.INSTANCE_TEMPLATE).exists()
    config = appconfig.load_config(str(project), project_name="demo")
    assert config.mains[0]["type"] == "daemon"


# -- Git-backed provisioning (custom templates + clone) ------------------
#
# A real local repository under /dev/shm stands in for a community
# template / clone remote.  The custom-template mode clones it into the
# vardir cache once and copies the checkout (minus .git and the seed)
# into each new project; the clone mode clones straight into the
# project folder, .git included.  cache_root() is monkeypatched into
# the shm sandbox so the cache never touches the real vardir.

_GIT_IDENTITY = ["-c", "user.name=Test", "-c", "user.email=test@localhost"]

TEMPLATE_TOML = """
[container.default]
image = "alpine:3.20"
volumes = ["./:/app"]

[[actions]]
name = "hello"
cmd = "echo hello"

[[main]]
type = "daemon"
fixture = "app"

[fixtures.app]
background = "sleep 30"
container = "default"
"""

# A second branch whose tree differs, so --branch selection is visible.
BRANCH_TOML = TEMPLATE_TOML.replace("echo hello", "echo from-branch")


def _git(cwd, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "--no-pager", *_GIT_IDENTITY, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def _template_repo(root: Path) -> Path:
    """Make a template repo: main + a ``feature`` branch, with a seed."""
    repo = root / "upstream"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    (repo / "container-app.toml").write_text(TEMPLATE_TOML)
    (repo / "README.md").write_text("upstream readme\n")
    seed = repo / provisioning.INSTANCE_TEMPLATE
    seed.mkdir()
    (seed / "seed.txt").write_text("seed-data\n")
    nested = seed / "nested"
    nested.mkdir()
    (nested / "deep.txt").write_text("deep\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "main commit")
    _git(repo, "checkout", "--quiet", "-b", "feature")
    (repo / "container-app.toml").write_text(BRANCH_TOML)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "feature commit")
    _git(repo, "checkout", "--quiet", "main")
    return repo


@pytest.fixture
def template_repo(shm_tmp, monkeypatch):
    cache = shm_tmp / "cache"
    cache.mkdir()
    monkeypatch.setattr(provisioning, "cache_root", lambda: str(cache))
    return _template_repo(shm_tmp)


def test_cache_path_is_deterministic_and_branch_sensitive(template_repo):
    a = provisioning.cache_path(str(template_repo))
    assert a == provisioning.cache_path(str(template_repo))
    assert a != provisioning.cache_path(str(template_repo), "feature")
    assert os.path.dirname(a) == provisioning.cache_root()
    # Trailing slash / .git suffix do not change the base name.
    assert os.path.basename(a).startswith("upstream-")


def test_custom_template_copies_without_git_or_seed(template_repo, shm_tmp):
    project = shm_tmp / "proj"
    seed = provisioning.provision_custom(
        str(template_repo), "", str(project)
    )
    assert seed is not None
    assert os.path.basename(seed) == provisioning.INSTANCE_TEMPLATE
    # The cache clone holds .git; the project copy must not.
    assert (project / "container-app.toml").is_file()
    assert (project / "README.md").read_text() == "upstream readme\n"
    assert not (project / ".git").exists()
    assert not (project / provisioning.INSTANCE_TEMPLATE).exists()
    # The seed in the cache carries the instance data.
    assert (Path(seed) / "seed.txt").read_text() == "seed-data\n"
    config = appconfig.load_config(str(project), project_name="demo")
    assert config.mains[0]["type"] == "daemon"


def test_custom_template_cache_reuse_picks_up_new_commits(
    template_repo, shm_tmp
):
    first = shm_tmp / "first"
    provisioning.provision_custom(str(template_repo), "", str(first))
    dest = provisioning.cache_path(str(template_repo))
    assert os.path.isdir(os.path.join(dest, ".git"))

    # A new upstream commit must reach the next project via the
    # fetch/reset/clean cache update, and stray cache files must go.
    (template_repo / "README.md").write_text("v2 readme\n")
    _git(template_repo, "add", "-A")
    _git(template_repo, "commit", "--quiet", "-m", "v2")
    (Path(dest) / "stray.txt").write_text("stray\n")

    second = shm_tmp / "second"
    provisioning.provision_custom(str(template_repo), "", str(second))
    assert (second / "README.md").read_text() == "v2 readme\n"
    assert not (second / "stray.txt").exists()
    assert not (Path(dest) / "stray.txt").exists()


def test_custom_template_branch_selection(template_repo, shm_tmp):
    project = shm_tmp / "proj"
    provisioning.provision_custom(
        str(template_repo), "feature", str(project)
    )
    assert "echo from-branch" in (project / "container-app.toml").read_text()


def test_custom_template_empty_repo_rejected(shm_tmp):
    with pytest.raises(ValueError, match="repository is required"):
        provisioning.provision_custom("  ", "", str(shm_tmp / "proj"))


def test_custom_template_missing_repo_rejected(template_repo, shm_tmp):
    missing = str(template_repo.parent / "does-not-exist")
    with pytest.raises(RuntimeError, match="git clone failed"):
        provisioning.provision_custom(missing, "", str(shm_tmp / "proj"))
    # Nothing half-cloned is left in the cache or the project.
    assert not os.path.exists(
        provisioning.cache_path(missing)
    )
    assert not (shm_tmp / "proj").exists()


def test_fetch_custom_template_recovers_from_broken_cache(
    template_repo, shm_tmp
):
    # A partial clone (folder without .git) is deleted and re-cloned.
    dest = provisioning.cache_path(str(template_repo))
    os.makedirs(dest)
    (Path(dest) / "junk.txt").write_text("junk\n")
    fetched = provisioning.fetch_custom_template(str(template_repo))
    assert fetched == dest
    assert (Path(dest) / "README.md").is_file()
    assert not (Path(dest) / "junk.txt").exists()


def test_custom_template_cache_without_upstream_is_still_used(
    template_repo, shm_tmp
):
    # If the cached clone's remote is gone (or fetch otherwise fails)
    # the update is logged and the existing copy is used as-is.
    dest = provisioning.cache_path(str(template_repo))
    provisioning.fetch_custom_template(str(template_repo))
    _git(dest, "remote", "remove", "origin")

    project = shm_tmp / "proj"
    seed = provisioning.provision_custom(
        str(template_repo), "", str(project)
    )
    assert seed is not None
    assert (project / "README.md").read_text() == "upstream readme\n"


def test_clone_provision_keeps_git_and_seed(template_repo, shm_tmp):
    project = shm_tmp / "proj"
    seed = provisioning.provision_clone(
        str(template_repo), "", str(project)
    )
    assert seed is not None
    assert Path(seed) == project / provisioning.INSTANCE_TEMPLATE
    # A literal clone: .git and the seed folder stay in the checkout.
    assert (project / ".git").is_dir()
    assert (project / "instance-template" / "seed.txt").read_text() == (
        "seed-data\n"
    )
    assert (project / "container-app.toml").is_file()


def test_clone_provision_branch_selection(template_repo, shm_tmp):
    project = shm_tmp / "proj"
    provisioning.provision_clone(
        str(template_repo), "feature", str(project)
    )
    assert "echo from-branch" in (project / "container-app.toml").read_text()
    branch = _git(project, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    assert branch == "feature"


def test_clone_provision_empty_repo_rejected(shm_tmp):
    with pytest.raises(ValueError, match="repository is required"):
        provisioning.provision_clone("", "", str(shm_tmp / "proj"))


def test_clone_provision_missing_repo_rejected(shm_tmp):
    project = shm_tmp / "proj"
    with pytest.raises(RuntimeError, match="git clone failed"):
        provisioning.provision_clone(
            str(shm_tmp / "no-such-repo"), "", str(project)
        )
    assert not project.exists()


def test_copy_instance_seed_copies_files_and_dirs(shm_tmp):
    seed = shm_tmp / "seed"
    (seed / "sub").mkdir(parents=True)
    (seed / "top.txt").write_text("top\n")
    (seed / "sub" / "deep.txt").write_text("deep\n")
    data = shm_tmp / "data"
    provisioning.copy_instance_seed(str(seed), str(data))
    assert (data / "top.txt").read_text() == "top\n"
    assert (data / "sub" / "deep.txt").read_text() == "deep\n"


@pytest.fixture
def capp_module():
    """A throwaway module for create_container_app end-to-end tests."""
    from kaithem.src import modules

    name = "cappcreate" + str(time.time()).replace(".", "_")
    modules.newModule(name)
    try:
        yield name
    finally:
        modules.rmModule(name)


def test_create_container_app_custom_mode(template_repo, capp_module):
    # End to end through the resource layer: project files are laid
    # down from the cached template, and the instance-template seed
    # becomes the default instance's data.
    resource = plugin.resource_types.create_container_app(
        capp_module,
        {
            "name": "customapp",
            "mode": "custom",
            "repo": str(template_repo),
        },
    )
    assert resource == "customapp"
    root = modules_state.filename_for_file_resource(
        capp_module, "customapp.d"
    )
    project = Path(root) / "app"
    assert (project / "container-app.toml").is_file()
    assert not (project / ".git").exists()
    # The default instance's data dir is a sibling resource, seeded
    # from the template's instance-template folder.
    instance_root = modules_state.filename_for_file_resource(
        capp_module, "customapp_default.d"
    )
    data = Path(instance_root) / "data" / "seed.txt"
    assert data.read_text() == "seed-data\n"


def test_create_container_app_clone_mode(template_repo, capp_module):
    resource = plugin.resource_types.create_container_app(
        capp_module,
        {
            "name": "cloneapp",
            "mode": "clone",
            "repo": str(template_repo),
        },
    )
    assert resource == "cloneapp"
    root = modules_state.filename_for_file_resource(
        capp_module, "cloneapp.d"
    )
    project = Path(root) / "app"
    assert (project / ".git").is_dir()
    assert (project / "container-app.toml").is_file()


def test_create_container_app_unknown_mode_rejected(shm_tmp):
    with pytest.raises(ValueError, match="Unknown creation mode"):
        plugin.resource_types.create_container_app(
            "testmodule",
            {"name": "badmode", "mode": "teleport"},
        )


def test_create_dir_drops_filedata_tree():
    # Browsing a project exposes <resource>.d directory resources;
    # a new app there belongs beside the containing app/instance,
    # not inside its filedata tree (names may not contain ".").
    create_dir = plugin.resource_types._create_dir
    assert create_dir("") == ""
    assert create_dir("apps") == "apps"
    assert create_dir("test.d/app") == ""
    assert create_dir("apps/test.d/app") == "apps"
    assert create_dir("apps/test_default.d/data") == "apps"
    assert create_dir("/test.d/app/") == ""


def test_create_rejects_dotted_folder_before_provisioning():
    with pytest.raises(ValueError, match="Cannot create container app"):
        plugin.resource_types.create_container_app(
            "testmodule",
            {
                "name": "testapp",
                "dir": "nope.folder",
                "mode": "builtin",
                "template": "uv-python",
            },
        )
    root = modules_state.filename_for_file_resource(
        "testmodule", "nope.folder/testapp.d"
    )
    assert not os.path.exists(root)


# -- env_config resolution (unchanged translator behaviour) ----------------


def test_resolve_env_config_default_and_value():
    entries = [{"variable": "X", "format": "text", "default": "dflt"}]
    assert env_config.resolve_env_config(entries, {}, "/tmp") == {"X": "dflt"}
    assert env_config.resolve_env_config(entries, {"X": "given"}, "/tmp") == {
        "X": "given"
    }


def test_validate_value_enum():
    entry = {"variable": "X", "format": "enum", "options": ["a", "b"]}
    env_config.validate_value(entry, "a")
    with pytest.raises(ValueError):
        env_config.validate_value(entry, "nope")


def test_list_options_static_format():
    assert env_config.list_options("text") == []


# -- DAP bridge primitives ----------------------------------------------------


def test_dap_message_roundtrip():
    buffer = io.BytesIO()
    dap_bridge._write_dap_message(buffer, {"seq": 7, "type": "request"})
    buffer.seek(0)
    body = dap_bridge._read_dap_message(buffer)
    assert json.loads(body) == {"seq": 7, "type": "request"}


def test_dap_synthetic_response():
    response = dap_bridge._synthetic_response(
        {"seq": 3, "command": "disconnect"}, {"ok": True}
    )
    assert response["request_seq"] == 3
    assert response["command"] == "disconnect"


# -- Runtime lifecycle against a fake podman_util -----------------------------


class _FakeProc:
    returncode = 0

    def communicate(self, timeout=None):
        return b"fake-id\n", b""


class _FakePodman:
    """podman_util stand-in: exec runs real bash in the project dir."""

    def __init__(self, cwd: str):
        self.cwd = cwd
        self.statuses: dict[str, str] = {}
        self.run_calls: list[dict] = []
        self.exec_envs: list[dict] = []
        self.removed: list[str] = []
        self.stopped: list[str] = []

    def run_container(self, image, name, **kwargs):
        self.statuses[name] = "running"
        self.run_calls.append({"image": image, "name": name, **kwargs})
        return _FakeProc()

    def container_status(self, name):
        return self.statuses.get(name, "missing")

    def container_running(self, name):
        return self.statuses.get(name) == "running"

    def start_container(self, name, track=True):
        self.statuses[name] = "running"

    def stop_keep(self, name):
        self.stopped.append(name)
        if name in self.statuses:
            self.statuses[name] = "exited"

    def remove_container(self, name):
        self.removed.append(name)
        self.statuses.pop(name, None)

    def exec_container(
        self,
        name,
        args,
        env=None,
        workdir=None,
        stdin=None,
        stdout=None,
        stderr=None,
        detach=False,
        tty=False,
    ):
        self.exec_envs.append(dict(env or {}))
        full_env = dict(os.environ)
        full_env.update(env or {})
        return subprocess.Popen(
            ["/bin/bash", "-c", args[-1]],
            cwd=self.cwd,
            env=full_env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
        )

    def get_image_arch(self, image):
        return "amd64"

    def resolve_image_name(self, image):
        return image if ":" in image else f"{image}:latest"


def _wait_for(predicate, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


PROJECT_TOML = """
[container.default]
image = "alpine:3.20"
volumes = ["./:/app", "${KAITHEM_CONTAINER_DATA_DIR}:/data"]

[[env-config]]
title = "Greeting"
variable = "GREETING"
format = "text"
default = "hi"

[fixtures.app]
background = "touch started.flag; echo fixture-ready; sleep 30"
ready_wait = "test -f started.flag"

[[actions]]
name = "hello"
cmd = "echo hello-action"

[[actions]]
name = "cat"
cmd = "cat"
interactive = true

[[main]]
type = "daemon"
fixture = "app"
"""


def _make_runtime(tmp_path: Path, monkeypatch):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "container-app.toml").write_text(PROJECT_TOML)
    data_dir = tmp_path / "data"
    fake = _FakePodman(str(project))
    monkeypatch.setattr(
        runtime.podman_util, "run_container", fake.run_container
    )
    monkeypatch.setattr(
        runtime.podman_util, "container_status", fake.container_status
    )
    monkeypatch.setattr(
        runtime.podman_util, "container_running", fake.container_running
    )
    monkeypatch.setattr(
        runtime.podman_util, "start_container", fake.start_container
    )
    monkeypatch.setattr(runtime.podman_util, "stop_keep", fake.stop_keep)
    monkeypatch.setattr(
        runtime.podman_util, "remove_container", fake.remove_container
    )
    monkeypatch.setattr(
        runtime.podman_util, "exec_container", fake.exec_container
    )
    monkeypatch.setattr(
        runtime.podman_util, "get_image_arch", fake.get_image_arch
    )
    monkeypatch.setattr(
        runtime.podman_util, "resolve_image_name", fake.resolve_image_name
    )
    rt = runtime.ContainerRuntime(
        owner_id="test-owner",
        project_folder=str(project),
        data_dir=str(data_dir),
        base_path="/apps/demo",
        project_name="demo",
    )
    return rt, fake, project


def test_runtime_fixture_and_main_lifecycle(tmp_path, monkeypatch):
    rt, fake, project = _make_runtime(tmp_path, monkeypatch)
    try:
        rt.start()
        assert rt.status == "running"
        assert (project / "started.flag").exists()
        fixtures = {f["name"]: f for f in rt.get_fixtures()}
        assert fixtures["app"]["status"] == "running"
        # Default name keys on project+image (shared container), so
        # it no longer carries the fixture/node name.
        assert fixtures["app"]["container_name"].startswith("demo-")
        assert fixtures["app"]["container_name"] != "demo-app"
        # /ipc is always injected, /app and /data came from the spec.
        mounts = " ".join(fake.run_calls[0]["mounts"])
        assert "dst=/ipc" in mounts
        assert "dst=/app" in mounts
        assert "dst=/data" in mounts
        assert str(tmp_path / "data") in mounts
        # Adapter env reaches exec sessions.
        assert fake.exec_envs[0]["BASE_PATH"] == "/apps/demo"
        assert (
            fake.exec_envs[0]["GREETING"] == "default"
            or fake.exec_envs[0]["GREETING"] == "hi"
        )
        mains = rt.get_mains()
        assert mains[0]["type"] == "daemon"
        assert mains[0]["status"] == "running"
    finally:
        rt.close()


def test_runtime_action_run_and_input(tmp_path, monkeypatch):
    rt, fake, project = _make_runtime(tmp_path, monkeypatch)
    try:
        rt.run_action("hello")
        assert _wait_for(lambda: rt.get_actions()[0]["status"] == "exited")
        assert "hello-action" in rt.get_command_log("hello")
        # Two-way: keyboard input reaches the running action's stdin.
        rt.run_action("cat")
        assert _wait_for(
            lambda: rt.get_actions()[1]["status"] == "running"
            and rt._actions["cat"].proc is not None
        )
        assert rt.write_input("action:cat", "hello-input\n") is True
        assert _wait_for(lambda: "hello-input" in rt.get_command_log("cat"))
        rt.stop_action("cat")
        assert _wait_for(lambda: rt.get_actions()[1]["status"] == "stopped")
    finally:
        rt.close()


def test_runtime_force_stop_removes_container(tmp_path, monkeypatch):
    rt, fake, project = _make_runtime(tmp_path, monkeypatch)
    try:
        rt.start_fixture("app")
        container = rt.get_fixtures()[0]["container_name"]
        assert container in fake.statuses
        rt.stop_fixture("app", force=True)
        assert container in fake.removed
        assert container not in fake.statuses
        assert rt.get_fixtures()[0]["status"] == "stopped"
    finally:
        rt.close()


def test_runtime_env_config(tmp_path, monkeypatch):
    rt, fake, project = _make_runtime(tmp_path, monkeypatch)
    try:
        assert rt.get_environment()["GREETING"] == "hi"
        rt.set_env_config({"GREETING": "yo"})
        assert rt.get_environment()["GREETING"] == "yo"
    finally:
        rt.close()
