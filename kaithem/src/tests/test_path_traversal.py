"""Path traversal must never escape the folder an endpoint serves from."""

from kaithem.src import quart_app


async def test_static_routes_block_traversal():
    client = quart_app.app.test_client()
    for url in [
        "/static/js/../../../../etc/passwd",
        "/static/css/%2e%2e/%2e%2e/%2e%2e/etc/passwd",
        "/static/vite/../../../../etc/passwd",
        "/static/img/../../../../etc/passwd",
        "/static/public_resource/admin/../../../../etc/passwd",
    ]:
        r = await client.get(url)
        assert r.status_code == 404, (url, r.status_code)


async def test_chandler_static_blocks_traversal():
    client = quart_app.app.test_client()
    for url in [
        "/chandler/static/../../../etc/passwd",
        "/chandler/static/1/../../../etc/passwd",
    ]:
        r = await client.get(url)
        assert r.status_code == 404, (url, r.status_code)


async def test_file_thumbnail_requires_login():
    client = quart_app.app.test_client()
    r = await client.get("/chandler/file_thumbnail?file=/etc/passwd")
    assert r.status_code != 200


async def test_web_media_server_requires_login():
    client = quart_app.app.test_client()
    r = await client.get("/chandler/WebMediaServer?file=/etc/passwd")
    assert r.status_code != 200
