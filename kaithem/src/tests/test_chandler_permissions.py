# SPDX-License-Identifier: GPL-3.0-or-later
"""Chandler operators can run a show, but not edit it."""

import json
import uuid

import niquests
import pytest

from kaithem.src import auth

SERVER_BASE = "http://127.0.0.1:8002"


def _token(username: str, group: str) -> str:
    auth.add_user(username, "test-chandler-password")
    auth.add_user_to_group(username, group)
    auth.assignNewToken(username, logout_old=False)
    return auth.Users[username].token


def _put(path: str, token: str, body=None) -> niquests.Response:
    with niquests.Session() as session:
        return session.put(
            SERVER_BASE + path,
            headers={"Cookie": f"kaithem_auth={token}"},
            data=json.dumps(body or {}),
            allow_redirects=False,
            timeout=15,
        )


@pytest.fixture
def users():
    suffix = uuid.uuid4().hex[:8]
    operator, admin = f"operator{suffix}", f"admin{suffix}"
    role = f"ChandlerOperators{suffix}"
    auth.addGroup(role)
    auth.addGroupPermission(role, "chandler_operator")
    try:
        yield _token(operator, role), _token(admin, "Administrators")
    finally:
        auth.removeUser(operator)
        auth.removeUser(admin)
        auth.removeGroup(role)


@pytest.fixture
def group():
    from kaithem.src.chandler import WebChandlerConsole, core
    from kaithem.src.chandler.groups import Group

    name = "test_perm_" + uuid.uuid4().hex[:8]
    board = WebChandlerConsole.WebConsole(name)
    core.boards[name] = board
    g = Group(board, name=name)
    try:
        yield g
    finally:
        g.close()
        core.boards.pop(name, None)


def test_operator_cannot_change_group_settings(users, group):
    operator, admin = users
    url = f"/chandler/api/set-group-properties/{group.id}"
    before = list(group.cue_providers)

    for body in ({"cueProviders": ["file:///etc"]}, {"priority": 77}):
        response = _put(url, operator, body)
        # Denied requests are redirected to the login page
        assert response.status_code == 302
        assert "/login" in response.headers["location"]
    assert list(group.cue_providers) == before
    assert group.priority != 77

    assert _put(url, admin, {"priority": 77}).status_code == 200
    assert group.priority == 77


def test_operator_cannot_edit_cues_fixtures_or_universes(users, group):
    operator, admin = users
    cue = group.cues["default"]
    board = group.board.name
    fixture = {"channels": [{"name": "red", "type": "red"}]}

    props = f"/chandler/api/set-cue-properties/{cue.id}"
    fixture_url = f"/chandler/api/set-fixture-class/{board}/permtest"
    for path, body in (
        (props, {"notes": "changed"}),
        (f"/chandler/api/set-cue-value/{cue.id}/default/dmx/1?value=5", None),
        (
            f"/chandler/api/set-cue-keypoint-position/{cue.id}"
            "/default/dmx?position=0",
            None,
        ),
        (
            f"/chandler/api/set-cue-keypoint-meta/{cue.id}/default/dmx/1?value=5",
            None,
        ),
        (
            f"/chandler/api/set-cue-effect-meta/{cue.id}/default?value=null",
            None,
        ),
        (f"/chandler/api/rename-cue/{group.id}/default/other", None),
        (fixture_url, fixture),
        (f"/chandler/api/set-fixture-class-opz/{board}", fixture),
        (f"/chandler/api/rm-fixture-class/{board}/permtest", None),
        (f"/chandler/api/import-file/{board}", None),
        (f"/chandler/api/delete-universe/{board}/dmx", None),
    ):
        response = _put(path, operator, body)
        assert response.status_code == 302, path
        assert "/login" in response.headers["location"], path
    assert cue.notes != "changed"
    assert "permtest" not in group.board.fixture_classes

    assert _put(props, admin, {"notes": "changed"}).status_code == 200
    assert cue.notes == "changed"
    assert _put(fixture_url, admin, fixture).status_code == 200
    assert "permtest" in group.board.fixture_classes


def test_operator_keeps_live_controls(users, group):
    operator, _ = users
    cue = group.cues["default"]
    for path, body in (
        (f"/chandler/api/go-to-cue-by-cue-id/{cue.id}", None),
        (f"/chandler/api/go-to-cue-by-name/{group.id}/default", None),
        (f"/chandler/api/group-go/{group.id}", None),
        (f"/chandler/api/group-add-time/{group.id}", {"minutes": 1}),
        (f"/chandler/api/refresh-group-cue-providers/{group.id}", None),
        (f"/chandler/api/group-stop/{group.id}", None),
    ):
        assert _put(path, operator, body).status_code == 200, path

    # These go over the websocket, which checks the user by name
    username = next(u for u in auth.Users if auth.Users[u].token == operator)
    group.board._onmsg(username, ["setalpha", group.id, 0.5], "test")
    assert group.alpha == 0.5
    group.board._onmsg(username, ["shortcut", "no_such_shortcut"], "test")
    with pytest.raises(PermissionError):
        group.board._onmsg(username, ["rmcue", cue.id], "test")
