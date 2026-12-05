# SPDX-License-Identifier: GPL-3.0-or-later
"""Public API for exposing backends on a Kaithem path.

The implementation lives in the ``CorePluginProxies`` plugin; this module
is the stable import surface for other code::

    from kaithem.api.proxies import Proxy

    proxy = Proxy(
        path="/myapp",
        target="http://127.0.0.1:8080",
        permissions=["view_status"],
    )
    ...
    proxy.close()

Two classes are available:

* :class:`Proxy` is the base implementation.  It forwards requests under
  its mount path with the prefix removed.
* :class:`PathProxy` mounts a backend under a path prefix on the Kaithem
  host, for example ``/apps/myapp``, and redirects the bare prefix to the
  canonical trailing-slash URL.  This is what the ``proxy`` resource type
  and container apps use.
"""

from kaithem.src.plugins.CorePluginProxies.proxy import (
    HeaderInterceptor,
    PathProxy,
    Proxy,
)

__all__ = ["Proxy", "PathProxy", "HeaderInterceptor"]
