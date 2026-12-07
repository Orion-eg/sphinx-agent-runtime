"""The same runtime against a real model provider.

Works with any OpenAI-compatible endpoint (Groq, OpenRouter, DeepSeek,
Together, vLLM, Ollama, OpenAI). Export:

    export SPHINX_RUNTIME_BASE_URL=https://api.groq.com/openai/v1
    export SPHINX_RUNTIME_MODEL=llama-3.3-70b-versatile
    export SPHINX_RUNTIME_API_KEY=...        # optional for local servers

Then:

    python examples/02_openai_compatible.py
"""

import os

from sphinx_agent_runtime import AgentRuntime, OpenAICompatibleProvider, RetryPolicy

base_url = os.environ.get("SPHINX_RUNTIME_BASE_URL", "http://localhost:11434/v1")
model = os.environ.get("SPHINX_RUNTIME_MODEL", "llama3.1")
api_key = os.environ.get("SPHINX_RUNTIME_API_KEY")

provider = OpenAICompatibleProvider(name="main", base_url=base_url, model=model, api_key=api_key)

runtime = AgentRuntime.from_provider(
    provider,
    retry=RetryPolicy(max_attempts=3, base_delay_s=1.0),
)

run = runtime.run(
    "Write a note titled 'standup' with the body 'ship the runtime'.",
    session_id="demo-live",
    allow_writes=True,
)

print("status :", run.status.value)
print("summary:", run.summary)
if run.status.value != "succeeded":
    print("error  :", run.error)
print("plan   :", run.plan.to_dict() if run.plan else None)
