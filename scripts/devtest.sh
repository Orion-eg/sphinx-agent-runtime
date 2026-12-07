#!/usr/bin/env bash
# Clean-room developer test: fresh venv, install the built wheel, no repository on
# the path, no project files, then run the documented scenario.
#
#   bash scripts/devtest.sh [path/to/wheel]
#
# Prints the transcript to stdout and writes it to release/evidence/devtest-transcript.txt
set -euo pipefail

cd "$(dirname "$0")/.."
REPO="$PWD"
WHEEL="${1:-$(ls -t dist/*.whl 2>/dev/null | head -1)}"
if [ -z "${WHEEL}" ] || [ ! -f "${WHEEL}" ]; then
  echo "no wheel found: build one with python3 -m build --wheel" >&2
  exit 1
fi

CLEAN="$(mktemp -d /tmp/devtest-XXXXXX)"
echo "clean room: ${CLEAN}"
echo "wheel: $(basename "${WHEEL}")"

python3 -m venv "${CLEAN}/venv"
"${CLEAN}/venv/bin/python" -m pip install -q --no-index --no-deps "${WHEEL}"
cp scripts/devtest_scenario.py "${CLEAN}/scenario.py"

mkdir -p release/evidence
{
  echo "=== external developer clean-room run ==="
  echo "date: $(date -u +%FT%TZ)"
  echo "python: $("${CLEAN}/venv/bin/python" -V 2>&1)"
  echo "installed from: $(basename "${WHEEL}") (offline: --no-index --no-deps)"
  echo "docs followed: docs/quickstart.md, docs/tools.md, docs/providers.md, docs/storage.md"
  echo "working directory: ${CLEAN} (no repository, no project files on the path)"
  echo
  cd "${CLEAN}"
  "${CLEAN}/venv/bin/python" scenario.py 2>&1
} | tee release/evidence/devtest-transcript.txt
