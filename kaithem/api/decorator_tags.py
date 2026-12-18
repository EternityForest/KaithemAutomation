# SPDX-License-Identifier: GPL-3.0-or-later
"""Decorator tags with no Kaithem imports.

Keep this module dependency-free: route decorators are applied while
``kaithem.src.quart_app`` is still initialising, so tags must not import
``kaithem.api.web`` (which imports the Quart app) or any other Kaithem
module.  ``scripts/check_route_security.py`` recognises these names
statically.

Most tags change nothing at runtime.  They are the vocabulary the
route-security analyser uses:

``@router``
    Meta-decorator: whatever this decorates becomes a route-maker, and
    anything decorated by it is treated as a ``@public_endpoint``.
    Quart/Blueprint ``.route``/``.websocket`` are treated as routers
    by the analyser even though we do not wrap them.

``@public_endpoint``
    Web route or other externally accessible endpoint: its inputs are
    untrusted, unless it is also ``@admin_only``.  Routers imply this,
    so it is rarely written explicitly.

``@authenticator``
    Meta-decorator applied to a decorator function: applying that
    decorator authenticates whatever it decorates.

``@unauthenticated``
    Intentionally open endpoint (public, or protected by custom logic
    the analyser cannot see).  A public endpoint must carry this or
    be behind an ``@authenticator``.

``@admin_only``
    Marks code that runs only behind an authenticator (full-trust
    system-user level).  Parameters are not considered tainted.
    Only legal inside an ``@authenticator``; use
    ``kaithem.api.web.admin_only_page``/``admin_only_api`` on handlers
    instead of writing this by hand.

``@sanitizer``
    Takes untrusted input and returns a version sanitized for the
    attack class it handles (e.g. ``fsutil.safe_join`` for paths).

``@no_untrusted``
    Cannot accept untrusted input.  The analyser's built-in sink list
    (``eval``, ``exec``, ``compile``, ``subprocess.*``, ``open()``
    for paths, ...) is treated as if tagged with this.

``@returns_untrusted``
    Returns an untrusted value (e.g. Quart cookie/header getters,
    which are built into the analyser's source list).
"""

from collections.abc import Callable
from typing import TypeVar

F = TypeVar("F", bound=Callable[..., object])


def _tag(f: F) -> F:
    return f


@_tag
def router(f: F) -> F:
    """Meta-decorator: ``f`` is a router; its targets are public endpoints."""
    return f


@_tag
def public_endpoint(f: F) -> F:
    """Externally accessible endpoint: inputs are untrusted by default."""
    return f


@_tag
def authenticator(f: F) -> F:
    """Meta-decorator: ``f`` is a decorator that authenticates its target."""
    return f


@_tag
def unauthenticated(f: F) -> F:
    """Intentionally open endpoint (public or custom-protected)."""
    return f


@_tag
def admin_only(f: F) -> F:
    """Full-trust code: only legal inside an ``@authenticator`` body.

    On a handler this means params are untainted.  Prefer
    ``admin_only_page``/``admin_only_api`` from ``kaithem.api.web``,
    which actually perform the check.
    """
    return f


@_tag
def sanitizer(f: F) -> F:
    """Returns a sanitized version of (some of) its untrusted arguments."""
    return f


@_tag
def no_untrusted(f: F) -> F:
    """Cannot accept untrusted input (a taint sink)."""
    return f


@_tag
def returns_untrusted(f: F) -> F:
    """Returns an untrusted value."""
    return f
