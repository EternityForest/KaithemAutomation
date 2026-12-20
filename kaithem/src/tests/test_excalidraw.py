# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the CorePluginExcalidraw plugin endpoints.

The save/load round-trip is exercised over HTTP with the Quart test
client: ``quick_save`` writes the uploaded PNG to the module's
filedata, the file-resource URL then serves those exact bytes back,
and the ``/edit`` redirect points the editor at that URL only when
the file exists.  The drawing itself is a fixed byte string — the
plugin treats it as opaque — while the real canvas behaviour (draw,
save from the menu, reload) is covered by the Playwright spec.
"""

from __future__ import annotations

import io
import time
import urllib.parse

import pytest
from quart.datastructures import FileStorage

from kaithem.api.modules import filename_for_file_resource
from kaithem.src.plugins.CorePluginExcalidraw import (
    filter_excalidraw_resources,
)

from .helpers import make_client

#: Fake drawing bytes (PNG header + payload).  The plugin never parses
#: the image, so the round-trip only needs distinctive bytes.
DRAWING = b"\x89PNG\r\n\x1a\nfake-excalidraw-scene-bytes"


@pytest.fixture
def excal_module():
    from kaithem.src import modules

    name = "excal" + str(time.time()).replace(".", "_")
    modules.newModule(name)
    try:
        yield name
    finally:
        modules.rmModule(name, "test cleanup")


async def _save(client, module: str, resource: str, data: bytes = DRAWING):
    return await client.post(
        "/excalidraw-plugin/quick_save",
        query_string={"module": module, "resource": resource},
        files={
            "data": FileStorage(
                io.BytesIO(data), filename="drawing.excalidraw.png"
            )
        },
    )


async def test_quick_save_writes_file_to_disk(excal_module):
    client = await make_client()
    response = await _save(client, excal_module, "drawing.excalidraw.png")
    assert response.status_code == 200
    assert (await response.get_data()) == b"OK"

    fn = filename_for_file_resource(
        excal_module, "drawing.excalidraw.png"
    )
    with open(fn, "rb") as f:
        assert f.read() == DRAWING


async def test_quick_save_creates_parent_folders(excal_module):
    client = await make_client()
    response = await _save(
        client, excal_module, "drawings/nested/deep.excalidraw.png"
    )
    assert response.status_code == 200

    fn = filename_for_file_resource(
        excal_module, "drawings/nested/deep.excalidraw.png"
    )
    with open(fn, "rb") as f:
        assert f.read() == DRAWING


async def test_saved_drawing_loads_back_over_http(excal_module):
    """What quick_save writes, the load_file URL serves back verbatim."""
    client = await make_client()
    assert (await _save(client, excal_module, "drawing.excalidraw.png")).status_code == 200

    loaded = await client.get(
        f"/modules/module/{excal_module}/getfileresource/drawing.excalidraw.png"
    )
    assert loaded.status_code == 200
    assert (await loaded.get_data()) == DRAWING


async def test_quick_save_overwrites_existing_drawing(excal_module):
    client = await make_client()
    assert (await _save(client, excal_module, "drawing.excalidraw.png")).status_code == 200
    updated = b"\x89PNG\r\n\x1a\nsecond-version"
    assert (
        await _save(
            client, excal_module, "drawing.excalidraw.png", updated
        )
    ).status_code == 200

    fn = filename_for_file_resource(
        excal_module, "drawing.excalidraw.png"
    )
    with open(fn, "rb") as f:
        assert f.read() == updated


async def test_quick_save_requires_admin(excal_module):
    from kaithem.src import quart_app

    guest = quart_app.app.test_client(use_cookies=True)
    response = await _save(guest, excal_module, "drawing.excalidraw.png")
    assert response.status_code in (301, 302, 400, 401, 403)
    fn = filename_for_file_resource(
        excal_module, "drawing.excalidraw.png"
    )
    import os

    assert not os.path.exists(fn)


async def test_edit_redirect_loads_saved_file(excal_module):
    client = await make_client()
    assert (await _save(client, excal_module, "drawing.excalidraw.png")).status_code == 200

    response = await client.get(
        "/excalidraw-plugin/edit",
        query_string={
            "module": excal_module,
            "resource": "drawing.excalidraw.png",
        },
    )
    assert response.status_code in (301, 302, 303)
    location = response.headers["Location"]
    params = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
    assert params["module"] == [excal_module]
    assert params["resource"] == ["drawing.excalidraw.png"]
    assert params["load_file"] == [
        f"/modules/module/{excal_module}/getfileresource/drawing.excalidraw.png"
    ]


async def test_edit_redirect_without_file_starts_blank(excal_module):
    client = await make_client()
    response = await client.get(
        "/excalidraw-plugin/edit",
        query_string={
            "module": excal_module,
            "resource": "never_saved.excalidraw.png",
        },
    )
    assert response.status_code in (301, 302, 303)
    params = urllib.parse.parse_qs(
        urllib.parse.urlparse(response.headers["Location"]).query,
        keep_blank_values=True,
    )
    # No file on disk yet: the editor must not try to load anything.
    assert params["load_file"] == [""]


async def test_edit_redirect_passes_callback_and_ratio_guide(excal_module):
    client = await make_client()
    response = await client.get(
        "/excalidraw-plugin/edit",
        query_string={
            "module": excal_module,
            "resource": "drawing.excalidraw.png",
            "callback": "/some/callback",
            "ratio_guide": "16_9",
        },
    )
    assert response.status_code in (301, 302, 303)
    params = urllib.parse.parse_qs(
        urllib.parse.urlparse(response.headers["Location"]).query
    )
    assert params["callback"] == ["/some/callback"]
    assert params["ratio_guide"] == ["16_9"]


async def test_module_plugin_dialog_renders(excal_module):
    client = await make_client()
    response = await client.get(
        "/excalidraw-plugin/module_plugin",
        query_string={"module": excal_module, "dir": "drawings"},
    )
    assert response.status_code == 200
    body = (await response.get_data()).decode()
    assert ".excalidraw.png" in body
    assert excal_module in body


def test_filter_excalidraw_resources_links_drawings(excal_module):
    result = filter_excalidraw_resources(
        excal_module, "drawing.excalidraw.png"
    )
    assert result is not None
    label, url = result
    assert "Edit" in label
    params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert params["module"] == [excal_module]
    assert params["resource"] == ["drawing.excalidraw.png"]
    assert params["load_file"] == [
        f"/modules/module/{excal_module}/getfileresource/drawing.excalidraw.png"
    ]


def test_filter_excalidraw_resources_ignores_other_files(excal_module):
    assert (
        filter_excalidraw_resources(excal_module, "photo.png") is None
    )
    assert (
        filter_excalidraw_resources(excal_module, "notes.txt") is None
    )
    # The suffix must be at the very end.
    assert (
        filter_excalidraw_resources(excal_module, "drawing.excalidraw.png.bak")
        is None
    )
