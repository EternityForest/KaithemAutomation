# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import quart
import structlog
from quart import Blueprint

from kaithem.api import web
from kaithem.api.web import quart_app

from . import dap_bridge
from .constants import PAGE_URL
from .env_config import ENV_FORMATS, list_options
from .provisioning import TEMPLATES
from .resource_types import (
    ContainerAppInstanceResource,
    ContainerAppResource,
    app_resource_type,
    create_container_app,
    instance_resource_type,
)

"""REST and websocket API for the container app resources.

Two management surfaces share this module:

``app``
    The development view of a ``container_app``.  It can run the project
    in throwaway dev mode, run and stop named scripts.  Building is never
    automatic; a build is just an ordinary script the developer triggers
    by hand.

``create``
    The interactive creation flow: pick a builtin template, a cached
    custom git template, or clone a repository, then lay the project down
    and register the resource (plus a default instance when the template
    ships an ``instance-template`` folder).

``instance``
    The admin view of a ``container_app_instance``.  It can start and
    stop the running app, run and stop scripts, and show their output.

Every endpoint is admin only: these pages manage the app, they are not
the app itself.  The app is reached through its path proxy under
``/apps/<name>``.
"""

logger = structlog.get_logger(__name__)

api_bp = Blueprint(
    "container_apps_api",
    __name__,
    url_prefix="/containerapps/api",
)

# -- Lookup helpers -----------------------------------------------------


def _get_app(module: str, resource: str) -> ContainerAppResource | None:
    return app_resource_type.runtime_objects.get((module, resource))


def _get_instance(
    module: str, resource: str
) -> ContainerAppInstanceResource | None:
    return instance_resource_type.runtime_objects.get((module, resource))


def _error(message: str, status: int = 400):
    return quart.jsonify({"error": message}), status


# -- Snapshots ----------------------------------------------------------


def _app_snapshot(app: ContainerAppResource) -> dict[str, Any]:
    runtime = app.sandbox_runtime
    return {
        "type": "app",
        "module": app.module,
        "resource": app.resource,
        "title": app.title,
        "status": app.status,
        "error": app.error,
        "dev": app.is_dev,
        "built": app.is_built(),
        "kind": app.app_kind,
        "commands": app.get_commands(),
        "fixtures": app.get_fixtures(),
        "mains": app.get_mains(),
        "pages": app.get_pages(),
        "dev_url": app.dev_prefix,
        "run_images": runtime.run_images if runtime else [],
        "environment": app.get_environment(),
        "env_config": app.get_env_config(),
        "web": runtime.web_enabled if runtime else False,
    }


def _instance_snapshot(
    instance: ContainerAppInstanceResource,
) -> dict[str, Any]:
    runtime = instance.runtime
    app_ref = ""
    if instance.app_module is not None:
        app_ref = f"{instance.app_module}:{instance.app_resource}"
    return {
        "type": "instance",
        "module": instance.module,
        "resource": instance.resource,
        "title": instance.data.get("title") or instance.name,
        "name": instance.name,
        "status": instance.status,
        "error": instance.error,
        "running": instance.is_running(),
        "built": instance.is_built(),
        "kind": instance.app_kind,
        "app": app_ref,
        "url": instance.base_path,
        "commands": instance.get_commands(),
        "fixtures": instance.get_fixtures(),
        "mains": instance.get_mains(),
        "pages": instance.get_pages(),
        "run_images": runtime.run_images if runtime else [],
        "environment": instance.get_environment(),
        "env_config": instance.get_env_config(),
        "web": runtime.web_enabled if runtime else False,
    }


# -- Actions ------------------------------------------------------------


def _script_name(body: dict[str, Any]) -> str:
    name = body.get("name") or body.get("node") or body.get("fixture")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("'name' must be a script, action or fixture name")
    return name.strip()


def _force(body: dict[str, Any]) -> bool:
    return bool(body.get("force", False))


def _main_index(body: dict[str, Any]) -> int:
    index = body.get("index")
    if isinstance(index, bool) or not isinstance(index, int):
        raise ValueError("'index' must be the [[main]] entry number")
    return index


def _env_values(body: dict[str, Any]) -> dict[str, str]:
    values = body.get("values")
    if not isinstance(values, dict):
        raise TypeError("'values' must be a mapping of variable to value")
    result: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise TypeError("env config variables and values must be strings")
        result[key] = value
    return result


APP_ACTIONS: dict[
    str, Callable[[ContainerAppResource, dict[str, Any]], None]
] = {
    "dev": lambda app, body: app.start_dev(),
    "stop-dev": lambda app, body: app.stop_dev(),
    "reload": lambda app, body: app.reload(),
    "delete-runtime": lambda app, body: app.delete_runtime(),
    "run-script": lambda app, body: app.run_script(_script_name(body)),
    "stop-script": lambda app, body: app.stop_action(
        _script_name(body), force=_force(body)
    ),
    "run-action": lambda app, body: app.run_script(_script_name(body)),
    "stop-action": lambda app, body: app.stop_action(
        _script_name(body), force=_force(body)
    ),
    "force-stop-action": lambda app, body: app.stop_action(
        _script_name(body), force=True
    ),
    "start-fixture": lambda app, body: app.start_fixture(_script_name(body)),
    "stop-fixture": lambda app, body: app.stop_fixture(
        _script_name(body), force=_force(body)
    ),
    "force-stop-fixture": lambda app, body: app.stop_fixture(
        _script_name(body), force=True
    ),
    "start-main": lambda app, body: app.start_main(_main_index(body)),
    "stop-main": lambda app, body: app.stop_main(
        _main_index(body), force=_force(body)
    ),
    "force-stop-main": lambda app, body: app.stop_main(
        _main_index(body), force=True
    ),
    "stop-app": lambda app, body: app.stop_app(),
    "set-env-config": lambda app, body: app.set_env_values(_env_values(body)),
}

INSTANCE_ACTIONS: dict[
    str, Callable[[ContainerAppInstanceResource, dict[str, Any]], None]
] = {
    "start": lambda instance, body: instance.start(),
    "stop": lambda instance, body: instance.stop(),
    "reload": lambda instance, body: instance.reload(),
    "delete-runtime": lambda instance, body: instance.delete_runtime(),
    "run-script": lambda instance, body: instance.run_script(
        _script_name(body)
    ),
    "stop-script": lambda instance, body: instance.stop_action(
        _script_name(body), force=_force(body)
    ),
    "run-action": lambda instance, body: instance.run_script(
        _script_name(body)
    ),
    "stop-action": lambda instance, body: instance.stop_action(
        _script_name(body), force=_force(body)
    ),
    "force-stop-action": lambda instance, body: instance.stop_action(
        _script_name(body), force=True
    ),
    "start-fixture": lambda instance, body: instance.start_fixture(
        _script_name(body)
    ),
    "stop-fixture": lambda instance, body: instance.stop_fixture(
        _script_name(body), force=_force(body)
    ),
    "force-stop-fixture": lambda instance, body: instance.stop_fixture(
        _script_name(body), force=True
    ),
    "start-main": lambda instance, body: instance.start_main(_main_index(body)),
    "stop-main": lambda instance, body: instance.stop_main(
        _main_index(body), force=_force(body)
    ),
    "force-stop-main": lambda instance, body: instance.stop_main(
        _main_index(body), force=True
    ),
    "stop-app": lambda instance, body: instance.stop_app(),
    "set-env-config": lambda instance, body: instance.set_env_values(
        _env_values(body)
    ),
}


async def _read_body() -> dict[str, Any]:
    """Return the JSON request body, or an empty dict if there is none."""
    raw = await quart.request.get_data()
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("Body must be valid JSON") from None
    if not isinstance(body, dict):
        raise TypeError("Body must be a JSON object")
    return body


async def _run_action(
    handler: Callable[[ContainerAppResource, dict[str, Any]], None]
    | Callable[
        [ContainerAppInstanceResource, dict[str, Any]],
        None,
    ],
    target: ContainerAppResource | ContainerAppInstanceResource,
    action: str,
):
    try:
        body = await _read_body()
    except ValueError as exc:
        return _error(str(exc), 400)
    try:
        # todo bad typing practice
        await asyncio.to_thread(handler, target, body)  # type: ignore
    except KeyError as exc:
        return _error(str(exc), 404)
    except Exception as exc:
        logger.exception("Container app action %r failed", action)
        return _error(str(exc), 500)
    return None


# -- App endpoints ------------------------------------------------------


@api_bp.route("/app/<module>/<resource>", methods=["GET"])
@web.admin_only_api()
async def get_app(module: str, resource: str):
    app = _get_app(module, resource)
    if app is None:
        return _error("not_found", 404)
    return quart.jsonify(_app_snapshot(app))


@api_bp.route("/app/<module>/<resource>/<action>", methods=["POST"])
@web.admin_only_api()
async def app_action(module: str, resource: str, action: str):
    app = _get_app(module, resource)
    if app is None:
        return _error("not_found", 404)
    handler = APP_ACTIONS.get(action)
    if handler is None:
        return _error("unknown_action", 404)
    failure = await _run_action(handler, app, action)
    if failure is not None:
        return failure
    return quart.jsonify(_app_snapshot(app))


# -- Instance endpoints -------------------------------------------------


@api_bp.route("/instance/<module>/<resource>", methods=["GET"])
@web.admin_only_api()
async def get_instance(module: str, resource: str):
    instance = _get_instance(module, resource)
    if instance is None:
        return _error("not_found", 404)
    return quart.jsonify(_instance_snapshot(instance))


@api_bp.route("/instance/<module>/<resource>/<action>", methods=["POST"])
@web.admin_only_api()
async def instance_action(module: str, resource: str, action: str):
    instance = _get_instance(module, resource)
    if instance is None:
        return _error("not_found", 404)
    handler = INSTANCE_ACTIONS.get(action)
    if handler is None:
        return _error("unknown_action", 404)
    failure = await _run_action(handler, instance, action)
    if failure is not None:
        return failure
    return quart.jsonify(_instance_snapshot(instance))


# -- Markdown pages ---------------------------------------------------------


def _target_runtime(target: Any):
    return getattr(target, "sandbox_runtime", None) or getattr(
        target, "runtime", None
    )


def _lookup(kind: str, module: str, resource: str):
    return (
        _get_app(module, resource)
        if kind == "app"
        else _get_instance(module, resource)
    )


@api_bp.route("/<kind>/<module>/<resource>/page", methods=["GET"])
@web.admin_only_api()
async def get_page(kind: str, module: str, resource: str):
    """Markdown content for one declared ``[[pages]]`` entry."""
    if kind not in ("app", "instance"):
        return _error("not_found", 404)
    target = _lookup(kind, module, resource)
    if target is None:
        return _error("not_found", 404)
    runtime = _target_runtime(target)
    if runtime is None:
        return _error("not_found", 404)
    page_name = quart.request.args.get("name", "")
    try:
        path = runtime.resolve_page_file(page_name)
    except KeyError as exc:
        return _error(str(exc), 404)
    try:
        with (
            open(path, encoding="utf-8") as handle
        ):  # pragma: allow-unsafe-traversal -- resolve_page_file() exact-matches a declared [[pages]] entry; request only selects among them
            content = handle.read()
    except OSError as exc:
        return _error(str(exc), 500)
    directory = os.path.relpath(os.path.dirname(path), runtime.project_folder)
    return quart.jsonify(
        {
            "page": page_name,
            "content": content,
            "dir": "" if directory == "." else directory,
        }
    )


@api_bp.route("/<kind>/<module>/<resource>/page-file", methods=["GET"])
@web.admin_only_api()
async def get_page_file(kind: str, module: str, resource: str):
    """A file under the project folder (images/links in pages)."""
    if kind not in ("app", "instance"):
        return _error("not_found", 404)
    target = _lookup(kind, module, resource)
    if target is None:
        return _error("not_found", 404)
    runtime = _target_runtime(target)
    if runtime is None:
        return _error("not_found", 404)
    relative = quart.request.args.get("path", "")
    try:
        path = runtime.page_file_path(relative)
    except KeyError as exc:
        return _error(str(exc), 404)
    mimetype, _encoding = mimetypes.guess_type(path)
    return await quart.send_file(
        path, mimetype=mimetype or "application/octet-stream"
    )


# -- Creation -----------------------------------------------------------


@api_bp.route("/templates", methods=["GET"])
@web.admin_only_api()
async def list_templates():
    return quart.jsonify({"builtin": sorted(TEMPLATES)})


@api_bp.route("/create", methods=["POST"])
@web.admin_only_api()
async def create_app():
    try:
        body = await _read_body()
    except (ValueError, TypeError) as exc:
        return _error(str(exc), 400)
    module = body.get("module")
    if not isinstance(module, str) or not module.strip():
        return _error("'module' must be a module name", 400)
    try:
        resource = await asyncio.to_thread(
            create_container_app, module.strip(), body
        )
    except PermissionError as exc:
        return _error(str(exc), 403)
    except ValueError as exc:
        return _error(str(exc), 400)
    except Exception as exc:
        logger.exception("Container app creation failed")
        return _error(str(exc), 500)
    url = (
        f"/containerapps/app/{quote(module.strip(), safe='')}"
        f"/{quote(resource, safe='')}"
    )
    return quart.jsonify({"resource": resource, "url": url})


# -- Environment options -----------------------------------------------


@api_bp.route("/env-options/<format>", methods=["GET"])
@web.admin_only_api()
async def env_options(format: str):
    """List the choices a ``[[env-config]]`` format offers.

    Formats without dynamic choices (``text``, ``file``, ``enum``) return
    an empty list; the enum's choices ship with the entry itself.
    """
    if format not in ENV_FORMATS:
        return _error("unknown_format", 404)
    options = await asyncio.to_thread(list_options, format)
    return quart.jsonify({"options": options})


# -- Websocket monitor --------------------------------------------------


async def _monitor(
    target: ContainerAppResource | ContainerAppInstanceResource,
    snapshot_fn: Callable[[], dict[str, Any]],
) -> None:
    """Stream a target's log and status changes over the websocket."""
    if hasattr(target, "runtime"):
        runtime = target.runtime
    elif hasattr(target, "sandbox_runtime"):
        runtime = target.sandbox_runtime
    else:
        raise TypeError("Object has no runtime to monitor")
    ws = quart.websocket
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=1000)

    def push(payload: dict[str, Any]) -> None:
        text = json.dumps(payload)

        def _put() -> None:
            try:
                queue.put_nowait(text)
            except asyncio.QueueFull:
                logger.warning("Container app log queue full, dropping")

        loop.call_soon_threadsafe(_put)

    def on_output(script: str, data: str) -> None:
        push(
            {"event": "output", "node": script, "script": script, "data": data}
        )

    def on_command(script: str, status: str, exit_code: int | None) -> None:
        dap_id = (
            runtime.get_command_dap_id(script) if runtime is not None else None
        )
        push(
            {
                "event": "command",
                "node": script,
                "script": script,
                "status": status,
                "exit_code": exit_code,
                "dap_id": dap_id,
            }
        )

    def on_status(status: str) -> None:
        push({"event": "status", "status": status})

    if runtime is not None:
        runtime.add_message_callback(on_output)
        runtime.add_command_callback(on_command)
        runtime.add_status_callback(on_status)

    try:
        await ws.send(
            json.dumps({"event": "snapshot", "snapshot": snapshot_fn()})
        )
        while True:
            try:
                while True:
                    await ws.send(queue.get_nowait())
            except asyncio.QueueEmpty:
                pass

            try:
                message = await asyncio.wait_for(ws.receive(), timeout=0.1)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            if isinstance(message, str) and message.strip():
                try:
                    incoming = json.loads(message)
                except (ValueError, TypeError):
                    incoming = None
                if (
                    isinstance(incoming, dict)
                    and incoming.get("type") == "input"
                ):
                    node = incoming.get("node", "")
                    data = incoming.get("data", "")
                    if isinstance(node, str) and isinstance(data, str):

                        def _write() -> None:
                            try:
                                target.write_input(node, data)
                            except Exception:
                                logger.debug(
                                    "Container app input write failed",
                                    exc_info=True,
                                )

                        await asyncio.to_thread(_write)
            if message is None:
                break
    except Exception:
        logger.debug("Container app websocket closed", exc_info=True)
    finally:
        if runtime is not None:
            runtime.remove_message_callback(on_output)
            runtime.remove_command_callback(on_command)
            runtime.remove_status_callback(on_status)


def _authorized_ws() -> bool:
    return web.has_permission("system_admin", asgi=quart.websocket.scope)


@quart_app.websocket("/containerapps/ws/app/<module>/<resource>")
async def app_websocket(module: str, resource: str):
    if not _authorized_ws():
        await quart.websocket.close(1008)
        return
    app = _get_app(module, resource)
    if app is None:
        await quart.websocket.close(1008)
        return
    await _monitor(app, lambda: _app_snapshot(app))


@quart_app.websocket("/containerapps/ws/instance/<module>/<resource>")
async def instance_websocket(module: str, resource: str):
    if not _authorized_ws():
        await quart.websocket.close(1008)
        return
    instance = _get_instance(module, resource)
    if instance is None:
        await quart.websocket.close(1008)
        return
    await _monitor(instance, lambda: _instance_snapshot(instance))


# -- DAP websocket ------------------------------------------------------


@quart_app.websocket("/containerapps/dap/<bridge_id>")
async def dap_websocket(bridge_id: str):
    """Bridge a browser debugger to a container app's DAP adapter.

    Only one browser may be attached at a time; attaching a new one
    silently detaches the previous one.  The adapter stays running when
    the browser detaches, so another browser can attach later.
    """
    ws = quart.websocket
    await ws.accept()
    if not _authorized_ws():
        await ws.close(1008)
        return
    bridge = dap_bridge.get(bridge_id)
    if bridge is None:
        await ws.close(4004, "no_dap")
        return
    loop = asyncio.get_running_loop()
    out_queue: asyncio.Queue[str | None] = asyncio.Queue()
    bridge.acquire_browser(loop, out_queue)

    async def _pump_to_ws() -> None:
        while True:
            text = await out_queue.get()
            if text is None:
                await ws.close(4000, "debugger_disconnected")
                return
            await ws.send(text)

    pump_task = asyncio.create_task(_pump_to_ws())
    try:
        while True:
            data = await ws.receive()
            if data is None:
                break
            if isinstance(data, bytes):
                data = data.decode("utf-8")
            bridge.from_browser(data)
    except Exception:
        # A disconnect is the normal way this loop ends; anything else
        # (decode errors, dead socket) is worth a log line.
        logger.debug("DAP websocket pump ended with an error", exc_info=True)
    finally:
        pump_task.cancel()
        bridge.detach()


# -- Page redirects -----------------------------------------------------


def _page_redirect(*, kind: str, module: str, resource: str):
    web.require("system_admin")
    query = (
        f"type={kind}"
        f"&module={quote(module, safe='')}"
        f"&resource={quote(resource, safe='')}"
    )
    return quart.redirect(f"{PAGE_URL}?{query}")


@quart_app.route("/containerapps/app/<module>/<resource>")
async def container_app_page(module: str, resource: str):
    return _page_redirect(kind="app", module=module, resource=resource)


@quart_app.route("/containerapps/instance/<module>/<resource>")
async def container_instance_page(module: str, resource: str):
    return _page_redirect(kind="instance", module=module, resource=resource)


quart_app.register_blueprint(api_bp)
