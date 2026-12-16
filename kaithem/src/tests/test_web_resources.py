# SPDX-License-Identifier: GPL-3.0-or-later
"""End to end tests for the web resource cache.

The pytest server runs for real on ``localhost:8002``, so these fetch from
the live app to exercise the whole download, cache, and unpack path.
"""

from __future__ import annotations

import os
import shutil
import time
import zipfile

import pytest

#: The live test server, started by ``conftest.py``.
SERVER = "http://localhost:8002"


def _new_module() -> str:
    """Create a fresh, uniquely named module and return its name."""
    from kaithem.src import modules

    name = "webres" + str(time.time()).replace(".", "_")
    modules.newModule(name)
    return name


def _clear_global(name: str) -> None:
    """Drop one entry from the global cache so the next fetch re-downloads.

    The global web resource cache is bind mounted and persists between test
    runs, so tests that download from our own test server have to start from
    a clean slate for that single entry.
    """
    from kaithem.api import web_resources

    target = web_resources._resolve_target(name, None, None, None)[0]
    if os.path.isdir(target):
        shutil.rmtree(target)
    elif os.path.exists(target):
        os.unlink(target)


async def test_get_web_resource_e2e_main_page():
    """A file is downloaded from the running app into a module's filedata."""
    from kaithem.api import web_resources
    from kaithem.api.modules import filename_for_file_resource

    module = _new_module()
    path = await web_resources.get_web_resource(
        SERVER + "/", name="page/index.html", module=module
    )

    assert os.path.isfile(path)
    assert path == os.path.abspath(
        filename_for_file_resource(module, "page/index.html")
    )
    with open(path, "rb") as handle:
        body = handle.read()
    assert len(body) > 0
    assert b"<" in body


async def test_get_web_resource_uses_cache():
    """A second request reuses the cached file without re-downloading."""
    from kaithem.api import web_resources

    module = _new_module()
    first = await web_resources.get_web_resource(
        SERVER + "/", name="cached/index.html", module=module
    )
    modified = os.path.getmtime(first)

    second = await web_resources.get_web_resource(
        SERVER + "/", name="cached/index.html", module=module
    )

    assert second == first
    assert os.path.getmtime(second) == modified


async def test_get_web_resource_global_target():
    """Without a module the resource lands in the global data directory."""
    from kaithem.api import web_resources
    from kaithem.src import directories

    _clear_global("global-page/index.html")
    path = await web_resources.get_web_resource(
        SERVER + "/", name="global-page/index.html"
    )

    assert os.path.isfile(path)
    assert os.path.abspath(path).startswith(os.path.abspath(directories.vardir))


async def test_get_web_resource_derives_name_from_url():
    """A missing name is derived from the URL and stored globally."""
    from kaithem.api import web_resources
    from kaithem.src import directories

    url = SERVER + "/docs/mdtemplate/help.md"
    _clear_global(web_resources._derive_name_from_url(url))
    path = await web_resources.get_web_resource(url)

    assert os.path.isfile(path)
    assert os.path.abspath(path).startswith(
        os.path.join(
            os.path.abspath(directories.vardir), ".cache/web-resources"
        )
    )
    assert path.endswith("mdtemplate/help.md")


async def test_get_web_resource_module_option_controls_location():
    """The same name can be stored in two different modules."""
    from kaithem.api import web_resources
    from kaithem.api.modules import filename_for_file_resource

    first_module = _new_module()
    second_module = _new_module()

    first = await web_resources.get_web_resource(
        SERVER + "/", name="shared/index.html", module=first_module
    )
    second = await web_resources.get_web_resource(
        SERVER + "/", name="shared/index.html", module=second_module
    )

    assert first != second
    assert first == os.path.abspath(
        filename_for_file_resource(first_module, "shared/index.html")
    )
    assert second == os.path.abspath(
        filename_for_file_resource(second_module, "shared/index.html")
    )


async def test_get_web_resource_unzip_e2e():
    """A zip served by the app is unpacked into a module's filedata."""
    from kaithem.api import web_resources
    from kaithem.api.modules import filename_for_file_resource

    host_module = _new_module()
    dest_module = _new_module()

    # Serve a real archive through the app's public resource route.
    zip_dir = filename_for_file_resource(host_module, "public_resources")
    os.makedirs(zip_dir, exist_ok=True)
    zip_path = os.path.join(zip_dir, "bundle.zip")
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("bundle/hello.txt", "hello world")
        archive.writestr("bundle/nested/data.bin", b"\x00\x01\x02")

    url = f"{SERVER}/static/public_resource/{host_module}/bundle.zip"
    root = await web_resources.get_web_resource(
        url, name="unpacked/bundle", module=dest_module, unzip=True
    )

    assert os.path.isdir(root)
    with open(os.path.join(root, "hello.txt"), "rb") as handle:
        assert handle.read() == b"hello world"
    assert os.path.isfile(os.path.join(root, "nested", "data.bin"))
    assert os.path.isfile(
        os.path.join(os.path.dirname(root), web_resources.COMPLETE_MARKER)
    )

    # A second request reuses the extracted tree.
    again = await web_resources.get_web_resource(
        url, name="unpacked/bundle", module=dest_module, unzip=True
    )
    assert again == root


async def test_get_web_resource_requires_url_or_path():
    """Neither a URL nor an absolute path is an error."""
    from kaithem.api import web_resources

    with pytest.raises(ValueError):
        await web_resources.get_web_resource(name="nowhere/file.bin")


async def test_get_web_resource_uncached_absolute_path():
    """An absolute path with no cached file and no URL raises."""
    from kaithem.api import web_resources

    target = "/dev/shm/kaithem_tests/webres_abs/missing.bin"
    with pytest.raises(FileNotFoundError):
        await web_resources.get_web_resource(
            name="missing/file.bin", absolute_path=target
        )


def test_hf_url_type_paths(monkeypatch):
    """The hf:// backend derives HF cache paths and honors HF_HUB_CACHE."""
    from kaithem.api import web_resources

    cache_dir = "/dev/shm/kaithem_tests/hf-unit-cache"
    monkeypatch.setenv("HF_HUB_CACHE", cache_dir)
    snapshot_url = (
        "hf://Cactus-Compute/whistle@88cb00eeb8928ddbcd410b491584f938ba030b07"
    )
    url_type = web_resources._get_url_type(snapshot_url)
    assert url_type is not None
    assert url_type.global_cache_root(snapshot_url) == os.path.abspath(
        cache_dir
    )
    assert (
        url_type.global_relative_path(snapshot_url)
        == "models--Cactus-Compute--whistle"
    )
    assert (
        url_type.module_relative_path(snapshot_url)
        == "hf_models/models--Cactus-Compute--whistle"
    )
    assert (
        url_type.cache_folder_name(snapshot_url)
        == "models--Cactus-Compute--whistle"
    )
    assert url_type.is_tree_resource(snapshot_url, False) is True

    file_url = snapshot_url + "/whistle.cact"
    expected_suffix = (
        "models--Cactus-Compute--whistle/snapshots/"
        "88cb00eeb8928ddbcd410b491584f938ba030b07/"  # pragma: allowlist secret
        "whistle.cact"
    )
    assert url_type.global_relative_path(file_url) == expected_suffix
    assert (
        url_type.module_relative_path(file_url)
        == "hf_models/" + expected_suffix
    )
    assert url_type.is_tree_resource(file_url, False) is False

    with pytest.raises(ValueError):
        url_type.global_relative_path(
            "hf://Cactus-Compute/whistle/whistle.cact"
        )


async def test_get_web_resource_hf_installs_module_and_global(monkeypatch):
    """An hf:// snapshot installs in-module and also to HF_HUB_CACHE."""
    from kaithem.api import web_resources
    from kaithem.api.modules import filename_for_file_resource

    module = _new_module()
    unique = str(time.time_ns())
    repo = f"kaithem-test/whistle-{unique}"
    revision = "0123456789abcdef0123456789abcdef01234567"
    url = f"hf://{repo}@{revision}"
    cache_root = f"/dev/shm/kaithem_tests/hf-cache-{unique}"
    monkeypatch.setenv("HF_HUB_CACHE", cache_root)

    calls: list[str] = []

    async def fake_fetch(
        self, url, cache_folder_name, staging_dir, unzip=False
    ):
        calls.append(url)
        cache_tree = os.path.join(staging_dir, cache_folder_name)
        snapshot_dir = os.path.join(cache_tree, "snapshots", revision)
        os.makedirs(snapshot_dir, exist_ok=True)
        with open(os.path.join(snapshot_dir, "whistle.cact"), "wb") as handle:
            handle.write(b"fake-weights")
        with open(os.path.join(snapshot_dir, "config.json"), "wb") as handle:
            handle.write(b"{}")
        return web_resources.FetchedResource(
            path=cache_tree, is_tree=True, archive_type="hf"
        )

    monkeypatch.setattr(web_resources._HuggingFaceUrlType, "fetch", fake_fetch)

    snapshot_dir = await web_resources.get_web_resource(
        url,
        module=module,
        ensure_also_at_global=True,
    )

    repo_folder = f"models--{repo.replace('/', '--')}"
    expected_snapshot = os.path.abspath(
        filename_for_file_resource(
            module, f"hf_models/{repo_folder}/snapshots/{revision}"
        )
    )
    assert snapshot_dir == expected_snapshot
    with open(os.path.join(snapshot_dir, "whistle.cact"), "rb") as handle:
        assert handle.read() == b"fake-weights"

    global_weights = os.path.join(
        cache_root, repo_folder, "snapshots", revision, "whistle.cact"
    )
    assert os.path.isfile(global_weights)
    with open(global_weights, "rb") as handle:
        assert handle.read() == b"fake-weights"

    again = await web_resources.get_web_resource(
        url, module=module, ensure_also_at_global=True
    )
    assert again == snapshot_dir
    assert calls == [url]


async def test_get_web_resource_hf_without_global_flag(monkeypatch):
    """Without the flag an hf:// snapshot stays in the module only."""
    from kaithem.api import web_resources

    module = _new_module()
    unique = str(time.time_ns())
    repo = f"kaithem-test/whistle-local-{unique}"
    revision = "0123456789abcdef0123456789abcdef01234567"
    url = f"hf://{repo}@{revision}"
    cache_root = f"/dev/shm/kaithem_tests/hf-local-cache-{unique}"
    monkeypatch.setenv("HF_HUB_CACHE", cache_root)

    async def fake_fetch(
        self, url, cache_folder_name, staging_dir, unzip=False
    ):
        cache_tree = os.path.join(staging_dir, cache_folder_name)
        snapshot_dir = os.path.join(cache_tree, "snapshots", revision)
        os.makedirs(snapshot_dir, exist_ok=True)
        with open(os.path.join(snapshot_dir, "whistle.cact"), "wb") as handle:
            handle.write(b"local-weights")
        return web_resources.FetchedResource(
            path=cache_tree, is_tree=True, archive_type="hf"
        )

    monkeypatch.setattr(web_resources._HuggingFaceUrlType, "fetch", fake_fetch)

    snapshot_dir = await web_resources.get_web_resource(url, module=module)
    repo_folder = f"models--{repo.replace('/', '--')}"
    assert os.path.isdir(snapshot_dir)
    assert not os.path.exists(os.path.join(cache_root, repo_folder))


async def test_get_web_resource_hf_file_url(monkeypatch):
    """An hf:// file URL installs the file in-module and globally."""
    from kaithem.api import web_resources
    from kaithem.api.modules import filename_for_file_resource

    module = _new_module()
    unique = str(time.time_ns())
    repo = f"kaithem-test/whistle-file-{unique}"
    revision = "0123456789abcdef0123456789abcdef01234567"
    filename = f"files/model-{unique}.bin"
    url = f"hf://{repo}@{revision}/{filename}"
    cache_root = f"/dev/shm/kaithem_tests/hf-file-cache-{unique}"
    monkeypatch.setenv("HF_HUB_CACHE", cache_root)

    async def fake_fetch(
        self, url, cache_folder_name, staging_dir, unzip=False
    ):
        staged = os.path.join(staging_dir, cache_folder_name, filename)
        os.makedirs(os.path.dirname(staged), exist_ok=True)
        with open(staged, "wb") as handle:
            handle.write(b"single-file")
        return web_resources.FetchedResource(
            path=staged, is_tree=False, archive_type="hf"
        )

    monkeypatch.setattr(web_resources._HuggingFaceUrlType, "fetch", fake_fetch)

    path = await web_resources.get_web_resource(
        url,
        module=module,
        ensure_also_at_global=True,
    )
    repo_folder = f"models--{repo.replace('/', '--')}"
    relative = f"hf_models/{repo_folder}/snapshots/{revision}/{filename}"
    assert path == os.path.abspath(filename_for_file_resource(module, relative))
    with open(path, "rb") as handle:
        assert handle.read() == b"single-file"

    global_path = os.path.join(
        cache_root, repo_folder, "snapshots", revision, filename
    )
    assert os.path.isfile(global_path)
    with open(global_path, "rb") as handle:
        assert handle.read() == b"single-file"
