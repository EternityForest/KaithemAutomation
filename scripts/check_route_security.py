#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""CLI wrapper for the reusable route_taint analyser.

Kept for backwards compatibility
(``ckbridge actions/diagnostics/check-route-security``, existing
CI).  New code should import ``route_taint.Analyzer`` from
``scripts/`` or copy the ``route_taint`` package into the target
project — it is stdlib-only and imports nothing from Kaithem.

Usage:
    scripts/check_route_security.py [--check traversal|auth|both]
                                    [--config config.json] [PATH ...]

Config JSON keys map to ``route_taint.tags.Tables`` fields, e.g.::

    {"sink_calls": ["my_exec"], "sanitizer_calls": ["my_clean"],
     "returns_untrusted_calls": ["request_cookie"]}
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from route_taint import Analyzer, BuiltinTables  # noqa: E402
from route_taint.tags import tables_from_config  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Check Kaithem route handlers for unsafe paths and missing auth."
        )
    )
    parser.add_argument(
        "--check",
        choices=["traversal", "auth", "both"],
        default="both",
        help="which check to run (default: both)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="JSON file with extra source/sink/sanitizer names",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help=(
            "files or directories to scan "
            "(default: kaithem/src and kaithem/api)"
        ),
    )
    args = parser.parse_args(argv)

    tables = BuiltinTables()
    if args.config:
        extra = tables_from_config(
            json.loads(args.config.read_text(encoding="utf-8"))
        )
        tables = BuiltinTables.merged_with(extra)

    analyzer = Analyzer(tables)
    roots = args.paths or [Path("kaithem/src"), Path("kaithem/api")]
    findings = analyzer.run(roots, args.check)
    for finding in findings:
        print(
            finding,
            file=sys.stderr if finding.code == "KAITPARSE" else sys.stdout,
        )
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
