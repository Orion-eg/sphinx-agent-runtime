# Security model

This page states what the runtime enforces, what proves it, and what it does
**not** protect against. The claims are deliberately narrow: a security claim
without a test in this repository is not a claim we make.

## Enforced, with the test that proves it

| Control | Where it lives | Proof |
| --- | --- | --- |
| Writes are opt-in | `ToolContext.allow_writes` | `tests/test_tools.py::test_write_refused_when_writes_disabled` |
| Sensitive tools need explicit approval | `ToolSpec.requires_approval` + `approved` set | `tests/test_tools.py::test_approval_gate` |
| A tool cannot reach another session's data | `ToolSpec.session_scoped`; the run's session is injected before validation and a conflicting one is refused by the registry | `tests/test_isolation.py::test_a_plan_naming_another_session_is_refused`, `tests/test_front_door.py` |
| A state change is only "done" after an independent read-back | `Verifier` | `tests/test_executor.py::test_write_without_verifier_cannot_be_certified` |
| A lying handler cannot produce a success | verifier + summary | `tests/test_end_to_end.py::test_proof_7` |
| System access is jailed: no shell, allow-listed programs only | `security/sandbox.py`, `tools/shell.py` | `tests/test_sandbox.py` (21 tests) |
| A program cannot be talked into writing, reading through flag values, or launching another program: every argument must match a closed per-program specification; flags whose value is a path or an output file (`sort -o`, `grep -f`, `wc/du --files0-from`, ...) and launcher forms (`env <command>`, `sort --compress-program`) are refused | per-program argument specifications (`ARGUMENT_SPECS`, `validate_arguments`) in `security/sandbox.py` | `tests/test_sandbox_hardening.py` |
| Paths cannot escape the jail (`..`, absolute, symlink) | `resolve_under()` | `tests/test_sandbox.py::test_symlink_out_of_jail_is_refused` |
| Commands cannot run forever or flood output | `SandboxPolicy` limits | `tests/test_sandbox.py::test_timeout_kills_the_process`, `test_output_is_capped` |
| A legitimate command still runs when the machine is busy: the per-call process budget is translated into what the user id already holds plus the budget | `process_limit()` in `security/sandbox.py` | `tests/test_resource_budget.py` (3 tests) |
| A child process does not inherit the runtime's environment | minimal env in `run_command` | `tests/test_sandbox.py::test_child_environment_is_minimal` |
| External text cannot grant permissions or approvals | provenance marking + policy from the run record | `tests/test_injection.py` (8 tests) |
| A refusal cannot be replanned around | executor replan rule | `tests/test_ops.py::test_replan_cannot_turn_a_refusal_into_a_write` |
| A run stops at its cost ceiling | `Budget` in router and executor | `tests/test_ops.py::BudgetTests` (5 tests) |
| A failed side effect is not retried blind | `ToolSpec.idempotent` | `tests/test_ops.py::test_side_effect_tool_is_not_retried_blind` |

### A note on `env`

`env` is a launcher by design (`env CMD ...` runs a command), so it cannot
stay on the allow-list in its general form. It has NOT been removed from
the list; it has been reduced to a **print-only form**, and the launcher
capability - the actual defect - is eliminated and regression-tested
(`tests/test_sandbox_hardening.py`). Its argument specification can
express only: bare `env`, `-i`/`--ignore-environment`, `-0`/`--null`, and
`NAME=VALUE` assignment operands. A command operand is inexpressible (any
non-assignment operand is refused), and every value-taking option (`-u`,
`-C`, `-S`, `--unset`, `--chdir`, `--split-string`) is refused by its
absence from the specification. Under that grammar `env` can only print
the minimal, policy-controlled environment and exit.

Why the name was not deleted outright: the shipped suite's
`test_child_environment_is_minimal` uses bare `env` as its probe that the
child process does not inherit the runtime's environment, and the
hardening programme's governance forbids editing existing tests. Deleting
`env` would have forced either a red suite or a forbidden test edit;
constraining it is the disposition the programme sanctions for a program
that can be made safe by a per-program argument validator. **Flagged for
the maintainers' decision at acceptance:** if full removal is nevertheless
required, it is a one-line change whose only cost is rewriting that one
test's probe.

## What prompt injection can and cannot do

The runtime cannot stop a model from being fooled. What it does is remove the
model's ability to turn text into authority:

- the goal, the context and tool outputs are wrapped in `<untrusted-data>` and
  the planner prompt states that this text carries no authority;
- the plan cannot change `allow_writes`, the approved set, the session, the
  budget or the tool list: all of those come from the run record;
- a tool that is not in the registry cannot be called, whatever the model writes;
- a plan that names another session is refused, not silently rewritten;
- an injected instruction that asks for a write gets `not_authorized` or
  `approval_required`, and the test asserts the file was not created.

What remains: a model that is fooled into calling an *allowed, approved,
verified* tool with bad arguments will do exactly that. Injection changes what
the agent tries, not what it is allowed to do.

## What is not protected

- **No container or VM isolation.** `shell.read` bounds what the model can name
  (program, arguments, paths, resources) but a permitted binary that has its own
  network code path still has it. For untrusted workloads, run the whole process
  in a container, a gVisor sandbox or a separate machine.
- **No multi-tenancy.** Isolation is per `session_id` inside one runtime. There
  is no tenant concept in the store (`tests/test_isolation.py::test_store_has_no_tenant_concept`).
  For tenants, use one database per tenant or row-level security in your store.
- **Tool handlers are trusted code.** Schema validation is a guardrail against a
  confused model, not a security boundary for a hostile handler.
- **No rate limiting per caller, no spend cap beyond `Budget`.** Provider quotas
  and billing limits belong to the provider account.
- **Plans are not formally verified.** Allow-listing and schema checks bound what
  a plan can say, not what it should say.

## Reporting a problem

Open an issue with the failing test or a reproduction. Security-relevant reports
get a test in `tests/` before a fix, and the fix is not considered done until
that test fails without it.
