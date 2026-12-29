import itertools
import json
import os
import time

import pytest

from .helpers import make_client

_screen_counter = itertools.count()


def _guest_client():
    from kaithem.src import quart_app

    return quart_app.app.test_client(use_cookies=True)


def _make_screen(title: str = "Test Screen", name: str = "screen"):
    """Create a presentation_screen resource and return (module, path)."""
    from kaithem.api import modules as modules_api
    from kaithem.src import modules, modules_state

    module = f"testpresentation{next(_screen_counter)}_" + str(
        time.time()
    ).replace(".", "_")
    modules.newModule(module)

    resource_type = modules_state.resource_types["presentation_screen"]
    data = resource_type.on_create_request(module, name, {"title": title})
    resource_type._validate(data)
    with modules_api.modules_lock:
        modules_state.raw_insert_resource(module, name, data)
    resource_type.on_load(module, name, data)

    path = modules_api.filename_for_file_resource(module, name + ".content")
    return module, path


def _delete_screen(module: str):
    """Delete a screen and its module, tolerating an already-deleted screen."""
    from kaithem.src import modules

    try:
        modules.rmResource(module, "screen")
    except KeyError:
        pass
    try:
        modules.rmModule(module)
    except KeyError:
        pass


@pytest.fixture
def screen():
    """A presentation screen that is always deleted after the test."""
    module, path = _make_screen()
    yield module, path
    _delete_screen(module)


def _api(module: str, suffix: str) -> str:
    """URL for an endpoint keyed only by module and resource."""
    return f"/presentation-screen/api{suffix}/{module}/screen"


def _file_api(module: str, verb: str, filename: str) -> str:
    """URL for an endpoint that also takes a filename."""
    return f"/presentation-screen/api/{verb}/{module}/screen/{filename}"


async def test_resource_creates_content_folder(screen):
    _, path = screen
    assert os.path.isdir(path)


async def test_save_list_get_delete_roundtrip(screen):
    module, path = screen
    client = await make_client()

    response = await client.get(_api(module, "/files"))
    assert response.status_code == 200
    assert (await response.get_json())["files"] == []

    payload = b"PK\x03\x04fake-pptx-body"
    response = await client.post(
        _file_api(module, "save", "deck.pptx"), data=payload
    )
    assert response.status_code == 200

    response = await client.get(_api(module, "/files"))
    files = (await response.get_json())["files"]
    assert [f["name"] for f in files] == ["deck.pptx"]
    assert files[0]["size"] == len(payload)

    assert os.path.isfile(os.path.join(path, "deck.pptx"))

    response = await client.get(_file_api(module, "file", "deck.pptx"))
    assert response.status_code == 200
    assert await response.get_data() == payload
    assert response.headers["Cache-Control"] == "no-store"

    response = await client.post(_file_api(module, "delete", "deck.pptx"))
    assert response.status_code == 200
    assert not os.path.exists(os.path.join(path, "deck.pptx"))

    response = await client.get(_file_api(module, "file", "deck.pptx"))
    assert response.status_code == 404


async def test_save_rejects_bad_input(screen):
    module, _ = screen
    client = await make_client()

    response = await client.post(
        _file_api(module, "save", "notes.txt"), data=b"PK"
    )
    assert response.status_code == 400

    response = await client.post(
        _file_api(module, "save", "../evil.pptx"), data=b"PK"
    )
    assert response.status_code in (400, 404)

    response = await client.post(
        _file_api(module, "save", "empty.pptx"), data=b""
    )
    assert response.status_code == 400

    response = await client.post(
        _file_api(module, "save", "notzip.pptx"), data=b"not a zip"
    )
    assert response.status_code == 400


async def test_config_defaults_open_and_admin_can_lock(screen):
    module, _ = screen
    admin = await make_client()
    guest = _guest_client()

    response = await guest.get(_api(module, "/config"))
    assert response.status_code == 200
    assert (await response.get_json())["view_permission"] == ""

    # Open viewing: guests may fetch files (once one exists).
    response = await admin.post(
        _file_api(module, "save", "guest.pptx"), data=b"PKok"
    )
    assert response.status_code == 200
    response = await guest.get(_file_api(module, "file", "guest.pptx"))
    assert response.status_code == 200
    # Viewers need the state to know what to show.
    response = await guest.get(_api(module, "/state"))
    assert response.status_code == 200
    assert (await response.get_json())["state"] == {"type": "none"}

    # The permission is stripped before being stored.
    response = await admin.post(
        _api(module, "/config"),
        json={"view_permission": "  system_admin  "},
    )
    assert response.status_code == 200
    assert (await response.get_json())["view_permission"] == "system_admin"

    response = await guest.get(_file_api(module, "file", "guest.pptx"))
    assert response.status_code in (401, 403)
    response = await guest.get(_api(module, "/files"))
    assert response.status_code in (401, 403)
    response = await guest.get(_api(module, "/state"))
    assert response.status_code in (401, 403)

    # Admin keeps access.
    response = await admin.get(_file_api(module, "file", "guest.pptx"))
    assert response.status_code == 200

    # And can unlock again.
    response = await admin.post(
        _api(module, "/config"),
        json={"view_permission": "", "title": "Renamed"},
    )
    assert response.status_code == 200
    body = await response.get_json()
    assert body["view_permission"] == ""
    assert body["title"] == "Renamed"


async def test_set_config_validates_title(screen):
    module, _ = screen
    client = await make_client()

    response = await client.post(_api(module, "/config"), json={"title": ""})
    assert response.status_code == 400

    response = await client.post(
        _api(module, "/config"), json={"title": "x" * 201}
    )
    assert response.status_code == 400


async def test_guest_cannot_save_or_delete(screen):
    module, _ = screen
    guest = _guest_client()

    response = await guest.post(_file_api(module, "save", "x.pptx"), data=b"PK")
    assert response.status_code in (401, 403)

    response = await guest.post(_file_api(module, "delete", "x.pptx"))
    assert response.status_code in (401, 403)

    response = await guest.post(_api(module, "/state"), json={"type": "none"})
    assert response.status_code in (401, 403)

    response = await guest.post(_api(module, "/state-default"))
    assert response.status_code in (401, 403)


def _squash_state_broadcasts(monkeypatch):
    """Collect state broadcasts instead of putting them on the message bus."""
    from kaithem.src.plugins import CorePluginPresentationScreen as plugin

    sent: list[dict] = []

    def fake_broadcast(self, payload):  # noqa: ANN001 - test double
        sent.append(payload)
        if not self.is_virtual:
            plugin._current_states[(self.module, self.resource)] = dict(
                payload.get("state") or {}
            )

    monkeypatch.setattr(
        plugin.ScreenRuntimeState, "_broadcast", fake_broadcast
    )
    return sent


async def test_state_endpoint_replaces_the_whole_state(monkeypatch, screen):
    module, _ = screen
    client = await make_client()
    sent = _squash_state_broadcasts(monkeypatch)

    response = await client.get(_api(module, "/state"))
    body = await response.get_json()
    assert body["state"] == {"type": "none"}
    assert body["default_state"] == {"type": "none"}

    response = await client.post(
        _file_api(module, "save", "deck.pptx"), data=b"PKok"
    )
    assert response.status_code == 200

    playing = {"type": "pptx", "file": "deck.pptx", "slide": 2}
    response = await client.post(_api(module, "/state"), json=playing)
    assert response.status_code == 200
    assert sent == [{"action": "state", "state": playing}]

    body = await (await client.get(_api(module, "/state"))).get_json()
    assert body["state"] == playing

    # Replacement is total: stopping drops the file and the slide.
    response = await client.post(_api(module, "/state"), json={"type": "none"})
    assert response.status_code == 200
    assert sent[-1] == {"action": "state", "state": {"type": "none"}}
    body = await (await client.get(_api(module, "/state"))).get_json()
    assert body["state"] == {"type": "none"}

    for body in (
        {"type": "bogus"},
        {"type": "pptx"},
        {"type": "pptx", "file": "deck.pptx", "slide": -1},
        {"type": "pptx", "file": "deck.pptx", "slide": "2"},
        {"type": "pptx", "file": "deck.pptx", "slide": True},
        {"type": "pptx", "file": "../deck.pptx"},
        ["nope"],
    ):
        response = await client.post(_api(module, "/state"), json=body)
        assert response.status_code == 400

    response = await client.post(
        _api(module, "/state"),
        json={"type": "pptx", "file": "missing.pptx", "slide": 0},
    )
    assert response.status_code == 404

    # Nothing invalid was published.
    assert len(sent) == 2


async def test_default_state_is_stored_in_the_resource(monkeypatch, screen):
    from kaithem.src import modules_state
    from kaithem.src.plugins import CorePluginPresentationScreen as plugin

    module, _ = screen
    client = await make_client()
    _squash_state_broadcasts(monkeypatch)

    await client.post(_file_api(module, "save", "deck.pptx"), data=b"PKok")

    response = await client.post(_api(module, "/state-default"))
    assert response.status_code == 200
    assert (await response.get_json())["default_state"] == {"type": "none"}

    playing = {"type": "pptx", "file": "deck.pptx", "slide": 3}
    await client.post(_api(module, "/state"), json=playing)

    response = await client.post(_api(module, "/state-default"))
    assert response.status_code == 200
    assert (await response.get_json())["default_state"] == playing
    stored = modules_state.ActiveModules[module]["screen"]
    assert stored["default_state"] == playing

    # Without a live state (e.g. after a restart) the default is used.
    plugin.get_resource_runtime(module, "screen").clear_current()
    plugin._current_states.pop((module, "screen"), None)
    body = await (await client.get(_api(module, "/state"))).get_json()
    assert body["state"] == playing
    assert body["default_state"] == playing


async def test_deleting_the_playing_file_falls_back_to_the_default(
    monkeypatch, screen
):
    module, _ = screen
    client = await make_client()
    sent = _squash_state_broadcasts(monkeypatch)

    await client.post(_file_api(module, "save", "deck.pptx"), data=b"PKok")
    playing = {"type": "pptx", "file": "deck.pptx", "slide": 1}
    await client.post(_api(module, "/state"), json=playing)
    assert len(sent) == 1

    response = await client.post(_file_api(module, "delete", "deck.pptx"))
    assert response.status_code == 200
    assert sent[-1] == {"action": "state", "state": {"type": "none"}}


def test_sanitize_pptx_filename():
    from kaithem.src.plugins.CorePluginPresentationScreen import (
        sanitize_pptx_filename,
    )

    assert sanitize_pptx_filename("deck.pptx") == "deck.pptx"
    assert sanitize_pptx_filename("DECK.PPTX") == "DECK.PPTX"

    bad_names = (
        "",
        "deck",
        "deck.ppt",
        "a/b.pptx",
        "../b.pptx",
        ".pptx",
        "x" * 256,
    )
    for bad in bad_names:
        with pytest.raises(ValueError):
            sanitize_pptx_filename(bad)


def test_delete_removes_content_folder(screen):
    from kaithem.src import modules_state

    module, path = screen
    assert os.path.isdir(path)

    resource_type = modules_state.resource_types["presentation_screen"]
    data = dict(modules_state.ActiveModules[module]["screen"])
    resource_type.on_delete(module, "screen", data)

    assert not os.path.exists(path)


async def test_websocket_broadcasts_state_to_all_viewers(screen):
    module, _ = screen
    admin = await make_client()
    response = await admin.post(
        _file_api(module, "save", "deck.pptx"), data=b"PKok"
    )
    assert response.status_code == 200

    stopped = {"action": "state", "state": {"type": "none"}, "volume": 1.0}
    url = f"/presentation-screen/ws/{module}/screen"
    async with admin.websocket(url) as first:
        # A fresh viewer starts from the server's state.
        assert json.loads(await first.receive()) == stopped

        async with admin.websocket(url) as second:
            assert json.loads(await second.receive()) == stopped

            playing = {"type": "pptx", "file": "deck.pptx", "slide": 0}
            response = await admin.post(_api(module, "/state"), json=playing)
            assert response.status_code == 200

            expected = {"action": "state", "state": playing}
            assert json.loads(await first.receive()) == expected
            assert json.loads(await second.receive()) == expected

            moved = {"type": "pptx", "file": "deck.pptx", "slide": 1}
            response = await admin.post(_api(module, "/state"), json=moved)
            assert response.status_code == 200
            expected = {"action": "state", "state": moved}
            assert json.loads(await first.receive()) == expected
            assert json.loads(await second.receive()) == expected

            response = await admin.get(_api(module, "/status"))
            assert (await response.get_json())["connected"] == 2

    response = await admin.get(_api(module, "/status"))
    assert (await response.get_json())["connected"] == 0


async def test_websocket_viewing_respects_locked_setting(screen):
    module, _ = screen
    admin = await make_client()
    guest = _guest_client()
    url = f"/presentation-screen/ws/{module}/screen"

    # Open by default: guests are accepted and receive the current state.
    connection = guest.websocket(url)
    async with connection:
        assert json.loads(await connection.receive()) == {
            "action": "state",
            "state": {"type": "none"},
            "volume": 1.0,
        }
        assert connection.accepted is True

    response = await admin.post(
        _api(module, "/config"), json={"view_permission": "system_admin"}
    )
    assert response.status_code == 200

    locked = guest.websocket(url)
    async with locked:
        pass
    assert locked.accepted is False


async def test_editor_redirect_preserves_file_parameter(screen):
    module, _ = screen
    client = await make_client()

    response = await client.get(
        f"/presentation-screen/editor/{module}/screen?file=deck.pptx",
        follow_redirects=False,
    )
    assert response.status_code in (301, 302, 303, 307, 308)
    location = response.headers["Location"]
    assert "file=deck.pptx" in location
    assert "module=" + module in location

    response = await client.get(
        f"/presentation-screen/editor/{module}/screen",
        follow_redirects=False,
    )
    assert response.status_code in (301, 302, 303, 307, 308)
    assert "file=" not in response.headers["Location"]


# ---------------------------------------------------------------------------
# Bookmarks
# ---------------------------------------------------------------------------


def _bookmarks_api(module: str) -> str:
    """URL for the whole bookmark collection of a screen."""
    return f"/presentation-screen/api/bookmarks/{module}/screen"


def _bookmark_api(module: str, name: str, verb: str) -> str:
    """URL for one bookmark action (save/goto/meta/delete)."""
    return f"{_bookmarks_api(module)}/{name}/{verb}"


async def _save_deck(client, module: str, filename: str = "deck.pptx"):
    response = await client.post(
        _file_api(module, "save", filename), data=b"PKok"
    )
    assert response.status_code == 200


async def test_bookmark_save_list_goto_delete_roundtrip(monkeypatch, screen):
    module, _ = screen
    client = await make_client()
    sent = _squash_state_broadcasts(monkeypatch)
    await _save_deck(client, module)

    playing = {"type": "pptx", "file": "deck.pptx", "slide": 2}
    await client.post(_api(module, "/state"), json=playing)
    sent.clear()

    response = await client.post(_bookmark_api(module, "opening", "save"))
    assert response.status_code == 200
    bookmark = (await response.get_json())["bookmark"]
    assert bookmark["state"] == playing
    assert bookmark["meta"] == {}

    response = await client.get(_bookmarks_api(module))
    bookmarks = (await response.get_json())["bookmarks"]
    assert set(bookmarks) == {"opening"}
    assert bookmarks["opening"]["state"] == playing
    assert bookmarks["opening"]["meta"] == {}

    # Move the live show elsewhere, then jump back through the bookmark.
    await client.post(_api(module, "/state"), json={"type": "none"})
    sent.clear()
    response = await client.post(_bookmark_api(module, "opening", "goto"))
    assert response.status_code == 200
    assert sent == [{"action": "state", "state": playing}]

    response = await client.post(_bookmark_api(module, "opening", "delete"))
    assert response.status_code == 200
    response = await client.get(_bookmarks_api(module))
    assert (await response.get_json())["bookmarks"] == {}

    response = await client.post(_bookmark_api(module, "opening", "goto"))
    assert response.status_code == 404


async def test_bookmark_overwrite_updates_state_but_keeps_meta(
    monkeypatch, screen
):
    module, _ = screen
    client = await make_client()
    _squash_state_broadcasts(monkeypatch)
    await _save_deck(client, module)

    response = await client.post(_bookmark_api(module, "opening", "save"))
    assert response.status_code == 200

    meta = {"shortcut": "7", "note": "keep me"}
    response = await client.post(
        _bookmark_api(module, "opening", "meta"), json={"meta": meta}
    )
    assert response.status_code == 200
    assert (await response.get_json())["bookmark"]["meta"] == meta

    playing = {"type": "pptx", "file": "deck.pptx", "slide": 4}
    await client.post(_api(module, "/state"), json=playing)

    response = await client.post(_bookmark_api(module, "opening", "save"))
    assert response.status_code == 200
    bookmark = (await response.get_json())["bookmark"]
    assert bookmark["state"] == playing
    # The meta must survive an overwrite of the state.
    assert bookmark["meta"] == meta

    # Tidy up: deleting the bookmark also drops its shortcut listener.
    await client.post(_bookmark_api(module, "opening", "delete"))


async def test_goto_bookmark_excludes_meta_from_state(monkeypatch, screen):
    module, _ = screen
    client = await make_client()
    sent = _squash_state_broadcasts(monkeypatch)
    await _save_deck(client, module)

    playing = {"type": "pptx", "file": "deck.pptx", "slide": 1}
    await client.post(_api(module, "/state"), json=playing)
    await client.post(_bookmark_api(module, "opening", "save"))
    await client.post(
        _bookmark_api(module, "opening", "meta"),
        json={"meta": {"shortcut": "9", "colour": "red"}},
    )

    sent.clear()
    response = await client.post(_bookmark_api(module, "opening", "goto"))
    assert response.status_code == 200
    assert (await response.get_json())["state"] == playing
    assert sent == [{"action": "state", "state": playing}]
    # Meta is book-keeping and never leaks into the played state.
    assert "meta" not in sent[0]["state"]

    # Tidy up: deleting the bookmark also drops its shortcut listener.
    await client.post(_bookmark_api(module, "opening", "delete"))


async def test_bookmark_meta_validation(monkeypatch, screen):
    module, _ = screen
    client = await make_client()
    _squash_state_broadcasts(monkeypatch)

    # Meta on a bookmark that does not exist.
    response = await client.post(
        _bookmark_api(module, "nope", "meta"), json={"meta": {}}
    )
    assert response.status_code == 404

    await client.post(_bookmark_api(module, "opening", "save"))

    response = await client.post(
        _bookmark_api(module, "opening", "meta"), json={"meta": ["x"]}
    )
    assert response.status_code == 400

    response = await client.post(
        _bookmark_api(module, "opening", "meta"),
        json={"meta": {"shortcut": "1" * 65}},
    )
    assert response.status_code == 400


async def test_bookmark_shortcut_registers_updates_and_closes(
    monkeypatch, screen
):
    from kaithem.src.chandler import global_actions
    from kaithem.src.plugins import CorePluginPresentationScreen as plugin

    module, _ = screen
    client = await make_client()
    sent = _squash_state_broadcasts(monkeypatch)
    await _save_deck(client, module)

    key = (module, "screen", "opening")

    playing = {"type": "pptx", "file": "deck.pptx", "slide": 3}
    await client.post(_api(module, "/state"), json=playing)
    await client.post(_bookmark_api(module, "opening", "save"))

    # Editing meta to add a shortcut registers a live listener.
    await client.post(
        _bookmark_api(module, "opening", "meta"),
        json={"meta": {"shortcut": "42"}},
    )
    assert key in plugin._bookmark_listeners
    assert plugin._bookmark_listeners[key].code == "42"

    # Triggering the shortcut plays the bookmark's state.
    await client.post(_api(module, "/state"), json={"type": "none"})
    sent.clear()
    global_actions.cl_trigger_shortcut_code("42")
    assert sent == [{"action": "state", "state": playing}]

    # The callback re-reads the bookmark, so an overwrite takes effect
    # without touching the listener.
    moved = {"type": "pptx", "file": "deck.pptx", "slide": 5}
    await client.post(_api(module, "/state"), json=moved)
    await client.post(_bookmark_api(module, "opening", "save"))

    old_listener = plugin._bookmark_listeners[key]
    # Changing the shortcut closes the old listener and opens a new one.
    await client.post(
        _bookmark_api(module, "opening", "meta"),
        json={"meta": {"shortcut": "43"}},
    )
    assert old_listener.closed is True
    assert plugin._bookmark_listeners[key].code == "43"

    sent.clear()
    global_actions.cl_trigger_shortcut_code("42")
    assert sent == []
    global_actions.cl_trigger_shortcut_code("43")
    assert sent == [{"action": "state", "state": moved}]

    # Clearing the shortcut removes the listener entirely.
    await client.post(
        _bookmark_api(module, "opening", "meta"), json={"meta": {}}
    )
    assert key not in plugin._bookmark_listeners

    sent.clear()
    global_actions.cl_trigger_shortcut_code("43")
    assert sent == []


async def test_delete_bookmark_closes_its_listener(monkeypatch, screen):
    from kaithem.src.plugins import CorePluginPresentationScreen as plugin

    module, _ = screen
    client = await make_client()
    _squash_state_broadcasts(monkeypatch)

    await client.post(_bookmark_api(module, "opening", "save"))
    await client.post(
        _bookmark_api(module, "opening", "meta"),
        json={"meta": {"shortcut": "11"}},
    )
    key = (module, "screen", "opening")
    listener = plugin._bookmark_listeners[key]

    response = await client.post(_bookmark_api(module, "opening", "delete"))
    assert response.status_code == 200
    assert key not in plugin._bookmark_listeners
    assert listener.closed is True


async def test_missing_file_bookmark_still_lists(monkeypatch, screen):
    """A bookmark whose file was deleted must not break the list view."""
    module, _ = screen
    client = await make_client()
    _squash_state_broadcasts(monkeypatch)
    await _save_deck(client, module)

    await client.post(
        _api(module, "/state"),
        json={"type": "pptx", "file": "deck.pptx", "slide": 0},
    )
    await client.post(_bookmark_api(module, "opening", "save"))
    await client.post(_file_api(module, "delete", "deck.pptx"))

    # The list still renders the bookmark (it must not raise on the stale
    # file), but jumping to it now fails loudly.
    response = await client.get(_bookmarks_api(module))
    assert response.status_code == 200
    state = (await response.get_json())["bookmarks"]["opening"]["state"]
    assert state == {"type": "pptx", "file": "deck.pptx", "slide": 0}

    response = await client.post(_bookmark_api(module, "opening", "goto"))
    assert response.status_code == 404


def test_sanitize_bookmark_name():
    from kaithem.src.plugins.CorePluginPresentationScreen import (
        sanitize_bookmark_name,
    )

    assert sanitize_bookmark_name("  opening  ") == "opening"
    assert sanitize_bookmark_name("Scene 1") == "Scene 1"

    for bad in ("", "   ", "a/b", "a\\b", "x" * 65, "tab\there"):
        with pytest.raises(ValueError):
            sanitize_bookmark_name(bad)


# ---------------------------------------------------------------------------
# URL states, __default__, screen_id, virtual screens, playMedia
# ---------------------------------------------------------------------------


async def test_url_state_roundtrip_and_validation(monkeypatch, screen):
    module, _ = screen
    client = await make_client()
    sent = _squash_state_broadcasts(monkeypatch)

    url_state = {
        "type": "url",
        "url": "https://example.com/clip.mp4",
        "crossfade": 2.5,
        "volume": 0.7,
    }
    response = await client.post(_api(module, "/state"), json=url_state)
    assert response.status_code == 200
    assert sent == [{"action": "state", "state": url_state}]

    body = await (await client.get(_api(module, "/state"))).get_json()
    assert body["state"] == url_state

    for bad in (
        {"type": "url"},
        {"type": "url", "url": ""},
        {"type": "url", "url": "https://x", "crossfade": "soon"},
        {"type": "url", "url": "https://x", "volume": True},
    ):
        response = await client.post(_api(module, "/state"), json=bad)
        assert response.status_code == 400

    # Nothing invalid was published.
    assert len(sent) == 1


async def test_default_file_sentinel_restores_default(monkeypatch, screen):
    module, _ = screen
    client = await make_client()
    sent = _squash_state_broadcasts(monkeypatch)
    await _save_deck(client, module)

    # Default = a specific slide; live state starts there, then moves.
    playing = {"type": "pptx", "file": "deck.pptx", "slide": 3}
    await client.post(_api(module, "/state"), json=playing)
    await client.post(_api(module, "/state-default"))
    await client.post(
        _api(module, "/state"),
        json={"type": "url", "url": "https://example.com/other"},
    )
    sent.clear()

    response = await client.post(
        _api(module, "/state"),
        json={"type": "url", "url": "__default__"},
    )
    assert response.status_code == 200
    assert sent == [{"action": "state", "state": playing}]

    # The play-media API resolves __default__ the same way.
    from kaithem.src.plugins import CorePluginPresentationScreen as plugin

    await client.post(
        _api(module, "/state"), json={"type": "none"}
    )
    state = plugin.get_resource_runtime(module, "screen").play_media(
        "__default__"
    )
    assert state == playing


async def test_screen_id_config_unique_and_lookup(monkeypatch, screen):
    module, _ = screen
    client = await make_client()
    _squash_state_broadcasts(monkeypatch)

    response = await client.post(
        _api(module, "/config"), json={"screen_id": "main_hall"}
    )
    assert response.status_code == 200
    assert (await response.get_json())["screen_id"] == "main_hall"

    from kaithem.src.plugins import CorePluginPresentationScreen as plugin

    runtime = plugin.find_screen_by_id("main_hall")
    assert runtime is not None
    assert runtime.module == module

    # playMedia by ID: a URL becomes a url state on that screen.
    state = plugin.play_media(
        "main_hall", "https://example.com/a.mp4", crossfade=1.0
    )
    assert state["type"] == "url"
    assert state["url"] == "https://example.com/a.mp4"
    assert state["crossfade"] == 1.0

    with pytest.raises(KeyError):
        plugin.play_media("no_such_screen", "https://example.com/a.mp4")

    # Re-setting the same ID on the same screen is fine; junk is not.
    response = await client.post(
        _api(module, "/config"), json={"screen_id": "main_hall"}
    )
    assert response.status_code == 200
    response = await client.post(
        _api(module, "/config"), json={"screen_id": "has space"}
    )
    assert response.status_code == 400

    # The screens listing includes this screen with its ID.
    response = await client.get("/presentation-screen/api/screens")
    assert response.status_code == 200
    screens = (await response.get_json())["screens"]
    mine = [s for s in screens if s["screen_id"] == "main_hall"]
    assert len(mine) == 1
    assert mine[0]["kind"] == "resource"


def test_virtual_screen_runtime(monkeypatch):
    from kaithem.src.plugins import CorePluginPresentationScreen as plugin

    sent = _squash_state_broadcasts(monkeypatch)
    runtime = plugin.get_group_virtual_screen("group-123", "My Group")
    assert runtime.is_virtual
    assert runtime.screen_id == ""
    assert plugin.get_group_virtual_screen("group-123") is runtime

    state = runtime.play_media(
        "https://example.com/bg.mp4", crossfade=2.0, volume=0.5
    )
    assert state["type"] == "url"
    assert runtime.volume == 0.5
    assert sent[-1]["action"] == "state"

    # Looping forever is a loops count of 0 at the screen layer;
    # there is no separate screen-level loop_forever option.
    state = runtime.play_media("https://example.com/bg.mp4", loops=0)
    assert state["loops"] == 0
    assert "loop_forever" not in state

    runtime.set_volume(0.25)
    assert runtime.volume == 0.25
    assert sent[-1] == {
        "action": "volume",
        "volume": 0.25,
        "crossfade": 0.0,
    }

    runtime.stop_media()
    assert runtime.effective_state() == {"type": "none"}
    assert sent[-1]["action"] == "stop"

    # Virtual screens appear for pickers, addressed by group.
    listed = [
        s.to_dict()
        for s in plugin.list_screens()
        if s.group_id == "group-123"
    ]
    assert len(listed) == 1
    assert listed[0]["kind"] == "virtual"


async def test_play_by_id_endpoint(monkeypatch, screen):
    module, _ = screen
    client = await make_client()
    _squash_state_broadcasts(monkeypatch)
    await client.post(_api(module, "/config"), json={"screen_id": "by_id"})

    response = await client.post(
        "/presentation-screen/api/play/by_id",
        json={"file": "https://example.com/z.mp4", "crossfade": 3},
    )
    assert response.status_code == 200
    body = await response.get_json()
    assert body["state"]["type"] == "url"
    assert body["state"]["crossfade"] == 3.0

    response = await client.post(
        "/presentation-screen/api/play/missing_screen",
        json={"file": "https://example.com/z.mp4"},
    )
    assert response.status_code == 404
