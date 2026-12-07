# SPHINX 0.2.0rc2 - review package

SPHINX is a small, dependency-free runtime for goal-driven AI agents: a model
plans, tools execute, and every success claim is checked against real state
before a run may call itself finished.

Tagline: **Think. Act. Verify.** Attribution: **by ORION**.

This is an **internal release candidate**. Nothing is published on PyPI or
GitHub, and the name has not been cleared for a public launch. It is here so you
can read it and run it, and tell us what is wrong with it.

## What is in here

| Path | What it is |
| --- | --- |
| `README.md` | what the runtime guarantees, install, security limits |
| `LICENSE` | MIT |
| `CHANGELOG.md` | every change with its reason and the test that proves it |
| `SECURITY.md` | how to report a vulnerability |
| `CONTRIBUTING.md` | project rules, tests, release process |
| `pyproject.toml` | package metadata; **zero runtime dependencies** |
| `src/sphinx_agent_runtime/` | the runtime: planning, execution, verification, sandbox, state stores, providers |
| `tests/` | 101 tests |
| `examples/` | three runnable examples |
| `scripts/` | `demo.py` (8 end-to-end proofs), `ci.sh`, `devtest.sh`, `release.sh` |
| `docs/` | architecture, tools, providers, storage, security, limits, dependencies |
| `evidence/` | the results this candidate was frozen with |

## Requirements

Python 3.10 or newer. Standard library only; no runtime dependencies. The
optional PostgreSQL store needs `psycopg[binary]` (`pip install -e ".[postgres]"`).

## Install and run the tests

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"          # pytest, ruff, bandit, pip-audit, psycopg, pgserver

python -m unittest discover -s tests -t . -v     # 101 tests
python scripts/demo.py                           # 8 end-to-end proofs
bash scripts/ci.sh                               # every gate in one command
```

The tests use scripted providers, so no API key and no network are needed.

To try it by hand:

```bash
python examples/01_quickstart.py
```

`examples/02_openai_compatible.py` talks to any OpenAI-compatible endpoint
(including a local Ollama) through `SPHINX_RUNTIME_BASE_URL`,
`SPHINX_RUNTIME_MODEL` and `SPHINX_RUNTIME_API_KEY`.

## What the evidence shows

| File | Result |
| --- | --- |
| `evidence/ci-*.txt` | ruff clean, bandit 0 issues across 2,776 lines, dependency audit clean, 101 tests pass, 8/8 proofs |
| `evidence/python-matrix.txt` | 101 tests on Python 3.10, 3.11 and 3.12 (9 skipped on 3.11/3.12: the PostgreSQL extras are not installed there) |
| `evidence/devtest-transcript.txt` | 12/12 checks: a clean-room developer installs the built wheel into a fresh virtualenv and runs the documented scenario from the docs alone |
| `evidence/fingerprint.json` | the candidate's identity: source commit `9abc15e`, artifact sizes and sha256, and the evidence hashes |

Those runs were produced on the machine that built the candidate, from the
commit in the fingerprint, with a clean working tree.

## Limits, stated plainly

Design around these; they are not roadmap items.

- **No container isolation.** The sandbox bounds what a model can *name*
  (program, path, resources). It does not bound what a permitted program can do.
  Run untrusted workloads in a container or a separate host.
- **No multi-tenancy.** Isolation is per session. There is no tenant concept in
  the runtime; use one database per tenant, or row-level security in the store.
- **Prompt-injection protection is mitigation, not a solution.** The runtime
  removes the model's ability to turn text into authority. It cannot stop a model
  from being persuaded to call an allowed, approved tool with bad arguments.
- **No external CI run.** The workflow in `.github/workflows/ci.yml` exists, but
  every gate so far ran locally. No hosted CI service has executed it.
- **No streaming, no vector memory, no learning loop.** Providers return a full
  completion; recall is lexical and query-scoped.
- **The source archive is not bit-reproducible.** The wheel is stable across
  builds; the sdist hash changes because tar records file mtimes.

The full list, with the test that proves each enforced behaviour, is in
`docs/limits.md` and `docs/security.md`.

## Not included

- Git history and build artifacts (`dist/`, `build/`).
- Internal delivery reports, and an internal audit of the private source system
  this project was reimplemented from. `README.md` links to `docs/audit-orion.md`;
  that file is not in this package.
- Any credential, key, tenant data or infrastructure detail. There are none in
  this package.

## What we would like from a review

1. Does the verification model hold: is "a write is done only after an
   independent read-back" actually enforced everywhere a tool can change state?
2. Are the sandbox bounds the right ones (program allow-list, argv only, path
   jail, resource limits), and where would you break them?
3. Is the public API usable for a first agent without reading the source?
4. Anything in `docs/limits.md` you think is understated.
