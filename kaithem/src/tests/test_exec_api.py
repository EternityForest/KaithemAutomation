# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the stable in-process Python execution API."""

from kaithem.src.tests.helpers import make_client


def _guest_client():
    from kaithem.src import quart_app

    return quart_app.app.test_client(use_cookies=True)


async def test_exec_python_returns_result():
    client = await make_client()

    response = await client.post(
        "/api/exec/python",
        json={"code": "result = {'answer': 42}"},
    )

    assert response.status_code == 200
    assert (await response.get_json()) == {"result": {"answer": 42}}


async def test_exec_python_missing_result_is_null():
    client = await make_client()

    response = await client.post(
        "/api/exec/python",
        json={"code": "x = 1"},
    )

    assert response.status_code == 200
    assert (await response.get_json()) == {"result": None}


async def test_exec_python_runs_in_process():
    client = await make_client()

    response = await client.post(
        "/api/exec/python",
        json={
            "code": (
                "from kaithem.src import modules_state\n"
                "result = modules_state is not None"
            )
        },
    )

    assert response.status_code == 200
    assert (await response.get_json())["result"] is True


async def test_exec_python_returns_traceback_on_error():
    client = await make_client()

    response = await client.post(
        "/api/exec/python",
        json={"code": "raise ValueError('boom')"},
    )

    assert response.status_code == 500
    body = await response.get_json()
    assert "traceback" in body
    assert "ValueError: boom" in body["traceback"]


async def test_exec_python_non_serializable_result_uses_repr():
    client = await make_client()

    response = await client.post(
        "/api/exec/python",
        json={"code": "result = object()"},
    )

    assert response.status_code == 200
    assert (await response.get_json())["result"].startswith("<object object")


async def test_exec_python_rejects_missing_code():
    client = await make_client()

    for body in ({}, {"code": ""}, {"code": "   "}, {"code": 1}):
        response = await client.post("/api/exec/python", json=body)
        assert response.status_code == 400
        assert (await response.get_json())["error"] == "invalid_request"


async def test_exec_python_requires_system_admin():
    guest = _guest_client()

    response = await guest.post(
        "/api/exec/python",
        json={"code": "result = 1"},
    )

    assert response.status_code == 403


async def test_exec_python_accepts_api_key_auth():
    from kaithem.api import api_keys

    key = api_keys.add_ephemeral_api_key("admin")
    try:
        guest = _guest_client()
        response = await guest.post(
            "/api/exec/python",
            json={"code": "result = 7"},
            headers={"x-kaithem-api-key": key.key},
        )
    finally:
        key.remove()

    assert response.status_code == 200
    assert (await response.get_json()) == {"result": 7}
