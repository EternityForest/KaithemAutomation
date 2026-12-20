# SPDX-License-Identifier: GPL-3.0-or-later
"""A simple text editor plugin.

A micro version of vs code, for editing any plain text file resource.
Accessible from any file using the file actions system like Excalidraw.

REST APIs for reading/writing/renaming/deleting/creating files and
folders, a websocket for live file updates, and a dedicated websocket
that bridges the browser editor to a language server.
"""

import asyncio
import functools
import os
import shutil
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import quote_plus

import quart
import quart.utils

from kaithem.api import lifespan
from kaithem.api.modules import (
    filename_for_file_resource,
    scan_file_resources,
)
from kaithem.api.web import (
    add_file_resource_link,
    quart_app,
    require,
)
from kaithem.src import modules_state, pages
from kaithem.src.plugins.CorePluginLanguageServers import (
    lsp as lsp_protocol,
)
from kaithem.src.plugins.CorePluginLanguageServers import (
    pool as lsp_pool,
)
from kaithem.src.plugins.CorePluginLanguageServers import (
    session as lsp_session,
)

from . import self_debug

logger = __import__("structlog").get_logger(__name__)

_VITE_PAGE = (
    "/static/vite/kaithem/src/plugins/CorePluginTextEditor/html/index.html"
)

MAX_FILE_BYTES = 5 * 1024 * 1024

# Directory names that are never worth listing in the tree: build outputs
# and dependency caches can be huge and only slow the editor down.  Names
# starting with a dot are skipped too (see _list_dir).
PRUNED_DIRS = {
    "node_modules",
    "bower_components",
    "dist",
    "build",
    "target",
    "venv",
    "__pycache__",
    "__pypackages__",
}


def _admin_api(f: Callable[..., Any]) -> Callable[..., Any]:
    """Require the ``system_admin`` permission for an HTTP API handler.

    Unlike the default ``require`` behavior, an authentication failure is
    returned as JSON instead of a login redirect, so the frontend can show
    its own full-screen "not logged in" splash rather than silently
    following a redirect and receiving a login page.
    """

    @functools.wraps(f)
    # pyrefly: ignore [implicit-any-parameter]
    async def wrapper(*arg, **kwargs):
        try:
            require("system_admin")
        except pages.KaithemUserPermissionError:
            if pages.getAcessingUser() == "__guest__":
                return quart.jsonify({"error": "not_logged_in"}), 401
            return quart.jsonify({"error": "forbidden"}), 403
        return await f(*arg, **kwargs)  # noqa: F821

    return wrapper


# Websocket close codes for the editor sockets.  44xx codes are in the
# private-use range the browser passes through untouched, so the client
# can tell *why* a socket was refused instead of guessing from an
# opaque handshake failure.
WS_CLOSE_NOT_LOGGED_IN = 4401
WS_CLOSE_FORBIDDEN = 4403
WS_CLOSE_NO_WORKSPACE = 4004
WS_CLOSE_NO_LSP = 4004
WS_CLOSE_LSP_START_FAILED = 4505
WS_CLOSE_INSUFFICIENT_MEMORY = 4513


async def _ws_reject(code: int, reason: str, detail: str = "") -> None:
    """Log and close a websocket with a specific, client-visible reason.

    The socket must already be accepted: closing before accept is what
    turned every refusal into an opaque handshake 403 in the browser.
    """
    logger.warning(
        "text editor websocket rejected",
        close_code=code,
        reason=reason,
        user=pages.getAcessingUser(),
        detail=detail,
    )
    await quart.websocket.close(code, reason)


def _ws_check_admin() -> int | None:
    """Return a rejection close code for a non-admin caller, else None.

    The check runs against the websocket's ASGI scope, not the ambient
    Quart request: ``pages.require`` falls back to ``__no_request__``
    (trusted, server-internal) when no HTTP request context is bound,
    which is exactly the websocket handler's situation in the test
    client and under some ASGI servers.  Passing the scope forces real
    cookie/header auth, the same approach CorePluginContainerApps uses
    for its sockets.  A cross-site origin mismatch is a plain
    PermissionError and is reported as forbidden (4403).
    """
    ws = quart.websocket
    scope = getattr(ws, "scope", None)
    user = (
        pages.getAcessingUser(asgi=scope) if scope else pages.getAcessingUser()
    )
    if user == "__no_request__":
        # No request context at all: fail closed rather than trusting
        # the caller as server-internal code.
        user = "__guest__"
    try:
        has_admin = pages.canUserDoThis("system_admin", user=user, asgi=scope)
        if has_admin:
            return None
    except PermissionError:
        return WS_CLOSE_FORBIDDEN
    if user == "__guest__":
        return WS_CLOSE_NOT_LOGGED_IN
    return WS_CLOSE_FORBIDDEN


def _workspace_root(workspace: str) -> str:
    """Validate a workspace path and return its real absolute path."""
    if not workspace:
        raise ValueError("Missing workspace")
    root = os.path.realpath(workspace)
    if not os.path.isdir(root):
        raise ValueError("Workspace is not a directory")
    return root


def _workspace_path(workspace: str, path: str) -> str:
    """Resolve a workspace-relative path, rejecting escapes.

    Filenames are always relative to the workspace root, so ``..`` cannot
    walk out of the folder the editor was opened on.  Raises ``ValueError``
    for anything that resolves outside the workspace.
    """
    root = _workspace_root(workspace)
    fn = os.path.realpath(os.path.join(root, path))
    if fn != root and not fn.startswith(root + os.sep):
        raise ValueError("Path outside workspace")
    return fn


def _rel_path(path: str) -> str:
    """Reject an empty workspace-relative path.

    An empty path would silently mean "the workspace root" to
    ``_workspace_path``, which is never what a create/rename/delete call
    wants, so treat it as a client error instead.
    """
    if not path:
        raise ValueError("Missing path")
    return path


async def _run(job: Callable[[], Any]) -> Any:
    """Run a blocking filesystem job off the event loop.

    Path validation failures arrive as ``ValueError``; they are answered
    as 400 so a rejected path is a client error, not a server crash.
    """

    def wrapped() -> Any:
        try:
            return job()
        except ValueError as e:
            return (
                quart.jsonify({"error": "bad_request", "message": str(e)}),
                400,
            )

    return await quart.utils.run_sync(wrapped)()


def _rescan_module(abs_path: str) -> None:
    """Refresh Kaithem's file resource index for the owning module.

    Files the editor writes may live inside a module's file data folder,
    where Kaithem caches an index of file resources.  Rescan the module
    that owns ``abs_path`` (if any) so that index stays current; files
    outside every module are simply ignored.
    """
    real = os.path.realpath(abs_path)
    module = None
    with modules_state.modulesLock:
        for name in modules_state.ActiveModules:
            try:
                root = os.path.realpath(filename_for_file_resource(name, ""))
            except Exception:
                continue
            if real == root or real.startswith(root + os.sep):
                module = name
                break
    if module is None:
        return
    try:
        scan_file_resources(module)
    except Exception:
        logger.exception("Failed to rescan module after edit")


# Live file updates ---------------------------------------------------------

# A single process-wide manager polls the subscribed files for changes.  We
# deliberately use polling only: inotify needs a per-user instance
# (fs.inotify.max_user_instances), which is a small shared budget that other
# applications rely on, and the extra code path buys nothing for a simple
# text editor.
_POLL_INTERVAL_S = 1.0


class _FileWatchManager:
    """Process-wide live file change notifications.

    A single daemon thread polls the files that websocket clients have
    subscribed to.  Subscriptions are added/removed from the event loop
    thread; notifications are delivered by enqueuing onto each subscriber's
    asyncio queue via ``call_soon_threadsafe``.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # abs_path -> {queue: (workspace_root, loop)}
        self._subs = {}
        # abs_path -> last content sent, to suppress duplicate notifications
        self._last: dict[str, str] = {}
        self._started = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> None:
        if self._started:
            return
        self._started = True
        self._thread = threading.Thread(
            target=self._poll_loop, daemon=True, name="text-editor-file-watch"
        )
        self._thread.start()

    def subscribe(
        self,
        abs_path: str,
        queue: asyncio.queues.Queue[dict[str, Any]],
        workspace_root: str,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        with self._lock:
            self._subs.setdefault(abs_path, {})[queue] = (
                workspace_root,
                loop,
            )
        self._ensure_started()

    def unsubscribe(
        self, abs_path: str, queue: asyncio.queues.Queue[dict[str, Any]]
    ) -> None:
        with self._lock:
            subs = self._subs.get(abs_path)
            if not subs:
                return
            subs.pop(queue, None)
            if not subs:
                self._subs.pop(abs_path, None)
                self._last.pop(abs_path, None)

    def unsubscribe_all(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Drop every subscription belonging to one connection's queue."""
        with self._lock:
            for abs_path in list(self._subs):
                subs = self._subs[abs_path]
                subs.pop(queue, None)
                if not subs:
                    self._subs.pop(abs_path, None)
                    self._last.pop(abs_path, None)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)

    # -- background thread --

    def _poll_loop(self) -> None:
        last: dict[str, tuple[int, int]] = {}
        while not self._stop.wait(_POLL_INTERVAL_S):
            with self._lock:
                paths = list(self._subs)
            for abs_path in paths:
                try:
                    st = os.stat(abs_path)
                except OSError:
                    last.pop(abs_path, None)
                    continue
                sig = (st.st_mtime_ns, st.st_size)
                if last.get(abs_path) == sig:
                    continue
                last[abs_path] = sig
                self._dispatch(abs_path)

    def _dispatch(self, abs_path: str) -> None:
        with self._lock:
            if abs_path not in self._subs:
                return
        try:
            if os.path.getsize(abs_path) >= MAX_FILE_BYTES:
                return
            with open(abs_path, "rb") as f:
                content = f.read().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            # File removed, replaced by a directory, or no longer text.
            return
        with self._lock:
            if self._last.get(abs_path) == content:
                return
            self._last[abs_path] = content
            targets = list(self._subs.get(abs_path, {}).items())
        for queue, (workspace_root, loop) in targets:
            rel = os.path.relpath(abs_path, workspace_root).replace(os.sep, "/")
            try:
                loop.call_soon_threadsafe(
                    queue.put_nowait,
                    {
                        "type": "file-changed",
                        "path": rel,
                        "content": content,
                    },
                )
            except Exception:
                pass


_watch_manager: _FileWatchManager | None = None
_watch_manager_lock = threading.Lock()


def _get_watch_manager() -> _FileWatchManager:
    global _watch_manager
    with _watch_manager_lock:
        if _watch_manager is None:
            _watch_manager = _FileWatchManager()
        return _watch_manager


@quart_app.route("/text-editor-plugin/edit", methods=["GET"])
async def text_editor_edit():
    """Redirect to the editor, rooted at the opened file's workspace.

    The workspace is the innermost folder around the clicked file that
    looks like a project (see ``lsp_protocol.detect_workspace``); the file
    tree, chat, snapshots, and LSP are all rooted there.
    """
    require("system_admin")
    module = quart.request.args["module"]
    resource = quart.request.args["resource"]

    fn = os.path.abspath(filename_for_file_resource(module, resource))
    workspace = lsp_protocol.detect_workspace(fn)
    rel = os.path.relpath(fn, workspace).replace(os.sep, "/")

    url = (
        _VITE_PAGE
        + "?workspace="
        + quote_plus(workspace, safe="")
        + "&file="
        + quote_plus(rel, safe="")
    )
    # A caller (e.g. a debugger) may pass the DAP websocket address to
    # enable the debugger sidebar; forward it untouched.
    dap = quart.request.args.get("dap", "")
    if dap:
        url += "&dap=" + quote_plus(dap, safe="")
    return quart.redirect(url)


@quart_app.route("/text-editor-plugin/api/list", methods=["GET"])
@_admin_api
async def api_list():
    workspace = quart.request.args.get("workspace", "")
    path = quart.request.args.get("path", "")

    def f():
        root = _workspace_path(workspace, path)
        if not os.path.isdir(root):
            # A missing folder just means "nothing here yet" for the tree.
            return quart.jsonify([])
        return quart.jsonify(_list_dir(root))

    return await _run(f)


def _list_dir(root: str) -> list[dict[str, Any]]:
    """List one directory level, recursively, pruning noise.

    Hidden entries (leading dot) and the build/dependency folders in
    ``PRUNED_DIRS`` are skipped.  Symlinked directories are shown as
    files so a link back up the tree cannot loop forever.
    """
    out: list[dict[str, Any]] = []
    try:
        names = os.listdir(root)
    except OSError:
        return out
    # Folders first, then files, each alphabetical and case-insensitive,
    # like the vs code explorer.
    names.sort(key=lambda n: n.lower())
    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for name in names:
        if name.startswith(".") or name in PRUNED_DIRS:
            continue
        p = os.path.join(root, name)
        if os.path.isdir(p) and not os.path.islink(p):
            dirs.append(
                {
                    "name": name,
                    "type": "dir",
                    "children": _list_dir(p),
                }
            )
        else:
            try:
                size = os.path.getsize(p)
            except OSError:
                size = 0
            files.append({"name": name, "type": "file", "size": size})
    out.extend(dirs)
    out.extend(files)
    return out


@quart_app.route("/text-editor-plugin/api/read", methods=["GET"])
@_admin_api
async def api_read():
    workspace = quart.request.args.get("workspace", "")
    path = quart.request.args.get("path", "")

    def f():
        fn = _workspace_path(workspace, _rel_path(path))
        if not os.path.isfile(fn):
            return quart.jsonify({"error": "not_a_file"}), 400
        if os.path.getsize(fn) >= MAX_FILE_BYTES:
            return quart.jsonify({"error": "too_large"}), 400
        with open(fn, "rb") as f:
            data = f.read()
        try:
            return quart.jsonify({"content": data.decode("utf-8")})
        except UnicodeDecodeError:
            return quart.jsonify({"error": "binary"}), 400

    return await _run(f)


@quart_app.route("/text-editor-plugin/api/read_abs", methods=["GET"])
@_admin_api
async def api_read_abs():
    """Open any absolute path, read-only.

    A debugger can point at source files that live outside the editor's
    workspace, so this reads any absolute path the server process can
    access.  It is deliberately read-only: there is no matching write
    endpoint, so a debugger may display such a file but never modify it.
    """
    path = quart.request.args.get("path", "")

    def f():
        if not path or not os.path.isabs(path):
            return quart.jsonify({"error": "bad_request"}), 400
        fn = os.path.realpath(path)
        if not os.path.isfile(fn):
            return quart.jsonify({"error": "not_a_file"}), 400
        if os.path.getsize(fn) >= MAX_FILE_BYTES:
            return quart.jsonify({"error": "too_large"}), 400
        with (
            open(fn, "rb") as f
        ):  # pragma: allow-unsafe-traversal -- admin-only absolute-path read for debugger sources; deliberately unrestricted
            data = f.read()
        try:
            return quart.jsonify({"content": data.decode("utf-8")})
        except UnicodeDecodeError:
            return quart.jsonify({"error": "binary"}), 400

    return await _run(f)


@quart_app.route("/text-editor-plugin/api/write", methods=["POST"])
@_admin_api
async def api_write():
    kw = dict(await quart.request.form)
    workspace = kw.get("workspace", "")
    path = kw.get("path", "")
    content = kw.get("content", "")
    if len(content.encode("utf-8")) >= MAX_FILE_BYTES:
        return quart.jsonify({"error": "too_large"}), 400

    def f():
        fn = _workspace_path(workspace, _rel_path(path))
        os.makedirs(os.path.dirname(fn), exist_ok=True)
        with open(fn, "w", encoding="utf-8") as f:
            f.write(content)
        _rescan_module(fn)
        return quart.jsonify({"status": "ok"})

    return await _run(f)


@quart_app.route("/text-editor-plugin/api/rename", methods=["POST"])
@_admin_api
async def api_rename():
    kw = dict(await quart.request.form)
    workspace = kw.get("workspace", "")
    path = kw.get("path", "")
    new_name = kw.get("new_name", "")

    if not new_name or "/" in new_name or new_name.startswith("."):
        return quart.jsonify({"error": "invalid_name"}), 400

    def f():
        fn = _workspace_path(workspace, _rel_path(path))
        new_fn = os.path.join(
            os.path.dirname(fn), new_name
        )  # pragma: allow-unsafe-traversal -- validated workspace path / dirname of validated path
        if os.path.exists(new_fn):
            return quart.jsonify({"error": "exists"}), 400
        os.rename(fn, new_fn)
        _rescan_module(new_fn)
        return quart.jsonify({"status": "ok"})

    return await _run(f)


@quart_app.route("/text-editor-plugin/api/delete", methods=["POST"])
@_admin_api
async def api_delete():
    kw = dict(await quart.request.form)
    workspace = kw.get("workspace", "")
    path = kw.get("path", "")

    def f():
        root = _workspace_root(workspace)
        fn = _workspace_path(workspace, path)
        if fn == root:
            return quart.jsonify({"error": "cannot_delete_root"}), 400
        if os.path.isdir(fn):
            shutil.rmtree(fn)
        else:
            os.unlink(fn)
        _rescan_module(os.path.dirname(fn))
        return quart.jsonify({"status": "ok"})

    return await _run(f)


@quart_app.route("/text-editor-plugin/api/new_file", methods=["POST"])
@_admin_api
async def api_new_file():
    kw = dict(await quart.request.form)
    workspace = kw.get("workspace", "")
    path = kw.get("path", "")

    def f():
        fn = _workspace_path(workspace, _rel_path(path))
        if os.path.exists(fn):
            return quart.jsonify({"error": "exists"}), 400
        os.makedirs(os.path.dirname(fn), exist_ok=True)
        open(fn, "w").close()
        _rescan_module(fn)
        return quart.jsonify({"status": "ok"})

    return await _run(f)


@quart_app.route("/text-editor-plugin/api/new_folder", methods=["POST"])
@_admin_api
async def api_new_folder():
    kw = dict(await quart.request.form)
    workspace = kw.get("workspace", "")
    path = kw.get("path", "")

    def f():
        fn = _workspace_path(workspace, _rel_path(path))
        if os.path.exists(fn):
            return quart.jsonify({"error": "exists"}), 400
        os.makedirs(fn)
        _rescan_module(fn)
        return quart.jsonify({"status": "ok"})

    return await _run(f)


@quart_app.route("/text-editor-plugin/api/lsp_info", methods=["GET"])
@_admin_api
async def api_lsp_info():
    """Describe the language servers available for a workspace.

    The workspace folder is always mounted at ``/workspace`` in the
    container, so the client addresses files with
    ``file:///workspace/<workspace-relative path>`` URIs and only needs
    the list of languages plus the workspace path back.  This is
    per-workspace, not per-file: the client opens one socket per language
    on demand.
    """
    workspace = quart.request.args.get("workspace", "")

    def f():
        root = _workspace_root(workspace)
        available = lsp_pool.available_memory_bytes()
        return quart.jsonify(
            {
                "languages": sorted(lsp_protocol.LANGUAGE_IMAGES),
                "workspacePath": root,
                "availableMemoryBytes": available,
                "minFreeMemoryBytes": lsp_pool.MIN_FREE_MEMORY_BYTES,
                "lspAvailable": available is None
                or available >= lsp_pool.MIN_FREE_MEMORY_BYTES,
            }
        )

    return await _run(f)


@quart_app.websocket("/text-editor-plugin/ws")
async def text_editor_ws():
    """Live file update notifications for the text editor.

    The workspace comes in as a query argument.  Only the
    ``watch``/``unwatch`` control messages and the ``file-changed``
    notifications travel here; LSP traffic has its own socket.
    """
    ws = quart.websocket
    # Accept before deciding anything, so a refusal reaches the browser as
    # a real close code instead of an opaque handshake 403.
    await ws.accept()

    reject_code = _ws_check_admin()
    if reject_code is not None:
        reason = (
            "not_logged_in"
            if reject_code == WS_CLOSE_NOT_LOGGED_IN
            else "forbidden"
        )
        await _ws_reject(reject_code, reason)
        return

    loop = asyncio.get_running_loop()

    try:
        root = _workspace_root(ws.args.get("workspace", ""))
    except ValueError as e:
        await _ws_reject(WS_CLOSE_NO_WORKSPACE, "no_workspace", str(e))
        return

    send_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def _forward() -> None:
        while True:
            msg = await send_queue.get()
            await ws.send_json(msg)

    forward_task = asyncio.create_task(_forward())
    manager = _get_watch_manager()

    def _path_abs(p: str) -> str | None:
        """Resolve a subscribed path to an absolute path inside root."""
        full = os.path.realpath(
            os.path.join(root, p)
        )  # pragma: allow-unsafe-traversal -- validated workspace path / dirname of validated path
        if full != root and not full.startswith(root + os.sep):
            return None
        return full

    try:
        while True:
            msg = await ws.receive_json()
            mtype = msg.get("type") if isinstance(msg, dict) else None
            if mtype == "watch":
                abs_path = _path_abs(msg.get("path", ""))
                if abs_path is not None:
                    manager.subscribe(abs_path, send_queue, root, loop)
            elif mtype == "unwatch":
                abs_path = _path_abs(msg.get("path", ""))
                if abs_path is not None:
                    manager.unsubscribe(abs_path, send_queue)
    except Exception:
        pass
    finally:
        forward_task.cancel()
        manager.unsubscribe_all(send_queue)


@quart_app.websocket("/text-editor-plugin/lsp-ws")
async def text_editor_lsp_ws():
    """Bridge one browser editor to a pooled language server.

    One socket bridges one language for one workspace folder.  The server
    itself is shared through ``CorePluginLanguageServers.pool``; this
    route only creates a *session* on it, so several editors (and the AI
    tools) reuse the same container.

    The browser speaks raw JSON-RPC bodies (its client does its own
    ``initialize`` handshake, which the session answers from the pooled
    server's cached capabilities).  The backend never sends a message of
    its own, or it would corrupt the protocol stream.

    If the language is unknown or the workspace is unusable the socket is
    closed immediately with code 4004, which the client treats as
    "unavailable".  Auth failures close with 4401 (not logged in) or
    4403 (forbidden), low free RAM with 4513, and container startup
    failures with 4505, so the editor can say exactly what happened.
    """
    ws = quart.websocket
    # Accept before deciding anything, so a refusal reaches the browser as
    # a real close code instead of an opaque handshake 403.
    await ws.accept()

    reject_code = _ws_check_admin()
    if reject_code is not None:
        reason = (
            "not_logged_in"
            if reject_code == WS_CLOSE_NOT_LOGGED_IN
            else "forbidden"
        )
        await _ws_reject(reject_code, reason)
        return

    loop = asyncio.get_running_loop()

    language = ws.args.get("language", "")
    if language not in lsp_protocol.LANGUAGE_IMAGES:
        await _ws_reject(
            WS_CLOSE_NO_LSP,
            "no_lsp",
            f"language={language!r} workspace={ws.args.get('workspace', '')!r}",
        )
        return

    try:
        root = _workspace_root(ws.args.get("workspace", ""))
    except ValueError as e:
        await _ws_reject(
            WS_CLOSE_NO_WORKSPACE,
            "no_workspace",
            f"language={language} workspace={ws.args.get('workspace', '')!r}: {e}",
        )
        return

    try:
        # Acquiring the server may start a container (and pull its image),
        # so keep that off the event loop.
        session = await asyncio.to_thread(
            lsp_session.BrowserSession, language, root
        )
    except lsp_pool.InsufficientMemoryError as e:
        logger.warning(
            "Language server refused: not enough free RAM",
            language=language,
            workspace=root,
            available_bytes=e.available_bytes,
            required_bytes=e.required_bytes,
        )
        await _ws_reject(
            WS_CLOSE_INSUFFICIENT_MEMORY,
            "insufficient_memory",
            f"available={e.available_bytes} required={e.required_bytes}",
        )
        return
    except Exception as e:
        logger.exception(
            "Failed to start language server",
            language=language,
            workspace=root,
        )
        await _ws_reject(
            WS_CLOSE_LSP_START_FAILED,
            "lsp_start_failed",
            f"language={language} workspace={root}: {e}",
        )
        return

    out_queue: asyncio.Queue[str] = asyncio.Queue()

    def _on_session_message(text: str) -> None:
        # Called from the language server's reader thread; hop onto the
        # event loop that owns the websocket.
        try:
            loop.call_soon_threadsafe(out_queue.put_nowait, text)
        except Exception:
            pass

    session.add_listener(_on_session_message)

    async def _pump_to_ws() -> None:
        while True:
            text = await out_queue.get()
            await ws.send(text)

    pump_task = asyncio.create_task(_pump_to_ws())
    try:
        while True:
            data = await ws.receive()
            if data is None:
                break
            if isinstance(data, bytes):
                data = data.decode("utf-8")
            session.feed(data)
    except Exception:
        pass
    finally:
        pump_task.cancel()
        session.remove_listener(_on_session_message)
        await asyncio.to_thread(session.close)


# Self-debug ---------------------------------------------------------------

# The folder the editor opens when self-debugging: the project root of the
# Kaithem package itself.  This file lives four levels below it.
_KAITHEM_PKG = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)


@quart_app.route("/text-editor-plugin/self-debug", methods=["GET"])
async def text_editor_self_debug():
    """Arm the self-debugger and open the editor pointed at it.

    A last-resort tool for a system that is misbehaving in a way logs
    cannot explain: it reverse-connects a debugger to Kaithem's *own*
    process.  Refused unless ``self_debug`` is enabled in the config.
    """
    require("system_admin")
    if not self_debug.enabled():
        return quart.Response("Self-debug is disabled", status=404)

    try:
        # Arming blocks on the debugpy handshake, so keep it off the loop.
        await asyncio.to_thread(self_debug.get_proxy().arm)
    except Exception as e:
        logger.exception("Failed to arm the self-debugger")
        return quart.Response(f"Failed to start self-debug: {e}", status=500)

    scheme = "wss" if quart.request.scheme == "https" else "ws"
    dap = f"{scheme}://{quart.request.host}/text-editor-plugin/self-debug-ws"
    workspace = lsp_protocol.detect_workspace(_KAITHEM_PKG)
    url = (
        _VITE_PAGE
        + "?workspace="
        + quote_plus(workspace, safe="")
        + "&dap="
        + quote_plus(dap, safe="")
    )
    return quart.redirect(url)


@quart_app.websocket("/text-editor-plugin/self-debug-ws")
async def text_editor_self_debug_ws():
    """Bridge the browser debugger to Kaithem's own debugpy session.

    A newer browser takes over from an older one rather than being refused,
    so a reload or a second tab always works.  Before bridging we turn
    tracing off on the main thread, so a breakpoint can never stop the
    event loop and wedge the whole server.  When the browser disconnects we
    detach (if it still owns the link), ending the pydevd session so a later
    visit can attach again.
    """
    ws = quart.websocket
    loop = asyncio.get_running_loop()

    # Accept before deciding anything, so a refusal reaches the browser as a
    # real close code instead of an opaque handshake 403.
    await ws.accept()

    reject_code = _ws_check_admin()
    if reject_code is not None:
        reason = (
            "not_logged_in"
            if reject_code == WS_CLOSE_NOT_LOGGED_IN
            else "forbidden"
        )
        await _ws_reject(reject_code, reason)
        return

    if not self_debug.enabled():
        await ws.close(4004, "self_debug_disabled")
        return

    proxy = self_debug.get_proxy()
    out_queue: asyncio.Queue[str | None] = asyncio.Queue()
    # Take over the browser bridge; a newer connection supersedes any older
    # one (a reload, a second tab, or a stale socket), which is told to close
    # via a ``None`` on its queue.
    gen = proxy.acquire_browser(loop, out_queue)

    try:
        # Arm (or adopt) the link for this browser generation.  pydevd cannot
        # be re-initialized on a live link, so arm() tears down a link owned
        # by a different browser and starts a fresh one.
        try:
            await asyncio.to_thread(proxy.arm, gen)
        except Exception:
            logger.exception("Failed to arm the self-debugger")
            await ws.close(1011, "self_debug_arm_failed")
            return

        # The event loop runs on the main thread; make sure breakpoints there
        # can never suspend it.
        self_debug.disable_main_thread_tracing(loop)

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
                proxy.from_browser(data, gen)
        except Exception:
            pass
        finally:
            pump_task.cancel()
    finally:
        # Detach only if this browser still owns the link (a newer one may
        # have taken over), then release the slot if it is still ours.  Both
        # are under the lifecycle lock, so a fast reconnect cannot race a
        # half-torn-down link.
        try:
            await asyncio.to_thread(proxy.detach_if_owner, gen)
        except Exception:
            logger.exception("Failed to detach the self-debugger")
        proxy.release_browser(gen)


def filter_text_editor_resources(
    module: str, resource: str
) -> tuple[str, str] | None:
    """Add a link to all plain text files."""
    fn = filename_for_file_resource(module, resource)
    if not os.path.isfile(fn):
        return None
    try:
        with open(fn, "rb") as f:
            head = f.read(1024)
        head.decode("utf-8")
    except Exception:
        return None
    return (
        '<span class="mdi mdi-pencil"></span>Edit',
        f"/text-editor-plugin/edit?module={quote_plus(module, safe='')}"
        + f"&resource={quote_plus(resource, safe='')}",
    )


add_file_resource_link(filter_text_editor_resources)


def _stop_watch_manager() -> None:
    if _watch_manager is not None:
        _watch_manager.stop()


lifespan.at_shutdown(_stop_watch_manager)
