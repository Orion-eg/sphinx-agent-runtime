# Providers

```python
from sphinx_agent_runtime import (
    AgentRuntime,
    ModelRouter,
    OpenAICompatibleProvider,
    RetryPolicy,
    ScriptedProvider,
    builtin_tools,
)

router = ModelRouter(
    providers=[
        OpenAICompatibleProvider(name="groq", base_url="https://api.groq.com/openai/v1", model="llama-3.3-70b-versatile", api_key=key),
        OpenAICompatibleProvider(name="local", base_url="http://localhost:11434/v1", model="llama3.1"),
    ],
    policy=RetryPolicy(max_attempts=3, base_delay_s=1.0, max_delay_s=8.0),
)
runtime = AgentRuntime(router=router, tools=builtin_tools())
```

## What the router does

- tries providers in order, each with up to `max_attempts` attempts;
- classifies failures: `provider_transient` (timeout, connection, 5xx) is
  retried against the same provider; `provider_auth` (401/403) and
  `provider_bad_response` are not;
- a provider that answers `provider_rate_limited` (429), `provider_auth` or
  `provider_quota` is put into a cooldown window and skipped for the rest of
  the call - a rate-limited provider is never retried inside its own
  cooldown;
- raises `AllProvidersFailedError` only after every provider is exhausted, and
  records each attempt (`provider`, `attempt`, `ok`, `error_code`) for the log.

## Deadlines

`ProviderRequest.timeout_s` is a **total deadline** for one call in the
OpenAI-compatible adapter, not a per-socket-operation timeout: the response
body is read in chunks with the socket timeout re-armed to the remaining
time and the deadline checked between chunks, so a server that drips small
chunks forever, stalls mid-response, or never answers is cut at the
deadline and reported as `provider_transient`. When the router carries a
run `Budget`, each attempt's deadline is additionally clamped to the
budget's remaining wall time.

## Writing a provider

A provider is the `Provider` protocol from `providers/base.py`: a `name`
attribute and one method, `complete(request: ProviderRequest) -> Completion`.
It is structural - no inheritance is needed (neither shipped provider
inherits it); the router only ever calls that one method and reads
`completion.text`, `completion.provider` and `completion.model`.

```python
from sphinx_agent_runtime.providers.base import Completion, ProviderRequest


class MyProvider:
    name = "mine"

    def complete(self, request: ProviderRequest) -> Completion:
        # Call your model with request.messages (a tuple of Message), plus
        # request.temperature, request.max_tokens and request.timeout_s -
        # the last is a total deadline for the call, not a per-read timeout.
        text = my_model_call(request.messages)
        return Completion(text=text, provider=self.name, model="mine-1")
```

Raise `ProviderTransientError` for retryable conditions and `ProviderAuthError`
for credential problems; anything else is treated as a hard failure.

`ScriptedProvider` is the test double: it replays a list of strings or
exceptions, one per call, and records every call it received.
