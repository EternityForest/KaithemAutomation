# SPDX-License-Identifier: GPL-3.0-or-later
"""Command-line interface for the direct-file-write checker."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .analyzer import Analyzer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Statically detect direct (non-atomic) writes to constant "
            "file paths in Python sources. Flagged writes should go "
            "to a temporary file followed by os.replace(), or carry "
            "'# pragma: allow-direct-constant-file-write'."
        )
    )
    parser.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="output format (default: text)",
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

    roots = args.paths or [Path("kaithem/src"), Path("kaithem/api")]
    try:
        findings, sources = Analyzer().run(roots)
    except OSError as exc:
        print(f"direct_file_write_check: {exc}", file=sys.stderr)
        return 2

    if args.format == "json":
        payload = {
            "findings": [finding.to_dict() for finding in findings],
            "counts": {
                "error": sum(1 for f in findings if f.severity == "error"),
                "warning": sum(1 for f in findings if f.severity == "warning"),
                "info": sum(1 for f in findings if f.severity == "info"),
            },
        }
        print(json.dumps(payload, indent=2))
    else:
        source_lines = {
            path: text.splitlines() for path, text in sources.items()
        }
        for finding in findings:
            print(finding.render(source_lines))
        if findings:
            errors = sum(1 for f in findings if f.severity == "error")
            print(f"\n{errors} finding(s) in {len(sources)} file(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
