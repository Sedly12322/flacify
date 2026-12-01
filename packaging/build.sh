#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
uv sync --python 3.12 --group dev
uv run --python 3.12 pyinstaller --clean --noconfirm packaging/flacify.spec
echo "Build complete -> dist/flacify"
