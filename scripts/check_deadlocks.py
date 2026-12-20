#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""CLI wrapper for the deadlock_check static analyser.

Self-contained (stdlib + rustworkx, which is in the project's dev
dependency group).  Copy ``scripts/deadlock_check/`` into another
project and this wrapper keeps working.

Usage:
    scripts/check_deadlocks.py [--config locks.json] [--strict]
                               [--format text|json] [PATH ...]

Configuration: JSON file, or ``[tool.deadlock_check]`` in
``pyproject.toml`` (see ``deadlock_check.config`` module docstring).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deadlock_check.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
