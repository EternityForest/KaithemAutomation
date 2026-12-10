# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the stable identity API."""

from kaithem.api import api_keys
from kaithem.src.tests.helpers import make_client


def _guest_client():
    from kaithem.src import quart_app

    return quart_app.app.test_client(use_cookies=True)


async def test_users_me_reports_logged_in_user():
    client = await make_client()

    response = await client.get("/api/users/me")

    assert response.status_code == 200
    assert (await response.get_json()) == {"username": "admin"}


async def test_users_me_reports_guest_without_credentials():
    client = _guest_client()

    response = await client.get("/api/users/me")

    assert response.status_code == 200
    assert (await response.get_json()) == {"username": "__guest__"}


async def test_users_me_accepts_api_key_auth():
    key = api_keys.add_ephemeral_api_key("admin")
    try:
        client = _guest_client()
        response = await client.get(
            "/api/users/me",
            headers={"x-kaithem-api-key": key.key},
        )
    finally:
        key.remove()

    assert response.status_code == 200
    assert (await response.get_json()) == {"username": "admin"}
