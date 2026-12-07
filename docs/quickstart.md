# Quickstart

## 1. Install

```bash
git clone https://github.com/Orion-eg/sphinx-agent-runtime.git && cd sphinx-agent-runtime
python -m pip install -e .
python -m unittest discover -s tests -t .    # 290 tests
```

## 2. First run, no API key

```bash
python examples/01_quickstart.py
```

It uses a scripted provider: the "model" is a canned plan, so you see the whole
pipeline - plan validation, tool call, verification, event log - without a key.

## 3. A real model

Any OpenAI-compatible endpoint works.

```bash
export SPHINX_RUNTIME_BASE_URL=https://api.groq.com/openai/v1
export SPHINX_RUNTIME_MODEL=llama-3.3-70b-versatile
export SPHINX_RUNTIME_API_KEY=...
python examples/02_openai_compatible.py
```

Local, no key: `SPHINX_RUNTIME_BASE_URL=http://localhost:11434/v1 SPHINX_RUNTIME_MODEL=llama3.1`.

## 4. Your own goal

```python
from sphinx_agent_runtime import AgentRuntime, OpenAICompatibleProvider, RetryPolicy

runtime = AgentRuntime.from_provider(
    OpenAICompatibleProvider(name="main", base_url="...", model="...", api_key="..."),
    retry=RetryPolicy(max_attempts=3, base_delay_s=1.0),
)

run = runtime.run(
    "Write a note titled 'standup' with today's blockers.",
    session_id="user-42",
    allow_writes=True,          # writes are opt-in
)

print(run.status.value)
print(run.summary)              # evidence, or the reason it failed
for event in runtime.events(run.run_id):
    print(event.type, event.detail)
```

## 5. Read what happened

`run.steps[i]` carries the tool, arguments, output, attempt count, and the
`VerificationResult` (verified, method, detail, evidence). `runtime.events(run_id)`
is the ordered log. If `status` is `failed`, `run.error_code` says which class of
failure: `step_failed`, `not_authorized`, `approval_required`,
`all_providers_failed`, `validation_error`, `tool_input_invalid`, and so on.

## 6. Durability

```python
from sphinx_agent_runtime import AgentRuntime, SqliteRunStore

store = SqliteRunStore("runs.db")
runtime = AgentRuntime.from_provider(provider, store=store)
record = runtime.submit("...", "s1", allow_writes=True)   # queue
runtime.drain()                                            # work it
```

`submit` + `drain` is what `run` does in one call. With two workers pointed at
one store, `drain` on each is enough - no coordinator. "One store" may be one
shared instance used from several threads (every operation is atomic and
records are snapshots) or one instance per worker over the same database;
both shapes are the supported contract - see `docs/storage.md`.

To make a *repeated submission* safe, pass an idempotency key:

```python
run = runtime.run("charge the card", session_id="s1",
                  allow_writes=True, idempotency_key="order-1042")
```

The key is scoped to the session. Re-submitting with the same key and the same
request (goal, attempts, policy) returns the original run - queued, running,
succeeded or failed - instead of creating a new one, so a retried request
executes its side effects once. The same key with a *different* request raises
`IdempotencyConflictError`. Keys never expire: keep them unique per logical
request (an order id, a webhook delivery id). Without a key, every `submit`
creates a new run, exactly as before. Idempotency deduplicates *runs*; whether
an individual tool call is safe to repeat is still the tool's own property
(`idempotent` / its verifier).

## 7. Give it system access safely

```python
import tempfile
from pathlib import Path

from sphinx_agent_runtime import SandboxPolicy, files_tools, shell_tool

# Any directory the process owns works; a temp dir keeps the example portable
# and needs no root and no fixed path.
workspace = Path(tempfile.mkdtemp(prefix="sphinx-workspace-"))
policy = SandboxPolicy(root=workspace)
runtime = AgentRuntime.from_provider(provider, tools=[shell_tool(policy), *files_tools(policy)])
```

`shell.read` cannot run a shell, cannot leave the jail and cannot exceed its
limits. `files.write` is verified by reading the file back. See
[docs/tools.md](tools.md) for the allow-list and [docs/security.md](security.md)
for what the sandbox does not cover.

## 8. Put a ceiling on cost

```python
from sphinx_agent_runtime import AgentRuntime, Budget

runtime = AgentRuntime.from_provider(
    provider,
    budget=Budget(max_provider_calls=10, max_tool_calls=20, max_wall_seconds=120),
)
run = runtime.run("...", session_id="s1")
print(runtime.budget.snapshot())   # calls, tokens, elapsed, limits
```

A run that hits a ceiling fails with `budget_exceeded` and the specific limit in
`error_code`, instead of running until the invoice arrives.

## 9. Recover from a failed step

```python
runtime = AgentRuntime.from_provider(provider, max_replans=1)
```

One failed step triggers one replan, with the failure and the already-completed
steps as context. Work that already succeeded is not repeated, and a refusal is
never replanned around: a refusal means policy said no.

## 10. Production storage

```python
from sphinx_agent_runtime import PostgresRunStore

store = PostgresRunStore("postgresql://user:pass@host/db")
runtime = AgentRuntime.from_provider(provider, store=store)
```

Several workers can share that queue; claiming uses `FOR UPDATE SKIP LOCKED`.
See [docs/storage.md](storage.md).
