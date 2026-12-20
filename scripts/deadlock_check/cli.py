# SPDX-License-Identifier: GPL-3.0-or-later
"""Command-line interface for the deadlock checker."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import model
from .analyzer import Analyzer
from .config import Config, config_from_mapping, find_project_config
from .project import build_index


def _load_config(args: argparse.Namespace) -> Config:
    if args.config:
        raw = json.loads(args.config.read_text(encoding="utf-8"))
        return config_from_mapping(raw)
    discovered = find_project_config(Path.cwd())
    return discovered if discovered is not None else Config()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Statically detect lock-order deadlocks and blocking "
            "under lock in Python sources."
        )
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=(
            "JSON config file (lock patterns etc.).  Defaults to "
            "[tool.deadlock_check] in pyproject.toml, else builtins."
        ),
    )
    parser.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="output format (default: text)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="treat warnings as failures (exit 1)",
    )
    parser.add_argument(
        "--max-findings",
        type=int,
        default=0,
        help="stop after N findings (0 = unlimited)",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="files or directories to scan (default: kaithem/src)",
    )
    args = parser.parse_args(argv)

    try:
        config = _load_config(args)
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"deadlock_check: invalid config: {exc}", file=sys.stderr)
        return 2

    roots = args.paths or [Path("kaithem/src")]
    try:
        collected, sources = build_index(list(roots), config)
    except (OSError, ValueError) as exc:
        print(f"deadlock_check: {exc}", file=sys.stderr)
        return 2

    findings = Analyzer(config).analyze(collected, sources)

    if args.max_findings:
        findings = findings[: args.max_findings]

    if args.format == "json":
        payload = {
            "findings": [finding.to_dict() for finding in findings],
            "counts": {
                "error": sum(1 for f in findings if f.severity == "error"),
                "warning": sum(
                    1 for f in findings if f.severity == "warning"
                ),
                "info": sum(1 for f in findings if f.severity == "info"),
            },
        }
        print(json.dumps(payload, indent=2))
    else:
        source_lines = {
            path: text.splitlines() for path, text in sources.items()
        }
        for finding in findings:
            assert isinstance(finding, model.Finding)
            print(finding.render(source_lines))
        errors = sum(1 for f in findings if f.severity == "error")
        warnings = sum(1 for f in findings if f.severity == "warning")
        infos = sum(1 for f in findings if f.severity == "info")
        if findings:
            print(
                f"\n{errors} error(s), {warnings} warning(s), "
                f"{infos} info(s) in {len(sources)} file(s)"
            )

    has_error = any(f.severity == "error" for f in findings)
    has_warning = any(f.severity == "warning" for f in findings)
    return 1 if has_error or (args.strict and has_warning) else 0


if __name__ == "__main__":
    raise SystemExit(main())
