# SPDX-License-Identifier: GPL-3.0-or-later
"""Static deadlock analysis for Python (documented in README.py here).

Two-phase analysis built on rustworkx:

1. A *state graph* over ``(Function, LockSet)`` states answers "when
   lock Y is acquired, which locks X are held?" (worklist fixpoint).
2. A *lock-order graph* (edge ``X -> Y``) is checked for cycles
   (strongly connected components); a cycle means two threads/tasks
   can each hold one lock and wait for the other forever.

Lock identity is by pattern matching on constructor calls
(:mod:`deadlock_check.config`); the patterns are configurable via a
JSON file or ``[tool.deadlock_check]`` in ``pyproject.toml``, so the
tool works on projects other than Kaithem.  ``Context(exclusive=True)``
is recognised this way: a class named ``Context`` whose ``exclusive``
keyword is literally ``True``.

Public API::

    from pathlib import Path

    from deadlock_check import Analyzer, Config
    from deadlock_check.project import build_index

    collected, sources = build_index([Path("myapp")], Config())
    findings = Analyzer().analyze(collected, sources)
"""

from .analyzer import Analyzer
from .config import Config, LockPattern, config_from_mapping
from .model import Finding, LockId

__all__ = [
    "Analyzer",
    "Config",
    "Finding",
    "LockId",
    "LockPattern",
    "config_from_mapping",
]
