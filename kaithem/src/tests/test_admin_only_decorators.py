"""Runtime behaviour of web.admin_only_page / web.admin_only_api."""

from unittest.mock import patch

from kaithem.api import web
from kaithem.src import pages, quart_app


@web.admin_only_api()
async def _api_handler(x):
    return {"ok": x}


@web.admin_only_page()
async def _page_handler():
    return "page"


@web.admin_only_api("view_admin_info")
def _sync_handler():
    return "sync"


def _allow(perm):
    pass


def _deny(perm):
    raise pages.KaithemUserPermissionError(perm)


async def test_admin_only_allows_permitted_calls():
    async with quart_app.app.test_request_context("/x"):
        with (
            patch.object(web._pages, "require", _allow),
            patch.object(web._pages, "getAcessingUser", return_value="alice"),
        ):
            assert await _api_handler(1) == {"ok": 1}
            assert await _page_handler() == "page"
            assert _sync_handler() == "sync"


async def test_admin_only_api_guest_gets_401():
    async with quart_app.app.test_request_context("/x"):
        with (
            patch.object(web._pages, "require", _deny),
            patch.object(
                web._pages, "getAcessingUser", return_value="__guest__"
            ),
        ):
            response, code = await _api_handler(2)
            assert code == 401
            assert await response.get_json() == {"error": "not_logged_in"}


async def test_admin_only_api_forbidden_gets_403():
    async with quart_app.app.test_request_context("/x"):
        with (
            patch.object(web._pages, "require", _deny),
            patch.object(web._pages, "getAcessingUser", return_value="alice"),
        ):
            response, code = await _api_handler(3)
            assert code == 403
            assert await response.get_json() == {"error": "forbidden"}
            response, code = _sync_handler()
            assert code == 403


async def test_admin_only_page_raises_on_deny():
    async with quart_app.app.test_request_context("/x"):
        with (
            patch.object(web._pages, "require", _deny),
            patch.object(web._pages, "getAcessingUser", return_value="alice"),
        ):
            try:
                await _page_handler()
            except pages.KaithemUserPermissionError:
                pass
            else:
                raise AssertionError("admin_only_page should raise on deny")
