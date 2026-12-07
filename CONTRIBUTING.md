# Contributing

## Setup

```bash
git clone https://github.com/Orion-eg/sphinx-agent-runtime.git && cd sphinx-agent-runtime
python -m pip install -e ".[dev]"
bash scripts/ci.sh          # ruff, bandit, dependency audit, tests, proofs
```

Python 3.10, 3.11 and 3.12 are supported. The package has no runtime
dependencies; do not add one without a discussion in an issue first.

## The rules this project holds itself to

1. **No claim without a test.** A behaviour described in `README.md` or `docs/`
   must have a test that fails if the behaviour is removed.
2. **No feature without a reason.** Open an issue describing the problem before a
   pull request that adds surface area.
3. **Failures are evidence too.** If you find a bug while writing a test, keep the
   test and note the fix in `CHANGELOG.md`.
4. **Security fixes start with a failing test** (see `SECURITY.md`).

## Tests

```bash
python -m unittest discover -s tests -t .          # all
python -m unittest tests.test_sandbox -v           # one module
python scripts/demo.py                             # the 8 end-to-end proofs
```

The PostgreSQL tests need the dev extras (`pip install -e ".[dev]"`) and start
their own PostgreSQL; they skip with a reason if the extras are missing.

## Style

- `ruff` decides formatting and import order (`line-length = 110`).
- Type hints on public functions; `from __future__ import annotations` at the top.
- Comments explain *why*, not what the next line does.
- No emoji, no marketing language in docs.

## Commits and changelog

Each change updates `CHANGELOG.md` with three things: what changed, why, and the
test that proves it. One logical change per commit.

## Release process

`scripts/release.sh` builds the candidate and records its fingerprint;
`docs/release-checklist.md` lists the gates. Nothing is published from this
repository without the maintainers' explicit approval.
