"""Unit tests for scripts/check_route_security.py.

The checker is exercised on synthetic source strings (via temporary files)
and on the real tree.  It must stay fast and import-free: these tests load
it by path rather than importing Kaithem.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
CHECKER = REPO / "scripts/check_route_security.py"


def _load_checker():
    spec = importlib.util.spec_from_file_location(
        "check_route_security", CHECKER
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _load_checker()


def _check(source: str, name: str = "sample.py") -> list:
    path = REPO / "kaithem/src/tests" / name
    path.write_text(source)
    try:
        helpers = checker.collect_auth_helpers([path])
        return checker.check_file(path, "both", helpers)
    finally:
        path.unlink(missing_ok=True)


def _codes(findings) -> set[str]:
    return {finding.code for finding in findings}


def test_unsafe_join_flagged():
    findings = _check(
        """
import os
import quart
from kaithem.src import quart_app

@quart_app.app.route("/x/<path:path>")
async def handler(path):
    quart.request
    return await quart.send_file(os.path.join("/srv", path))
"""
    )
    assert "KAITRAVERSAL" in _codes(findings)
    assert "KAITAUTH" in _codes(findings)


def test_safe_join_not_flagged():
    findings = _check(
        """
import quart
from kaithem.api.web import require
from kaithem.api.decorator_tags import unauthenticated
from kaithem.src import fsutil, quart_app

@quart_app.app.route("/x/<path:path>")
async def handler(path):
    require("system_admin")
    return await quart.send_file(fsutil.safe_join("/srv", path))
"""
    )
    assert findings == []


def test_pragma_same_line_and_preceding_line():
    same_line = _check(
        """
import os
import quart
from kaithem.api.web import require
from kaithem.src import quart_app

@quart_app.app.route("/x/<path:path>")
async def handler(path):
    require("system_admin")
    return await quart.send_file(  # pragma: allow-unsafe-traversal
        os.path.join("/srv", path))
"""
    )
    assert "KAITRAVERSAL" not in _codes(same_line)

    preceding = _check(
        """
import os
import quart
from kaithem.api.web import require
from kaithem.src import quart_app

@quart_app.app.route("/x/<path:path>")
async def handler(path):
    require("system_admin")
    # pragma: allow-unsafe-traversal
    return await quart.send_file(os.path.join("/srv", path))
"""
    )
    assert "KAITRAVERSAL" not in _codes(preceding)


def test_two_step_join_then_send_flagged():
    findings = _check(
        """
import os
import quart
from kaithem.api.web import require
from kaithem.src import quart_app

@quart_app.app.route("/files/<path:path>")
async def handler(path):
    require("system_admin")
    target = os.path.join("/srv", path)
    return await quart.send_file(target)
"""
    )
    assert "KAITRAVERSAL" in _codes(findings)


def test_constant_join_not_flagged():
    findings = _check(
        """
import os
import quart
from kaithem.api.web import require
from kaithem.src import quart_app

@quart_app.app.route("/x")
async def handler():
    require("system_admin")
    return await quart.send_file(os.path.join("/srv", "static", "a.png"))
"""
    )
    assert "KAITRAVERSAL" not in _codes(findings)


def test_require_in_try_accepted():
    findings = _check(
        """
from kaithem.api.web import require
from kaithem.src import quart_app

@quart_app.app.route("/x")
async def handler():
    try:
        require("system_admin")
    except PermissionError:
        return "login"
    return "ok"
"""
    )
    assert "KAITAUTH" not in _codes(findings)


def test_branch_only_require_flagged():
    findings = _check(
        """
from kaithem.api.web import require
from kaithem.src import quart_app

@quart_app.app.route("/x")
async def handler(admin):
    if admin:
        require("system_admin")
    return "ok"
"""
    )
    assert "KAITAUTH" in _codes(findings)


def test_negated_guard_accepted():
    findings = _check(
        """
from kaithem.api.web import has_permission
from kaithem.src import quart_app

@quart_app.app.route("/x")
async def handler():
    if not has_permission("system_admin"):
        return "forbidden"
    return "ok"
"""
    )
    assert "KAITAUTH" not in _codes(findings)


def test_unauthenticated_marker_accepted():
    findings = _check(
        """
from kaithem.api.decorator_tags import unauthenticated
from kaithem.src import quart_app

@unauthenticated
@quart_app.app.route("/public")
async def handler():
    return "ok"
"""
    )
    assert "KAITAUTH" not in _codes(findings)


def test_helper_auth_accepted():
    findings = _check(
        """
import quart
from kaithem.api.web import has_permission
from kaithem.src import quart_app


def _check_admin():
    if has_permission("system_admin"):
        return None
    return quart.jsonify({"error": "forbidden"}), 403


@quart_app.app.route("/x")
async def handler():
    error = _check_admin()
    if error is not None:
        return error
    return "ok"
"""
    )
    assert "KAITAUTH" not in _codes(findings)


def test_admin_decorator_helper_accepted():
    findings = _check(
        """
import functools
from kaithem.api.web import require
from kaithem.src import quart_app


def _admin_api(f):
    @functools.wraps(f)
    async def wrapper(*args, **kwargs):
        require("system_admin")
        return await f(*args, **kwargs)

    return wrapper


@quart_app.app.route("/x")
@_admin_api
async def handler():
    return "ok"
"""
    )
    assert "KAITAUTH" not in _codes(findings)


def test_permission_loop_accepted():
    findings = _check(
        """
from kaithem.api.web import require
from kaithem.src import quart_app

@quart_app.app.route("/x")
async def handler(perms):
    for perm in perms:
        require(perm)
    return "ok"
"""
    )
    assert "KAITAUTH" not in _codes(findings)


def test_websocket_is_a_route():
    findings = _check(
        """
from kaithem.src import quart_app

@quart_app.websocket("/ws")
async def handler():
    return "ok"
"""
    )
    assert "KAITAUTH" in _codes(findings)


def test_legacy_route_name_is_a_route():
    findings = _check(
        """
def legacy_route(f):
    return f

@legacy_route
def handler():
    return "ok"
"""
    )
    assert "KAITAUTH" in _codes(findings)


def test_repo_tree_is_clean():
    assert checker.main([]) == 0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
