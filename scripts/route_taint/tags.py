# SPDX-License-Identifier: GPL-3.0-or-later
"""Tag names and built-in source/sink/sanitizer tables."""

from __future__ import annotations

from dataclasses import dataclass, field

TAG_ROUTER = "router"
TAG_PUBLIC = "public_endpoint"
TAG_AUTHENTICATOR = "authenticator"
TAG_UNAUTHENTICATED = "unauthenticated"
TAG_ADMIN_ONLY = "admin_only"
TAG_SANITIZER = "sanitizer"
TAG_NO_UNTRUSTED = "no_untrusted"
TAG_RETURNS_UNTRUSTED = "returns_untrusted"

ALL_TAGS = frozenset(
    {
        TAG_ROUTER,
        TAG_PUBLIC,
        TAG_AUTHENTICATOR,
        TAG_UNAUTHENTICATED,
        TAG_ADMIN_ONLY,
        TAG_SANITIZER,
        TAG_NO_UNTRUSTED,
        TAG_RETURNS_UNTRUSTED,
    }
)


@dataclass(frozen=True)
class Tables:
    """Name tables.  Matching is by final dotted component unless a
    full dotted name is given (entries containing ``.`` that are listed
    in ``dotted_*`` sets match the whole dotted name)."""

    # Call names (final component) whose result is tainted.
    returns_untrusted_calls: frozenset[str] = frozenset()
    # Attribute names whose value is tainted (e.g. ``request.args``).
    tainted_attributes: frozenset[str] = frozenset()
    # Full dotted prefixes that are tainted roots (e.g. ``quart.request``).
    tainted_roots: frozenset[str] = frozenset()
    # Call names that sanitize their arguments.
    sanitizer_calls: frozenset[str] = frozenset()
    # Call names that must never receive tainted input (generic sinks).
    sink_calls: frozenset[str] = frozenset()
    sink_dotted: frozenset[str] = frozenset()
    # Filesystem sinks (TAINT -> KAITRAVERSAL, clean name -> KAITRAVERSAL
    # only for joins / unsanitized construction).
    fs_sink_calls: frozenset[str] = frozenset()
    fs_sink_dotted: frozenset[str] = frozenset()
    # Auth gate call names.
    auth_calls: frozenset[str] = frozenset()
    # Decorator names that make their target a public endpoint.
    router_names: frozenset[str] = frozenset()
    # Decorator/factory names treated as authenticators by name
    # (cross-file factories such as admin_only_page/admin_only_api).
    authenticator_names: frozenset[str] = frozenset()
    # Trusted directory-root attribute/name hints for join bases.
    root_attr_hints: tuple[str, ...] = ("dir",)
    root_name_hints: frozenset[str] = frozenset({"sdn", "ddn"})


def _fs_tables() -> dict[str, frozenset[str]]:
    return {
        "fs_sink_calls": frozenset(
            {"open", "send_file", "send_from_directory", "send_file_range"}
        ),
        "fs_sink_dotted": frozenset(
            {
                "os.listdir",
                "os.walk",
                "os.remove",
                "os.unlink",
                "os.rename",
                "os.replace",
                "os.makedirs",
                "os.mkdir",
                "os.rmdir",
                "os.scandir",
                "shutil.copy",
                "shutil.copy2",
                "shutil.copyfile",
                "shutil.copytree",
                "shutil.move",
                "shutil.rmtree",
            }
        ),
    }


@dataclass(frozen=True)
class BuiltinTables(Tables):
    """Kaithem/Quart-flavoured defaults.  Other projects should pass
    their own ``Tables`` (or extend these) via ``Analyzer(tables=...)``
    or a ``--config`` JSON file."""

    returns_untrusted_calls: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {
                # Quart/Starlette request accessors.
                "get_data",
                "get_json",
                "get_data_as_text",
                "receive",
                "receive_json",
                "receive_text",
                "receive_bytes",
            }
        )
    )
    tainted_attributes: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {
                "args",
                "form",
                "files",
                "values",
                "headers",
                "cookies",
                "data",
                "json",
                "body",
                "query_string",
                "url",
                "full_path",
                "path",
                "host",
                "remote_addr",
                "referrer",
                "user_agent",
            }
        )
    )
    tainted_roots: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {
                "quart.request",
                "request",
                "quart.websocket",
                "websocket",
            }
        )
    )
    sanitizer_calls: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {"safe_join", "filename_for_file_resource"}
        )
    )
    sink_calls: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {
                "eval",
                "exec",
                "compile",
                "__import__",
                "system",
                "popen",
            }
        )
    )
    sink_dotted: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {
                "subprocess.Popen",
                "subprocess.run",
                "subprocess.call",
                "subprocess.check_call",
                "subprocess.check_output",
                "subprocess.getoutput",
                "os.system",
                "os.popen",
                "os.execv",
                "os.execve",
                "os.execl",
                "os.execle",
                "os.execvp",
                "os.execvpe",
                "pickle.loads",
                "pickle.load",
                "yaml.load",
                "yaml.unsafe_load",
            }
        )
    )
    fs_sink_calls: frozenset[str] = field(
        default_factory=lambda: _fs_tables()["fs_sink_calls"]
    )
    fs_sink_dotted: frozenset[str] = field(
        default_factory=lambda: _fs_tables()["fs_sink_dotted"]
    )
    auth_calls: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {"require", "canUserDoThis", "has_permission", "check_forbidden"}
        )
    )
    router_names: frozenset[str] = field(
        default_factory=lambda: frozenset({"route", "websocket"})
    )
    authenticator_names: frozenset[str] = field(
        default_factory=lambda: frozenset({"admin_only_page", "admin_only_api"})
    )

    @classmethod
    def merged_with(cls, extra: Tables | None) -> BuiltinTables:
        if extra is None:
            return cls()
        base = cls()
        return cls(
            returns_untrusted_calls=base.returns_untrusted_calls
            | extra.returns_untrusted_calls,
            tainted_attributes=base.tainted_attributes
            | extra.tainted_attributes,
            tainted_roots=base.tainted_roots | extra.tainted_roots,
            sanitizer_calls=base.sanitizer_calls | extra.sanitizer_calls,
            sink_calls=base.sink_calls | extra.sink_calls,
            sink_dotted=base.sink_dotted | extra.sink_dotted,
            fs_sink_calls=base.fs_sink_calls | extra.fs_sink_calls,
            fs_sink_dotted=base.fs_sink_dotted | extra.fs_sink_dotted,
            auth_calls=base.auth_calls | extra.auth_calls,
            router_names=base.router_names | extra.router_names,
            authenticator_names=base.authenticator_names
            | extra.authenticator_names,
            root_attr_hints=base.root_attr_hints + extra.root_attr_hints,
            root_name_hints=base.root_name_hints | extra.root_name_hints,
        )


def tables_from_config(data: dict) -> Tables:
    """Build ``Tables`` from a JSON config dict (lists become frozensets)."""

    def frozen(key: str) -> frozenset[str]:
        return frozenset(str(v) for v in data.get(key, []))

    return Tables(
        returns_untrusted_calls=frozen("returns_untrusted_calls"),
        tainted_attributes=frozen("tainted_attributes"),
        tainted_roots=frozen("tainted_roots"),
        sanitizer_calls=frozen("sanitizer_calls"),
        sink_calls=frozen("sink_calls"),
        sink_dotted=frozen("sink_dotted"),
        fs_sink_calls=frozen("fs_sink_calls"),
        fs_sink_dotted=frozen("fs_sink_dotted"),
        auth_calls=frozen("auth_calls"),
        router_names=frozen("router_names"),
        authenticator_names=frozen("authenticator_names"),
        root_attr_hints=tuple(str(v) for v in data.get("root_attr_hints", []))
        or ("dir",),
        root_name_hints=frozen("root_name_hints"),
    )
