# SPDX-License-Identifier: GPL-3.0-or-later
"""Parse and validate ``container-app.toml`` project configs.

Container apps are bridge configs (see
:mod:`cooperskeep_bridge.config`) in ``container_apps`` mode: the
shared parser handles includes, per-file relative path resolution,
``[container.*]`` defaults/references, ``[[main]]`` entries,
fixtures, actions, pages and strict validation -- including the
container-apps rules (no sudo, no bare metal, no shell-evaluated
global env).  This module is the thin container-apps adapter: it
finds the file, wraps bridge errors in :class:`ConfigError`, and
checks ``[[env-config]]`` formats against the known translators.

Example (see the shipped templates)::

    [container.default]
    image = "docker.io/jfxs/devcontainer-uv:0.13.8-001"
    volumes = ["./:/app", "${KAITHEM_CONTAINER_DATA_DIR}:/data"]

    [env]
    UV_PROJECT_ENVIRONMENT = ".venv-${IMAGE_ARCH}"

    [[actions]]
    name = "sync"
    cmd = "uv sync"

    [fixtures.app]
    background = "uv run --offline python main.py"
    ready_wait = "test -f main.py"

    [[main]]
    type = "daemon"
    fixture = "app"

Parsing and validation are kept completely separate from running
anything, so a broken config fails loudly on load instead of at
build time.  There is no legacy format: ``[app]``/``[scripts]``
configs are rejected with a pointer at the offending keys.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from cooperskeep_bridge.config import Config as BridgeConfig
from cooperskeep_bridge.config import (
    ConfigError as BridgeConfigError,
)
from cooperskeep_bridge.config import EnvConfigEntryDef

from .env_config import ENV_FORMATS

#: Name of the config file, relative to the project folder.
CONFIG_FILENAME = "container-app.toml"

#: Variables that may be referenced as ``${NAME}`` in an ``[env]`` value.
PREDEFINED_VARS: tuple[str, ...] = ("IMAGE_ARCH",)

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

#: The parsed config type handed to the runtime (bridge Config).
ContainerAppConfig = BridgeConfig

#: One editable ``[[env-config]]`` entry.
EnvConfigEntry = EnvConfigEntryDef


class ConfigError(ValueError):
    """Raised when a ``container-app.toml`` is missing or invalid."""


def expand_env(value: str, variables: dict[str, str]) -> str:
    """Expand ``${NAME}`` references (only IMAGE_ARCH is predefined)."""

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in variables:
            raise ConfigError(f"Unknown variable '${{{name}}}'")
        return variables[name]

    return _VAR_RE.sub(replace, value)


def _validate_env_formats(config: BridgeConfig) -> None:
    for entry in config.env_config:
        if entry.get("format") not in ENV_FORMATS:
            raise ConfigError(
                f"{CONFIG_FILENAME}: env-config variable "
                f"{entry.get('variable')!r} has unknown format "
                f"{entry.get('format')!r} (known: "
                f"{', '.join(sorted(ENV_FORMATS))})"
            )


def config_path(project_folder: str) -> str:
    """Return the absolute path of the config for a project folder."""
    return os.path.join(os.path.abspath(project_folder), CONFIG_FILENAME)


def load_config(
    project_folder: str, project_name: str | None = None
) -> BridgeConfig:
    """Read and validate ``container-app.toml`` from a project folder.

    ``project_name`` always wins when given: container apps
    programmatically know their instance/app name and never expect
    it in the file.
    """
    path = Path(config_path(project_folder))
    if not path.is_file():
        raise ConfigError(f"No {CONFIG_FILENAME} in the project folder")
    try:
        config = BridgeConfig(
            path, mode="container_apps", project_name=project_name
        )
    except BridgeConfigError as exc:
        raise ConfigError(f"{CONFIG_FILENAME}: {exc}") from exc
    _validate_env_formats(config)
    return config


def parse_config(
    raw: object,
    project_folder: str = ".",
    project_name: str | None = None,
) -> BridgeConfig:
    """Validate an already-parsed TOML table (unit tests, no disk)."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{CONFIG_FILENAME}: top level must be a table")
    try:
        config = BridgeConfig.from_raw(
            raw,
            Path(project_folder),
            mode="container_apps",
            project_name=project_name,
        )
    except BridgeConfigError as exc:
        raise ConfigError(f"{CONFIG_FILENAME}: {exc}") from exc
    _validate_env_formats(config)
    return config
