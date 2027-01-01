# SPDX-License-Identifier: GPL-3.0-or-later
"""Regression tests for the 0.99 security and reliability fixes."""

import os
import pathlib
import socket
import struct
import sys
import tempfile
import time

import pytest

if "--collect-only" not in sys.argv:  # pragma: no cover
    from scullery.ratelimits import RateLimiter

    from kaithem.src import (
        alerts,
        auth,
        auth_defaults,
        directories,
        fsutil,
        modules_state,
        pages,
        quart_app,
        util,
        weblogin,
    )
    from kaithem.src.chandler import core, universes
    from kaithem.src.plugins import CorePluginMapTileServer as tiles
    from kaithem.src.plugins import CorePluginTagHistorian as historian

LAN = ("192.168.1.20", 1234)
INTERNET = ("8.8.8.8", 1234)


@pytest.fixture
def user():
    name = "hardening_user"
    auth.add_user(name, "right-password")
    yield name
    auth.removeUser(name)
    weblogin.lockouts.pop(name, None)


@pytest.fixture
def shm_dir():
    # Tests may only write in /dev/shm
    with tempfile.TemporaryDirectory(dir="/dev/shm") as d:
        yield pathlib.Path(d)


async def _login(user, password, client=LAN):
    c = quart_app.app.test_client()
    return await c.post(
        "/login/login",
        form={"username": user, "password": password},
        scope_base={"client": client},
    )


def _token(response) -> str:
    for i in response.headers.getlist("Set-Cookie"):
        if i.startswith("kaithem_auth="):
            return i.split("=", 1)[1].split(";")[0].strip('"')
    return ""


def _valid(token: str) -> bool:
    try:
        auth.whoHasToken(token)
        return True
    except KeyError:
        return False


async def test_wrong_password_is_rate_limited(user):
    r = await _login(user, "wrong")
    assert r.headers["Location"] == "/errors/loginerror"
    assert user in weblogin.lockouts

    # Even the right password has to wait now
    r = await _login(user, "right-password")
    assert not _token(r)


async def test_logout_only_affects_one_session(user):
    a = _token(await _login(user, "right-password"))
    b = _token(await _login(user, "right-password"))
    assert a and b and a != b

    c = quart_app.app.test_client()
    await c.post("/login/logout", headers={"Cookie": f"kaithem_auth={a}"})
    assert not _valid(a)
    assert _valid(b)


def test_password_change_ends_sessions(user):
    t = auth.userLogin(user, "right-password")
    assert _valid(t)
    auth.changePassword(user, "other-password")
    assert not _valid(t)
    assert auth.userLogin(user, "right-password") == "failure"
    assert _valid(auth.userLogin(user, "other-password"))


def test_oldest_tokens_are_evicted(user, monkeypatch):
    monkeypatch.setattr(auth, "MAX_TOKENS_PER_USER", 2)
    t = [auth.userLogin(user, "right-password") for _ in range(3)]
    assert [_valid(i) for i in t] == [False, True, True]


async def test_restrict_lan(user):
    auth.setUserSetting(user, "restrict-lan", True)
    r = await _login(user, "right-password", INTERNET)
    assert r.headers["Location"] == "/errors/localonly"
    assert not _token(r)
    assert _token(await _login(user, "right-password", LAN))

    c = quart_app.app.test_client()
    assert (await c.get("/errors/localonly")).status_code == 403

    auth.setUserSetting(user, "restrict-lan", False)
    assert _token(await _login(user, "right-password", INTERNET))


def test_private_ips():
    for i in ("172.17.0.1", "::ffff:172.17.0.1", "::ffff:10.1.1.1"):
        assert util.is_private_ip(i)
    for i in ("172.32.0.1", "", "nonsense", "2001:4860:4860::8888"):
        assert not util.is_private_ip(i)


async def test_raw_config_needs_admin(user, monkeypatch):
    guests = auth_defaults.default_data["groups"]["Guests"]["permissions"]
    assert "view_admin_info" not in guests

    # Existing installs may still grant this, so check with it on
    auth.addGroup("hardening_viewers")
    auth.addGroupPermission("hardening_viewers", "view_admin_info")
    auth.add_user_to_group(user, "hardening_viewers")
    module = "hardening_module"
    monkeypatch.setitem(
        modules_state.ActiveModules,
        module,
        {"cam": {"resource": {"type": "device"}, "device": {"password": "x"}}},
    )
    try:
        t = _token(await _login(user, "right-password"))
        c = quart_app.app.test_client()
        for url in (
            f"/modules/yamldownload/{module}",
            f"/modules/module/{module}/download_resource/cam",
            f"/modules/module/{module}/resource/cam",
        ):
            r = await c.get(url, headers={"Cookie": f"kaithem_auth={t}"})
            assert r.status_code == 302, url
            assert r.headers["Location"].startswith("/login"), url
    finally:
        auth.removeGroup("hardening_viewers")


def test_operator_can_acknowledge_alerts(user):
    auth.addGroup("hardening_operators")
    auth.addGroupPermission("hardening_operators", "acknowledge_alerts")
    a = alerts.Alert("hardening alert")
    try:
        assert not pages.canUserDoThis(a.ackPermissions, user)
        auth.add_user_to_group(user, "hardening_operators")
        assert pages.canUserDoThis(a.ackPermissions, user)
    finally:
        auth.removeGroup("hardening_operators")
        a.close()


def test_artnet_packet():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    s.settimeout(5)
    with core.cl_context:
        u = universes.ArtNetUniverse(
            "hardening_artnet",
            channels=512,
            address=f"127.0.0.1:{s.getsockname()[1]}",
            number=1,
        )
    try:
        u.values[1] = 100
        u.values[2] = 300
        u.values[3] = -5
        u.values[512] = 7
        u.onFrame()
        d = s.recv(2000)
        payload = d[18:]
        assert struct.unpack(">H", d[16:18])[0] == len(payload) == 512
        assert payload[:3] == bytes([100, 255, 0])
        assert payload[511] == 7
    finally:
        with core.cl_context:
            u.close()
        s.close()


def test_enttec_connect_sends_no_stray_levels(monkeypatch):
    written = []

    class FakePort:
        in_waiting = 0

        def __init__(self, *a, **k):
            pass

        def write(self, b):
            written.append(bytes(b))

        def read(self, n):
            return b""

        def close(self):
            pass

    monkeypatch.setattr(universes.serial, "Serial", FakePort)
    with core.cl_context:
        u = universes.EnttecUniverse(
            "hardening_enttec", channels=512, portname="/dev/fake"
        )
    try:
        u.values[1] = 42
        u.values[512] = 9
        u.onFrame()
        written.clear()
        u.sender.reconnect()

        frames = [i for i in written if b"\x7e" in i]
        assert frames
        for f in frames:
            assert f == universes.message(u.values)
            assert f[2:4] == struct.pack("<H", 512)
            assert f[4] == 42 and f[4 + 511] == 9
        # Everything else must be ignored by the adapter
        for i in written:
            assert i in frames or not any(i)
    finally:
        with core.cl_context:
            u.close()


def test_atomic_write_keeps_old_file_on_failure(shm_dir, monkeypatch):
    real = shm_dir / "real.yaml"
    link = shm_dir / "link.yaml"
    real.write_bytes(b"old")
    link.symlink_to(real)

    def fail(*a):
        raise OSError("disk died")

    with monkeypatch.context() as m:
        m.setattr(os, "replace", fail)
        with pytest.raises(OSError):
            fsutil.atomic_write(str(link), b"new")
    assert real.read_bytes() == b"old"
    assert len(os.listdir(shm_dir)) == 2

    fsutil.atomic_write(str(link), b"new")
    assert real.read_bytes() == b"new"
    assert link.is_symlink()


def test_all_files_of_a_resource_are_written(shm_dir, monkeypatch):
    files = {"res.yaml": "a", "res.html": "b"}
    monkeypatch.setattr(modules_state, "serializeResource", lambda *a: files)
    modules_state.writeResource(
        {"resource": {"type": "test"}}, str(shm_dir), "res"
    )
    assert {i.name: i.read_text() for i in shm_dir.iterdir()} == files


def test_old_tag_history_is_deleted():
    fn = os.path.join(directories.vardir, "hardening_history.sqlite")
    h = historian.TagHistorian(fn)
    log = historian.TagLogger.__new__(historian.TagLogger)
    log.h, log.filename, log.chID, log.history_length = h, fn, 1, 3600
    now = time.time()
    con = historian.sqlite3.connect(fn)
    con.executemany(
        "INSERT INTO record VALUES (1,?,1)",
        [(historian.ts_to_iso(now - 7200),)] * 9000
        + [(historian.ts_to_iso(now),)] * 5,
    )
    con.commit()
    log.clearOldData()
    assert con.execute("SELECT count(*) FROM record").fetchone()[0] == 5
    con.close()
    h.flusher.unregister()


class _FakeTileSession:
    requests: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def get(self, url, headers=None):
        self.requests.append((url, headers))

        class R:
            content = b"tile"

            def raise_for_status(self):
                pass

        return R()


async def test_tile_fetch_identifies_and_limits(monkeypatch):
    _FakeTileSession.requests = []
    monkeypatch.setattr(tiles.niquests, "AsyncSession", _FakeTileSession)
    monkeypatch.setattr(tiles, "TILE_FETCH_MAX_WAIT", 0)
    monkeypatch.setattr(
        tiles, "remote_tile_rate_limit", RateLimiter(hz=0.0001, burst=3)
    )

    fetched = 0
    with pytest.raises(tiles.TileRateLimitError):
        for i in range(10):
            await tiles.fetch(f"https://tiles.invalid/{i}")
            fetched += 1

    assert 0 < fetched <= 3
    assert len(_FakeTileSession.requests) == fetched
    for _, headers in _FakeTileSession.requests:
        assert headers["User-Agent"].startswith("KaithemAutomation/")
