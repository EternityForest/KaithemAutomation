# SPDX-License-Identifier: GPL-3.0-or-later
"""Reusable route-security taint analysis for Python web handlers.

Stdlib-only.  Does not import the analysed project.

Tags (recognised by final decorator name, so any import path works):

* ``router`` — meta-decorator: targets of the decorated function are
  public endpoints.  Quart/Blueprint ``route``/``websocket`` and any
  ``*route*`` decorator are built-in routers.
* ``public_endpoint`` — externally reachable; params + request data
  are tainted unless the handler is admin-only.
* ``authenticator`` — meta-decorator: the decorated decorator
  authenticates whatever it is applied to.
* ``unauthenticated`` — intentionally open public endpoint.
* ``admin_only`` — full-trust code; only legal inside an
  ``@authenticator`` body.  Params untainted.
* ``sanitizer`` — untainted output for tainted input.
* ``no_untrusted`` — sink: tainted argument is a finding.
* ``returns_untrusted`` — call result is tainted.

Checks emitted:

* ``KAITAUTH`` — public endpoint with neither ``@unauthenticated``
  nor an authenticator / main-path auth check.
* ``KAITRAVERSAL`` — tainted (or unsanitized-join) value reaches a
  filesystem sink.  Waive with
  ``# pragma: allow-unsafe-traversal`` on/near the line.
* ``KAITAINT`` — tainted value reaches a ``@no_untrusted`` sink
  (``eval``/``exec``/``subprocess``/... built-ins).
* ``KAITTAG`` — misplaced tags (``@admin_only`` outside an
  authenticator, ``@authenticator`` with no auth gate in its body).

Reuse from Python::

    from route_taint import Analyzer
    findings = Analyzer().run([Path("myapp")])

Or pass extra sources/sinks/sanitizers to ``Analyzer(...)``; see
``tags.BuiltinTables``.  A JSON config file may be supplied with
``--config`` on the CLI wrapper (``scripts/check_route_security.py``).
"""

from .analyzer import Analyzer, Finding
from .tags import BuiltinTables, Tables

__all__ = ["Analyzer", "BuiltinTables", "Finding", "Tables"]
