# Architecture

```
        goal
          |
     [ Planner ]  -- provider (model) -->  validated Plan
          |                                  strict JSON, allow-listed tools,
          |                                  schema-checked arguments
     [ Executor ]
          |-- per step: policy check (writes allowed? approval given?)
          |-- ToolRegistry.validate(arguments)  (types, required, maxLength; undeclared keys refused or dropped per the schema's additionalProperties)
          |-- handler(args)
          |-- Verifier: independent read-back of the effect
          |-- retry on transient failures only, bounded backoff
          |
     [ RunStore ]  append-only events + run record (lease, attempts, steps)
          |
        result: status + summary built from evidence
```

## Run lifecycle

```
queued --claim(lease)--> running --+--> succeeded   (every executed step verified)
                                   +--> failed      (step failed, refused, or unverified)
                                   +--> queued      (transient failure, attempts remain)
```

A claim is transactional: `claim(worker_id, lease_s)` returns a run only if it is
queued and due, or running with an expired lease. The attempt count increments on
claim, so a reclaimed run carries the history of the worker that died. On
transient failure the run goes back to `queued` with `available_at` in the
future; on permanent failure it is `failed` with an error code.

While a worker executes, a heartbeat thread renews its lease
(`renew_lease`, every `lease_s / 3` by default), so a run whose tool or
provider call outlives the lease is *not* reclaimed mid-flight. Each claim
also stamps the record with a fresh `lock_token` - a claim epoch - and
`update` refuses a record whose token no longer matches the stored one
(`LeaseLostError`, code `lease_lost`). A worker that loses its lease
therefore cannot record results or overwrite its replacement's state; the
executor is told to stop before its next step. Fencing governs recorded
state, not physics: a tool call already in flight when the lease is lost
still lands, which is one more reason writes should be idempotent or
verified (see below).

Two workers can share one store - literally the same instance, from several
threads, or separate instances coordinating through the database; every store
operation is atomic in both shapes and records are snapshots, never live
objects (the full contract is in `docs/storage.md`). Crash recovery needs no
supervisor: the lease expires and the next claim picks the run up, and a claim
scans the whole queue, so a lease-exhausted run is failed in passing instead
of starving the runs behind it. The policy the run was submitted
with (writes allowed, approvals) is stored on the record, so a resumed run keeps
the same permissions - it does not inherit the resuming worker's defaults.

## Verification, not assertion

The executor never trusts a tool's return value for a state-changing step. Each
write tool declares a `verifier(args, output) -> VerificationResult` that reads
the effect back from the same source of truth the rest of the system uses. Three
outcomes:

- `verified=True` - the step counts as done, and its evidence goes into the summary;
- `verified=False` - the step fails, and so does the run;
- no verifier on a tool that declares side effects - the step is refused with
  "cannot be certified". The runtime would rather fail than claim an unproven write.

The run summary is assembled from step evidence, never from the plan's intent.

## Retries

| Layer | What retries | Policy |
| --- | --- | --- |
| Provider | timeouts, 5xx, connection errors | per-provider attempts, then next provider; auth, quota and rate-limit answers cool the provider and skip it for the rest of the call (a rate-limited provider is never retried inside its own cooldown) |
| Tool | transient tool failures | bounded exponential backoff (default 0.5s..8s) with jitter |
| Run | transient failures that survive the above | requeue with backoff, `max_attempts` on the record |

`is_retryable()` decides; a validation error or a refusal is never retried.

## Events

Every run writes an append-only log: `run.claimed`, `plan.created`, `plan.repaired`,
`plan.replanned`, `step.started`, `step.finished`, `step.refused`, `tool.retry`,
`tool.no_retry`, `run.lease_lost`, `run.requeued`, `run.succeeded`, `run.failed`.
Events are the audit trail; nothing in the runtime
depends on them for correctness, so a store can be replaced without losing
behaviour - only history.

## Budgets, replans, sandbox

- **Budget** (`budget.py`) is spent before each provider call and each tool call,
  and checked against the wall clock; `BudgetExceededError` carries which limit
  was hit. The router and the executor both spend from the same object. The wall
  clock is also enforced *during* a call: the executor passes the remaining time
  as the tool's bound and re-checks the deadline when the tool returns, and the
  router clamps each provider attempt's total deadline to what is left.
- **Replan** is bounded by `Executor.max_replans`. On a failed step the planner is
  asked again with the failure and the completed steps as context. The new plan
  skips work that already succeeded (same tool, same *validated* arguments - the
  planner stores the validator's output, defaults filled, so an omitted default
  cannot make completed work look new), so a write is not repeated. The failed
  record that triggered the replan is kept in the history marked `superseded`,
  and the run's verdict follows the final plan; a refusal is not replanned and
  never superseded: policy said no, so a new plan cannot help.
- **Sandbox** (`security/sandbox.py`) is a policy object: jail root, program
  allow-list, timeout, output cap and resource limits. `shell.read` and
  `files.*` are built from it, and both refuse anything outside the jail.

## Extension points

| You want | Implement |
| --- | --- |
| another model backend | `providers.base.Provider` (`complete(request: ProviderRequest) -> Completion`) |
| another store | `RunStore`: `create`, `create_idempotent`, `get`, `claim`, `renew_lease`, `update`, `append_event`, `events`, `list` |
| your own tools | `ToolSpec` with an input schema and optional verifier |
| different backoff | `RetryPolicy(base_delay_s, max_delay_s, max_attempts, jitter, sleep)` |
| plan format | `Planner` subclass overriding `parse()` |

## Deliberate limits

- **One process, no queue broker.** A store plus a lease is enough for the
  workloads this targets; add a broker by wrapping `Worker.run_once()`.
- **Replanning is bounded and off by default.** With `max_replans` set, a
  failed step triggers a bounded replan (see "Budgets, replans, sandbox"
  above): the new plan skips work that already succeeded, and a refusal is
  never replanned around. With the default `max_replans=0` a failed step
  fails the run. Separately, the planner itself gets exactly one repair
  round when a model reply fails validation.
- **No streaming.** Providers return a full completion; streaming belongs in a
  provider subclass that returns the assembled text.
- **Tool arguments are validated, not sandboxed.** A tool that runs shell
  commands is exactly as dangerous as its handler; see security.md.
