# SPDX-License-Identifier: GPL-3.0-or-later
"""Decorator tags with no Kaithem imports.

Keep this module dependency-free: route decorators are applied while
``kaithem.src.quart_app`` is still initialising, so tags must not import
``kaithem.api.web`` (which imports the Quart app) or any other Kaithem
module.  ``scripts/check_route_security.py`` recognises these names
statically; they change nothing at runtime.
"""

from collections.abc import Callable
from typing import TypeVar

F = TypeVar("F", bound=Callable[..., object])


def unauthenticated(f: F) -> F:
    """Dummy marker: this route is intentionally reachable without login.

    This decorator changes nothing at runtime.  It exists so that
    ``scripts/check_route_security.py`` can distinguish a reviewed public
    endpoint from a handler that simply forgot to call ``require(...)``.
    """
    return f
