# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared pool of language servers, plus AI tools built on top of it.

The pool keeps one language server container per ``(workspace, language)``
pair, shared by every browser editor session and by the AI tools.  Servers
are leased by their users and reaped by ``scullery.scheduling.every`` after
``pool.IDLE_TIMEOUT`` seconds with no users.

Importing this plugin wires the AI tools into the conversation tool
registry and arranges for all servers to be stopped at shutdown.
"""

from kaithem.api import lifespan

from . import pool
from .tools import register_lsp_tools

register_lsp_tools()

lifespan.at_shutdown(pool.shutdown_all)
