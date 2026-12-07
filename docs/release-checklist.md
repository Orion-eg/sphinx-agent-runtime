# Release checklist

Everything here is run by `bash scripts/release.sh`, which writes the evidence to
`release/evidence/` and the artifact hashes to `release/fingerprint.json`.

## Gates

- [ ] `python -m unittest discover -s tests -t .` passes (290 tests)
- [ ] `python scripts/demo.py` passes (8 end-to-end proofs)
- [ ] `ruff check src tests scripts examples` clean
- [ ] `bandit -r src` reports 0 issues
- [ ] dependency audit reports no runtime dependencies
- [ ] tests pass on Python 3.10, 3.11 and 3.12
- [ ] clean-room developer test passes against the built wheel (12/12)
- [ ] `docs/limits.md` still matches the code (no claim added or removed silently)
- [ ] `CHANGELOG.md` has an entry for every change since the last candidate
- [ ] `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md` present and current
- [ ] `release/fingerprint.json` written and committed

## Before a public release (maintainer decisions, not engineering)

- [ ] maintainers approve publication
- [x] project name decided: SPHINX, tagline "Think. Act. Verify.", attribution "by ORION" (2026-12-07)
- [x] repository and PyPI names checked for availability (2026-12-07, see `docs/name-options.md`)
- [ ] trademark cleared: a US registration for "SPHINX" exists in class 42 for
      AI-agent software services (Sphinx Labs, Inc.), so legal advice is needed
      before a public launch under this name
- [ ] CI workflow enabled on the hosting provider (the workflow ships
      in-repo at `.github/workflows/ci.yml` - Python 3.10/3.11/3.12 matrix,
      ruff, bandit, dependency audit, full suite, demo, failing the build
      on any gate - but it has **not** run on an external platform; no
      repository is hosted, and every gate so far was run locally)
- [ ] a coverage floor agreed and measured

## Never, without explicit maintainer approval

- pushing to GitHub or PyPI
- a public announcement
- a final name change
- touching ORION Core, its database or its environment
