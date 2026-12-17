# SPDX-License-Identifier: GPL-3.0-or-later

"""Stable identity endpoints.

The first endpoint here answers the question a container app or any other
API client most often needs: "which user does Kaithem think I am?"  That
is how an app can verify that the ephemeral API key it was given really
authenticates it as the intended user.
"""

from __future__ import annotations

import quart

from kaithem.api import web
from kaithem.api.decorator_tags import unauthenticated
from kaithem.src.quart_app import app


@unauthenticated
@app.route("/api/users/me", methods=["GET"])
async def users_me():
    """Return the username the current request authenticates as.

    Public and stable.  Unauthenticated requests are reported as
    ``__guest__`` so the response always has a username.
    """
    name = web.user()
    if not name or name == "__no_request__":
        name = "__guest__"
    return quart.jsonify({"username": name})
