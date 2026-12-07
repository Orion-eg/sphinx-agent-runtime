# Limits: what this project does not do

Read this before deploying. Every line below is a deliberate boundary, not a
to-do item. The tests in `tests/` prove the behaviour that exists; nothing here
is claimed to be handled.

## Isolation

- **No container or virtual-machine isolation.** `shell.read` bounds what the
  model can *name*: an allow-listed program, arguments that match a closed
  per-program specification (flags carrying paths or output files, and
  launcher programs, are refused), a jailed path, resource limits, no
  shell. It does not sandbox the program itself. A permitted binary with its own
  network code path still has that network access. For untrusted workloads, run
  the whole process in a container, a micro-VM (gVisor, Firecracker) or a
  separate host.
- **The sandbox is not a security boundary for a hostile handler.** Tool handlers
  are trusted code. Schema validation guards against a confused model, not
  against malicious code you chose to register.
- **No filesystem quotas beyond per-command limits.** `SandboxPolicy` caps a
  single child's file size, memory, CPU and process count. It does not cap the
  total disk a long-running agent can fill across many calls.
- **The process budget is counted per user id, not per call.** `RLIMIT_NPROC`
  counts every task the real user id holds on the machine, so
  `max_processes` is translated at spawn time into "what this uid holds now,
  plus the budget" (`security.sandbox.process_limit`). The child can still
  create at most `max_processes` further tasks; what changes is that an
  unrelated service on the same uid can no longer make an allow-listed program
  fail its first thread. If the process's own hard `RLIMIT_NPROC` is lower than
  that sum, the lower value wins and a command may still be refused - the only
  case where the machine, not the policy, decides.

## Prompt injection

- **Mitigation, not a solution.** The runtime removes the model's ability to turn
  text into authority: policy comes from the run record, external text is marked
  as data, a plan cannot grant approvals or reach another session, and a refusal
  is never replanned around. It cannot stop a model from being persuaded to call
  an *allowed, approved* tool with bad arguments. `tests/test_injection.py` proves
  the containment, not immunity.

## Tenancy

- **Not multi-tenant.** Isolation is per `session_id` inside one runtime. The
  store has no tenant concept (`tests/test_isolation.py`). For several customers,
  use one database (or schema) per tenant, or row-level security in your own
  store implementation.

## Model and cost

- **No per-caller rate limiting.** `Budget` caps one run's provider calls, tool
  calls, tokens and wall clock. It does not cap what a user does across many runs;
  that belongs to your API layer.
- **The wall clock binds during a call, not only before it.** A tool's bound
  is the smaller of its `ToolSpec.timeout_s` and the budget's remaining time;
  the deadline is re-checked when the tool returns; each provider attempt's
  total deadline is clamped to what is left. A run that overruns its budget
  fails with `budget_wall_clock` - it never succeeds late.
- **Tool timeouts are enforced, with one honest limit.** `ToolSpec.timeout_s`
  is a real bound in the registry. Subprocess-backed tools (the shell tool)
  are killed at the bound, process group included. An in-process Python
  handler cannot be force-killed - Python threads cannot - so the runtime
  stops waiting at the bound, records a `tool_timeout`, and discards the
  late result; the abandoned daemon thread never blocks the run. A handler
  that must be hard-stoppable belongs behind a subprocess or must poll
  `tools.base.current_tool_deadline` cooperatively.
- **No token-accurate accounting for every provider.** Tokens are counted when the
  provider reports usage; a provider that omits `usage` is not counted.
- **No streaming.** Providers return a full completion. A provider subclass can
  stream, but the runtime's planner expects a complete JSON answer.

## State and durability

- **Crash window.** The run record is written after each step. A crash between a
  tool's side effect and that write can repeat the step on recovery. This is why a
  side-effecting tool is retried automatically only when it declares
  `idempotent=True`; for writes, use a stable key and verify by reading back.
- **SQLite is single-writer.** One process, one machine. Use PostgreSQL for
  several workers.
- **Events are append-only by convention.** Nothing prevents a store
  implementation from rewriting history; ship events to an append-only sink if you
  need tamper evidence.

## Scope

- **No semantic memory.** Recall is lexical and scoped to the query and session.
- **No learning loop.** Feedback does not change prompts or behaviour.
- **No formal plan verification.** Allow-listing and schema checks bound what a
  plan can say, not what it should say.
- **No coverage number yet.** 290 tests exist; a coverage gate is not in place.
