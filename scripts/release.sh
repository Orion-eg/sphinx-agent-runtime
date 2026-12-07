#!/usr/bin/env bash
# Build the internal release candidate and record its fingerprint.
#
#   bash scripts/release.sh
#
# Runs every gate, the clean-room developer test, builds sdist+wheel, then writes
# release/fingerprint.json and release/evidence/*.txt. Nothing is published.
set -euo pipefail

cd "$(dirname "$0")/.."
export PATH="${HOME}/.local/bin:${PATH}"
VERSION="$(python3 - <<'PY'
import re
print(re.search(r'^version = "([^"]+)"', open("pyproject.toml").read(), re.M).group(1))
PY
)"
if [ "${1:-}" = "--fingerprint-only" ]; then
  python3 scripts/fingerprint.py
  exit 0
fi

echo "== candidate version: ${VERSION}"
mkdir -p release/evidence
rm -f release/evidence/ci-*.txt

echo "== gates (ruff, bandit, dependency audit, tests, proofs)"
bash scripts/ci.sh 2>&1 | tee release/evidence/ci-$(date -u +%Y%m%dT%H%M%SZ).txt >/dev/null
tail -n 6 "$(ls -t release/evidence/ci-*.txt | head -1)"

echo "== python matrix"
for v in 3.10 3.11 3.12; do
  if command -v "python${v}" >/dev/null 2>&1; then PY="python${v}"; elif [ "${v}" = "3.10" ]; then PY="python3"; else PY=""; fi
  if [ -n "${PY}" ]; then
    echo "-- ${v}: $(PYTHONPATH=src "${PY}" -m unittest discover -s tests -t . 2>&1 | tail -3 | tr '\n' ' ')"
  fi
done | tee release/evidence/python-matrix.txt

echo "== build artifacts"
rm -rf dist build src/*.egg-info
python3 -m build --sdist --wheel --outdir dist >/dev/null
ls -l dist

echo "== clean-room developer test against the built wheel"
bash scripts/devtest.sh dist/*.whl | tail -6

echo "== fingerprint"
python3 scripts/fingerprint.py

echo "== candidate ready (nothing published)"
