# Changelog

Every change in the hardening phase is logged here with its reason and the test
that proves it. Baseline for the phase: v0.1.0 (commit tagged `v0.1.0`).

## [0.2.0rc5] - acceptance closeout (2026-12-07)

Closes the six findings (N1-N6) of the final independent acceptance of
0.2.0rc3. No new features: only those six. Every fix carries a test that fails
on the rc3 tree.

### N1 - PostgreSQL cold start
`state/postgres_store.py`: schema creation now runs under
`pg_advisory_xact_lock` in the same transaction. `CREATE TABLE IF NOT EXISTS`
is not race-free in PostgreSQL: four stores created at the same instant on an
empty database collided in the catalog on `pg_type_typname_nsp_index` and three
of four raised `UniqueViolation`. **Tests**:
`tests/test_store_concurrency.py::PostgresColdStartTests` - four stores created
at one barrier on an empty database, then the documented 4-worker / 12-run
claim (12 runs, 12 effects, one attempt each). The store tests can also run
against an operator-started server through `SPHINX_TEST_PG_DSN` (one throwaway
schema per test), because `pgserver` has no installable release on every
platform.

### N2 - Dockerfile
The root `Dockerfile` never copied `docs/`, which `tests/test_docs_examples.py`
executes, so its own `pytest` step could not pass in a built image. It now
copies `docs/` and `examples/` and runs the suite, the example and the demo.
Not verified by a build: no container engine was available on either machine.

### N3 - package origin
The shipped tree is committed in the repository as an import commit followed by
this fix commit, so the bundle has a verifiable identity: `git archive <tag>`
reproduces the bundle's `sphinx/` tree byte for byte, and the import commit's
tree is byte-identical to the tree Muse delivered in
`sphinx-0.2.0-rc3-full.zip` (sha256 `3c5cc06f...f7cd`). The tree did not
descend from the repository's earlier history: 30 of 34 source files differ
from that line and the commits the rc3 bundle named (`4d3c62fd`, `8d1877b4`)
do not exist in it. The earlier history is therefore unprovable and is not
claimed.

### N4 - project URLs
The three `github.com/OWNER/...` placeholders are gone from `pyproject.toml`
and therefore from the wheel `METADATA`. Nothing is published, so there is no
real URL to name; an absent field is honest, an invented one is not.

### N5 - suite portability
`docs/quickstart.md`, `docs/tools.md` and the test that executes the quickstart
no longer use `/srv/agent-workspace` and no longer need root: the jail root is
a temp directory the process owns.
`tests/test_docs_examples.py::test_quickstart_blocks_run_in_document_order`
passes as an ordinary user.

### N6 - the per-call process budget on a shared machine
`security/sandbox.py`: `RLIMIT_NPROC` is counted per real user id, so a bare
budget of 16 stopped `sort` and `du` from creating their first thread on any
box where that uid already held more than 16 tasks (271 on the acceptance
server) - every such call aborted with SIGABRT (-6) and empty output.
`process_limit()` now translates the budget into "the uid's current task count,
plus the budget, plus a small margin", capped by the process's own hard limit.
The child can still spawn at most `max_processes` further tasks, so what one
tool call can spawn stays bounded. **Tests**: `tests/test_resource_budget.py`
(3 tests) - `sort` and `du` succeed while 64 extra tasks are held under the
same uid, the computed limit is the uid count plus the budget (and not
unlimited), and a child under that limit cannot spawn a burst.

### Docs and metadata
- Test counts updated to 290 in README, quickstart, limits and the release
  checklist; the suite asserts them.
- Version `0.2.0rc5` in `pyproject.toml`, `__init__.__version__`, README and
  SECURITY.

## [0.2.0rc3] - final hardening (release candidate, 2026-12-07)

An independent acceptance review of rc2 returned 11 FAILs (sandbox escapes,
duplicate execution, thread-unsafe stores, unenforced timeouts, a broken
documented front door). This section records the repair programme, one entry
per phase; each fix landed with regression tests that fail on the rc2 tree.

### Fixed - sandbox argument model (P0-A)
- `security/sandbox.py`: the "skip anything starting with `-`" checker is
  replaced by a closed per-program argument specification
  (`ARGUMENT_SPECS` + `validate_arguments`): every flag is named with the
  kind of value it takes, path operands are jail-checked in every form
  (separated, attached, `--flag=value`), and unknown flags/programs are
  refused by default. This closes `env` as a launcher (reduced to a
  print-only form - see docs/security.md for the disposition and the maintainers
  decision it waits on), `sort -o`/`uniq` write operands, `grep -f` and
  the `--files0-from` family, plus escapes found in the audit beyond the
  report (`sort --random-source`/`-T`, `grep --exclude-from`, `tail
  --pid`, dereference flags). `run_command` also jails TMPDIR.
- **Tests**: `tests/test_sandbox_hardening.py`, 45 tests.

### Fixed - lease renewal, fencing, idempotency (P0-B, P0-C)
- `worker.py` + stores: a claimed run's lease is renewed by a heartbeat
  thread (`renew_lease`, every `lease_s / 3`); each claim stamps a fencing
  `lock_token` and a stale owner's `update` raises `LeaseLostError`. A
  live run can no longer be reclaimed and executed twice.
- `runtime.py` + stores: `submit`/`run` accept an `idempotency_key`
  (session-scoped, stored durably in all three stores). Same key + same
  request returns the original run in any state; same key + different
  request raises `IdempotencyConflictError`. Keys never expire.
- **Tests**: `tests/test_lease_ownership.py` (11), `tests/test_idempotency.py` (12).

### Fixed - replan normalisation, verdict, timeouts (P0-D, P0-E, P0-F)
- The planner stores the VALIDATED arguments as the step's canonical form
  (defaults filled), so a replan can no longer re-execute a completed
  write whose only difference was a filled default.
- `StepRecord.superseded`: a replan that replaces a failed step no longer
  leaves the run FAILED after all work completed; the verdict follows the
  final plan, the superseded failure stays in the history, and a refusal
  poisons the run at the aggregation layer too.
- `ToolSpec.timeout_s` is enforced (subprocess tools are killed at the
  bound; in-process handlers are bounded-wait with the late result
  discarded - the honest limit is documented), the wall-clock budget is
  enforced during tool calls, and provider calls have a total deadline
  (slow-drip bounded), clamped to the run budget by the router.
- **Tests**: `tests/test_replan_normalization.py` (9),
  `tests/test_replan_verdict.py` (11), `tests/test_timeouts.py` (12),
  `tests/test_provider_deadline.py` (7).

### Fixed - store concurrency contract (mission section 4)
- All three stores: a shared instance is thread-safe by construction
  (per-instance serialisation), separate instances stay equally safe via
  database arbitration, records are snapshots, `update` never creates,
  and `claim` scans the whole queue (a lease-exhausted head no longer
  starves later runs - in the Memory store, in bounded form in the
  durable stores). Measured on rc2: SQLite lost 37 of 50 concurrent
  submissions; PostgreSQL completed 0 of 50. Both now complete 50/50.
- **Tests**: `tests/test_store_concurrency.py`, 31 tests.

### Fixed - front door, findings sweep, documentation (P1)
- Session id: the runtime injects the run's own session **before
  validation** (planner parse + registry) for session-scoped tools whose
  schema declares it; the planner prompt states the run's session and
  tells the model to omit the argument. A supplied conflicting id still
  meets the refusal - never a silent rewrite. The README flow now works
  with a model that cannot know the id.
- `AgentRuntime.from_provider`/`from_providers` accept `budget=` and
  `max_replans=` (quickstart sections 8/9 as documented); `builtin_tools()`
  works with no store argument; the providers.md provider example is
  rewritten to the real protocol (`complete(request) -> Completion`) and
  its first block's imports are completed.
- Serialisation: `StepRecord.to_dict` writes `ToolResult.call_id`/`tool`
  (they were read back but never written, so persisted results lost their
  identity). Dead code `sandbox.looks_like_path` removed.
- Undeclared arguments: the tolerant-schema drop is no longer silent -
  `PlanStep.dropped_arguments` records the dropped names and the
  `step.finished` event repeats them (refusal-by-default was not adopted:
  the canonical-form rule is pinned by the replan tests; every built-in
  tool refuses via `additionalProperties: False`).
- Router: a rate-limited provider is cooled and skipped for the rest of
  the call instead of being retried inside its own cooldown.
- `AgentRuntime.run()` waits for its own run's terminal state instead of
  returning a mid-flight snapshot when other runs consumed the drain
  budget.
- Events: `step.started`, `step.refused` and `plan.repaired` - listed in
  architecture.md but never emitted - are now emitted where they happen.
- Documentation audit: test counts corrected everywhere to the real suite
  size and pinned by a test; `plan_invalid` corrected to the real codes;
  architecture.md's "Plans are static" and "5s..300s" retry claims
  corrected; README points at the shipped `evidence/fingerprint.json`,
  names the real release-candidate artifacts, and no longer links the missing
  `docs/audit-orion.md`; the README and quickstart examples pass the
  provider's required `name`. An executable-docs harness
  (`tests/test_docs_examples.py`) now runs every python block in README,
  quickstart and providers.md, so doc drift fails the suite.
- **Tests**: `tests/test_front_door.py` (17),
  `tests/test_additional_findings.py` (15), `tests/test_docs_examples.py` (15).

### Release preparation - rc3 packaging
- Version is `0.2.0rc3` in `pyproject.toml`, `__init__.__version__`, the
  README status line and the README artifact names - one version, everywhere.
- `scripts/fingerprint.py` **measures** instead of remembering: the unittest
  counts come from running the suite at fingerprint time, the proof count
  from running the demo, the devtest count from the transcript written
  against the same build's wheel, and the artifact hashes from the built
  files. A measurement that did not happen is recorded as missing (null),
  never as a remembered number.
- The CI workflow (`.github/workflows/ci.yml`) runs the Python
  3.10/3.11/3.12 matrix with ruff, bandit, the dependency audit, the full
  suite and the demo, and fails the build if any gate fails. It ships
  in-repo; it has not run on a hosted platform (no repository is hosted -
  publication needs the maintainers' approval).

### Upgrading from rc2
- **No database migration step.** The durable stores gain the
  `idempotency_keys` table automatically on first open (same
  `CREATE TABLE IF NOT EXISTS` schema block); existing databases keep
  working. `idempotency_key` on `submit`/`run` is opt-in: without a key,
  behaviour is exactly rc2's.
- **Store contract, one behaviour change:** `update()` on a run that was
  never created now raises `KeyError` in the durable stores (rc2 silently
  upserted a phantom run), matching the Memory store. Records returned by
  the stores are snapshots - mutating them changes nothing without
  `update()`.
- **Sandbox:** `env` through `shell.read` is print-only (bare / `-i` /
  `-0` / `NAME=VALUE`); a command operand - and every other program's
  write/path-bearing flag - is refused. A plan that relied on
  `env CMD ...` or `sort -o` will now be refused, by design.
- **Timeouts are enforced during calls:** a tool that overruns its
  `timeout_s` or the run's remaining wall-clock budget is now recorded as
  a timeout / budget failure instead of running to completion.
- **Events added:** `step.started`, `step.refused`, `plan.repaired`,
  `run.lease_lost` are emitted; `PlanStep.dropped_arguments` records any
  argument a tolerant schema dropped (strict schemas still refuse).
- **Session-scoped tools:** the runtime injects the run's `session_id`
  before validation when a plan omits it; a plan naming a different
  session is still refused.
- `AgentRuntime.from_provider`/`from_providers` accept `budget=` and
  `max_replans=`; `builtin_tools()` can be called with no store.

## [0.2.0rc2] - identity applied (release candidate)

The maintainers approved the project identity on 2026-12-07. This candidate carries it.
The diff is names, docs and metadata only: no logic, interface or architecture
changed, and the ORION core was not touched.

### Changed
- Product name **SPHINX**, tagline **Think. Act. Verify.**, attribution **by ORION**.
- Distribution `orion-agent-runtime` -> `sphinx-agent-runtime`; import package
  `orion_agent_runtime` -> `sphinx_agent_runtime` (directory moved with `git mv`).
- Public exception base `OrionRuntimeError` -> `SphinxRuntimeError`.
- Environment variables `ORION_RUNTIME_*` -> `SPHINX_RUNTIME_*`.
- Default SQLite file `orion-runs.db` -> `sphinx-runs.db`.
- README, SECURITY, CONTRIBUTING, docs, examples and scripts carry the new name.
- The identity decision was recorded in a naming document that is no longer part of this repository.
- `docs/final-report.md` and `release/REPORT.md` are dated reports and keep their
  original wording; both are excluded from the sdist.

### Unchanged
- 101 tests, 8 end-to-end proofs and the 12-check clean-room developer run pass on
  this candidate exactly as they did on `v0.2.0-rc1`.

## [0.2.0-rc1] - release candidate (frozen)

No code changes. Packaging, disclosure and identity work only.

### Added
- `SECURITY.md` (disclosure process, what counts as a security issue, how fixes land).
- `CONTRIBUTING.md` (setup, the project's rules, tests, release process).
- `docs/limits.md`: the explicit list of what the project does not do: no container
  isolation, injection mitigation not immunity, no multi-tenancy, tool permission
  bounds, cost and durability limits.
- `docs/dependencies.md`: zero runtime dependencies, optional extras with licenses.
- A naming document with three identity options (no longer part of this repository). No name applied.
- `docs/release-checklist.md`: the gates, and what needs maintainer approval.
- `scripts/release.sh`, `scripts/devtest.sh`, `scripts/devtest_scenario.py`:
  build the candidate, run the clean-room developer test against the built wheel,
  and record the fingerprint and evidence.
- `release/fingerprint.json` and `release/evidence/`: the frozen candidate's
  identity (commit, artifact hashes, test results).
- README: install and upgrade instructions, and a plain statement of the security
  limits.

### Why
The hardening phase ended with a verdict of READY AFTER MAINTAINER APPROVAL. This phase
freezes that exact code, proves the frozen artifacts are the ones tested, and
states the limits where a reader will actually see them.

## [Unreleased] - pre-release hardening

### Added - PostgreSQL storage (operational item 1)
- `state/postgres_store.py`: `PostgresRunStore`, the same store contract as SQLite
  with claiming via `SELECT ... FOR UPDATE SKIP LOCKED`, so several workers share
  one queue with no broker. Optional dependency: `pip install -e ".[postgres]"`.
- **Why**: SQLite is fine for one process and a local file; a real deployment
  needs a server that many workers can claim from at once.
- **Tests**: `tests/test_postgres_store.py`, 9 integration tests against a real
  PostgreSQL 16 (bundled via the `pgserver` dev dependency): round trip, duplicate
  refusal, exclusive claim, expired-lease reclaim, lease exhaustion, ordered
  scoped events, 12 runs claimed by 4 concurrent workers with no double
  assignment, session filtering, and a full runtime run stored on Postgres.
  The tests skip with a reason if the extras are absent - they never fake a pass.
- docs/storage.md compares SQLite and PostgreSQL honestly.

### Added - replanning, budgets, safe retries (operational items)
- `budget.py`: `Budget` with provider-call, tool-call, token and wall-clock
  ceilings, enforced inside the router and the executor (spent *before* a call,
  so the last call cannot slip past the limit). New `BudgetExceededError` with a
  per-limit code, and it is never retried.
- `Executor.max_replans`: a failed step triggers one bounded replan with the
  failure and the already-done steps as context. A replan skips work that already
  succeeded, so a write is never repeated, and a **refusal is never replanned
  around** (a refusal means policy said no, not that the plan was wrong).
- `ToolSpec.idempotent`: a side-effecting tool is retried only when it declares
  its effect repeatable. Otherwise a timeout after the write landed fails the
  step instead of writing twice. Event `tool.no_retry` records the decision.
- **Why**: the previous release had no ceiling on calls, no recovery from a
  failed step, and retried every tool failure including writes.
- **Tests**: `tests/test_ops.py`, 12 tests.
- Found and fixed while testing: the run summary judged the *first* failed
  attempt even after a replan fixed it, so a recovered run reported failure. The
  summary now keeps one attempt per (tool, arguments) and a success wins.

### Added - prompt-injection containment (security item 2)
- `security/provenance.py`: `mark_untrusted()` wraps external text (goal, context,
  tool output) in `<untrusted-data>` with a notice that it carries no authority.
  The planner prompt now states the rule: a plan cannot grant permissions,
  approvals, tools or roles, and refusals must not be routed around.
- `ToolSpec.session_scoped` + enforcement in `ToolRegistry.execute`: a tool that
  reads or writes one session's data refuses a call naming another session, and
  the runtime overwrites the argument with the run's own session.
- **Why**: the previous release documented injection as "not solved" but nothing
  tested whether a fooled plan could escalate. Now there is a test per escalation
  route.
- **Tests**: `tests/test_injection.py`, 8 tests: injected goal cannot enable
  writes, cannot self-approve, cannot escape the jail, cannot exceed the step
  budget; injected tool output cannot authorize a write; a plan cannot address
  another session; the prompt really carries the wrapper and the policy line.
- Found and fixed while testing: `notes.*` tools accepted any `session_id` from
  the plan, so a plan naming another session could read its notes. That was a
  real cross-session hole, not a documentation gap.

### Added - session isolation (security item 3)
- `tests/test_isolation.py`, 7 tests: cross-session reads return nothing, a plan
  naming another session is refused with `not_authorized`, the runtime overwrites
  the session argument, memory recall does not cross sessions, four sessions
  writing concurrently stay separate, SQLite runs of two sessions stay separate,
  and the store has no tenant concept (so "multi-tenant ready" cannot be claimed).
- docs/security.md states the limit in the same words the test asserts.

### Added - sandboxed system access (security item 1)
- `security/sandbox.py`: `SandboxPolicy` (jail root, program allow-list, timeout,
  output cap, file/memory/CPU/process limits, minimal environment) and
  `resolve_under()`, which resolves a path and refuses anything outside the root,
  including symlinks planted inside it.
- `tools/shell.py`: `shell.read` runs one allow-listed, read-only program with an
  argv list (never a shell), jailed arguments, a minimal environment and resource
  limits. `shell_tool()` refuses to build if the policy allows a write-capable
  program: those need their own tool with a verifier.
- `tools/files.py`: `files.read` / `files.write` confined to the jail;
  `files.write` is verified by reading the file back from disk.
- **Why**: the previous release shipped no shell tool, so the risk was "a user who
  adds one gets whatever their handler does". Now the shipped way to give a model
  system access is bounded, and the unbounded way is refused at construction.
- **Tests**: `tests/test_sandbox.py`, 21 tests, one per attack: absolute path,
  `..` traversal, symlink escape, sibling-prefix path, `/bin/cat`, `sh -c`,
  non-allow-listed program, write-capable program, `; rm -rf /` and `$(id)`
  metacharacters, output flood, timeout kill, environment leak, plus the positive
  controls (a jailed read still works, the write verifier catches a lie).
- Found and fixed while testing: a bare filename argument was not jailed at all
  (only arguments containing `/` were), so `cat escape` followed a symlink out of
  the jail; `find` was dropped from the allow-list because `-exec`/`-delete`
  defeat the read-only intent; the timeout never fired on a silent child because
  the reader blocked on a pipe.
