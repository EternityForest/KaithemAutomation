# SPDX-License-Identifier: GPL-3.0-or-later
"""Chandler operators can run a show, but not change group settings."""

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


def test_operator_keeps_live_controls(users, group):
    operator, _ = users
    for path, body in (
        (f"/chandler/api/group-go/{group.id}", None),
        (f"/chandler/api/group-add-time/{group.id}", {"minutes": 1}),
        (f"/chandler/api/refresh-group-cue-providers/{group.id}", None),
        (f"/chandler/api/group-stop/{group.id}", None),
    ):
        assert _put(path, operator, body).status_code == 200, path
