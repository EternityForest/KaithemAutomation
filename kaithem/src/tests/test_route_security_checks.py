"""Unit tests for scripts/check_route_security.py.

The checker is exercised on synthetic source strings (via temporary files)
and on the real tree.  It must stay fast and import-free: these tests load
it by path rather than importing Kaithem.
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
CHECKER = REPO / "scripts/check_route_security.py"


def _load_checker():
    scripts_dir = str(REPO / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import route_taint

    return route_taint


checker = _load_checker()
_analyzer = checker.Analyzer()


def _check(source: str, name: str = "sample.py") -> list:
    path = REPO / "kaithem/src/tests" / name
    return _analyzer.check_source(source, path, "both")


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


# -- tag model ---------------------------------------------------------------


def test_router_meta_decorator_makes_public_endpoint():
    findings = _check(
        """
from kaithem.api.decorator_tags import router
from kaithem.src import quart_app


@router
def my_route(path):
    def deco(f):
        return quart_app.route(path)(f)

    return deco


@my_route("/x")
async def handler():
    return "ok"
"""
    )
    assert "KAITAUTH" in _codes(findings)


def test_authenticator_meta_decorator_protects():
    findings = _check(
        """
import functools
from kaithem.api.decorator_tags import authenticator
from kaithem.api.web import require
from kaithem.src import quart_app


@authenticator
def logged_in(f):
    @functools.wraps(f)
    async def wrapper(*args, **kwargs):
        require("system_admin")
        return await f(*args, **kwargs)

    return wrapper


@quart_app.app.route("/x")
@logged_in
async def handler():
    return "ok"
"""
    )
    assert findings == []


def test_authenticator_without_gate_is_flagged():
    findings = _check(
        """
import functools
from kaithem.api.decorator_tags import authenticator
from kaithem.src import quart_app


@authenticator
def broken(f):
    @functools.wraps(f)
    async def wrapper(*args, **kwargs):
        return await f(*args, **kwargs)

    return wrapper


@quart_app.app.route("/x")
@broken
async def handler():
    return "ok"
"""
    )
    assert "KAITTAG" in _codes(findings)


def test_admin_only_params_untainted():
    findings = _check(
        """
import os
import quart
from kaithem.api.decorator_tags import authenticator
from kaithem.api.web import require
from kaithem.src import quart_app


@authenticator
def logged_in(f):
    async def wrapper(*args, **kwargs):
        require("system_admin")
        return await f(*args, **kwargs)

    return wrapper


@quart_app.app.route("/x/<path:path>")
@logged_in
async def handler(path):
    return await quart.send_file(path)
"""
    )
    assert "KAITRAVERSAL" not in _codes(findings)
    assert "KAITAUTH" not in _codes(findings)


def test_admin_only_misuse_flagged():
    findings = _check(
        """
from kaithem.api.decorator_tags import admin_only
from kaithem.src import quart_app


@quart_app.app.route("/x")
@admin_only
async def handler():
    return "ok"
"""
    )
    assert "KAITTAG" in _codes(findings)


def test_taint_through_assignment_and_fstring():
    findings = _check(
        """
import quart
from kaithem.src import quart_app

@quart_app.app.route("/x")
async def handler():
    name = quart.request.args["file"]
    target = f"/srv/{name}"
    return await quart.send_file(target)
"""
    )
    assert "KAITRAVERSAL" in _codes(findings)


def test_taint_to_eval_is_kaintaint():
    findings = _check(
        """
from kaithem.src import quart_app

@quart_app.app.route("/x")
async def handler(code):
    return eval(code)
"""
    )
    assert "KAITAINT" in _codes(findings)


def test_sanitizer_cleans_taint():
    findings = _check(
        """
import quart
from kaithem.api.decorator_tags import sanitizer
from kaithem.src import quart_app


@sanitizer
def clean(value):
    return value


@quart_app.app.route("/x/<path:path>")
async def handler(path):
    return await quart.send_file(clean(path))
"""
    )
    assert "KAITRAVERSAL" not in _codes(findings)


def test_returns_untrusted_source():
    findings = _check(
        """
import quart
from kaithem.api.decorator_tags import returns_untrusted
from kaithem.src import quart_app


@returns_untrusted
def cookie_value():
    return "x"


@quart_app.app.route("/x")
async def handler():
    value = cookie_value()
    return eval(value)
"""
    )
    assert "KAITAINT" in _codes(findings)


def test_cookie_getter_is_tainted_source():
    findings = _check(
        """
import quart
from kaithem.src import quart_app

@quart_app.app.route("/x")
async def handler():
    value = quart.request.cookies.get("session")
    return eval(value)
"""
    )
    assert "KAITAINT" in _codes(findings)


def test_branch_only_sanitize_still_flagged():
    findings = _check(
        """
import quart
from kaithem.src import fsutil, quart_app

@quart_app.app.route("/x/<path:path>")
async def handler(path, use_safe):
    target = path
    if use_safe:
        target = fsutil.safe_join("/srv", path)
    return await quart.send_file(target)
"""
    )
    assert "KAITRAVERSAL" in _codes(findings)


def test_admin_only_api_decorator_protects_and_untaints():
    findings = _check(
        """
import quart
from kaithem.api import web
from kaithem.src import quart_app

@quart_app.app.route("/x/<path:path>")
@web.admin_only_api()
async def handler(path):
    return await quart.send_file(path)
"""
    )
    assert "KAITAUTH" not in _codes(findings)
    assert "KAITRAVERSAL" not in _codes(findings)


def test_admin_only_page_decorator_protects():
    findings = _check(
        """
import quart
from kaithem.api import web
from kaithem.src import quart_app

@quart_app.app.route("/x")
@web.admin_only_page("view_admin_info")
async def handler():
    return "ok"
"""
    )
    assert "KAITAUTH" not in _codes(findings)


def test_repo_tree_is_clean():
    assert _analyzer.run([]) == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
