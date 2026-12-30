#!/usr/bin/env python3
"""Build the stub-only ``kaithem`` wheel (PEP 561).

Kaithem itself is no longer distributed as a runtime wheel: it ships
from a GitHub source checkout (``uv sync``) or as a Docker image whose
venv is built from source per platform. This wheel exists only so
plugin authors can type-check against ``kaithem.api`` without a Kaithem
installation. It contains generated ``.pyi`` stubs plus ``py.typed`` —
no runtime code at all.

``Requires-Dist`` carries the pinned runtime dependencies from
``pinned_requirements.txt`` so that resolving this stub package also
pins a compatible dependency set for plugin development.

Not published anywhere yet; the build just drops the wheel in ``dist/``.
"""

import argparse
import base64
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

STUB_ONLY_NOTICE = """\
# Kaithem — type stubs only

This package contains **type stubs only** (`.pyi` files for
`kaithem.api`, generated with pyrefly) plus a `py.typed` marker.
It contains **no runtime code** — installing it does not give you a
working Kaithem server, and `import kaithem` will not run anything
useful from this package alone.

To actually run Kaithem, either:

- build it from the GitHub source checkout (`uv sync`), or
- use the official Docker image.

The dependency pins in this package's metadata exist so that
resolving it for plugin development also selects dependency versions
compatible with Kaithem. They do not make this wheel runnable.

Plugin authors: install this package next to your editor/type
checker and import from `kaithem.api`.
"""


def pinned_requires(pinned_path: Path) -> list[str]:
    """Requires-Dist lines from a pinned requirements file.

    Local path dependencies (the maturin crates) are dropped: they are
    not publishable and stub consumers must not try to fetch them.
    """
    requires = []
    for raw in pinned_path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("./crates/", "crates/", "-e ")):
            continue
        requires.append(line)
    if not requires:
        raise SystemExit(f"no requirements found in {pinned_path}")
    return requires


def run_stubgen(api_dir: Path, out_dir: Path) -> None:
    candidates = []
    if os.environ.get("PYREFLY"):
        candidates.append([os.environ["PYREFLY"]])
    if shutil.which("pyrefly"):
        candidates.append(["pyrefly"])
    candidates.append(["uvx", "pyrefly"])
    last_error = None
    for cmd in candidates:
        try:
            result = subprocess.run(
                [*cmd, "stubgen", str(api_dir), "-o", str(out_dir)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=600,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            last_error = e
            continue
        if result.returncode == 0:
            return
        last_error = RuntimeError(
            f"{cmd} stubgen failed:\n{result.stdout}\n{result.stderr}"
        )
    raise SystemExit(f"pyrefly stubgen failed: {last_error}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pinned", default=str(ROOT / "pinned_requirements.txt")
    )
    parser.add_argument("--out", default=str(ROOT / "dist"))
    parser.add_argument("--api", default=str(ROOT / "kaithem" / "api"))
    args = parser.parse_args()

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    version = pyproject["project"]["version"]
    requires = pinned_requires(Path(args.pinned))

    metadata = [
        "Metadata-Version: 2.1",
        "Name: kaithem",
        f"Version: {version}",
        "Summary: Kaithem API type stubs only (no runtime code)",
        "License: GPL-3.0-or-later",
        "Description-Content-Type: text/markdown",
    ]
    metadata += [f"Requires-Dist: {r}" for r in requires]
    metadata_text = "\n".join(metadata) + "\n\n" + STUB_ONLY_NOTICE

    wheel_text = (
        "Wheel-Version: 1.0\n"
        "Generator: scripts/build_api_stub_wheel.py\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_name = f"kaithem-{version}-py3-none-any.whl"
    dist_info = f"kaithem-{version}.dist-info"

    epoch = int(os.environ.get("SOURCE_DATE_EPOCH", "0") or 0)
    if epoch >= 315532800:  # 1980-01-01, zip epoch floor
        import time

        date_time = time.gmtime(epoch)[:6]
    else:
        date_time = (2024, 1, 1, 0, 0, 0)

    with tempfile.TemporaryDirectory() as tmp:
        stub_root = Path(tmp) / "kaithem" / "api"
        run_stubgen(Path(args.api), stub_root)
        stubs = sorted(stub_root.rglob("*.pyi"))
        if len(stubs) < 20 or not (stub_root / "__init__.pyi").exists():
            raise SystemExit(
                f"stubgen produced unexpected output: {len(stubs)} .pyi files"
            )

        files: dict[str, bytes] = {
            f"kaithem/api/{p.relative_to(stub_root).as_posix()}": p.read_bytes()
            for p in stubs
        }
        files["kaithem/api/py.typed"] = b""
        files[f"{dist_info}/METADATA"] = metadata_text.encode()
        files[f"{dist_info}/WHEEL"] = wheel_text.encode()

        record_lines = []
        for name, data in sorted(files.items()):
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                .rstrip(b"=")
                .decode()
            )
            record_lines.append(f"{name},sha256={digest},{len(data)}")
        record_lines.append(f"{dist_info}/RECORD,,")
        files[f"{dist_info}/RECORD"] = ("\n".join(record_lines) + "\n").encode()

    wheel_path = out_dir / wheel_name
    with zipfile.ZipFile(wheel_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=date_time)
            info.external_attr = 0o644 << 16
            zf.writestr(info, data)
    print(f"Built {wheel_path} ({len(files)} files, {len(requires)} pinned deps)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
