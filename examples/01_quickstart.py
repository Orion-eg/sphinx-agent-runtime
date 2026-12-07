"""Quickstart: an agent that plans, calls a tool, and proves it worked.

Runs offline with a scripted provider - no API key, no network.

    python examples/01_quickstart.py
"""

from sphinx_agent_runtime import AgentRuntime, RetryPolicy, ScriptedProvider

PLAN = """
{"understanding": "The user wants a note saved.",
 "steps": [{"description": "save the note",
            "tool": "notes.add",
            "arguments": {"session_id": "demo", "title": "buy milk", "body": "2 litres"},
            "expects": "the note is in the store"}]}
"""

runtime = AgentRuntime.from_provider(
    ScriptedProvider(script=[PLAN]),
    retry=RetryPolicy(max_attempts=2, base_delay_s=0.0, sleep=lambda _s: None),
)

run = runtime.run("remind me to buy milk", session_id="demo", allow_writes=True)

print("status :", run.status.value)
print("summary:", run.summary)
for step in run.steps:
    print(f"  step {step.index}: {step.tool} -> {step.status.value} (verified={step.verification.verified})")
print("events :", [event.type for event in runtime.events(run.run_id)])
