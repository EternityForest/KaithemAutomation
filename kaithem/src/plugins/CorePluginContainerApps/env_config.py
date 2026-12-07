# SPDX-License-Identifier: GPL-3.0-or-later
"""Resolve and enumerate the values of ``[[env-config]]`` entries.

A container app may declare named config options in its
``container-app.toml``::

    [[env-config]]
    title = "upload port"
    variable = "UPLOAD_PORT"
    format = "serial"
    default = ""

Each entry becomes an environment variable for every command the app runs.
Instances may override an entry without touching the app itself.

:data:`ENV_FORMATS` maps a format name to a translator.  A translator takes
the raw stored value and the entire entry (including a ``_base_dir`` key
naming the app or instance ``.d`` directory) and returns the environment
value to use.

The option listers at the bottom feed the admin page's pickers.  They are
best effort: a machine without Bluetooth, PortAudio or pyserial yields an
empty list instead of breaking the page.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any, Final

import structlog

logger = structlog.get_logger(__name__)

#: A translator turns a raw value plus its whole definition into an env value.
FormatTranslator = Callable[[str, Mapping[str, Any]], str]


def _pass_through(value: str, definition: Mapping[str, Any]) -> str:
    return value or ""


def _translate_file(value: str, definition: Mapping[str, Any]) -> str:
    """Resolve a file path against the app or instance ``.d`` directory."""
    raw = (value or "").strip()
    if not raw:
        return ""
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        base = str(definition.get("_base_dir") or "")
        if base:
            path = os.path.join(base, path)
    return os.path.normpath(path)


#: Format name -> translator.  Keep this the single source of truth for
#: which formats exist; the config parser validates against it.
ENV_FORMATS: Final[dict[str, FormatTranslator]] = {
    "text": _pass_through,
    "serial": _pass_through,
    "file": _translate_file,
    "bt-device": _pass_through,
    "enum": _pass_through,
    "portaudio-input": _pass_through,
    "portaudio-output": _pass_through,
}


def resolve_env_config(
    entries: list[Mapping[str, Any]],
    values: Mapping[str, str] | None,
    base_dir: str,
) -> dict[str, str]:
    """Return the environment for a set of ``[[env-config]]`` entries.

    A stored value wins over the entry's ``default``.  Every entry is
    emitted, even when its resolved value is empty, so a script can rely
    on the variable existing.
    """
    stored = values or {}
    env: dict[str, str] = {}
    for entry in entries:
        variable = str(entry.get("variable") or "")
        if not variable:
            continue
        raw = stored.get(variable)
        if raw is None:
            raw = str(entry.get("default") or "")
        translator = ENV_FORMATS.get(str(entry.get("format") or ""))
        definition = {**entry, "_base_dir": base_dir}
        if translator is None:
            env[variable] = raw
        else:
            env[variable] = translator(raw, definition)
    return env


def validate_value(entry: Mapping[str, Any], value: str) -> None:
    """Raise ``ValueError`` when a value is invalid for its format.

    An empty value always means "use the default", so it is accepted.
    """
    if value == "":
        return
    if entry.get("format") == "enum":
        options = list(entry.get("options") or [])
        if value not in options:
            raise ValueError(
                f"{value!r} is not one of the allowed options: "
                f"{', '.join(options)}"
            )


# -- Option listers -----------------------------------------------------


def _serial_by_path() -> list[dict[str, str]]:
    directory = "/dev/serial/by-path"
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    return [
        {"value": os.path.join(directory, name), "label": name}
        for name in names
    ]


def list_serial_ports() -> list[dict[str, str]]:
    """Serial ports as ``[{"value", "label"}]`` for a datalist."""
    try:
        import serial.tools.list_ports
    except Exception:
        logger.warning("pyserial is unavailable; no serial ports listed")
        return _serial_by_path()
    options: list[dict[str, str]] = []
    try:
        ports = list(serial.tools.list_ports.comports())
    except Exception:
        logger.exception("Failed to enumerate serial ports")
        return _serial_by_path()
    for port in ports:
        device = str(getattr(port, "device", "") or "")
        if not device:
            continue
        description = str(getattr(port, "description", "") or "")
        label = device if not description else f"{device} ({description})"
        options.append({"value": device, "label": label})
    return options or _serial_by_path()


def list_bt_devices() -> list[dict[str, str]]:
    """Paired Bluetooth devices as address/value with a name label."""
    try:
        from kaithem.src.plugins.CorePluginBluetooth import manager

        snapshot = manager.snapshot()
    except Exception:
        logger.warning("Bluetooth manager unavailable; no devices listed")
        return []
    options: list[dict[str, str]] = []
    for device in snapshot.get("devices") or []:
        if not device.get("paired"):
            continue
        address = str(device.get("address") or "")
        if not address:
            continue
        label = (
            str(device.get("alias") or "")
            or str(device.get("name") or "")
            or address
        )
        options.append({"value": address, "label": label})
    return options


def _list_portaudio(channel_key: str) -> list[dict[str, str]]:
    try:
        import sounddevice as sd
    except Exception:
        logger.warning("sounddevice is unavailable; no audio devices listed")
        return []
    try:
        hostapis = sd.query_hostapis()
        devices = sd.query_devices()
    except Exception:
        logger.exception("Failed to enumerate PortAudio devices")
        return []
    options: list[dict[str, str]] = []
    for device in devices:
        try:
            if device.get(channel_key, 0) <= 0:
                continue
        except Exception:
            continue
        name = str(device.get("name", "") or "")
        if not name:
            continue
        hostapi_name = ""
        try:
            hostapi = hostapis[int(device.get("hostapi", -1))]
            hostapi_name = str(hostapi.get("name", "") or "")
        except Exception:
            hostapi_name = ""
        value = f"{hostapi_name}:{name}"
        options.append({"value": value, "label": value})
    return options


def list_portaudio_inputs() -> list[dict[str, str]]:
    return _list_portaudio("max_input_channels")


def list_portaudio_outputs() -> list[dict[str, str]]:
    return _list_portaudio("max_output_channels")


_OPTION_LISTERS: Final[dict[str, Callable[[], list[dict[str, str]]]]] = {
    "serial": list_serial_ports,
    "bt-device": list_bt_devices,
    "portaudio-input": list_portaudio_inputs,
    "portaudio-output": list_portaudio_outputs,
}


def list_options(format: str) -> list[dict[str, str]]:
    """Return the choices a format offers, or ``[]`` when it is static."""
    lister = _OPTION_LISTERS.get(format)
    return lister() if lister is not None else []
