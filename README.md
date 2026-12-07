<p align="center">
  <img src=".github/assets/sphinx-cover.png" alt="SPHINX: Think. Act. Verify. by ORION" width="100%">
</p>

# SPHINX

**Think. Act. Verify.** _by ORION_

[![ci](https://github.com/Orion-eg/sphinx-agent-runtime/actions/workflows/ci.yml/badge.svg)](https://github.com/Orion-eg/sphinx-agent-runtime/actions/workflows/ci.yml)
![tests](https://img.shields.io/badge/tests-290%20passing-informational)
![runtime dependencies](https://img.shields.io/badge/runtime%20dependencies-0-brightgreen)
![license](https://img.shields.io/badge/license-MIT-blue)

SPHINX is a small agent runtime in pure Python. A model plans, tools execute, and
every success claim is checked against real state before a run may call itself
finished. It has no runtime dependencies and works with any OpenAI-compatible
endpoint.

## Why this exists

Most agent failures are quiet: a tool call returns "ok", the model says "done",
and nothing changed. SPHINX makes the check part of the run. Every write tool
declares a verifier that re-reads the change, and a run that cannot prove its
result is reported as failed. Approval, retries, budgets and session isolation are
enforced by the runtime, not left to the prompt.

The runtime was extracted from a production agent system and hardened for outside
use. It is a reimplementation against clean interfaces; the production system's
data layer, tenancy and business models are not part of it.

## Install

Python 3.10, 3.11 or 3.12.

```bash
git clone https://github.com/Orion-eg/sphinx-agent-runtime.git
cd sphinx-agent-runtime
pip install -e .                 # editable install from a checkout
pip install -e ".[postgres]"     # plus PostgreSQL storage
```

The release candidate wheel and sdist are in [`artifacts/`](artifacts/):
`sphinx_agent_runtime-0.2.0rc5-py3-none-any.whl` and
`sphinx_agent_runtime-0.2.0rc5.tar.gz`. Nothing is published to PyPI.

## Quickstart

Run it offline first. A scripted provider stands in for the model, so no API key
is needed:

```bash
python examples/01_quickstart.py
```

You will see the plan, the tool call, the verification result and the event log.
With a real model:

```python
from sphinx_agent_runtime import AgentRuntime, OpenAICompatibleProvider

provider = OpenAICompatibleProvider(
    name="groq",
    base_url="https://api.groq.com/openai/v1",
    model="llama-3.3-70b-versatile",
    api_key="...",
)
runtime = AgentRuntime.from_provider(provider)

run = runtime.run("note that I need milk", session_id="s1", allow_writes=True)
print(run.status.value)   # succeeded
print(run.summary)        # Completed with verified evidence: ...
```

Any OpenAI-compatible endpoint works. The other examples are
[`examples/02_openai_compatible.py`](examples/02_openai_compatible.py) and
[`examples/03_custom_tools.py`](examples/03_custom_tools.py).

## What verification means here

A step succeeds only when its tool reports success **and** its verifier reads the
changed state back and confirms it. For `notes.add` the verifier looks the note up
in the store. For `files.write` it reads the file back. A tool that
writes state but declares no verifier cannot be certified, so its step is refused. If the read-back disagrees with
the tool, the step fails and the run says why. The proof is
`tests/test_executor.py` and proof 7 of `scripts/demo.py`.

## Architecture in five points

- **Planner**: turns a goal into a validated plan (strict JSON, allow-listed tools only).
- **Executor**: runs steps with bounded retries, approval checks and one bounded replan.
- **Verifier**: re-reads real state after each write and decides whether the step happened.
- **Tools and sandbox**: a registry of typed tools, with a read-only program allow-list, a path jail and resource limits for system access.
- **State and worker**: memory, SQLite or PostgreSQL stores, and a lease-based worker that survives crashes.

Details are in [docs/architecture.md](docs/architecture.md).

## What it guarantees

| Guarantee | How | Proof |
| --- | --- | --- |
| A run never reports success it cannot prove | every write tool needs a verifier that re-reads the change | `tests/test_executor.py`, proof 7 |
| Sensitive actions need explicit approval | `requires_approval=True` tools are refused unless the caller names them | `tests/test_tools.py`, `tests/test_injection.py` |
| Writes are opt-in | a run with `allow_writes=False` cannot call a side-effecting tool | `tests/test_tools.py` |
| System access is jailed | allow-listed read-only programs, argv only, no shell, path jail, resource limits | `tests/test_sandbox.py` (21 tests) |
| External text cannot become authority | untrusted-data marking, policy from the run record, session scoping | `tests/test_injection.py`, `tests/test_isolation.py` |
| Crashed workers do not lose work | lease-based claiming, attempt counting, reclaim on expiry | `tests/test_worker_state.py`, `tests/test_postgres_store.py` |
| Failed steps get one bounded replan | replan skips work that already succeeded; a refusal is never replanned around | `tests/test_ops.py` |
| Cost and effort have ceilings | `Budget` for provider calls, tool calls, tokens and wall clock | `tests/test_ops.py` |
| Writes are not retried blind | a side-effecting tool is retried only if it declares `idempotent=True` | `tests/test_ops.py` |
| Sessions stay separate | session-scoped tools, query-scoped memory recall | `tests/test_isolation.py` |

## Limits, stated plainly

- **No container isolation.** The sandbox bounds what a model can name, not what a permitted program can do. Run untrusted workloads in a container or on a separate host.
- **Prompt-injection protection is mitigation, not a solution.** The runtime stops text from becoming authority. It cannot stop a model from calling an allowed, approved tool with bad arguments.
- **Not multi-tenant.** Isolation is per `session_id`. Use one database per tenant.
- **Tools are trusted code.** A registered tool runs with your process's privileges.

The full list, with the test behind each enforced behaviour, is in
[docs/limits.md](docs/limits.md) and [docs/security.md](docs/security.md).

## Run the checks

```bash
python -m unittest discover -s tests -t .   # 290 tests
python scripts/demo.py                      # 8 end-to-end proofs with printed evidence
bash scripts/ci.sh                          # ruff, bandit, pip-audit, tests, demo
```

290 tests, 8 executable end-to-end proofs. GitHub Actions
([`ci.yml`](.github/workflows/ci.yml)) runs lint, the security scan, the tests and
the proofs on Python 3.10, 3.11 and 3.12 for every push to `main` and every pull
request. The first run on this repository passed on all three versions.

## Evidence

- [`evidence/fingerprint.json`](evidence/fingerprint.json): the fingerprint of the rc5 candidate, with artifact hashes.
- [`release/evidence/`](release/evidence/): run logs from the candidate build (ruff, bandit, Python matrix, clean-room developer run).
- [`artifacts/`](artifacts/): the built wheel and sdist.

These are records of how the candidate was built and checked. The GitHub Actions
run is the check for the code in this repository.

## Package map

```
src/sphinx_agent_runtime/
  types.py            Goal, RunRecord, StepRecord, VerificationResult, Event
  errors.py           one exception per failure class, each with a stable code
  retry.py            RetryPolicy: bounded exponential backoff, jitter, retryability
  budget.py           Budget: provider calls, tool calls, tokens, wall clock
  providers/          base, scripted, openai_compatible, router (failover + cooldown)
  planning/           planner: prompt -> validated Plan (strict JSON, allow-listed tools)
  tools/              ToolSpec, registry, builtin notes, shell.read, files.read/write
  security/           sandbox policy, path jail, untrusted-data marking
  execution/          executor (retry, approval, refusal, replan), verifier (read-back)
  memory/             SessionMemory: per-session context with query-scoped recall
  state/              MemoryRunStore, SqliteRunStore, PostgresRunStore
  worker.py           claim -> execute -> requeue or fail
  runtime.py          AgentRuntime: the facade most projects use
```

## Status of each part

| Part | Status | Notes |
| --- | --- | --- |
| Planner, executor, verifier, worker | ready | tested on three Python versions |
| Memory (in-process, lexical) | ready | per session; no vector store, no persistence |
| SQLite storage | ready | single process, durable |
| PostgreSQL storage | ready, tested | needs `[postgres]`; tested against real PostgreSQL 16 |
| `shell.read` sandbox | ready, bounded | read-only allow-list; not a container |
| `files.read` / `files.write` | ready | jailed, write verified by read-back |
| Streaming | not supported | providers return a full completion; a provider subclass can stream |
| Multi-tenancy | not supported | isolation is per session; use one database per tenant |
| Vector/semantic memory | not supported | recall is lexical and query-scoped |
| Learning from feedback | not supported | out of scope for the runtime core |

## Documentation

- [docs/quickstart.md](docs/quickstart.md): install to first verified run
- [docs/architecture.md](docs/architecture.md): run lifecycle, leases, retries, verification, replans
- [docs/tools.md](docs/tools.md): writing tools, schemas, verifiers, approvals, the sandbox
- [docs/providers.md](docs/providers.md): providers, failover, writing your own
- [docs/storage.md](docs/storage.md): SQLite vs PostgreSQL, durability limits
- [docs/security.md](docs/security.md): what is enforced, what proves it, what is not protected
- [docs/limits.md](docs/limits.md): what the project does not do
- [docs/dependencies.md](docs/dependencies.md): dependencies and licenses
- [docs/release-checklist.md](docs/release-checklist.md): the gates a candidate must pass
- [CHANGELOG.md](CHANGELOG.md): every change with the reason and the test
- [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## Project status

Version 0.2.0rc5, a release candidate. The API may still change before 0.2.0.
No package is published to PyPI and no release has been tagged.

## License

MIT. See [LICENSE](LICENSE).
