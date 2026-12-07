#!/usr/bin/env bash
# One command that runs every gate this project claims to pass.
# Used by CI and by a developer locally; the output is the evidence.
set -euo pipefail

cd "$(dirname "$0")/.."
echo "== python: $(python3 -V)"
echo "== install"
python3 -m pip install -q -e ".[dev]"

echo "== ruff"
python3 -m ruff check src tests scripts examples

echo "== bandit"
python3 -m bandit -q -r src -f json | python3 -c "
import json,sys
data=json.load(sys.stdin)
issues=data['results']
print(f'bandit: {len(issues)} issues across {data[\"metrics\"][\"_totals\"][\"loc\"]} lines')
for issue in issues:
    print(' -', issue['test_id'], issue['filename'], issue['line_number'], issue['issue_text'])
sys.exit(1 if issues else 0)
"

echo "== pip-audit"
python3 - <<'PY'
import subprocess, sys
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]
data = tomllib.load(open("pyproject.toml", "rb"))
deps = data["project"].get("dependencies", [])
print(f"runtime dependencies declared: {len(deps)}")
if deps:
    subprocess.run([sys.executable, "-m", "pip_audit", *deps], check=True)
else:
    print("nothing to audit: the package ships with no runtime dependencies")
PY

echo "== tests"
python3 -m unittest discover -s tests -t . -v 2>&1 | tail -5

echo "== demo (8 end-to-end proofs)"
python3 scripts/demo.py

echo "== all gates passed"
