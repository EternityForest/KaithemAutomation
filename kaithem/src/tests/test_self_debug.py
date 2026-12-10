# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the self-debug route and its websocket lifecycle.

The real debugger is never started here.  A stub proxy stands in for the
process-wide one, so these tests cover the ``self_debug`` gating and the
arm-on-connect / detach-on-disconnect contract the websocket handler
drives without touching debugpy.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from kaithem.src import config, quart_app
from kaithem.src.plugins.CorePluginTextEditor import self_debug

from .helpers import assert_websocket_closed, make_client


class _StubProxy:
    """Records the calls the websocket handler makes on the real proxy."""

    def __init__(self) -> None:
        self.armed = False
        self.arm_calls = 0
        self.detach_calls = 0
        self.acquire_calls = 0
        self.release_calls = 0
        self.received: list[tuple[str, int]] = []
        self.received_event = asyncio.Event()
        self._gen = 0

    def arm(self, owner_gen=None) -> int:
        self.arm_calls += 1
        self.armed = True
        return 12345

    def detach_if_owner(self, gen) -> None:
        self.detach_calls += 1
        self.armed = False

    def acquire_browser(self, loop, queue) -> int:
        self.acquire_calls += 1
        self._gen += 1
        return self._gen

    def release_browser(self, gen) -> None:
        self.release_calls += 1

    def from_browser(self, text: str, gen: int) -> None:
        self.received.append((text, gen))
        self.received_event.set()


@pytest.fixture
def stub_proxy(monkeypatch):
    """Install a stub proxy and neutralise the debugpy main-thread tweak."""
    monkeypatch.setitem(config.config, "self_debug", True)
    stub = _StubProxy()
    monkeypatch.setattr(self_debug, "get_proxy", lambda: stub)
    monkeypatch.setattr(
        self_debug, "disable_main_thread_tracing", lambda _loop: None
    )
    return stub


async def test_self_debug_route_is_hidden_when_disabled(monkeypatch):
    monkeypatch.setitem(config.config, "self_debug", False)
    client = await make_client()
    response = await client.get("/text-editor-plugin/self-debug")
    assert response.status_code == 404


async def test_self_debug_route_redirects_guests_to_login(monkeypatch):
    monkeypatch.setitem(config.config, "self_debug", False)
    client = quart_app.app.test_client(use_cookies=True)
    response = await client.get("/text-editor-plugin/self-debug")
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


async def test_self_debug_socket_refuses_when_disabled(monkeypatch):
    monkeypatch.setitem(config.config, "self_debug", False)
    client = await make_client()
    await assert_websocket_closed(
        client.websocket("/text-editor-plugin/self-debug-ws"), code=4004
    )


async def test_self_debug_socket_arms_on_connect_and_detaches(stub_proxy):
    client = await make_client()
    async with client.websocket("/text-editor-plugin/self-debug-ws") as ws:
        await ws.send('{"seq": 1, "type": "request", "command": "threads"}')
        # Wait until the handler has bridged the message, so the assertions
        # below do not race the server task.
        await asyncio.wait_for(stub_proxy.received_event.wait(), 5)

    # The link is armed on connect and fully torn down on disconnect, so the
    # next session can attach again.
    assert stub_proxy.arm_calls == 1
    assert stub_proxy.acquire_calls == 1
    assert stub_proxy.release_calls == 1
    assert stub_proxy.detach_calls == 1
    assert stub_proxy.received == [
        ('{"seq": 1, "type": "request", "command": "threads"}', 1)
    ]
    assert not stub_proxy.armed


async def test_self_debug_socket_can_reconnect(stub_proxy):
    # The regression this guards against: the proxy must accept more than one
    # connection over its lifetime, arming and detaching each time.
    client = await make_client()
    for _ in range(3):
        async with client.websocket("/text-editor-plugin/self-debug-ws") as ws:
            await ws.send('{"seq": 1, "type": "request", "command": "threads"}')
            await asyncio.wait_for(stub_proxy.received_event.wait(), 5)
            stub_proxy.received_event.clear()

    assert stub_proxy.arm_calls == 3
    assert stub_proxy.acquire_calls == 3
    assert stub_proxy.release_calls == 3
    assert stub_proxy.detach_calls == 3
    assert not stub_proxy.armed


async def test_proxy_newer_browser_takes_over_and_stale_ops_ignored():
    # Exercised against the real proxy (no debugpy needed): a newer browser
    # supersedes the older one, and the older one's cleanup cannot clobber the
    # live session.
    proxy = self_debug.SelfDebugProxy()
    loop = asyncio.get_running_loop()
    q1: asyncio.Queue = asyncio.Queue()
    q2: asyncio.Queue = asyncio.Queue()

    g1 = proxy.acquire_browser(loop, q1)
    g2 = proxy.acquire_browser(loop, q2)
    assert g2 > g1

    # The older browser is told to close; the newer one is not.
    await asyncio.sleep(0)
    assert q1.get_nowait() is None
    assert q2.empty()

    # A stale session's release must not clear the live browser.
    proxy.release_browser(g1)
    assert proxy._browser_queue is q2
    # The live session's release does clear it.
    proxy.release_browser(g2)
    assert proxy._browser_queue is None


async def test_proxy_refuses_pause_with_an_error():
    # Pausing suspends every thread, including the event loop, which would
    # freeze the server.  The proxy must refuse it instead of forwarding it.
    proxy = self_debug.SelfDebugProxy()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    gen = proxy.acquire_browser(loop, queue)

    proxy.from_browser(
        json.dumps({"seq": 7, "type": "request", "command": "pause"}), gen
    )
    await asyncio.sleep(0)

    response = json.loads(queue.get_nowait())
    assert response["type"] == "response"
    assert response["request_seq"] == 7
    assert response["command"] == "pause"
    assert response["success"] is False
    assert "Pause is not supported" in response["message"]
