# SPDX-License-Identifier: GPL-3.0-or-later
"""Process a ``container`` spec dict into podman flags/options.

This is the reusable core shared by the bridge engine (raw ``podman``
CLI in the user's environment) and container apps (``podman_util``):
both call :func:`process_container` with the already default-merged
spec from :mod:`cooperskeep_bridge.config` and get back a
:class:`ProcessedContainer` carrying both the raw CLI flags and the
``podman_util.run_container`` keyword options.

The spec is an almost-subset of docker compose service syntax::

    [container.default]
    image = "docker.io/library/alpine:3.20"
    ephemeral = true
    network_mode = "host"
    volumes = ["./data:/data:ro", "cache:/cache"]
    ports = ["8080:80"]
    cap_add = ["SYS_PTRACE"]
    group_add = ["video"]
    [container.default.ulimit]
    nofile = 4096
    [container.default.environment]
    FOO = "${HOME}/foo"

Deliberately unsupported (rejected by config validation, never
emitted here): ``privileged``, pid mapping, running as an unusual
user.  Containers run as the host user (uid/gid passthrough).

Environment values get ``${VAR}``/``$VAR`` expanded from the *host*
environment at processing time -- no shell is involved, so a value
cannot execute anything.  ``$$`` is a literal ``$``.  Unknown
variables are an error, never silently empty.
"""

from __future__ import annotations

import grp
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from collections.abc import Mapping

PROJECT_ENV_VAR = "COOPERSKEEP_BRIDGE_PROJECT"

_ENV_VAR_RE = re.compile(
    r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)"
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_UNSANITARY_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class ContainerError(ValueError):
    """A container spec cannot be processed on this host."""


class ContainerSpec(TypedDict, total=False):
    """One node/file-level container dict (defaults already merged)."""

    image: str
    name: str
    ephemeral: bool
    network_mode: str
    network: str  # alias for network_mode
    volumes: list[str | dict]
    ports: list[str | int | dict]
    cap_add: list[str]
    ulimit: dict | list
    group_add: list[str | int]
    environment: dict[str, str | None]
    working_dir: str


CONTAINER_KEYS = {
    "image",
    "name",
    "ephemeral",
    "network_mode",
    "network",
    "volumes",
    "ports",
    "cap_add",
    "ulimit",
    "group_add",
    "environment",
    "working_dir",
}


def expand_host_env(
    value: str, host_env: Mapping[str, str], where: str = "value"
) -> str:
    """Expand ``${VAR}``/``$VAR`` in *value* from *host_env* only."""

    def replace(match: re.Match[str]) -> str:
        if match.group(0) == "$$":
            return "$"
        name = match.group(1) or match.group(2)
        if name not in host_env:
            raise ContainerError(
                f"{where}: unknown host variable '${{{name}}}' "
                f"(value: {value!r})"
            )
        return host_env[name]

    return _ENV_VAR_RE.sub(replace, value)


def project_name_for(
    root: Path,
    explicit: str | None = None,
    host_env: Mapping[str, str] | None = None,
) -> str:
    """Project name: explicit > ``$COOPERSKEEP_BRIDGE_PROJECT`` > folder.

    The folder fallback strips a trailing ``.d`` or ``-d``
    (Kaithem resource folders are named ``<resource>.d``).
    """
    if explicit and explicit.strip():
        return explicit.strip()
    env = os.environ if host_env is None else host_env
    from_env = (env.get(PROJECT_ENV_VAR) or "").strip()
    if from_env:
        return from_env
    name = root.name
    for suffix in (".d", "-d"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name or "project"


def derive_container_name(project_name: str, node_name: str) -> str:
    """Default container name: ``<project>-<node>``, sanitized.

    Only used when no image is available to key on; see
    :func:`derive_shared_container_name`.
    """
    parts = [
        _UNSANITARY_RE.sub("-", part).strip("-._")
        for part in (project_name, node_name)
    ]
    cleaned = "-".join(part for part in parts if part)
    if not cleaned:
        raise ContainerError("cannot derive a container name")
    return cleaned[:128].rstrip("-._")


def derive_shared_container_name(project_name: str, image: str) -> str:
    """Default shared-container name for a project+image.

    Every node in a project that uses the same image shares one
    container (one writable layer), so an install performed by one
    node -- ``uv sync`` writing ``.venv`` into the project folder,
    say -- is visible to the next.  The image is hashed because
    names cannot carry ``:``/``/`` and must stay short; differing
    specs under one name are still caught by ``spec_key`` checks.
    """
    slug = _UNSANITARY_RE.sub("-", project_name).strip("-._") or "project"
    digest = hashlib.sha256(image.encode("utf-8")).hexdigest()[:12]
    return f"{slug}-{digest}"[:128].rstrip("-._")


def validate_container_name(name: str, where: str = "container.name") -> str:
    name = name.strip()
    if not _CONTAINER_NAME_RE.match(name) or len(name) > 128:
        raise ContainerError(f"{where}: invalid container name {name!r}")
    return name


@dataclass
class ProcessedContainer:
    """A container spec resolved against one host."""

    image: str
    name: str
    ephemeral: bool = False
    network_mode: str | None = None
    mounts: list[str] = field(default_factory=list)  # --mount specs
    bind_sources: list[str] = field(default_factory=list)  # host bind paths
    publish: list[str] = field(default_factory=list)  # --publish specs
    cap_add: list[str] = field(default_factory=list)
    ulimits: list[str] = field(default_factory=list)  # --ulimit values
    group_add: list[str] = field(default_factory=list)  # numeric GIDs
    environment: dict[str, str] = field(default_factory=dict)
    working_dir: str | None = None

    def spec_key(self) -> tuple:
        """Identity for shared-instance mismatch checks (env excluded:
        a passthrough host-env snapshot legitimately drifts)."""
        return (
            self.image,
            self.name,
            self.ephemeral,
            self.network_mode,
            tuple(self.mounts),
            tuple(self.publish),
            tuple(self.cap_add),
            tuple(self.ulimits),
            tuple(self.group_add),
            self.working_dir,
        )

    def cli_flags(
        self, uid: int | None = None, gid: int | None = None
    ) -> list[str]:
        """Raw ``podman run`` flags (before image/entrypoint/args)."""
        flags: list[str] = ["--name", self.name]
        if self.ephemeral:
            flags.append("--rm")
        if self.network_mode:
            flags += ["--network", self.network_mode]
        for mount in self.mounts:
            flags += ["--mount", mount]
        for published in self.publish:
            flags += ["--publish", published]
        for cap in self.cap_add:
            flags += ["--cap-add", cap]
        for ulimit in self.ulimits:
            flags += ["--ulimit", ulimit]
        for group in self.group_add:
            flags += ["--group-add", group]
        for key, value in self.environment.items():
            flags += ["--env", f"{key}={value}"]
        if self.working_dir:
            flags += ["--workdir", self.working_dir]
        if uid is None and hasattr(os, "geteuid") and os.geteuid() != 0:
            uid = os.getuid()
            gid = os.getgid()
        if uid is not None and gid is not None:
            flags += ["--userns=keep-id", "--user", f"{uid}:{gid}"]
        return flags

    def podman_util_options(self, default_workdir: str | None = None) -> dict:
        """Keyword arguments for ``podman_util.run_container``."""
        return {
            "image": self.image,
            "name": self.name,
            "mounts": list(self.mounts),
            "publish": list(self.publish),
            "network": self.network_mode,
            "env": dict(self.environment),
            "cap_add": list(self.cap_add),
            "ulimits": list(self.ulimits),
            "group_add": list(self.group_add),
            "workdir": self.working_dir or default_workdir or "/",
            "keep_user": True,
            "remove_on_exit": self.ephemeral,
        }


def _resolve_group(entry: str | int, groups: Mapping[str, int] | None) -> str:
    text = str(entry).strip()
    if text.isdigit():
        return text
    if groups is not None:
        gid = groups.get(text)
        if gid is None:
            raise ContainerError(f"group_add: unknown host group {text!r}")
        return str(gid)
    try:
        return str(grp.getgrnam(text).gr_gid)
    except KeyError:
        raise ContainerError(
            f"group_add: unknown host group {text!r}"
        ) from None


def _parse_port(entry: str | int | dict, where: str) -> str:
    protocol = ""
    if isinstance(entry, dict):
        unknown = set(entry) - {"target", "published", "host_ip", "protocol"}
        if unknown:
            raise ContainerError(
                f"{where}: unknown port keys {sorted(unknown)}"
            )
        target = entry.get("target")
        published = entry.get("published")
        host_ip = entry.get("host_ip", "")
        protocol = str(entry.get("protocol", "") or "")
        parts = [
            str(p)
            for p in (host_ip, published, target)
            if p != "" and p is not None
        ]
        spec = ":".join(parts)
    elif isinstance(entry, int):
        if isinstance(entry, bool):
            raise ContainerError(f"{where}: invalid port {entry!r}")
        spec = str(entry)
    else:
        spec = str(entry).strip()
        if "/" in spec:
            spec, _, protocol = spec.rpartition("/")
    if protocol and protocol not in ("tcp", "udp", "sctp"):
        raise ContainerError(f"{where}: invalid port protocol {protocol!r}")
    fields = spec.split(":")
    if not (1 <= len(fields) <= 3) or any(not f for f in fields):
        raise ContainerError(f"{where}: invalid port {entry!r}")
    for numeric in fields[-2:] if len(fields) > 1 else fields:
        # A leading IP field (3-part form) is not numeric-checked.
        pass
    numeric_fields = fields if len(fields) < 3 else fields[1:]
    for numeric in numeric_fields:
        if not numeric.isdigit() or not (1 <= int(numeric) <= 65535):
            raise ContainerError(f"{where}: invalid port {entry!r}")
    return f"{spec}/{protocol}" if protocol else spec


def _parse_ulimits(spec: dict | list, where: str) -> list[str]:
    out: list[str] = []
    if isinstance(spec, list):
        for entry in spec:
            text = str(entry).strip()
            if "=" not in text:
                raise ContainerError(
                    f"{where}: ulimit entries must look like "
                    f"'nofile=1024:1024', got {entry!r}"
                )
            out.append(text)
        return out
    for name, value in spec.items():
        if isinstance(value, dict):
            unknown = set(value) - {"soft", "hard"}
            if unknown:
                raise ContainerError(
                    f"{where}: ulimit {name} unknown keys {sorted(unknown)}"
                )
            soft = value.get("soft")
            hard = value.get("hard", soft)
            if soft is None:
                raise ContainerError(f"{where}: ulimit {name} needs soft=")
            out.append(f"{name}={soft}:{hard}")
        elif isinstance(value, int) and not isinstance(value, bool):
            out.append(f"{name}={value}")
        else:
            raise ContainerError(
                f"{where}: ulimit {name} must be an int or "
                "{soft=, hard=} table"
            )
    return out


def _is_path_source(source: str) -> bool:
    return source.startswith(("/", "~", ".")) or "/" in source


def _parse_volume(
    entry: str | dict,
    where: str,
    host_env: Mapping[str, str],
    base_dir: str | None,
) -> tuple[str, str | None]:
    """Return (--mount spec, host bind source or None)."""
    read_only = False
    if isinstance(entry, dict):
        unknown = set(entry) - {"type", "source", "target", "read_only"}
        if unknown:
            raise ContainerError(
                f"{where}: unknown volume keys {sorted(unknown)}"
            )
        vtype = str(entry.get("type", "volume"))
        source = entry.get("source")
        target = str(entry.get("target", "")).strip()
        read_only = bool(entry.get("read_only", False))
        if not target.startswith("/"):
            raise ContainerError(
                f"{where}: volume target must be absolute, got {target!r}"
            )
        if vtype == "tmpfs":
            return (f"type=tmpfs,dst={target}", None)
        if vtype not in ("bind", "volume"):
            raise ContainerError(f"{where}: unsupported volume type {vtype!r}")
        if source is None:
            return (f"type=volume,dst={target}", None)
        source = expand_host_env(str(source), host_env, f"{where} source")
        if vtype == "bind" or _is_path_source(str(source)):
            host = _host_bind_path(str(source), where, base_dir)
            mount = f"type=bind,src={host},dst={target}"
            return (mount + (",readonly" if read_only else ""), host)
        mount = f"type=volume,src={source},dst={target}"
        return (mount + (",readonly" if read_only else ""), None)

    text = str(entry).strip()
    parts = text.split(":")
    if len(parts) == 1:
        target = parts[0]
        if not target.startswith("/"):
            raise ContainerError(
                f"{where}: anonymous volume must be an absolute "
                f"container path, got {text!r}"
            )
        return (f"type=volume,dst={target}", None)
    source = expand_host_env(parts[0], host_env, f"{where} source")
    target = parts[1].strip()
    options = parts[2] if len(parts) > 2 else ""
    if not target.startswith("/"):
        raise ContainerError(
            f"{where}: volume target must be absolute, got {target!r}"
        )
    read_only = any(
        opt in ("ro", "readonly") for opt in re.split(r"[,:]", options) if opt
    )
    if _is_path_source(source):
        host = _host_bind_path(source, where, base_dir)
        mount = f"type=bind,src={host},dst={target}"
        return (mount + (",readonly" if read_only else ""), host)
    mount = f"type=volume,src={source},dst={target}"
    return (mount + (",readonly" if read_only else ""), None)


def _host_bind_path(source: str, where: str, base_dir: str | None) -> str:
    path = Path(source).expanduser()
    if not path.is_absolute():
        if base_dir is None:
            raise ContainerError(
                f"{where}: relative bind source {source!r} needs a "
                "base directory (config loading resolves these "
                "against the file that declared them)"
            )
        path = Path(base_dir) / path
    return str(path.resolve())


def process_container(
    spec: dict,
    *,
    project_name: str,
    node_name: str,
    host_env: Mapping[str, str] | None = None,
    base_dir: str | None = None,
    groups: Mapping[str, int] | None = None,
    passthrough_env: bool = False,
    extra_volumes: list[str] | None = None,
    extra_environment: dict[str, str] | None = None,
    default_network: str | None = None,
    default_workdir: str | None = None,
) -> ProcessedContainer:
    """Resolve one merged container spec against this host.

    ``spec`` must already have ``[container.default]`` merged in and
    string references resolved (config loading does that).  Relative
    bind sources resolve against ``base_dir`` (config loading already
    absolutized them per-file; this is the standalone fallback).
    """
    env = dict(os.environ if host_env is None else host_env)
    where = f"container for {node_name}"
    unknown = set(spec) - CONTAINER_KEYS
    if unknown:
        raise ContainerError(f"{where}: unknown keys {sorted(unknown)}")
    image_raw = spec.get("image")
    if not isinstance(image_raw, str) or not image_raw.strip():
        raise ContainerError(f"{where}: image= is required")
    image = expand_host_env(image_raw.strip(), env, f"{where} image")

    name_raw = spec.get("name")
    if name_raw is not None:
        name = validate_container_name(
            expand_host_env(str(name_raw), env, f"{where} name")
        )
    else:
        # No explicit name: one shared container per project+image,
        # regardless of which node (fixture/action/group) asks.
        name = derive_shared_container_name(project_name, image)

    ephemeral = spec.get("ephemeral", False)
    if not isinstance(ephemeral, bool):
        raise ContainerError(f"{where}: ephemeral= must be a bool")

    network_mode = spec.get("network_mode") or spec.get("network")
    if network_mode is not None:
        network_mode = expand_host_env(
            str(network_mode), env, f"{where} network_mode"
        )
    else:
        network_mode = default_network

    mounts: list[str] = []
    bind_sources: list[str] = []
    volumes = list(spec.get("volumes") or []) + list(extra_volumes or [])
    for entry in volumes:
        if not isinstance(entry, (str, dict)):
            raise ContainerError(f"{where}: invalid volume {entry!r}")
        mount, host = _parse_volume(entry, where, env, base_dir)
        mounts.append(mount)
        if host is not None:
            bind_sources.append(host)

    publish: list[str] = []
    for entry in spec.get("ports") or []:
        if not isinstance(entry, (str, int, dict)) or isinstance(entry, bool):
            raise ContainerError(f"{where}: invalid port {entry!r}")
        publish.append(_parse_port(entry, where))

    cap_add = [str(c).strip() for c in (spec.get("cap_add") or [])]
    if any(not c for c in cap_add):
        raise ContainerError(f"{where}: cap_add entries must not be empty")

    ulimits = (
        _parse_ulimits(spec.get("ulimit") or {}, where)
        if spec.get("ulimit") is not None
        else []
    )
    group_add = [
        _resolve_group(entry, groups) for entry in (spec.get("group_add") or [])
    ]

    environment: dict[str, str] = dict(env) if passthrough_env else {}
    for key, value in (spec.get("environment") or {}).items():
        if not _ENV_NAME_RE.match(str(key)):
            raise ContainerError(f"{where}: invalid environment name {key!r}")
        if value is None:
            if key not in env:
                raise ContainerError(
                    f"{where}: environment {key} passes through a host "
                    "variable that is not set"
                )
            environment[str(key)] = env[key]
        else:
            environment[str(key)] = expand_host_env(
                str(value), env, f"{where} environment.{key}"
            )
    for key, value in (extra_environment or {}).items():
        environment[str(key)] = str(value)

    working_dir = spec.get("working_dir")
    if working_dir is not None:
        working_dir = expand_host_env(
            str(working_dir), env, f"{where} working_dir"
        )
        if not working_dir.startswith("/"):
            raise ContainerError(
                f"{where}: working_dir must be absolute, got {working_dir!r}"
            )
    elif default_workdir is not None:
        working_dir = default_workdir

    return ProcessedContainer(
        image=image,
        name=name,
        ephemeral=ephemeral,
        network_mode=network_mode,
        mounts=mounts,
        bind_sources=bind_sources,
        publish=publish,
        cap_add=cap_add,
        ulimits=ulimits,
        group_add=group_add,
        environment=environment,
        working_dir=working_dir,
    )
