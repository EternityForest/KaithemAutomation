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
