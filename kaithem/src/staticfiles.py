import os

import quart
from structlog import get_logger

from kaithem.api import modules
from kaithem.api.decorator_tags import unauthenticated
from kaithem.src import fsutil, quart_app

logger = get_logger(__name__)

sdn = os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "src"
)
ddn = os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "data"
)


def _send(root, *parts):
    try:
        return quart.send_file(fsutil.safe_join(root, *parts))
    except ValueError:
        quart.abort(404)


@unauthenticated
@quart_app.app.route("/static/vite/<path:path>")
async def static_vite(path):
    return await _send(os.path.join(ddn, "static", "vite"), path)


@unauthenticated
@quart_app.app.route("/static/js/<path:path>")
async def static_js(path):
    return await _send(os.path.join(sdn, "js"), path)


@unauthenticated
@quart_app.app.route("/static/css/<path:path>")
async def static_css(path):
    return await _send(os.path.join(sdn, "css"), path)


@unauthenticated
@quart_app.app.route("/static/vue/<path:path>")
async def static_vue(path):
    return await _send(os.path.join(sdn, "vue"), path)


@unauthenticated
@quart_app.app.route("/static/docs/<path:path>")
async def static_docs(path):
    return await _send(os.path.join(sdn, "docs"), path)


## Catchall isn't working
@unauthenticated
@quart_app.app.route("/static/mdicons/<path:path>")
async def static_icons(path):
    return await _send(os.path.join(ddn, "static", "mdicons"), path)


@unauthenticated
@quart_app.app.route("/static/fonts/<path:path>")
async def static_fonts(path):
    return await _send(os.path.join(ddn, "static", "fonts"), path)


@unauthenticated
@quart_app.app.route("/static/sounds/<path:path>")
async def static_fbsounds(path):
    return await _send(os.path.join(ddn, "static", "sounds"), path)


@unauthenticated
@quart_app.app.route("/static/img/<path:path>")
async def static_img(path):
    return await _send(os.path.join(ddn, "static", "img"), path)


@unauthenticated
@quart_app.app.route("/static/public_resource/<path:path>")
async def static_pub_resource(path):
    path = path.split("/")
    try:
        p = modules.filename_for_file_resource(path[0], "public_resources")
    except (KeyError, RuntimeError):
        quart.abort(404)
    return await _send(p, *path[1:])
