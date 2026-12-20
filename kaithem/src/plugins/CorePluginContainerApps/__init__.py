# SPDX-License-Identifier: GPL-3.0-or-later
"""Container app resources.

Two resource types work together:

``container_app``
    A project folder holding a ``container-app.toml`` -- a bridge
    config in restricted container-apps mode (see :mod:`appconfig`
    and :mod:`cooperskeep_bridge.config`).  It owns the code, the
    fixtures/actions, and the ``[[main]]`` entries that start at
    load, and can be started in a throwaway dev mode whose data
    folder lives in the vardir sandbox instead of the module.

``container_app_instance``
    A running instance of a ``container_app``.  It references the app by
    ``module:resource`` name, owns the persistent data, is started at boot
    and is reachable at ``/apps/<name>`` on the Kaithem host.

Creating a ``container_app`` interactively also provisions its project
folder from a builtin template, a cached custom git template, or a fresh
git clone.  A default ``container_app_instance`` named ``<app>_default``
is created only when the chosen template ships an ``instance-template``
folder, which seeds the instance's data directory; instanceless
templates skip it.  Building is never automatic: a project that needs a
build exposes it as an ordinary action the developer runs by hand, and a
project may have no main entries at all and only actions.
"""

from __future__ import annotations

from . import (
    api,  # noqa: E402,F401
    resource_types,  # noqa: E402,F401
)
