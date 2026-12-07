# Tools

A tool is a name, a JSON-schema input, a handler, and a policy.

```python
from sphinx_agent_runtime import ToolSpec, VerificationResult

def write_file(args):
    FILES[args["path"]] = args["content"]
    return {"path": args["path"], "bytes": len(args["content"])}

def verify_write(args, output):
    return VerificationResult(
        verified=FILES.get(args["path"]) == args["content"],
        method="write_file",
        detail="re-read the file after the write",
        evidence={"path": args["path"], "bytes": output["bytes"]},
    )

write = ToolSpec(
    name="files.write",
    description="Write a text file.",
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "maxLength": 200},
            "content": {"type": "string", "maxLength": 4000},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    },
    handler=write_file,
    side_effects=True,      # needs allow_writes on the run
    verifier=verify_write,  # required for a state-changing step to be certifiable
)
```

## Policy flags

| Flag | Meaning |
| --- | --- |
| `side_effects=True` | the tool changes state; the run must pass `allow_writes=True` |
| `requires_approval=True` | the tool is refused unless its name is in the run's `approved` set |
| `verifier=...` | independent read-back; without it a side-effecting step cannot succeed |

## Argument validation

The registry validates against the declared schema before the handler runs:
required keys, primitive types, `maxLength`, `enum`, `minimum`/`maximum`.
An invalid call is a validation failure, not a tool error - it is not
retried. At plan time the plan is rejected and the run fails with the
validation error's code (`tool_input_invalid` for bad arguments,
`validation_error` for a structurally invalid plan); a call that reaches
execution anyway fails the step with `tool_input_invalid`.

What happens to an argument the schema does not declare depends on
`additionalProperties`:

- `additionalProperties: False` - the argument is **refused**, as above.
  Every built-in tool sets this, and your tools should too, unless you
  deliberately want the tolerant mode:
- `additionalProperties: True` or absent - the argument is **dropped** by
  validation. It never reaches the handler, and the validated dict (without
  it) is the call's canonical arguments - the form the plan stores, the
  executor records and replan signatures compare. The drop is not silent:
  the plan step records the dropped names (`PlanStep.dropped_arguments`,
  persisted with the plan) and the `step.finished` event repeats them, so
  the audit trail shows exactly what was thrown away.

Validation is a guardrail against a confused model, not a security boundary: it
does not make a dangerous handler safe.

## Timeouts

`timeout_s` on a `ToolSpec` is a real bound, enforced by the registry on
every call; the executor may tighten it to the run's remaining wall-clock
budget. What enforcement means depends on the tool kind:

- **Subprocess tools** (the built-in shell tool): the child process group is
  killed at the bound. The work really stops, children included.
- **In-process handlers**: Python threads cannot be killed safely, so the
  runtime stops waiting at the bound, records the step as a `tool_timeout`
  failure, and discards the handler's late result if it ever returns. The
  handler runs in a daemon thread, so it cannot block the run or process
  exit. A handler that must be hard-stoppable should run its work in a
  subprocess, or poll `sphinx_agent_runtime.tools.base.current_tool_deadline`
  (an absolute monotonic deadline for the current call) cooperatively.

A timed-out tool follows the same retry rule as any other failure:
side-effecting tools are retried only when declared `idempotent`.

## Session scoping

Session-scoped tools declare `session_id` in their schema, but the value is
the run's, never the model's: the planner prompt tells the model to omit it,
and the runtime injects the run's own session **before validation** (in the
planner's parse and again in the registry), so a plan that omits it - the
normal case - validates and runs. A plan that supplies a *different* session
id is refused with `not_authorized`, never silently rewritten, so a plan
cannot reach another session's data even if the model emits a wrong id on
purpose. (For a session-scoped tool whose schema does not declare
`session_id` at all, the registry stamps the handler's copy after
validation; the recorded arguments keep their canonical, unstamped form.)

## Flags that change behaviour

| Flag | Meaning |
| --- | --- |
| `side_effects=True` | needs `allow_writes=True` on the run |
| `requires_approval=True` | refused unless the tool name is in the run's `approved` set |
| `verifier=...` | independent read-back; without it a side-effecting step cannot succeed |
| `idempotent=True` | the effect is safe to repeat, so a transient failure may be retried |
| `session_scoped=True` | the tool belongs to one session; a call naming another session is refused |

## Sandboxed system access

```python
import tempfile
from pathlib import Path

from sphinx_agent_runtime import SandboxPolicy, files_tools, shell_tool

workspace = Path(tempfile.mkdtemp(prefix="sphinx-workspace-"))   # any directory you own
policy = SandboxPolicy(root=workspace)                          # the jail
tools = [shell_tool(policy), *files_tools(policy)]
```

`shell.read` runs one program from a read-only allow-list (`ls`, `cat`, `grep`,
`wc`, `head`, `tail`, `echo`, `env`, `stat`, `du`, `sort`, `uniq`, `cut`, `pwd`,
`sleep`) with an argv list and no shell. Every argument must match the
program's closed per-program specification in `security/sandbox.py`: flags
that carry a path or an output file (`sort -o`, `grep -f`,
`wc --files0-from`, ...) and launcher forms are refused, and every path
operand is resolved inside the jail, so `..`, absolute paths and symlinks
out of the root are refused. The child gets a minimal environment and CPU, memory, file-size,
descriptor and process limits, plus a wall-clock timeout and an output cap.
`shell_tool()` refuses to build if the policy allows a program that can write:
that needs a dedicated tool with a verifier.

`files.write` is jailed and verified by reading the file back from disk.

## Built-in tools

| Tool | Side effects | Notes |
| --- | --- | --- |
| `notes.add` | yes | writes to a `NotesStore`, verified by reading the note back |
| `notes.list` | no | |
| `notes.count` | no | |

They exist to make the runtime runnable out of the box and to be the reference
implementation of a verified write. Replace them with your own domain tools.
