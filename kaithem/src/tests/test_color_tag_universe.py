# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for ``ColorTagUniverse`` and color-device discovery.

A ``ColorTagUniverse`` bridges one RGB fixture to a device's color
(price) tagpair: each frame it turns the fixture's red/green/blue
channel values into an HTML color and writes it to the tag, telling
the bulb's fade-duration tag how long the fade should take when the
device has one.  Discovery (``cl_discover_color_tag_devices``) builds
one universe per device that exposes a ``color``-subtype tag.

Tags and devices are fakes with the same shapes the real ones have
(callable tag objects with ``name``/``subtype``/``value``, a device
namespace whose values expose a ``tagpoints`` dict); everything else
— the universe, its fixture, the frame conversion — is the real code.
"""

from __future__ import annotations

import time
import uuid


class FakeTag:
    """Callable stand-in for a device tagpoint."""

    def __init__(self, name: str, subtype: str = ""):
        self.name = name
        self.subtype = subtype
        self.value: object = ""
        self.calls: list[tuple] = []

    def __call__(self, value, timestamp=None, annotation=None):
        self.calls.append((value, timestamp, annotation))
        self.value = value


class FakeDevice:
    def __init__(self, tagpoints: dict):
        self.tagpoints = tagpoints


class FakeDevices:
    """``devices.all_devices`` stand-in: iterable of names + getitem."""

    def __init__(self, devices: dict):
        self._devices = devices

    def __iter__(self):
        return iter(self._devices)

    def __getitem__(self, name):
        return self._devices[name]


def _stem() -> str:
    return "ctu" + uuid.uuid4().hex[:8]


def _make_universe(name: str, with_fade: bool):
    from kaithem.src.chandler import universes

    tag = FakeTag(f"/devices/{name}.color", subtype="color")
    fade = (
        FakeTag(f"/devices/{name}.fade", subtype="light_fade_duration")
        if with_fade
        else None
    )
    universe = universes.ColorTagUniverse(name, tag, fade)
    return universe, tag, fade


def test_color_tag_universe_without_fade_tag_uses_local_fading():
    from kaithem.src.chandler import universes

    name = _stem()
    universe, tag, _fade = _make_universe(name, with_fade=False)
    try:
        assert universe.local_fading is True
        assert universe.fadeTag is None
        assert universe.tag is tag
        assert universe.count == 4
        assert len(universe.values) == 4
        assert universe.f.name == name + ".rgb"
        assert universes._universes[name]() is universe
    finally:
        universe.close()


def test_color_tag_universe_with_fade_tag_disables_local_fading():
    name = _stem()
    universe, _tag, fade = _make_universe(name, with_fade=True)
    try:
        assert universe.local_fading is False
        assert universe.fadeTag is fade
    finally:
        universe.close()


def test_color_tag_universe_onframe_sends_html_color():
    name = _stem()
    universe, tag, _fade = _make_universe(name, with_fade=False)
    try:
        universe.values[1] = 255  # red
        universe.values[2] = 0  # green
        universe.values[3] = 0  # blue
        universe._onFrame()

        assert len(tag.calls) == 1
        value, _timestamp, annotation = tag.calls[0]
        assert value == "#ff0000"
        assert annotation == "Chandler"
        assert universe.lastColor == "#ff0000"
    finally:
        universe.close()


def test_color_tag_universe_onframe_dedupes_unchanged_color():
    name = _stem()
    universe, tag, _fade = _make_universe(name, with_fade=False)
    try:
        universe.values[1] = 255
        universe._onFrame()
        # Same frame again: neither the color nor the tag value changed,
        # so the bulb must not be written to twice.
        universe._onFrame()
        assert len(tag.calls) == 1

        universe.values[2] = 128  # green joins in -> new color
        universe._onFrame()
        assert len(tag.calls) == 2
        assert tag.calls[1][0] != tag.calls[0][0]
        assert universe.lastColor == tag.calls[1][0]
    finally:
        universe.close()


def test_color_tag_universe_fade_tag_gets_remaining_fade_time():
    name = _stem()
    universe, tag, fade = _make_universe(name, with_fade=True)
    assert fade is not None
    try:
        universe.fadeEndTime = time.time() + 2.0
        universe.interpolationTime = 0.5
        universe.values[1] = 255
        universe._onFrame()

        assert len(fade.calls) == 1
        duration, _timestamp, annotation = fade.calls[0]
        # max(fadeEndTime - now, interpolationTime, 0) rounded to 1/20s.
        assert 1.9 < duration <= 2.0
        assert annotation == "Chandler"

        # The fade tag is only written alongside an actual color change.
        universe._onFrame()
        assert len(fade.calls) == 1
        assert len(tag.calls) == 1
    finally:
        universe.close()


def test_color_tag_universe_onframe_via_worker():
    """``onFrame`` dispatches through the worker pool under the lock."""
    name = _stem()
    universe, tag, _fade = _make_universe(name, with_fade=False)
    try:
        universe.values[3] = 255  # blue
        universe.onFrame()
        deadline = time.time() + 5
        while not tag.calls and time.time() < deadline:
            time.sleep(0.05)
        assert len(tag.calls) == 1
        assert tag.calls[0][0] == "#0000ff"
    finally:
        universe.close()


def _discover(monkeypatch, devices: dict) -> None:
    from kaithem.src.chandler import universes

    monkeypatch.setattr(
        universes.devices, "all_devices", FakeDevices(devices)
    )
    universes.cl_discover_color_tag_devices()


def _close_discovered() -> None:
    from kaithem.src.chandler import universes

    for universe in list(universes.colorTagDeviceUniverses.values()):
        universe.close()
    universes.colorTagDeviceUniverses = {}


def test_discover_creates_universe_for_color_device(monkeypatch):
    from kaithem.src.chandler import universes

    dev = _stem()
    color = FakeTag(f"/devices/{dev}.color", subtype="color")
    fade = FakeTag(
        f"/devices/{dev}.fade", subtype="light_fade_duration"
    )
    device = FakeDevice(
        {color.name: color, fade.name: fade}
    )
    try:
        _discover(monkeypatch, {dev: device})

        assert dev in universes.colorTagDeviceUniverses
        universe = universes.colorTagDeviceUniverses[dev]
        assert isinstance(universe, universes.ColorTagUniverse)
        assert universe.tag is color
        assert universe.fadeTag is fade
        assert universes.addedTags[color.name] is True
        assert universes.addedTags[fade.name] is True
    finally:
        _close_discovered()
        universes.addedTags.pop(color.name, None)
        universes.addedTags.pop(fade.name, None)


def test_discover_skips_device_without_color_tag(monkeypatch):
    dev = _stem()
    other = FakeTag(f"/devices/{dev}.power", subtype="switch")
    device = FakeDevice({other.name: other})
    try:
        _discover(monkeypatch, {dev: device})
        from kaithem.src.chandler import universes

        assert dev not in universes.colorTagDeviceUniverses
    finally:
        _close_discovered()


def test_discover_reuses_existing_universe(monkeypatch):
    from kaithem.src.chandler import universes

    dev = _stem()
    color = FakeTag(f"/devices/{dev}.color", subtype="color")
    device = FakeDevice({color.name: color})
    try:
        _discover(monkeypatch, {dev: device})
        first = universes.colorTagDeviceUniverses[dev]

        _discover(monkeypatch, {dev: device})
        second = universes.colorTagDeviceUniverses[dev]

        assert first is second
    finally:
        _close_discovered()
        universes.addedTags.pop(color.name, None)


def test_discover_names_subdevice_universes(monkeypatch):
    """Tags under ``/devices/<dev>/<sub>.color`` get ``dev.sub`` universes."""
    from kaithem.src.chandler import universes

    dev = _stem()
    color = FakeTag(f"/devices/{dev}/lamp.color", subtype="color")
    device = FakeDevice({color.name: color})
    try:
        _discover(monkeypatch, {dev: device})

        expected = f"{dev}.lamp"
        assert expected in universes.colorTagDeviceUniverses
        assert universes.colorTagDeviceUniverses[expected].tag is color
    finally:
        _close_discovered()
        universes.addedTags.pop(color.name, None)


def test_on_add_tag_ignores_unrelated_tags(monkeypatch):
    from kaithem.src.chandler import universes

    dev = _stem()
    color = FakeTag(f"/devices/{dev}.color", subtype="color")
    device = FakeDevice({color.name: color})
    monkeypatch.setattr(
        universes.devices, "all_devices", FakeDevices({dev: device})
    )
    try:
        universes.onAddTag(None, "/system/some_unrelated_tag")
        assert dev not in universes.colorTagDeviceUniverses

        universes.onAddTag(None, color.name)
        assert dev in universes.colorTagDeviceUniverses
    finally:
        _close_discovered()
        universes.addedTags.pop(color.name, None)
