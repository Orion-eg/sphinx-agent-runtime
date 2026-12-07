#!/usr/bin/env python3
"""Write release/fingerprint.json for the current artifacts and evidence.

Run after `scripts/release.sh` has built dist/ and written release/evidence/.
Nothing in this fingerprint is remembered or hardcoded: every number is
measured at run time.

- artifact names, sizes and hashes come from the files in dist/;
- evidence hashes come from the files in release/evidence/;
- the unittest counts come from running the suite here and now, on this
  interpreter (ran / skipped / failures / errors and the verdict);
- the end-to-end proof count comes from running scripts/demo.py and
  parsing its own summary line;
- the devtest count is parsed from release/evidence/devtest-transcript.txt,
  which scripts/devtest.sh wrote during the same release run against the
  wheel in dist/; if that transcript is absent the field is null - a
  missing measurement is recorded as missing, never replaced by a
  remembered number;
- the commit and dirty state come from git.

Nothing is published; the file is the candidate's identity card.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECKS_PASSED = re.compile(r"(\d+)/(\d+) checks passed")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def git(*args: str) -> str:
    return subprocess.run(  # noqa: S603 - git from PATH, fixed argv
        ["git", *args],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()


def measure_unittest() -> dict:
    """Run the shipped suite in-process and report what actually happened."""
    src = str(ROOT / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    previous_cwd = Path.cwd()
    os.chdir(ROOT)
    try:
        suite = unittest.TestLoader().discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
    finally:
        os.chdir(previous_cwd)
    return {
        "ran": result.testsRun,
        "skipped": len(result.skipped),
        "failures": len(result.failures),
        "errors": len(result.errors),
        "ok": result.wasSuccessful(),
        "failure_tests": [str(test) for test, _tb in result.failures],
        "error_tests": [str(test) for test, _tb in result.errors],
    }


def measure_demo() -> str | None:
    """Run the demo and parse its own summary line; None if it cannot be read."""
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    proc = subprocess.run(  # noqa: S603 - fixed argv, this repo's own script
        [sys.executable, str(ROOT / "scripts" / "demo.py")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    match = CHECKS_PASSED.search(proc.stdout)
    if proc.returncode != 0 or match is None:
        return None
    return f"{match.group(1)}/{match.group(2)}"


def measure_devtest() -> str | None:
    """Parse the devtest transcript written against this build's wheel.

    scripts/devtest.sh (run by scripts/release.sh in the same release pass)
    writes release/evidence/devtest-transcript.txt. Absent transcript ->
    None: the count was not measured in this run.
    """
    transcript = ROOT / "release" / "evidence" / "devtest-transcript.txt"
    if not transcript.exists():
        return None
    matches = CHECKS_PASSED.findall(transcript.read_text(encoding="utf-8"))
    if not matches:
        return None
    passed, total = matches[-1]
    return f"{passed}/{total}"


def main() -> int:
    artifacts = sorted((ROOT / "dist").glob("*"))
    evidence = sorted((ROOT / "release" / "evidence").glob("*.txt"))
    if not artifacts:
        print("no artifacts in dist/: run scripts/release.sh first", file=sys.stderr)
        return 1
    version = re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.M).group(1)
    data = {
        "version": version,
        "git_commit": git("rev-parse", "HEAD"),
        "git_dirty": bool(git("status", "--porcelain", "--", ":!release")),
        "built_at": datetime.now(timezone.utc).isoformat(),
        "python": sys.version.split()[0],
        "artifacts": [{"name": p.name, "bytes": p.stat().st_size, "sha256": sha256(p)} for p in artifacts],
        "evidence": [{"name": p.name, "sha256": sha256(p)} for p in evidence],
        "tests": {
            "unittest": measure_unittest(),
            "end_to_end_proofs": measure_demo(),
            "devtest_checks": measure_devtest(),
        },
        "note": "internal release candidate for SPHINX (by ORION); nothing is published",
    }
    (ROOT / "release" / "fingerprint.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(json.dumps(data, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
