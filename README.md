# SPHINX

**Think. Act. Verify.**

_by ORION_

![tests](https://img.shields.io/badge/tests-290%20passing-informational)
![python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue)
![runtime dependencies](https://img.shields.io/badge/runtime%20dependencies-0-brightgreen)
![license](https://img.shields.io/badge/license-MIT-blue)

_Badges describe the RC5 candidate validation snapshot; GitHub Actions runs the
current test matrix on pushes and pull requests._

A small, dependency-free agent runtime: a model plans, tools execute, and every
success claim is checked against real state before a run is allowed to call
itself finished.

Extracted from a production agent system, then hardened for outside use. The
runtime is a reimplementation against clean interfaces: the production system's
data layer, tenancy and business models stay private.

- Python 3.10, 3.11 and 3.12, **zero runtime dependencies** (standard library only)
- 290 tests, 8 executable end-to-end proofs, and a clean-room developer run, all reproducible
- MIT licensed
- Status: **v0.2.0rc5 release candidate**, prepared as a public source repository snapshot. This repository does not
  publish a package or create a release automatically.

**Validation evidence.** The original RC5 candidate fingerprint is preserved at
[`evidence/fingerprint.json`](evidence/fingerprint.json), with supporting run logs in
[`release/evidence/`](release/evidence/) and the shipped wheel/sdist in [`artifacts/`](artifacts/).
These are historical candidate records, not a substitute for the GitHub Actions run on this repository.

**Validation note.** The original RC5 package records local validation results;
those historical results are not a substitute for the GitHub Actions run on this
repository. There is no container isolation either. The sandbox bounds what a model can name
(program, path, resources); it does not bound what a permitted program can do. See
[docs/limits.md](docs/limits.md).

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

## Install

```bash
pip install -e .                 # from a checkout, editable
pip install -e ".[postgres]"     # plus PostgreSQL storage
```

From a built artifact (what the release candidate ships):

```bash
python -m build --wheel --sdist            # produces dist/
pip install artifacts/sphinx_agent_runtime-0.2.0rc5-py3-none-any.whl
pip install "artifacts/sphinx_agent_runtime-0.2.0rc5.tar.gz[postgres]"
```

**Upgrading**: there is no published index yet, so an upgrade is
`pip install --upgrade <new artifact>`. Check `CHANGELOG.md` for behaviour changes
before upgrading across a minor version. Nothing is published to PyPI, and
nothing will be without the owner's approval.

## Security limits, stated plainly

These are not roadmap items, they are boundaries you must design around. The full
list, with the test that proves each enforced behaviour, is in
[docs/limits.md](docs/limits.md) and [docs/security.md](docs/security.md).

- **No container isolation.** The sandbox bounds what a model can name (program,
  path, resources), not what a permitted binary can do. Run untrusted workloads in
  a container or a separate host.
- **Prompt-injection protection is mitigation, not a solution.** The runtime
  removes the model's ability to turn text into authority. It cannot stop a model
  from being persuaded to call an allowed, approved tool with bad arguments.
- **Not multi-tenant.** Isolation is per `session_id` in one runtime; the store has
  no tenant concept. Use one database per tenant, or row-level security.
- **Tool permissions are bounded by the registry, not by the OS.** A tool you
  register is trusted code with your process's privileges unless you sandbox the
  process itself.

## Twelve lines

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

Run it offline first: `python examples/01_quickstart.py` (scripted provider, no key).

## Try the whole thing

```bash
python -m unittest discover -s tests -t .   # 290 tests
python scripts/demo.py                      # 8 end-to-end proofs with printed evidence
bash scripts/ci.sh                          # every gate: ruff, bandit, pip-audit, tests, demo
python examples/03_custom_tools.py          # your own tools, approval gating, verification
```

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

- [docs/quickstart.md](docs/quickstart.md) - install to first verified run
- [docs/architecture.md](docs/architecture.md) - run lifecycle, leases, retries, verification, replans
- [docs/tools.md](docs/tools.md) - writing tools, schemas, verifiers, approvals, the sandbox
- [docs/providers.md](docs/providers.md) - providers, failover, writing your own
- [docs/storage.md](docs/storage.md) - SQLite vs PostgreSQL, durability limits
- [docs/security.md](docs/security.md) - what is enforced, what proves it, what is not protected
- [docs/limits.md](docs/limits.md) - what the project does not do, in plain terms
- [docs/dependencies.md](docs/dependencies.md) - dependencies and licenses
- [docs/name-options.md](docs/name-options.md) - the identity decision (SPHINX, by ORION) and the options weighed
- [docs/release-checklist.md](docs/release-checklist.md) - the gates a candidate must pass
- [SECURITY.md](SECURITY.md) - how to report a vulnerability
- [CONTRIBUTING.md](CONTRIBUTING.md) - how to work on the project
- [CHANGELOG.md](CHANGELOG.md) - every change in the hardening phase, with the reason and the test

## License

MIT - see [LICENSE](LICENSE).
