#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""CLI wrapper for the direct-file-write static analyser.

Self-contained (stdlib only).  Copy ``scripts/direct_file_write_check/``
into another project and this wrapper keeps working.

Usage:
    scripts/check_direct_file_writes.py [--format text|json] [PATH ...]

Finds direct writes to constant file paths (literals, stable
module globals, attributes only assigned in ``__init__``, ...),
which are not atomic.  Append writes are excluded; waive a line
with ``# pragma: allow-direct-constant-file-write``.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from direct_file_write_check.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
