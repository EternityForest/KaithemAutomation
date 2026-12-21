# SPDX-License-Identifier: GPL-3.0-or-later
"""Configuration for the deadlock checker.

Locks are recognised by *patterns*, not by hardcoded imports: a
:class:`LockPattern` matches a constructor call by class name (and
optionally module) plus required keyword parameters.  That makes the
tool usable outside Kaithem, e.g.::

    {"class_name": "Context", "kind": "sync", "reentrant": true,
     "required_params": {"exclusive": true}}

matches any ``Context(..., exclusive=True)`` constructor, whatever
module ``Context`` lives in.

A config mapping (JSON file, or the ``[tool.deadlock_check]`` table in
``pyproject.toml``) may contain:

* ``lock_patterns`` — replaces the built-in pattern list.
* ``extra_lock_patterns`` — appended to the built-in (or replacement)
  list.  Patterns are tried in order; first match wins.
* ``bridge_methods`` — method names treated as synchronous bridges
  (default ``["result"]``).
* ``join_methods`` — method names treated as thread joins
  (default ``["join"]``).
* ``slow_op_patterns`` — ``fnmatch`` globs on dotted callee names
  treated as slow/blocking operations when held under a lock
  (subprocess, network, sleep, imports, ...).  Replaces the built-in
  list when given; use ``extra_slow_op_patterns`` to extend it.
* ``max_states_per_function`` — widening cap for entry locksets.
* ``exclude`` — glob patterns (``fnmatch`` on the path as given and
  on the filename) skipped during directory walks.  Files passed
  explicitly on the command line / as roots are still analysed.
"""

from __future__ import annotations

import fnmatch
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeAlias

JsonValue: TypeAlias = (
    str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
)
JsonObject: TypeAlias = dict[str, JsonValue]

ANY_VALUE = "*"

_LOCK_KINDS = frozenset({"sync", "async", "semaphore"})

_CONFIG_KEYS = frozenset(
    {
        "lock_patterns",
        "extra_lock_patterns",
        "bridge_methods",
        "join_methods",
        "max_states_per_function",
        "exclude",
        "slow_op_patterns",
        "extra_slow_op_patterns",
    }
)

_PATTERN_KEYS = frozenset(
    {"class_name", "module", "kind", "reentrant", "required_params"}
)


@dataclass(frozen=True)
class LockPattern:
    """One constructor shape that creates a lock.

    ``class_name`` matches the final dotted component of the callee
    (``threading.Lock`` matches ``Lock``).  ``module``, when set, must
    match the dotted prefix (``asyncio`` matches ``asyncio.Lock`` and
    ``x.asyncio.Lock``, but not a bare ``Lock``).  ``required_params``
    maps keyword names to the literal value they must have; the
    string ``"*"`` means "present with any value".
    """

    class_name: str
    kind: str
    module: str | None = None
    reentrant: bool = False
    required_params: tuple[tuple[str, JsonValue], ...] = ()

    def matches_class(self, dotted: str) -> bool:
        if dotted.rsplit(".", 1)[-1] != self.class_name:
            return False
        if self.module is None:
            return "." not in self.class_name or (
                dotted == self.class_name
                or dotted.endswith("." + self.class_name)
            )
        prefix = dotted[: -len(self.class_name)].rstrip(".")
        return prefix == self.module or prefix.endswith("." + self.module)

    def params_match(
        self, keywords: dict[str, object], positional_count: int
    ) -> bool:
        for name, expected in self.required_params:
            if name.startswith("#"):
                index = int(name[1:])
                present = positional_count > index
            else:
                present = name in keywords
            if not present:
                return False
            if expected == ANY_VALUE:
                continue
            value = keywords.get(name)
            if value is None or value != expected:
                return False
        return True


def _pattern_from_mapping(raw: JsonValue) -> LockPattern:
    if not isinstance(raw, dict):
        raise TypeError(f"lock pattern must be an object, got {raw!r}")
    unknown = set(raw) - _PATTERN_KEYS
    if unknown:
        raise ValueError(
            f"unknown lock pattern keys {sorted(unknown)}; "
            f"allowed: {sorted(_PATTERN_KEYS)}"
        )
    class_name = raw.get("class_name")
    kind = raw.get("kind")
    if not isinstance(class_name, str) or not class_name:
        raise ValueError(f"lock pattern needs class_name, got {raw!r}")
    if kind not in _LOCK_KINDS:
        raise ValueError(
            f"lock pattern kind must be one of {sorted(_LOCK_KINDS)}, "
            f"got {kind!r}"
        )
    module = raw.get("module")
    if module is not None and not isinstance(module, str):
        raise ValueError(f"lock pattern module must be a string: {raw!r}")
    reentrant = raw.get("reentrant", False)
    if not isinstance(reentrant, bool):
        raise TypeError(f"lock pattern reentrant must be bool: {raw!r}")
    required_raw = raw.get("required_params", {})
    if not isinstance(required_raw, dict):
        raise TypeError(
            f"lock pattern required_params must be an object: {raw!r}"
        )
    required = tuple(
        sorted((str(name), value) for name, value in required_raw.items())
    )
    return LockPattern(
        class_name=class_name,
        kind=str(kind),
        module=module,
        reentrant=reentrant,
        required_params=required,
    )


def builtin_patterns() -> tuple[LockPattern, ...]:
    """Default patterns: threading/asyncio locks plus generic names.

    Module-specific patterns come first so ``asyncio.Lock`` is async
    while a bare ``Lock()`` (e.g. ``from threading import Lock``)
    falls through to the generic sync pattern.
    """
    return (
        LockPattern("Lock", "async", module="asyncio"),
        LockPattern("Semaphore", "semaphore", module="asyncio"),
        LockPattern("Semaphore", "semaphore", module="threading"),
        LockPattern("BoundedSemaphore", "semaphore", module="threading"),
        LockPattern("Lock", "sync", module="threading"),
        LockPattern("Lock", "sync", module="_thread"),
        LockPattern("RLock", "sync", module="threading", reentrant=True),
        LockPattern("RLock", "sync", module="_thread", reentrant=True),
        LockPattern(
            "Context",
            "sync",
            reentrant=True,
            required_params=(("exclusive", True),),
        ),
        LockPattern("Lock", "sync"),
        LockPattern("RLock", "sync", reentrant=True),
        LockPattern("Semaphore", "semaphore"),
        LockPattern("BoundedSemaphore", "semaphore"),
    )


def builtin_slow_op_patterns() -> tuple[str, ...]:
    """Dotted-name globs for slow/blocking operations.

    Matched (``fnmatch``) against the full dotted callee name and
    its final component, so ``subprocess.run`` also catches
    ``mod.subprocess.run`` style receivers.  Covers subprocess /
    shell, network clients, sleep, socket IO, and blocking bridge
    helpers.  Imports are handled separately by the walker (an
    ``import`` statement emits a ``slowop`` event directly).

    Async-native lookalikes are deliberately absent: ``asyncio``
    itself (``asyncio.sleep``) is never blocking, and the generic
    ``*.send`` / ``httpx.*`` / ``socket.*`` globs must not flag
    ``ws.send(...)`` / ``httpx.AsyncClient(...)`` in async code.
    Bare ``sleep`` is kept (``time.sleep`` imported directly) —
    ``asyncio.sleep`` is spelled with the module, so it does not
    match the bare tail... except through the tail rule in
    :meth:`Config.is_slow_op`, which is why ``asyncio.sleep`` is
    excluded explicitly there.  Async client classes
    (``niquests.AsyncSession``, ``httpx.AsyncClient``, ...) are
    likewise excluded in :meth:`Config.is_slow_op` even though the
    sync ``niquests.*`` glob below matches them: construction is
    cheap and their methods must be awaited.  Template rendering
    (``render_jinja_template`` / ``get_template``) is included:
    Jinja renders routinely cost tens of milliseconds, more with
    large contexts, and ``get_template`` is the reliably detectable
    companion call immediately before ``.render()``.
    """
    return (
        "subprocess.*",
        "*.Popen",
        "Popen",
        "os.system",
        "os.popen",
        "commands.*",
        "requests.*",
        "niquests.*",
        "httpx.*",
        "urllib.request.*",
        "urllib.error.*",
        "http.client.*",
        "socket.socket",
        "*.socket",
        "time.sleep",
        "sleep",
        "threading.Thread.start",
        "*.run_until_complete",
        "run_until_complete",
        "*.result",
        "asyncio.run",
        "run_coroutine_threadsafe",
        "render_jinja_template",
        "*.render_jinja_template",
        "get_template",
        "*.get_template",
    )


@dataclass(frozen=True)
class Config:
    lock_patterns: tuple[LockPattern, ...] = field(
        default_factory=builtin_patterns
    )
    bridge_methods: frozenset[str] = frozenset({"result"})
    join_methods: frozenset[str] = frozenset({"join"})
    max_states_per_function: int = 64
    exclude: tuple[str, ...] = ()
    slow_op_patterns: tuple[str, ...] = field(
        default_factory=lambda: builtin_slow_op_patterns()
    )

    def is_slow_op(self, dotted: str) -> bool:
        """True when ``dotted`` matches a slow/blocking op pattern.

        Patterns are tried against the full dotted name and its
        final component (``*.Popen`` style receivers included).
        ``asyncio.sleep`` is never blocking and is excluded
        explicitly: the bare ``sleep`` tail pattern would otherwise
        match it.  Async client classes (tail starting ``Async``,
        e.g. ``niquests.AsyncSession``, ``httpx.AsyncClient``) are
        likewise excluded: construction is cheap and their I/O
        methods are coroutines that must be awaited, so flagging
        them only manufactures transitive false positives.
        """
        if not dotted or dotted == "asyncio.sleep":
            return False
        tail = dotted.rsplit(".", 1)[-1]
        if tail.startswith("Async") and (
            dotted.startswith(("niquests", "httpx"))
            or ".niquests." in dotted
            or ".httpx." in dotted
        ):
            return False
        return any(
            fnmatch.fnmatch(dotted, pattern) or fnmatch.fnmatch(tail, pattern)
            for pattern in self.slow_op_patterns
        )

    def is_excluded(self, path: Path) -> bool:
        """True when ``path`` matches an exclude glob.

        Matched with ``fnmatch`` against the path as given and
        against the bare filename, so ``test_*.py`` matches at any
        depth and ``**/tests/**`` matches test directories.
        """
        text = str(path)
        return any(
            fnmatch.fnmatch(text, pattern)
            or fnmatch.fnmatch(path.name, pattern)
            for pattern in self.exclude
        )

    def match_lock(
        self, dotted: str, keywords: dict[str, object], positional: int
    ) -> LockPattern | None:
        for pattern in self.lock_patterns:
            if pattern.matches_class(dotted) and pattern.params_match(
                keywords, positional
            ):
                return pattern
        return None


def _str_tuple(raw: JsonValue, key: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise TypeError(f"config {key!r} must be a list of strings")
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise TypeError(f"config {key!r} must be a list of strings")
        result.append(item)
    return tuple(result)


def config_from_mapping(raw: JsonObject) -> Config:
    """Build a Config from a JSON/TOML mapping (see module docstring)."""
    unknown = set(raw) - _CONFIG_KEYS
    if unknown:
        raise ValueError(
            f"unknown deadlock_check config keys {sorted(unknown)}; "
            f"allowed: {sorted(_CONFIG_KEYS)}"
        )
    patterns: tuple[LockPattern, ...] = builtin_patterns()
    if "lock_patterns" in raw:
        patterns = tuple(
            _pattern_from_mapping(p)
            for p in _str_list_of_objects(raw["lock_patterns"])
        )
    if "extra_lock_patterns" in raw:
        patterns += tuple(
            _pattern_from_mapping(p)
            for p in _str_list_of_objects(raw["extra_lock_patterns"])
        )
    kwargs: dict[str, object] = {"lock_patterns": patterns}
    if "bridge_methods" in raw:
        kwargs["bridge_methods"] = frozenset(
            _str_tuple(raw["bridge_methods"], "bridge_methods")
        )
    if "join_methods" in raw:
        kwargs["join_methods"] = frozenset(
            _str_tuple(raw["join_methods"], "join_methods")
        )
    if "max_states_per_function" in raw:
        cap = raw["max_states_per_function"]
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
            raise ValueError(
                f"max_states_per_function must be a positive int, got {cap!r}"
            )
        kwargs["max_states_per_function"] = cap
    if "exclude" in raw:
        kwargs["exclude"] = _str_tuple(raw["exclude"], "exclude")
    if "slow_op_patterns" in raw:
        kwargs["slow_op_patterns"] = _str_tuple(
            raw["slow_op_patterns"], "slow_op_patterns"
        )
    if "extra_slow_op_patterns" in raw:
        base_raw = kwargs.get("slow_op_patterns")
        base: tuple[str, ...] = (
            base_raw
            if isinstance(base_raw, tuple)
            else builtin_slow_op_patterns()
        )
        kwargs["slow_op_patterns"] = base + _str_tuple(
            raw["extra_slow_op_patterns"], "extra_slow_op_patterns"
        )
    return Config(**kwargs)  # ty: ignore[invalid-argument-type]


def _str_list_of_objects(raw: JsonValue) -> list[JsonValue]:
    if not isinstance(raw, list):
        raise TypeError(f"expected a list, got {raw!r}")
    return list(raw)


def find_project_config(start: Path) -> Config | None:
    """First ``[tool.deadlock_check]`` in a pyproject.toml at/above start."""
    current = start.resolve()
    if current.is_file():
        current = current.parent
    for directory in (current, *current.parents):
        candidate = directory / "pyproject.toml"
        if not candidate.is_file():
            continue
        with candidate.open("rb") as handle:
            data = tomllib.load(handle)
        tool = data.get("tool", {})
        if isinstance(tool, dict) and "deadlock_check" in tool:
            table = tool["deadlock_check"]
            if not isinstance(table, dict):
                raise ValueError(
                    f"[tool.deadlock_check] in {candidate} must be a table"
                )
            return config_from_mapping(table)
        return None
    return None
