# SPDX-License-Identifier: GPL-3.0-or-later

"""Stable in-process Python execution API.

This endpoint runs a block of Python code inside the running Kaithem
process and reports what the code left in a module-level ``result``
variable.  It exists so that automated tests (Playwright, CI scripts)
can inspect and manipulate internal state that has no dedicated public
API yet.

The endpoint is deliberately powerful: it can run arbitrary code with
the privileges of a ``system_admin``.  It is therefore restricted to
that permission and should only be reachable on trusted networks.

Request body::

    {"code": "import foo\\nresult = foo.bar()"}

Response body::

    {"result": <JSON value of ``result``, or None>}

On error the response is::

    {"traceback": "<formatted traceback>"}

with HTTP status 500.
"""

from __future__ import annotations

import asyncio
import json
import traceback
from typing import Any

import quart

from kaithem.api import web
from kaithem.src.quart_app import app


def _execute(code: str) -> Any:
    """Run ``code`` and return its ``result`` variable, if any.

    ``result`` is looked up after the code runs; if the name was never
    assigned the function returns ``None``.
    """
    namespace: dict[str, Any] = {
        "__name__": "__kaithem_exec__",
        "__builtins__": __builtins__,
    }
    exec(compile(code, "<kaithem-api-exec>", "exec"), namespace)
    return namespace.get("result")


def _json_safe(value: Any) -> Any:
    """A value that ``json.dumps`` can always encode.

    ``result`` may hold objects that are not JSON serializable (models,
    resources, dataclasses).  Fall back to ``repr`` so the caller still
    gets something useful instead of a 500.
    """
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return repr(value)
    return value


@app.route("/api/exec/python", methods=["POST"])
async def exec_python():
    """Execute Python code in-process and return its ``result``."""
    if not web.has_permission("system_admin"):
        return quart.jsonify({"error": "forbidden"}), 403

    body = await quart.request.get_json(force=True, silent=True)
    code = body.get("code") if isinstance(body, dict) else None
    if not isinstance(code, str) or not code.strip():
        return (
            quart.jsonify(
                {
                    "error": "invalid_request",
                    "message": "code must be a non-empty string",
                }
            ),
            400,
        )

    try:
        result = await asyncio.to_thread(_execute, code)
    except BaseException:
        return quart.jsonify({"traceback": traceback.format_exc()}), 500

    return quart.Response(
        json.dumps({"result": _json_safe(result)}),
        mimetype="application/json",
    )
