import asyncio
import queue

from kaithem.src import quart_app


async def make_client():
    client = quart_app.app.test_client(use_cookies=True)
    x = await client.post(
        "/login/login",
        follow_redirects=True,
        form={
            "username": "admin",  # pragma: allowlist secret
            "password": "test-admin-password",  # pragma: allowlist secret
        },  # pragma: allowlist secret
    )  # pragma: allowlist secret

    assert x.status_code == 200
    return client


async def assert_websocket_closed(connection, *, code=None, timeout=5.0):
    """Assert the server closed ``connection`` without awaiting ``receive()``.

    Quart >= 0.23 no longer surfaces a server-initiated close as an
    exception from ``receive()``: the client's receive queue stays empty,
    so awaiting it hangs forever.  Instead record the ASGI messages the
    app sends and wait for the ``websocket.close`` frame.  Returns that
    close message.
    """
    messages = []
    closed = asyncio.Event()
    original_send = connection._asgi_send

    async def record_send(message):
        messages.append(message)
        if message.get("type") == "websocket.close":
            closed.set()
        await original_send(message)

    connection._asgi_send = record_send
    async with connection:
        await asyncio.wait_for(closed.wait(), timeout=timeout)

    assert connection.accepted is True
    closes = [m for m in messages if m.get("type") == "websocket.close"]
    assert closes, "server never sent a websocket.close frame"
    if code is not None:
        assert closes[0].get("code") == code, closes[0]
    return closes[0]


class JackMidiSender:
    """Tiny test helper that opens a JACK MIDI output port and lets
    the caller push MIDI events through it.

    This replaces the rtmidi2 ``MidiOut`` helper used previously by the
    MIDI tests so the tests no longer depend on python-rtmidi.

    Events are queued and written from inside JACK's process callback,
    which is the only safe place to call ``OwnMidiPort.write_midi_event``.
    """

    def __init__(self, client_name: str, port_name: str):
        import queue

        import jack

        self._queue: queue.Queue[bytes] = queue.Queue()
        # no_start_server: fail fast rather than auto-starting a
        # private jackd (which would not be the PipeWire server the
        # app under test connects to via pw-jack).
        self._client = jack.Client(client_name, no_start_server=True)
        p = self._client.midi_outports.register(port_name)
        assert isinstance(p, jack.OwnMidiPort)
        self._port = p
        self._client.set_process_callback(self._process)
        self._client.activate()

    def _process(self, _frames):
        self._port.clear_buffer()
        while True:
            try:
                event = self._queue.get_nowait()
            except queue.Empty:
                break
            self._port.write_midi_event(0, event)

    def send_message(self, data: bytes | list[int]):
        """Queue a MIDI event for the next JACK process cycle.

        ``data`` may be a ``bytes`` object or any iterable of ints.
        """
        self._queue.put(bytes(data))

    def close(self):
        try:
            self._client.deactivate()
        except Exception:
            pass
        try:
            self._client.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
