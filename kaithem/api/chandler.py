from typing import Any

from kaithem.src.chandler import global_actions as _global_actions
from kaithem.src.chandler import groups as _groups
from kaithem.src.chandler.core import serialized_async_with_core_lock
from kaithem.src.chandler.global_actions import ShortcutCodeListener
from kaithem.src.scriptbindings import (
    EventProvider,
    Observable,
    StatelessFunction,
    register_event_provider,
)


def add_command(name: str, f: type[StatelessFunction]):
    """Add a StatelessFunction subclass command to the Logic Editor.

    The class must define explicit ``doc`` and ``args`` manifests.
    """
    _groups.rootContext.commands[name] = f


def trigger_event(event: str, value: Any = None):
    "Trigger an event in all groups"

    def f():
        _global_actions.cl_event(event, value)

    serialized_async_with_core_lock(f)


def shortcut(s: str):
    """Trigger a shortcut code.  All matching cues will be jumped to."""

    def f():
        _global_actions.cl_trigger_shortcut_code(s)

    serialized_async_with_core_lock(f)


__all__ = [
    "add_command",
    "trigger_event",
    "shortcut",
    "ShortcutCodeListener",
    "StatelessFunction",
    "Observable",
    "EventProvider",
    "register_event_provider",
]
