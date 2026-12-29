# SPDX-License-Identifier: GPL-3.0-or-later
"""Presentation screens: named, addressable media surfaces.

A screen runtime (``ScreenRuntimeState``) is the single abstraction
behind every video-ish output in Kaithem:

* A ``presentation_screen`` **resource** owns a runtime, addressed by
  its (module, resource) origin and, optionally, by a user-settable
  global ``screen_id`` (the canonical cross-resource way to refer to
  it: Chandler outputs are written ``screen:<screen_id>``).
* A Chandler **group** without an external default screen gets a
  **virtual** runtime with no resource at all, addressed by group id.
  The legacy web/media-link player is gone; group web displays are
  just viewers of that virtual screen.

Each runtime holds a playback state
(``{"type": "none"}`` | ``{"type": "pptx", ...}`` |
``{"type": "url", ...}``), a default state, an effective volume, and
its connected viewers.  Viewers keep a WebSocket open and mirror the
runtime's commands, so every connected viewer shows the same thing.
Admins and the Chandler media interpreter drive runtimes through
``play_media``/``stop_media``/``set_volume``; viewers never write
state back.  Playing the imaginary file ``"__default__"`` returns a
screen to its default state.

PowerPoint files live in a resource's ``<resource>.content`` folder
and are an ordinary media type: a play command naming an existing
``.pptx`` there becomes a pptx state, anything else a url state.

Bookmarks (named states + meta, with optional shortcut-code
listeners) are unchanged from the PPTX-only era and remain a normal,
bookmarkable way to drive a screen; the ``playMedia`` Chandler
scriptbinding function does the same thing programmatically.
"""

import asyncio
import json
import os
import re
import shutil
import tempfile
import threading
from collections.abc import Mapping
from typing import Any, override
from urllib.parse import quote, urlencode

import pydantic
import quart
import structlog
from quart import Blueprint

from kaithem.api import chandler as chandler_api
from kaithem.api import modules, resource_types, web
from kaithem.api.web import quart_app
from kaithem.api.web.dialogs import SimpleDialog
from kaithem.src import messagebus, modules_state, scriptbindings

logger = structlog.get_logger(__name__)

CONTENT_SUFFIX = ".content"
PPTX_MIME = (
    "application/vnd.openxmlformats-officedocument.presentationml.presentation"
)
MAX_UPLOAD_BYTES = 200 * 1024 * 1024

#: Playing this file restores a screen's default state.
DEFAULT_FILE = "__default__"

_SCREEN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


# ---------------------------------------------------------------------------
# Runtime registry
# ---------------------------------------------------------------------------


class ScreenRuntimeState:
    """Live playback state of one screen, resource-backed or virtual.

    Exactly one runtime exists per resource origin
    ``(module, resource)`` and per virtual group.  ``screen_id`` is
    the user-facing global name; it is read from the resource on
    demand when present, and may be set explicitly.
    """

    def __init__(
        self,
        *,
        module: str | None = None,
        resource: str | None = None,
        group_id: str | None = None,
        group_name: str = "",
        screen_id: str = "",
    ):
        self.module = module
        self.resource = resource
        self.group_id = group_id
        self.group_name = group_name
        self._explicit_screen_id = screen_id.strip()
        self._lock = threading.RLock()
        self._current: dict[str, Any] | None = None
        self._default: dict[str, Any] = {"type": "none"}
        self.volume: float = 1.0
        self.connections: set[Any] = set()
        # Free-form info for the media channels iframe (last play/stop).
        self.last_action: dict[str, Any] = {}

    # -- identity ---------------------------------------------------------

    @property
    def is_virtual(self) -> bool:
        return self.module is None

    @property
    def key(self) -> str:
        if self.is_virtual:
            return f"virtual:{self.group_id}"
        return f"resource:{self.module}/{self.resource}"

    @property
    def screen_id(self) -> str:
        if self._explicit_screen_id:
            return self._explicit_screen_id
        if not self.is_virtual and self.module and self.resource:
            data = _resource_data(self.module, self.resource) or {}
            sid = data.get("screen_id")
            return sid.strip() if isinstance(sid, str) else ""
        return ""

    @screen_id.setter
    def screen_id(self, value: str) -> None:
        self._explicit_screen_id = (value or "").strip()

    @property
    def title(self) -> str:
        if self.is_virtual:
            return self.group_name or "Group screen"
        data = _resource_data(self.module or "", self.resource or "") or {}
        title = data.get("title")
        return title if isinstance(title, str) and title else "Presentation Screen"

    def viewer_kind(self) -> str:
        """'resource' or 'virtual' — selects the viewer page params."""
        return "virtual" if self.is_virtual else "resource"

    # -- state --------------------------------------------------------------

    def _origin(self) -> tuple[str, str] | None:
        if self.is_virtual:
            return None
        return (self.module or "", self.resource or "")

    def _stored_default(self) -> dict[str, Any]:
        if not self.is_virtual and self.module and self.resource:
            data = _resource_data(self.module, self.resource) or {}
            return _coerce_state(
                data.get("default_state"), self.module, self.resource
            )
        return dict(self._default)

    def effective_state(self) -> dict[str, Any]:
        with self._lock:
            if self._current is not None:
                return dict(self._current)
        return self._stored_default()

    def default_state(self) -> dict[str, Any]:
        return self._stored_default()

    def set_default(self, state: dict[str, Any]) -> None:
        with self._lock:
            self._default = dict(state)
        if not self.is_virtual and self.module and self.resource:
            data = _resource_data(self.module, self.resource)
            if data is not None:
                result = modules.mutable_copy_resource(data)
                result["default_state"] = dict(state)
                modules_state.raw_insert_resource(
                    self.module, self.resource, result
                )

    def publish_state(self, state: dict[str, Any]) -> None:
        """Make ``state`` current and push it to every viewer."""
        with self._lock:
            self._current = dict(state)
            self.last_action = {"action": "state", "state": dict(state)}
        self._broadcast({"action": "state", "state": state})

    def clear_current(self) -> None:
        with self._lock:
            self._current = None

    # -- media commands -------------------------------------------------------

    def _resolve_default_file(self) -> dict[str, Any]:
        return self._stored_default()

    def play_media(
        self,
        file_or_url: str,
        *,
        crossfade: float = 0.0,
        volume: float | None = None,
        slide: int = 0,
        loops: int = 1,
        start: float = 0.0,
        speed: float = 1.0,
    ) -> dict[str, Any]:
        """Play a file/URL on this screen; returns the played state.

        ``"__default__"`` restores the default state.  An existing
        ``.pptx`` in this screen's content folder becomes a pptx
        state; anything else becomes a url state (absolute URLs and
        server-relative paths pass through untouched).  ``loops`` is
        how many times to repeat the media (1 = once, 0 = forever);
        whether to loop forever is decided by the calling media
        command, screens only receive the count.
        """
        target = (file_or_url or "").strip()
        if not target:
            raise ValueError("play_media needs a file or URL")
        if target == DEFAULT_FILE:
            state = self._resolve_default_file()
            self.publish_state(state)
            return state

        crossfade = max(0.0, float(crossfade or 0))
        if volume is not None:
            self.volume = min(5.0, max(0.0, float(volume)))
        state: dict[str, Any]
        if (
            not self.is_virtual
            and self.module
            and self.resource
            and target.lower().endswith(".pptx")
            and "/" not in target
            and "\\" not in target
            and os.path.isfile(
                os.path.join(_content_dir(self.module, self.resource), target)
            )
        ):
            state = {
                "type": "pptx",
                "file": target,
                "slide": max(0, int(slide or 0)),
            }
        else:
            state = {
                "type": "url",
                "url": target,
                "crossfade": crossfade,
            }
            if volume is not None:
                state["volume"] = self.volume
            loop_count = 1 if loops is None else int(loops)
            if loop_count <= 0:
                state["loops"] = 0  # forever
            elif loop_count > 1:
                state["loops"] = loop_count
            if start:
                state["start"] = float(start)
            if speed and float(speed) != 1.0:
                state["speed"] = float(speed)
            if self.module and self.resource:
                state["screen"] = {
                    "module": self.module,
                    "resource": self.resource,
                }
        self.publish_state(state)
        return state

    def stop_media(self, *, crossfade: float = 0.0, volume: float = 0.0) -> None:
        """Fade this screen to its default state (or none)."""
        state = self._stored_default()
        payload: dict[str, Any] = {
            "action": "stop",
            "state": state,
            "crossfade": max(0.0, float(crossfade or 0)),
            "volume": max(0.0, float(volume or 0)),
        }
        with self._lock:
            self._current = dict(state)
            self.last_action = payload
        self._broadcast(payload)

    def set_volume(self, volume: float, *, crossfade: float = 0.0) -> None:
        self.volume = min(5.0, max(0.0, float(volume)))
        payload = {
            "action": "volume",
            "volume": self.volume,
            "crossfade": max(0.0, float(crossfade or 0)),
        }
        with self._lock:
            self.last_action = payload
        self._broadcast(payload)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.viewer_kind(),
            "module": self.module or "",
            "resource": self.resource or "",
            "group_id": self.group_id or "",
            "group_name": self.group_name,
            "screen_id": self.screen_id,
            "title": self.title,
            "state": self.effective_state(),
            "default_state": self.default_state(),
            "volume": self.volume,
            "connected": len(self.connections),
            "last_action": dict(self.last_action),
        }

    # -- transport --------------------------------------------------------------

    def _broadcast(self, payload: dict[str, Any]) -> None:
        messagebus.post_message(self._topic(), payload)

    def _topic(self) -> str:
        if self.is_virtual:
            return f"/presentation-screen/virtual/{self.group_id}/cmd"
        return _command_topic(self.module or "", self.resource or "")


# (module, resource) -> runtime; group_id -> runtime
_resource_runtimes: dict[tuple[str, str], ScreenRuntimeState] = {}
_virtual_runtimes: dict[str, ScreenRuntimeState] = {}
_registry_lock = threading.RLock()


def get_resource_runtime(module: str, resource: str) -> ScreenRuntimeState:
    key = (module, resource)
    with _registry_lock:
        runtime = _resource_runtimes.get(key)
        if runtime is None:
            runtime = ScreenRuntimeState(module=module, resource=resource)
            _resource_runtimes[key] = runtime
        return runtime


def get_group_virtual_screen(group_id: str, group_name: str = "") -> ScreenRuntimeState:
    """The virtual screen belonging to one Chandler group."""
    with _registry_lock:
        runtime = _virtual_runtimes.get(group_id)
        if runtime is None:
            runtime = ScreenRuntimeState(
                group_id=group_id, group_name=group_name
            )
            _virtual_runtimes[group_id] = runtime
        elif group_name:
            runtime.group_name = group_name
        return runtime


def find_screen_by_id(screen_id: str) -> ScreenRuntimeState | None:
    """Resolve a global screen_id to its runtime, or None.

    Resource runtimes are discovered from the live modules, so a
    screen_id assigned in a resource resolves even before anyone has
    asked for its runtime directly.
    """
    wanted = (screen_id or "").strip()
    if not wanted:
        return None
    with _registry_lock:
        candidates = list(_resource_runtimes.values()) + list(
            _virtual_runtimes.values()
        )
    for runtime in candidates:
        if runtime.screen_id == wanted:
            return runtime
    # Fall back to scanning resources (covers not-yet-loaded screens).
    for module, resources in list(
        getattr(modules_state, "ActiveModules", {}).items()
    ):
        if not isinstance(resources, dict):
            continue
        for resource, data in list(resources.items()):
            if not isinstance(data, dict):
                continue
            sid = data.get("screen_id")
            if isinstance(sid, str) and sid.strip() == wanted:
                return get_resource_runtime(module, resource)
    return None


def list_screens() -> list[ScreenRuntimeState]:
    """Every known screen: resource runtimes (live modules), virtuals."""
    found: dict[str, ScreenRuntimeState] = {}
    for module, resources in list(
        getattr(modules_state, "ActiveModules", {}).items()
    ):
        if not isinstance(resources, dict):
            continue
        for resource, data in list(resources.items()):
            if not isinstance(data, dict):
                continue
            rtype = (data.get("resource") or {}).get("type")  # type: ignore[union-attr]
            if rtype == "presentation_screen":
                runtime = get_resource_runtime(module, resource)
                found[runtime.key] = runtime
    with _registry_lock:
        for runtime in _virtual_runtimes.values():
            found[runtime.key] = runtime
        for runtime in _resource_runtimes.values():
            found.setdefault(runtime.key, runtime)
    return sorted(found.values(), key=lambda r: (r.screen_id or r.title, r.key))


def validate_screen_id(screen_id: str) -> str:
    """Return a cleaned screen_id or raise ValueError ("" allowed)."""
    cleaned = (screen_id or "").strip()
    if not cleaned:
        return ""
    if not _SCREEN_ID_RE.match(cleaned):
        raise ValueError(
            "Screen ID may use letters, numbers, '.', '_' and '-' only"
        )
    return cleaned


def screen_id_conflict(
    screen_id: str, exclude: tuple[str, str] | None = None
) -> bool:
    """True if another screen already uses this global id."""
    wanted = (screen_id or "").strip()
    if not wanted:
        return False
    for runtime in list_screens():
        if runtime.is_virtual:
            continue
        origin = runtime._origin()
        if exclude is not None and origin == exclude:
            continue
        if runtime.screen_id == wanted:
            return True
    return False


# Kept for backwards compatibility with the PPTX-only era tests/tools:
# (module, resource) -> set of connected viewer websockets.  Live
# viewer tracking now lives on the runtime itself.
_connections: dict[tuple[str, str], set[Any]] = {}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _command_topic(module: str, resource: str) -> str:
    return f"/presentation-screen/{module}/{resource}/cmd"


def _virtual_topic(group_id: str) -> str:
    return f"/presentation-screen/virtual/{group_id}/cmd"


def _content_dir(module: str, resource: str) -> str:
    return modules.filename_for_file_resource(module, resource + CONTENT_SUFFIX)


def _ensure_content_dir(module: str, resource: str) -> str:
    path = _content_dir(module, resource)
    os.makedirs(path, exist_ok=True)
    return path


def _resource_data(module: str, resource: str) -> dict[str, Any] | None:
    try:
        return dict(modules_state.ActiveModules[module][resource])
    except (KeyError, TypeError):
        return None


def _view_permission(data: dict[str, Any]) -> str:
    """The permission required to watch a screen, or ``""`` for guest view.

    Legacy screens stored a boolean ``view_requires_admin``; treat it as
    requiring ``system_admin`` so they keep their previous access rules.
    """
    permission = data.get("view_permission")
    if isinstance(permission, str) and permission.strip():
        return permission.strip()
    if data.get("view_requires_admin"):
        return "system_admin"
    return ""


def _check_admin() -> tuple[Any, int] | None:
    """Return a 403 response unless the caller is a system admin."""
    if web.has_permission("system_admin"):
        return None
    return quart.jsonify({"error": "forbidden"}), 403


def _check_view_access(
    module: str,
    resource: str,
) -> tuple[dict[str, Any] | None, tuple[Any, int] | None]:
    """Return the resource data, or an error response if access is denied.

    Unlike ``web.require`` this never redirects to the login page; API and
    page callers get an explicit 403/404 so failures are unambiguous.
    """
    data = _resource_data(module, resource)
    if data is None:
        return None, (quart.jsonify({"error": "not_found"}), 404)
    permission = _view_permission(data)
    if permission and not web.has_permission(permission):
        return None, (quart.jsonify({"error": "forbidden"}), 403)
    return data, None


def _ws_can_view(module: str, resource: str) -> bool:
    """Permission check usable from a websocket handler.

    ``web.require`` reads ``quart.request``, which is unavailable while
    handling a websocket; pass the ASGI scope explicitly instead.
    """
    data = _resource_data(module, resource)
    if data is None:
        return False
    permission = _view_permission(data)
    if not permission:
        return True
    scope: Any = quart.websocket.scope
    return web.has_permission(permission, asgi=scope)


def sanitize_pptx_filename(name: str) -> str:
    """Return a safe bare ``.pptx`` filename or raise ``ValueError``."""
    if not name:
        raise ValueError("Filename is empty")
    if "\x00" in name:
        raise ValueError("Filename contains a null byte")
    if name != os.path.basename(name):
        raise ValueError("Filename must not contain a path")
    if name in (".", ".."):
        raise ValueError("Invalid filename")
    if name.startswith("."):
        raise ValueError("Filename must not start with a dot")
    if not name.lower().endswith(".pptx"):
        raise ValueError("Only .pptx files are supported")
    if len(name) > 255:
        raise ValueError("Filename is too long")
    return name


def _file_path(module: str, resource: str, filename: str) -> str:
    return os.path.join(
        _content_dir(module, resource),
        sanitize_pptx_filename(filename),
    )


def _atomic_write(path: str, data: bytes) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _broadcast(module: str, resource: str, payload: dict[str, Any]) -> None:
    messagebus.post_message(_command_topic(module, resource), payload)


# ---------------------------------------------------------------------------
# Playback state
# ---------------------------------------------------------------------------

# (module, resource) -> current state.  A missing entry means "use the
# resource's default_state", so a restart falls back to the configured start.
# Kept as a compatibility view over the runtimes below: the runtime is
# the source of truth, this dict mirrors it for older callers/tests.
_current_states: dict[tuple[str, str], dict[str, Any]] = {}


def _empty_state() -> dict[str, Any]:
    return {"type": "none"}


def _parse_pptx_state(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate the ``pptx`` members of a state object."""
    try:
        filename = sanitize_pptx_filename(str(raw.get("file", "")))
    except ValueError as exc:
        raise ValueError("State needs a valid .pptx file") from exc

    slide = raw.get("slide", 0)
    if isinstance(slide, bool) or not isinstance(slide, int) or slide < 0:
        raise ValueError("Slide must be a non-negative integer")
    return {"type": "pptx", "file": filename, "slide": slide}


def _parse_url_state(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate/normalise the ``url`` members of a state object."""
    url = str(raw.get("url", "")).strip()
    if not url:
        raise ValueError("State needs a url")
    if "\x00" in url or len(url) > 4096:
        raise ValueError("Invalid url")
    state: dict[str, Any] = {"type": "url", "url": url}
    crossfade = raw.get("crossfade", 0)
    if isinstance(crossfade, bool) or not isinstance(crossfade, (int, float)):
        raise ValueError("Crossfade must be a number")
    if crossfade:
        state["crossfade"] = max(0.0, float(crossfade))
    for key in ("volume", "start", "speed"):
        if key in raw and raw[key] is not None:
            val = raw[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"{key} must be a number")
            state[key] = float(val)
    if raw.get("loops") is not None:
        loops = raw["loops"]
        if isinstance(loops, bool) or not isinstance(loops, (int, float)):
            raise ValueError("loops must be a number")
        loop_count = int(loops)
        if loop_count <= 0:
            state["loops"] = 0  # forever
        elif loop_count > 1:
            state["loops"] = loop_count
    screen = raw.get("screen")
    if isinstance(screen, dict):
        mod = screen.get("module")
        res = screen.get("resource")
        if isinstance(mod, str) and isinstance(res, str) and mod and res:
            state["screen"] = {"module": mod, "resource": res}
    return state


def _normalize_state(module: str, resource: str, raw: Any) -> dict[str, Any]:
    """Turn client input into a state, or raise ``ValueError``.

    PPTX files must exist (the viewer would otherwise sit on a broken
    state); url states are accepted as-is, except ``__default__``
    which resolves to the screen's stored default.
    """
    if not isinstance(raw, dict):
        raise TypeError("State must be an object")

    state_type = raw.get("type", "none")
    if state_type == "none":
        return _empty_state()
    if state_type == "url":
        state = _parse_url_state(raw)
        if state["url"] == DEFAULT_FILE:
            runtime = get_resource_runtime(module, resource)
            return runtime._resolve_default_file()
        return state
    if state_type != "pptx":
        # playMedia-style shorthand: {"file": ..., ...} without a type.
        if raw.get("file") and not raw.get("url"):
            state_type = "pptx"
        else:
            raise ValueError("Unknown state type")

    state = _parse_pptx_state(raw)
    if state["file"] == DEFAULT_FILE:
        runtime = get_resource_runtime(module, resource)
        return runtime._resolve_default_file()
    if not os.path.isfile(_file_path(module, resource, state["file"])):
        raise FileNotFoundError(state["file"])
    return state


def _default_state(data: dict[str, Any] | None) -> dict[str, Any]:
    """The start state stored in the resource, or ``{"type": "none"}``."""
    if data is None:
        return _coerce_state(None, "", "")
    return _coerce_state(
        data.get("default_state"),
        str(data.get("__module__", "")),
        str(data.get("__resource__", "")),
    )


def _coerce_state(
    raw: Any, module: str = "", resource: str = ""
) -> dict[str, Any]:
    """Best-effort conversion of stored state data to a valid state.

    Unlike ``_normalize_state`` this never raises: stored bookmarks may
    reference a file that has since been deleted, and the list view must
    still render them.  URL states pass through (normalised leniently).
    """
    if not isinstance(raw, dict):
        return _empty_state()
    if raw.get("type") == "url":
        try:
            return _parse_url_state(raw)
        except ValueError:
            return _empty_state()
    if raw.get("type") != "pptx":
        return _empty_state()
    try:
        return _parse_pptx_state(raw)
    except ValueError:
        return _empty_state()


@pydantic.validate_call
def sanitize_bookmark_name(name: str) -> str:
    """Return a safe, non-empty bookmark key or raise ``ValueError``."""
    stripped = name.strip()
    if not stripped:
        raise ValueError("Bookmark name is empty")
    if len(stripped) > 64:
        raise ValueError("Bookmark name is too long")
    if any(ord(char) < 32 or ord(char) == 127 for char in stripped):
        raise ValueError("Bookmark name contains control characters")
    if "/" in stripped or "\\" in stripped:
        raise ValueError("Bookmark name must not contain a path")
    return stripped


def _bookmarks(data: Mapping[str, Any]) -> dict[str, Any]:
    """The well-formed bookmarks stored in a resource, keyed by name."""
    raw = data.get("bookmarks", {})
    if not isinstance(raw, dict):
        return {}
    return {
        name: bookmark
        for name, bookmark in raw.items()
        if isinstance(name, str) and isinstance(bookmark, dict)
    }


def _bookmark_meta(bookmark: Any) -> dict[str, Any]:
    """The ``meta`` sub-dict of a bookmark, or an empty dict."""
    if not isinstance(bookmark, dict):
        return {}
    meta = bookmark.get("meta")
    return dict(meta) if isinstance(meta, dict) else {}


def _shortcut_of(meta: dict[str, Any]) -> str:
    """The normalized shortcut code stored in a bookmark's meta, or ``""``."""
    shortcut = meta.get("shortcut")
    if not isinstance(shortcut, str):
        return ""
    return shortcut.strip()


# ---------------------------------------------------------------------------
# Bookmark shortcut listeners
# ---------------------------------------------------------------------------

# (module, resource, bookmark name) -> ShortcutCodeListener.  Only bookmarks
# whose meta carries a non-empty "shortcut" appear here.
_bookmark_listeners: dict[tuple[str, str, str], Any] = {}
_bookmark_lock = threading.Lock()


def _make_bookmark_callback(module: str, resource: str, name: str):
    """Build the shortcut callback for a bookmark.

    The callback re-reads the bookmark at trigger time so that overwriting a
    bookmark with a new state takes effect without touching the listener.
    """

    def callback(code: str, t: float, props: dict[str, Any]) -> None:
        data = _resource_data(module, resource)
        if data is None:
            return
        bookmark = _bookmarks(data).get(name)
        if bookmark is None:
            return
        _publish_state(module, resource, _coerce_state(bookmark.get("state"), module, resource))

    return callback


def _close_bookmark_listener(module: str, resource: str, name: str) -> None:
    with _bookmark_lock:
        listener = _bookmark_listeners.pop((module, resource, name), None)
    if listener is not None:
        try:
            listener.close()
        except Exception:
            logger.debug(
                "Could not close bookmark shortcut listener",
                exc_info=True,
            )


def _sync_bookmark_listener(
    module: str, resource: str, name: str, meta: dict[str, Any]
) -> None:
    """(Re)register the shortcut listener for one bookmark from its meta.

    Any previously registered listener is closed first, so this is the
    bookmark "change handler" that runs whenever meta changes.
    """
    _close_bookmark_listener(module, resource, name)
    shortcut = _shortcut_of(meta)
    if not shortcut:
        return
    try:
        listener = chandler_api.ShortcutCodeListener(
            shortcut,
            _make_bookmark_callback(module, resource, name),
            description=f"Presentation bookmark {name}",
        )
    except Exception:
        logger.exception(
            "Could not register shortcut for bookmark %s/%s/%s",
            module,
            resource,
            name,
        )
        return
    with _bookmark_lock:
        _bookmark_listeners[(module, resource, name)] = listener


def _sync_bookmark_listeners(
    module: str, resource: str, bookmarks: dict[str, Any]
) -> None:
    """Reconcile every listener for a resource with its stored bookmarks."""
    keep: set[str] = set()
    for name, bookmark in bookmarks.items():
        meta = _bookmark_meta(bookmark)
        if _shortcut_of(meta):
            keep.add(name)
        _sync_bookmark_listener(module, resource, name, meta)

    with _bookmark_lock:
        stale = [
            key
            for key in _bookmark_listeners
            if key[0] == module and key[1] == resource and key[2] not in keep
        ]
    for key in stale:
        _close_bookmark_listener(*key)


def _close_all_bookmark_listeners(module: str, resource: str | None = None):
    """Close every listener for a resource, or a whole module."""
    with _bookmark_lock:
        keys = [
            key
            for key in _bookmark_listeners
            if key[0] == module and (resource is None or key[1] == resource)
        ]
    for key in keys:
        _close_bookmark_listener(*key)


def _effective_state(
    module: str, resource: str, data: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Current state if one was set, else the resource's default."""
    runtime = get_resource_runtime(module, resource)
    return runtime.effective_state()


def _publish_state(module: str, resource: str, state: dict[str, Any]) -> None:
    """Make ``state`` the current state and push it to every viewer."""
    runtime = get_resource_runtime(module, resource)
    runtime.publish_state(state)
    _current_states[(module, resource)] = dict(state)


def play_media(
    screen: str,
    file_or_url: str,
    *,
    crossfade: float = 0.0,
    volume: float | None = None,
    slide: int = 0,
    loops: int = 1,
) -> dict[str, Any]:
    """Play media on a screen addressed by global screen_id.

    Raises ``KeyError`` if no screen has that id.  This is the same
    entry point the ``playMedia`` Chandler function uses, so anything
    done here is a normal bookmarkable state.
    """
    runtime = find_screen_by_id(screen)
    if runtime is None:
        raise KeyError(f"No presentation screen with id {screen!r}")
    return runtime.play_media(
        file_or_url,
        crossfade=crossfade,
        volume=volume,
        slide=slide,
        loops=loops,
    )


class _PlayMediaCommand(scriptbindings.StatelessFunction):
    doc = (
        "Play a file or URL on a presentation screen (by global "
        "screen ID).  Use '__default__' as the file to restore the "
        "screen's default state.  PPTX files already in the screen's "
        "folder play as presentations; anything else plays as media."
    )
    args = [
        {"name": "screen", "type": "str", "default": ""},
        {"name": "file", "type": "str", "default": "__default__"},
        {"name": "crossfade", "type": "float", "default": "0"},
    ]

    def call(self, screen: str = "", file: str = "__default__", crossfade: float = 0) -> bool:
        play_media(screen, file, crossfade=float(crossfade or 0))
        return True


def _register_play_media():
    try:
        from kaithem.src.chandler.group_context_commands import rootContext

        rootContext.commands["playMedia"] = _PlayMediaCommand
        rootContext.commands["play_media"] = _PlayMediaCommand
    except Exception:
        logger.debug("Could not register playMedia command", exc_info=True)


# ---------------------------------------------------------------------------
# Resource type
# ---------------------------------------------------------------------------


class PresentationScreenType(resource_types.ResourceType):
    """A screen that shows PowerPoint files and arbitrary media URLs."""

    def __init__(self):
        schema = {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "title": "Title",
                    "default": "Presentation Screen",
                },
                "screen_id": {
                    "type": "string",
                    "title": "Global screen ID",
                    "description": (
                        "Canonical name other systems use to address "
                        "this screen (screen:<id> outputs).  Must be "
                        "unique across all screens; leave empty to "
                        "keep it unaddressable by ID."
                    ),
                    "default": "",
                },
                "view_permission": {
                    "type": "string",
                    "title": "Viewing permission",
                    "description": (
                        "Permission a viewer must hold to watch.  Leave "
                        "empty to allow guests."
                    ),
                    "default": "",
                },
                "default_state": {
                    "type": "object",
                    "title": "Default start state",
                    "default": {"type": "none"},
                },
                "bookmarks": {
                    "type": "object",
                    "title": "Bookmarked states",
                    "description": (
                        "Named states, each {name: {state, meta}}.  meta "
                        "never becomes part of the played state."
                    ),
                    "default": {},
                },
            },
        }
        super().__init__(
            type="presentation_screen",
            mdi_icon="presentation",
            title="Presentation Screen",
            schema=schema,
            priority=50,
        )

    def _admin_url(self, module: str, resource: str) -> str:
        return f"/presentation-screen/admin/{quote(module)}/{quote(resource)}"

    @override
    def blurb(
        self,
        module: str,
        resource: str,
        data: modules_state.ResourceDictType,
    ) -> str:
        title = data.get("title", "Presentation Screen")
        admin_url = self._admin_url(module, resource)
        return f"""
        <div data-testid="presentation-screen-blurb-{quote(resource)}">
            <p><strong>{title}</strong></p>
            <a href="{admin_url}" class="btn"
               data-testid="edit-presentation-screen">Manage</a>
        </div>
        """  # noqa: E501

    @override
    def create_page(self, module: str, path: str) -> str:
        dialog = SimpleDialog("New Presentation Screen")
        dialog.text_input("name", title="Resource Name")
        dialog.text_input("title", title="Title")
        dialog.text_input("screen_id", title="Global Screen ID (optional)")
        dialog.submit_button("Create")
        return dialog.render(self.get_create_target(module, path.strip("/")))

    @override
    def on_create_request(
        self, module: str, resource: str, kwargs: dict[str, Any]
    ) -> modules_state.ResourceDictType:
        return {
            "resource": {"type": self.type},
            "title": kwargs.get("title") or "Presentation Screen",
            "screen_id": kwargs.get("screen_id") or "",
            "view_permission": "",
            "default_state": _empty_state(),
            "bookmarks": {},
        }

    @override
    def on_load(
        self,
        module: str,
        resource: str,
        data: modules_state.ResourceDictType,
    ) -> None:
        get_resource_runtime(module, resource)
        try:
            _ensure_content_dir(module, resource)
        except Exception:
            logger.exception(
                "Could not create presentation content dir for %s/%s",
                module,
                resource,
            )
        _sync_bookmark_listeners(module, resource, _bookmarks(data))

    @override
    def on_update(
        self,
        module: str,
        resource: str,
        data: modules_state.ResourceDictType,
    ) -> None:
        _sync_bookmark_listeners(module, resource, _bookmarks(data))

    @override
    def edit_page(
        self,
        module: str,
        resource: str,
        data: modules_state.ResourceDictType,
    ):
        return quart.redirect(self._admin_url(module, resource))

    @override
    def on_update_request(
        self,
        module: str,
        resource: str,
        data: modules_state.ResourceDictType,
        kwargs: dict[str, Any],
    ) -> modules_state.ResourceDictType:
        result = modules.mutable_copy_resource(data)
        result.update(kwargs)
        return result

    @override
    def on_unload(
        self,
        module: str,
        resource: str,
        data: modules_state.ResourceDictType,
    ) -> None:
        _close_all_bookmark_listeners(module, resource)

    @override
    def on_delete_module(self, module: str) -> None:
        _close_all_bookmark_listeners(module)

    @override
    def on_delete(
        self,
        module: str,
        resource: str,
        data: modules_state.ResourceDictType,
    ) -> None:
        _current_states.pop((module, resource), None)
        with _registry_lock:
            _resource_runtimes.pop((module, resource), None)
        _close_all_bookmark_listeners(module, resource)
        try:
            path = _content_dir(module, resource)
            if os.path.isdir(path):
                shutil.rmtree(path)
        except Exception:
            logger.exception(
                "Error removing presentation content for %s/%s",
                module,
                resource,
            )


presentation_screen_type = PresentationScreenType()
modules_state.resource_types["presentation_screen"] = presentation_screen_type
_register_play_media()


# ---------------------------------------------------------------------------
# Page routes (redirect into the Vite apps)
# ---------------------------------------------------------------------------


@quart_app.route("/presentation-screen/admin/<module>/<resource>")
async def admin_page(module: str, resource: str):
    web.require("system_admin")
    return quart.redirect(
        "/static/vite/kaithem/src/plugins/"
        "CorePluginPresentationScreen/html/admin.html"
        f"?module={quote(module)}&resource={quote(resource)}"
    )


@quart_app.route("/presentation-screen/editor/<module>/<resource>")
async def presentation_editor_page(module: str, resource: str):
    web.require("system_admin")
    params = {"module": module, "resource": resource}
    requested = quart.request.args.get("file")
    if requested:
        params["file"] = requested
    return quart.redirect(
        "/static/vite/kaithem/src/plugins/"
        "CorePluginPresentationScreen/html/editor.html?" + urlencode(params)
    )


@quart_app.route("/presentation-screen/viewer/<module>/<resource>")
async def presentation_viewer_page(module: str, resource: str):
    _data, error = _check_view_access(module, resource)
    if error is not None:
        return error
    return quart.redirect(
        "/static/vite/kaithem/src/plugins/"
        "CorePluginPresentationScreen/html/viewer.html"
        f"?module={quote(module)}&resource={quote(resource)}"
    )


@quart_app.route("/virtual-screen/viewer/<group_id>")
async def virtual_screen_viewer_page(group_id: str):
    """Viewer for a group's virtual screen (no resource involved)."""
    return quart.redirect(
        "/static/vite/kaithem/src/plugins/"
        "CorePluginPresentationScreen/html/viewer.html"
        f"?virtual={quote(group_id)}"
    )


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------

api_bp = Blueprint(
    "presentation_screen_api",
    __name__,
    url_prefix="/presentation-screen/api",
)


@api_bp.route("/screens", methods=["GET"])
async def presentation_list_screens():
    """Every screen (resource + virtual), for output pickers."""
    error = _check_admin()
    if error is not None:
        return error
    return quart.jsonify({"screens": [s.to_dict() for s in list_screens()]})


@api_bp.route("/play/<screen_id>", methods=["POST"])
async def presentation_play_by_id(screen_id: str):
    """Play media on a screen addressed by global ID (playMedia API)."""
    error = _check_admin()
    if error is not None:
        return error
    body = await quart.request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict):
        return quart.jsonify({"error": "invalid_body"}), 400
    try:
        state = play_media(
            screen_id,
            str(body.get("file") or body.get("url") or ""),
            crossfade=float(body.get("crossfade") or 0),
            volume=body.get("volume"),
            slide=int(body.get("slide") or 0),
            loops=int(body["loops"]) if body.get("loops") is not None else 1,
        )
    except KeyError:
        return quart.jsonify({"error": "screen_not_found"}), 404
    except (TypeError, ValueError) as exc:
        return quart.jsonify({"error": str(exc)}), 400
    return quart.jsonify({"status": "ok", "state": state})


@api_bp.route("/files/<module>/<resource>", methods=["GET"])
async def presentation_list_files(module: str, resource: str):
    error = _check_admin()
    if error is not None:
        return error
    if _resource_data(module, resource) is None:
        return quart.jsonify({"error": "not_found"}), 404

    directory = _content_dir(module, resource)
    files: list[dict[str, Any]] = []
    try:
        for name in os.listdir(directory):
            if not name.lower().endswith(".pptx"):
                continue
            full = os.path.join(
                directory, name
            )  # pragma: allow-unsafe-traversal -- entry under _content_dir
            if not os.path.isfile(full):
                continue
            stat = os.stat(full)
            files.append(
                {
                    "name": name,
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                }
            )
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("Could not list presentation files")
        return quart.jsonify({"error": "list_failed"}), 500

    files.sort(key=lambda item: item["name"])
    return quart.jsonify({"files": files})


@api_bp.route("/file/<module>/<resource>/<filename>", methods=["GET"])
async def presentation_get_file(module: str, resource: str, filename: str):
    _data, error = _check_view_access(module, resource)
    if error is not None:
        return error

    try:
        path = _file_path(module, resource, filename)
    except ValueError as exc:
        return quart.jsonify({"error": str(exc)}), 400

    if not os.path.isfile(path):
        return quart.jsonify({"error": "not_found"}), 404

    response = await quart.send_file(path, mimetype=PPTX_MIME)
    response.headers["Cache-Control"] = "no-store"
    return response


@api_bp.route(
    "/save/<module>/<resource>/<filename>",
    methods=["POST"],
)
async def presentation_save_file(module: str, resource: str, filename: str):
    error = _check_admin()
    if error is not None:
        return error
    if _resource_data(module, resource) is None:
        return quart.jsonify({"error": "not_found"}), 404

    try:
        safe_name = sanitize_pptx_filename(filename)
    except ValueError as exc:
        return quart.jsonify({"error": str(exc)}), 400

    data = await quart.request.get_data()
    if not data:
        return quart.jsonify({"error": "empty_body"}), 400
    if len(data) > MAX_UPLOAD_BYTES:
        return quart.jsonify({"error": "file_too_large"}), 413
    if not (isinstance(data, bytes) and data.startswith(b"PK")):
        return quart.jsonify({"error": "not_a_pptx"}), 400

    path = os.path.join(
        _ensure_content_dir(module, resource), safe_name
    )  # pragma: allow-unsafe-traversal --from sanitize_pptx_filename
    try:
        _atomic_write(path, data)
    except OSError:
        logger.exception("Could not save presentation file")
        return quart.jsonify({"error": "save_failed"}), 500

    return quart.jsonify({"status": "ok", "name": safe_name})


@api_bp.route(
    "/delete/<module>/<resource>/<filename>",
    methods=["POST"],
)
async def presentation_delete_file(module: str, resource: str, filename: str):
    error = _check_admin()
    if error is not None:
        return error
    if _resource_data(module, resource) is None:
        return quart.jsonify({"error": "not_found"}), 404

    try:
        path = _file_path(module, resource, filename)
    except ValueError as exc:
        return quart.jsonify({"error": str(exc)}), 400

    if not os.path.isfile(path):
        return quart.jsonify({"error": "not_found"}), 404

    try:
        os.unlink(path)
    except OSError:
        logger.exception("Could not delete presentation file")
        return quart.jsonify({"error": "delete_failed"}), 500

    runtime = get_resource_runtime(module, resource)
    state = runtime.effective_state()
    if state.get("file") == os.path.basename(path):
        runtime.publish_state(runtime.default_state())
        _current_states[(module, resource)] = runtime.default_state()

    return quart.jsonify({"status": "ok"})


@api_bp.route("/config/<module>/<resource>", methods=["GET"])
async def presentation_get_config(module: str, resource: str):
    # Readable by anyone who may view the screen (open by default);
    # writing stays admin-only.  _check_view_access still 403s when locked.
    data, error = _check_view_access(module, resource)
    if error is not None:
        return error
    if data is None:
        return quart.jsonify({"error": "not_found"}), 404
    return quart.jsonify(
        {
            "title": data.get("title", "Presentation Screen"),
            "screen_id": (data.get("screen_id") or "") if isinstance(data.get("screen_id"), str) else "",
            "view_permission": _view_permission(data),
        }
    )


@api_bp.route("/config/<module>/<resource>", methods=["POST"])
async def presentation_set_config(module: str, resource: str):
    error = _check_admin()
    if error is not None:
        return error
    data = _resource_data(module, resource)
    if data is None:
        return quart.jsonify({"error": "not_found"}), 404

    body = await quart.request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict):
        return quart.jsonify({"error": "invalid_body"}), 400

    result = modules.mutable_copy_resource(data)
    if "title" in body:
        title = body["title"]
        if not isinstance(title, str) or not title.strip():
            return quart.jsonify({"error": "invalid_title"}), 400
        if len(title) > 200:
            return quart.jsonify({"error": "title_too_long"}), 400
        result["title"] = title.strip()
    if "screen_id" in body:
        raw_id = body["screen_id"]
        if not isinstance(raw_id, str):
            return quart.jsonify({"error": "invalid_screen_id"}), 400
        try:
            cleaned = validate_screen_id(raw_id)
        except ValueError as exc:
            return quart.jsonify({"error": str(exc)}), 400
        if cleaned and screen_id_conflict(cleaned, exclude=(module, resource)):
            return quart.jsonify({"error": "screen_id_in_use"}), 409
        result["screen_id"] = cleaned
    if "view_permission" in body:
        permission = body["view_permission"]
        if not isinstance(permission, str):
            return quart.jsonify({"error": "invalid_view_permission"}), 400
        permission = permission.strip()
        if len(permission) > 100:
            return quart.jsonify({"error": "view_permission_too_long"}), 400
        result["view_permission"] = permission
        result.pop("view_requires_admin", None)

    modules_state.raw_insert_resource(module, resource, result)
    runtime = get_resource_runtime(module, resource)
    runtime.screen_id = str(result.get("screen_id") or "")
    return quart.jsonify(
        {
            "status": "ok",
            "title": result["title"],
            "screen_id": str(result.get("screen_id") or ""),
            "view_permission": _view_permission(result),
        }
    )


@api_bp.route("/status/<module>/<resource>", methods=["GET"])
async def presentation_get_status(module: str, resource: str):
    error = _check_admin()
    if error is not None:
        return error
    if _resource_data(module, resource) is None:
        return quart.jsonify({"error": "not_found"}), 404
    runtime = get_resource_runtime(module, resource)
    return quart.jsonify({"connected": len(runtime.connections)})


@api_bp.route("/state/<module>/<resource>", methods=["GET"])
async def presentation_get_state(module: str, resource: str):
    data, error = _check_view_access(module, resource)
    if error is not None:
        return error
    runtime = get_resource_runtime(module, resource)
    return quart.jsonify(
        {
            "state": runtime.effective_state(),
            "default_state": runtime.default_state(),
        }
    )


@api_bp.route("/state/<module>/<resource>", methods=["POST"])
async def presentation_set_state(module: str, resource: str):
    """Replace the whole current state; this is the only way to change it."""
    error = _check_admin()
    if error is not None:
        return error
    if _resource_data(module, resource) is None:
        return quart.jsonify({"error": "not_found"}), 404

    body = await quart.request.get_json(force=True, silent=True) or {}
    try:
        state = _normalize_state(module, resource, body)
    except FileNotFoundError:
        return quart.jsonify({"error": "file_not_found"}), 404
    except (TypeError, ValueError) as exc:
        return quart.jsonify({"error": str(exc)}), 400

    _publish_state(module, resource, state)
    return quart.jsonify({"status": "ok", "state": state})


@api_bp.route("/state-default/<module>/<resource>", methods=["POST"])
async def presentation_set_default_state(module: str, resource: str):
    """Copy the current state into the resource as its start state."""
    error = _check_admin()
    if error is not None:
        return error
    data = _resource_data(module, resource)
    if data is None:
        return quart.jsonify({"error": "not_found"}), 404

    runtime = get_resource_runtime(module, resource)
    default_state = runtime.effective_state()
    runtime.set_default(default_state)
    return quart.jsonify({"status": "ok", "default_state": default_state})


@api_bp.route("/bookmarks/<module>/<resource>", methods=["GET"])
async def presentation_list_bookmarks(module: str, resource: str):
    """Every bookmark on a screen: its state and its meta."""
    error = _check_admin()
    if error is not None:
        return error
    data = _resource_data(module, resource)
    if data is None:
        return quart.jsonify({"error": "not_found"}), 404

    bookmarks = {
        name: {
            "state": _coerce_state(bookmark.get("state"), module, resource),
            "meta": _bookmark_meta(bookmark),
        }
        for name, bookmark in _bookmarks(data).items()
    }
    return quart.jsonify({"bookmarks": bookmarks})


def _write_bookmarks(
    module: str, resource: str, data: dict[str, Any], bookmarks: dict[str, Any]
) -> None:
    result = modules.mutable_copy_resource(data)
    result["bookmarks"] = bookmarks
    modules_state.raw_insert_resource(module, resource, result)


@api_bp.route("/bookmarks/<module>/<resource>/<name>/save", methods=["POST"])
async def presentation_save_bookmark(module: str, resource: str, name: str):
    """Store the current state under ``name``; existing meta is kept."""
    error = _check_admin()
    if error is not None:
        return error
    data = _resource_data(module, resource)
    if data is None:
        return quart.jsonify({"error": "not_found"}), 404

    try:
        clean_name = sanitize_bookmark_name(name)
    except ValueError as exc:
        return quart.jsonify({"error": str(exc)}), 400

    runtime = get_resource_runtime(module, resource)
    state = runtime.effective_state()
    bookmarks = dict(_bookmarks(data))
    existing = bookmarks.get(clean_name)
    meta = _bookmark_meta(existing) if existing is not None else {}
    bookmarks[clean_name] = {"state": state, "meta": meta}
    _write_bookmarks(module, resource, data, bookmarks)
    return quart.jsonify({"status": "ok", "bookmark": bookmarks[clean_name]})


@api_bp.route("/bookmarks/<module>/<resource>/<name>/goto", methods=["POST"])
async def presentation_goto_bookmark(module: str, resource: str, name: str):
    """Publish the state stored in a bookmark, excluding its meta."""
    error = _check_admin()
    if error is not None:
        return error
    data = _resource_data(module, resource)
    if data is None:
        return quart.jsonify({"error": "not_found"}), 404

    try:
        clean_name = sanitize_bookmark_name(name)
    except ValueError as exc:
        return quart.jsonify({"error": str(exc)}), 400

    bookmark = _bookmarks(data).get(clean_name)
    if bookmark is None:
        return quart.jsonify({"error": "not_found"}), 404

    try:
        state = _normalize_state(module, resource, bookmark.get("state"))
    except FileNotFoundError:
        return quart.jsonify({"error": "file_not_found"}), 404
    except (TypeError, ValueError) as exc:
        return quart.jsonify({"error": str(exc)}), 400

    _publish_state(module, resource, state)
    return quart.jsonify({"status": "ok", "state": state})


@api_bp.route("/bookmarks/<module>/<resource>/<name>/meta", methods=["POST"])
async def presentation_set_bookmark_meta(module: str, resource: str, name: str):
    """Replace a bookmark's meta and re-run its change handlers."""
    error = _check_admin()
    if error is not None:
        return error
    data = _resource_data(module, resource)
    if data is None:
        return quart.jsonify({"error": "not_found"}), 404

    try:
        clean_name = sanitize_bookmark_name(name)
    except ValueError as exc:
        return quart.jsonify({"error": str(exc)}), 400

    bookmarks = dict(_bookmarks(data))
    bookmark = bookmarks.get(clean_name)
    if bookmark is None:
        return quart.jsonify({"error": "not_found"}), 404

    body = await quart.request.get_json(force=True, silent=True) or {}
    meta = body.get("meta") if isinstance(body, dict) else None
    if not isinstance(meta, dict):
        return quart.jsonify({"error": "invalid_meta"}), 400

    shortcut = _shortcut_of(meta)
    if len(shortcut) > 64:
        return quart.jsonify({"error": "shortcut_too_long"}), 400

    bookmarks[clean_name] = {
        "state": _coerce_state(bookmark.get("state"), module, resource),
        "meta": dict(meta),
    }
    _write_bookmarks(module, resource, data, bookmarks)
    _sync_bookmark_listener(module, resource, clean_name, dict(meta))
    return quart.jsonify({"status": "ok", "bookmark": bookmarks[clean_name]})


@api_bp.route("/bookmarks/<module>/<resource>/<name>/delete", methods=["POST"])
async def presentation_delete_bookmark(module: str, resource: str, name: str):
    """Remove a bookmark and tear down its shortcut listener."""
    error = _check_admin()
    if error is not None:
        return error
    data = _resource_data(module, resource)
    if data is None:
        return quart.jsonify({"error": "not_found"}), 404

    try:
        clean_name = sanitize_bookmark_name(name)
    except ValueError as exc:
        return quart.jsonify({"error": str(exc)}), 400

    bookmarks = dict(_bookmarks(data))
    if clean_name not in bookmarks:
        return quart.jsonify({"error": "not_found"}), 404

    del bookmarks[clean_name]
    _write_bookmarks(module, resource, data, bookmarks)
    _close_bookmark_listener(module, resource, clean_name)
    return quart.jsonify({"status": "ok"})


# ---------------------------------------------------------------------------
# Virtual screen API (per-group screens with no resource)
# ---------------------------------------------------------------------------


@api_bp.route("/virtual/<group_id>", methods=["GET"])
async def presentation_get_virtual(group_id: str):
    runtime = get_group_virtual_screen(group_id)
    return quart.jsonify(
        {
            "state": runtime.effective_state(),
            "default_state": runtime.default_state(),
            "title": runtime.title,
            "volume": runtime.volume,
            "connected": len(runtime.connections),
        }
    )


@api_bp.route("/virtual/<group_id>/play", methods=["POST"])
async def presentation_play_virtual(group_id: str):
    error = _check_admin()
    if error is not None:
        return error
    body = await quart.request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict):
        return quart.jsonify({"error": "invalid_body"}), 400
    runtime = get_group_virtual_screen(group_id)
    try:
        state = runtime.play_media(
            str(body.get("file") or body.get("url") or ""),
            crossfade=float(body.get("crossfade") or 0),
            volume=body.get("volume"),
            loops=int(body["loops"]) if body.get("loops") is not None else 1,
        )
    except (TypeError, ValueError) as exc:
        return quart.jsonify({"error": str(exc)}), 400
    return quart.jsonify({"status": "ok", "state": state})


quart_app.register_blueprint(api_bp)


async def _serve_runtime_ws(runtime: ScreenRuntimeState, topic: str) -> None:
    ws = quart.websocket
    with runtime._lock:
        runtime.connections.add(ws)
    origin = runtime._origin()
    if origin is not None:
        _connections.setdefault(origin, set()).add(ws)

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=100)

    def on_command(data: Any) -> None:
        payload = json.dumps(data)

        def _put() -> None:
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                logger.warning("Presentation command queue full, dropping")

        loop.call_soon_threadsafe(_put)

    messagebus.subscribe(topic, on_command)

    try:
        # Every new connection starts from the server's state, so a refresh
        # picks the show back up where the server says it is.
        initial = {
            "action": "state",
            "state": runtime.effective_state(),
            "volume": runtime.volume,
        }
        await ws.send(json.dumps(initial))
        while True:
            try:
                queued = queue.get_nowait()
                await ws.send(queued)
            except asyncio.QueueEmpty:
                pass

            try:
                message = await asyncio.wait_for(ws.receive(), timeout=0.1)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            if message is None:
                break

            # Viewers never drive the show; acknowledge keepalives only.
            try:
                parsed = json.loads(message)
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, dict) and parsed.get("action") == "ping":
                await ws.send(json.dumps({"action": "pong"}))
    except Exception:
        logger.debug("Presentation websocket closed", exc_info=True)
    finally:
        try:
            messagebus.unsubscribe(topic, on_command)
        except Exception:
            logger.debug("Could not unsubscribe presentation socket")
        with runtime._lock:
            runtime.connections.discard(ws)
        if origin is not None:
            conns = _connections.get(origin)
            if conns is not None:
                conns.discard(ws)
                if not conns:
                    _connections.pop(origin, None)


@quart_app.websocket("/presentation-screen/ws/<module>/<resource>")
async def presentation_ws_viewer(module: str, resource: str):
    if not _ws_can_view(module, resource):
        await quart.websocket.close(1008)
        return
    runtime = get_resource_runtime(module, resource)
    await _serve_runtime_ws(runtime, _command_topic(module, resource))


@quart_app.websocket("/virtual-screen/ws/<group_id>")
async def virtual_ws_viewer(group_id: str):
    runtime = get_group_virtual_screen(group_id)
    await _serve_runtime_ws(runtime, _virtual_topic(group_id))
