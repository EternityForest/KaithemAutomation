#!/bin/bash
# Export pinned runtime requirements and build the stub-only kaithem
# wheel (PEP 561, kaithem.api .pyi files — see
# scripts/build_api_stub_wheel.py). Kaithem itself is no longer built
# as a runtime wheel: installs come from a GitHub source checkout
# (uv sync) or from the Docker image, whose venv platform-build
# creates directly from this pinned requirements file + source tree.
# Nothing here is published.
set -euo pipefail

uv lock --check

# CD to the directory one level up from where this script is.
cd "$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"/..

# Non-editable export: local crates appear as ./crates/... paths so the
# Docker platform-build can install them from the copied source tree.
uv export --locked --no-hashes --no-dev --no-emit-workspace --no-editable \
    --output-file pinned_requirements.txt > /dev/null

file="pinned_requirements.txt"

if grep -Eq '==[\d \.]*[0-9][\d \.]*[A-Za-z]' "$file"; then
  echo "❌ Error: prerelease versions detected in $file"
  echo "Lines matching==[\d \.]*[0-9][\d \.]*[A-Za-z]:"
  grep -En '==[\d \.]*[0-9][\d \.]*[A-Za-z]' "$file"
  exit 1
fi

# Remove any stale stub wheels from a previous build.
rm -f dist/*.whl dist/*.tar.gz

python3 scripts/build_api_stub_wheel.py

echo "🎉 Pinned requirements exported; stub wheel built in dist/ (not published)."
