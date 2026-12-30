# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import logging
import os

import quart
import quart.utils
import structlog

from kaithem.api import lifespan
from kaithem.api.util import get_builtin_datadir
from kaithem.api.web import render_html_file
from kaithem.src import (
    apps_page,
    dialogs,
    fsutil,
    modules_state,
    pages,
    quart_app,
    widgets,
)
from kaithem.src.plugins.CorePluginJackMixer.engine_supervisor import (
    RustMixingBoard,
)

global_api = widgets.APIWidget()
global_api.require("system_admin")

log = structlog.get_logger("system.mixer")

staticdir = get_builtin_datadir()

# Public name kept for annotations/other modules.
MixingBoard = RustMixingBoard


def STOP():
    for board in list(boards.values()):
        try:
            board.stop()
        except Exception:
            logging.exception("Exception stopping mixer board")


lifespan.at_shutdown(STOP)


td = os.path.join(os.path.dirname(__file__), "html", "mixer.html")


@quart_app.app.route("/settings/mixer/<boardname>/<channel>/image")
async def get_label_image(boardname: str, channel: int):
    pages.require("system_admin")

    @quart.ctx.copy_current_request_context
    def f():
        c = boards[boardname].channels[channel].get("label_image", "")
        m = boards[boardname].module
        mf = os.path.join(  # pragma: allow-unsafe-traversal -- constant media dir under module dir
            modules_state.getModuleDir(m), "__filedata__", "media"
        )

        try:
            fn = fsutil.safe_join(mf, c)
        except ValueError:
            quart.abort(404)
        if os.path.isfile(fn):
            return fn
        quart.abort(404)

    fn = await f()
    return await quart.send_file(fn)


@quart_app.app.route(
    "/settings/mixer/<boardname>/<channel>/set_channel_img", methods=["POST"]
)
async def set_mixer_channel_label(boardname: str, channel: int):
    pages.require("system_admin")
    kw = dict(await quart.request.form)
    kw.update(quart.request.args)

    fn = kw["resource"][len("media/") :]

    boards[boardname].channels[channel]["label_image"] = fn

    boards[boardname].send_channels()

    return "OK"


htmlfile = os.path.join(
    staticdir,
    "static/vite/kaithem/src/plugins/CorePluginJackMixer/next/index.html",
)


@quart_app.app.route("/settings/mixer/<boardname>")
def handle_mixer_plugin(boardname: str):
    pages.require("system_admin")
    return render_html_file(
        htmlfile,
        title=f"Mixing Board: {boardname}",
    )


@quart_app.app.route("/settings/mixer/<boardname>/config")
def mixer_config(boardname: str):
    """Provide mixer configuration as JSON for client-side initialization"""
    pages.require("system_admin")

    try:
        board = boards[boardname]
        return quart.jsonify(
            {
                "boardApiUuid": board.api.uuid,
                "globalApiUuid": global_api.uuid,
                "boardResource": board.resource,
                "boardModule": board.module,
            }
        )
    except KeyError:
        return quart.jsonify({"error": "Board not found"}), 404


# ---------------------------------------------------------------------------
# Rust engine proxy API for the Lit UI (Phase 7).
# The browser only talks to Kaithem; these routes forward to the
# per-board engine over UDS. All require system_admin.


def _rust_board(boardname: str):
    board = boards.get(boardname)
    if board is None:
        return quart.jsonify({"error": "Board not found"}), 404
    return board


async def _proxy(board, method, path, body=None):
    def call():
        return board.client.request(method, path, body)

    try:
        code, payload = await quart.utils.run_sync(call)()
    except (ConnectionError, FileNotFoundError, OSError, TimeoutError) as e:
        # Engine down/restarting: JSON 503, not a traceback page. The
        # supervisor respawns it; the UI retries via refresh pushes.
        return quart.jsonify({"error": f"engine unavailable: {e}"}), 503
    return quart.jsonify(payload), code


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/preset", methods=["GET", "POST"]
)
async def mixer_api_preset(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    if quart.request.method == "POST":
        body = await quart.request.get_json(force=True)
        resp, code = await _proxy(board, "POST", "/preset", body)
        if code == 200:
            board._refresh_from_engine()
        return resp, code
    return await _proxy(board, "GET", "/preset")


@quart_app.app.route("/settings/mixer/<boardname>/api/params", methods=["POST"])
async def mixer_api_params(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    body = await quart.request.get_json(force=True)
    resp, code = await _proxy(board, "POST", "/params", body)
    if code == 200:
        board._refresh_from_engine()
    return resp, code


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/channels", methods=["POST"]
)
async def mixer_api_add_channel(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    body = await quart.request.get_json(force=True)
    name = body.get("name", "")
    channels_n = int(body.get("channels", 2))

    def mutate(p):
        board._add_channel(p, name, channels_n)

    board._structural_change(mutate)
    return quart.jsonify({"ok": True}), 200


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/channels/<name>", methods=["DELETE"]
)
async def mixer_api_delete_channel(boardname: str, name: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board

    def mutate(p):
        p.get("channels", {}).pop(name, None)

    board._structural_change(mutate)
    return quart.jsonify({"ok": True}), 200


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/channels/<name>/effects", methods=["POST"]
)
async def mixer_api_add_effect(boardname: str, name: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    body = await quart.request.get_json(force=True)
    resp, code = await _proxy(board, "POST", f"/channels/{name}/effects", body)
    if code == 200:
        board._refresh_from_engine()
    return resp, code


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/channels/<name>/effects/<fxid>",
    methods=["DELETE"],
)
async def mixer_api_delete_effect(boardname: str, name: str, fxid: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    resp, code = await _proxy(
        board, "DELETE", f"/channels/{name}/effects/{fxid}"
    )
    if code == 200:
        board._refresh_from_engine()
    return resp, code


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/channels/<name>/effects/<fxid>/move",
    methods=["POST"],
)
async def mixer_api_move_effect(boardname: str, name: str, fxid: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    body = await quart.request.get_json(force=True)
    resp, code = await _proxy(
        board, "POST", f"/channels/{name}/effects/{fxid}/move", body
    )
    if code == 200:
        board._refresh_from_engine()
    return resp, code


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/channels/<name>/effects/<fxid>/action",
    methods=["POST"],
)
async def mixer_api_effect_action(boardname: str, name: str, fxid: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    body = await quart.request.get_json(force=True)
    return await _proxy(
        board, "POST", f"/channels/{name}/effects/{fxid}/action", body
    )


@quart_app.app.route("/settings/mixer/<boardname>/api/effects", methods=["GET"])
async def mixer_api_effects(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    return await _proxy(board, "GET", "/effects")


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/effects/manifest", methods=["GET"]
)
async def mixer_api_manifest(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    import urllib.parse

    uri = quart.request.args.get("uri", "")
    return await _proxy(
        board,
        "GET",
        f"/effects/manifest?uri={urllib.parse.quote(uri, safe='')}",
    )


@quart_app.app.route("/settings/mixer/<boardname>/api/ports", methods=["GET"])
async def mixer_api_ports(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    return await _proxy(board, "GET", "/ports")


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/monitor", methods=["POST"]
)
async def mixer_api_monitor(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    body = await quart.request.get_json(force=True)
    return await _proxy(board, "POST", "/monitor", body)


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/effects/rescan", methods=["POST"]
)
async def mixer_api_rescan(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    return await _proxy(board, "POST", "/effects/rescan", {})


@quart_app.app.route("/settings/mixer/<boardname>/api/scan-status", methods=["GET"])
async def mixer_api_scan_status(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    return await _proxy(board, "GET", "/effects/scan-status")


async def _board_call(fn):
    """Run a blocking supervisor call, mapping errors to JSON codes."""
    try:
        result = await quart.utils.run_sync(fn)()
    except RuntimeError as e:
        return quart.jsonify({"error": str(e)}), 400
    except Exception as e:
        return quart.jsonify({"error": f"recorder operation failed: {e}"}), 500
    return quart.jsonify(result), 200


@quart_app.app.route("/settings/mixer/<boardname>/api/modules", methods=["GET"])
async def mixer_api_modules(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    return quart.jsonify(
        {"modules": board.recorder_modules(), "boardModule": board.module}
    ), 200


@quart_app.app.route("/settings/mixer/<boardname>/api/recorders", methods=["POST"])
async def mixer_api_add_recorder(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    body = await quart.request.get_json(force=True)
    name = str(body.get("name", ""))
    channels_n = int(body.get("channels", 2))
    individual = bool(body.get("individual_ports", False))
    return await _board_call(
        lambda: board.add_recorder(name, channels_n, individual)
    )


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/recorders/<name>", methods=["DELETE"]
)
async def mixer_api_delete_recorder(boardname: str, name: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    return await _board_call(lambda: board.delete_recorder(name))


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/recorders/<name>/start", methods=["POST"]
)
async def mixer_api_recorder_start(boardname: str, name: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    return await _board_call(lambda: board.recorder_start(name))


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/recorders/<name>/stop", methods=["POST"]
)
async def mixer_api_recorder_stop(boardname: str, name: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    return await _board_call(lambda: board.recorder_stop(name))


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/recorders/<name>/status", methods=["GET"]
)
async def mixer_api_recorder_status(boardname: str, name: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    return await _board_call(lambda: board.recorder_status(name))


@quart_app.app.route(
    "/settings/mixer/<boardname>/api/channels/<name>/ding", methods=["POST"]
)
async def mixer_api_ding(boardname: str, name: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board

    def call():
        return board.ding(name)

    try:
        result = await quart.utils.run_sync(call)()
    except RuntimeError as e:
        return quart.jsonify({"error": str(e)}), 400
    except Exception as e:
        return quart.jsonify({"error": f"ding failed: {e}"}), 500
    return quart.jsonify(result), 200


@quart_app.app.route("/settings/mixer/<boardname>/api/midi/inject", methods=["POST"])
async def mixer_api_midi_inject(boardname: str):
    pages.require("system_admin")
    board = _rust_board(boardname)
    if not isinstance(board, RustMixingBoard):
        return board
    body = await quart.request.get_json(force=True)
    return await _proxy(board, "POST", "/midi/inject", body)


boards: dict[str, RustMixingBoard] = {}


class MixingBoardType(modules_state.ResourceType):
    def blurb(self, module, resource, data):
        return f"""
        <div class="tool-bar">
            <a href="/settings/mixer/{module}:{resource}">
            Mixing Board</a>
        </div>
        """

    def on_load(self, module, resource, data):
        x = boards.pop(f"{module}:{resource}", None)
        boards[f"{module}:{resource}"] = RustMixingBoard(module, resource, data)
        if x:
            x.stop()

    def on_move(self, module, resource, to_module, to_resource, data):
        x = boards.pop(f"{module}:{resource}", None)
        if x:
            boards[f"{to_module}:{to_resource}"] = x

    def on_update(self, module, resource, data):
        self.on_load(module, resource, data)

    def on_unload(self, module, name, value):
        boards[f"{module}:{name}"].stop()
        del boards[f"{module}:{name}"]

    def on_create_request(self, module, name, kwargs):
        d = {"resource": {"type": self.type}}
        return d

    def on_update_request(self, module, resource, data, kwargs):
        d = data
        kwargs.pop("name", None)
        kwargs.pop("Save", None)
        return d

    def create_page(self, module, path):
        d = dialogs.SimpleDialog("New Mixer")
        d.text_input("name", title="Resource Name")

        d.submit_button("Save")
        return d.render(self.get_create_target(module, path))

    def edit_page(self, module, name, value):
        d = dialogs.SimpleDialog("Editing Mixer")
        d.text("Edit the board in the mixer UI")

        return d.render(self.get_update_target(module, name))


drt = MixingBoardType(
    "mixing_board",
    mdi_icon="tune-vertical-variant",
    title="Mixing Board",
    priority=10,
)
modules_state.resource_types["mixing_board"] = drt
