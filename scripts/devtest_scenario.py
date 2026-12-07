"""External-developer scenario: the clean-room proof, kept in the repo so it is reproducible.

It is written as an outside developer would write it, following docs/quickstart.md and
docs/tools.md only. Run it with scripts/devtest.sh, which creates a fresh virtualenv,
installs the built wheel and executes this file with no repository on the path.

Ten steps, each printed with the evidence it observed:
 1 install            (done by the shell before this script; asserted here)
 2 configure a model key
 3 register a new tool
 4 create an agent
 5 give it a goal
 6 generate a plan
 7 execute the steps
 8 record the results
 9 verify the execution independently
10 handle failure and recover state
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sphinx_agent_runtime import (  # noqa: E402 - see above
    AgentRuntime,
    OpenAICompatibleProvider,
    RetryPolicy,
    SqliteRunStore,
    ToolSpec,
    VerificationResult,
)

RESULTS: list[tuple[str, bool, str]] = []
FAHRENHEIT: dict[str, float] = {}


def check(name: str, ok: bool, evidence: str) -> None:
    RESULTS.append((name, ok, evidence))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {evidence}")


# ---------------------------------------------------------------- step 2
# A local OpenAI-compatible endpoint stands in for a paid provider: same wire
# format, same Authorization header, no cost.
PLAN = {
    "understanding": "convert 100C to F and store the result",
    "steps": [
        {
            "description": "convert 100 celsius",
            "tool": "temp.convert",
            "arguments": {"celsius": 100},
            "expects": "212 fahrenheit stored",
        }
    ],
}
FAIL_PLAN = {
    "understanding": "this one fails on purpose",
    "steps": [
        {"description": "convert a bad value", "tool": "temp.convert", "arguments": {"celsius": -500}, "expects": "rejected"}
    ],
}
STATE = {"plan": PLAN, "calls": 0, "auth": []}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        STATE["calls"] += 1
        STATE["auth"].append(self.headers.get("Authorization", ""))
        body = json.dumps(
            {
                "model": "fake-model",
                "choices": [{"message": {"content": json.dumps(STATE["plan"])}}],
                "usage": {"total_tokens": 123},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:  # keep the transcript clean
        return


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
base_url = f"http://127.0.0.1:{server.server_port}/v1"

# ---------------------------------------------------------------- step 1
import sphinx_agent_runtime  # noqa: E402 - imported after the stand-in provider is started

check("1 install", True, f"imported sphinx_agent_runtime {sphinx_agent_runtime.__version__} from {sphinx_agent_runtime.__file__}")

# ---------------------------------------------------------------- step 2
os.environ["SPHINX_RUNTIME_API_KEY"] = "dev-key-not-a-secret"
provider = OpenAICompatibleProvider(
    name="local",
    base_url=base_url,
    model="fake-model",
    api_key=os.environ["SPHINX_RUNTIME_API_KEY"],
)
check("2 configure model key", provider.api_key == "dev-key-not-a-secret", f"provider={provider.name} base_url={base_url}")

# ---------------------------------------------------------------- step 3
def convert(args: dict) -> dict:
    celsius = args["celsius"]
    if celsius < -273.15:
        raise ValueError("below absolute zero")
    fahrenheit = celsius * 9 / 5 + 32
    FAHRENHEIT[str(celsius)] = fahrenheit
    return {"celsius": celsius, "fahrenheit": fahrenheit}


def verify_convert(args: dict, output: dict) -> VerificationResult:
    stored = FAHRENHEIT.get(str(args["celsius"]))
    ok = stored is not None and abs(stored - output["fahrenheit"]) < 1e-9
    return VerificationResult(ok, "temp.convert", "re-read the conversion cache", {"stored": stored})


convert_tool = ToolSpec(
    name="temp.convert",
    description="Convert Celsius to Fahrenheit and cache the result.",
    input_schema={
        "type": "object",
        "properties": {"celsius": {"type": "number", "minimum": -1000, "maximum": 1000}},
        "required": ["celsius"],
        "additionalProperties": False,
    },
    handler=convert,
    side_effects=True,
    verifier=verify_convert,
)
check("3 register a new tool", convert_tool.name == "temp.convert", f"tool={convert_tool.name} side_effects={convert_tool.side_effects}")

# ---------------------------------------------------------------- step 4
store = SqliteRunStore("dev-runs.db")
runtime = AgentRuntime.from_provider(
    provider,
    tools=[convert_tool],
    store=store,
    retry=RetryPolicy(max_attempts=2, base_delay_s=0.0, sleep=lambda _s: None),
)
check("4 create an agent", runtime is not None, f"store={type(store).__name__} tools={[t.name for t in runtime.registry.specs()]}")

# ---------------------------------------------------------------- step 5-7
run = runtime.run("convert 100C to Fahrenheit and keep the result", session_id="dev-session", allow_writes=True)
check("5 give it a goal", run.goal.startswith("convert 100C"), f"goal={run.goal!r} session={run.session_id}")
check(
    "6 generate a plan",
    run.plan is not None and len(run.plan.steps) == 1,
    f"steps={[s.tool for s in run.plan.steps] if run.plan else None} provider={run.plan.provider if run.plan else None}",
)
check(
    "7 execute the steps",
    run.status.value == "succeeded" and run.steps[0].status.value == "succeeded",
    f"status={run.status.value} step={run.steps[0].status.value} result={run.steps[0].result.output}",
)

# ---------------------------------------------------------------- step 8
stored = store.get(run.run_id)
check(
    "8 record the results",
    stored is not None and stored.status.value == "succeeded",
    f"store={type(store).__name__} run_id={run.run_id} persisted_status={stored.status.value} events={[e.type for e in store.events(run.run_id)]}",
)

# ---------------------------------------------------------------- step 9
verification = run.steps[0].verification
independent = abs(FAHRENHEIT.get("100", 0) - 212.0) < 1e-9
check(
    "9 verify the execution independently",
    bool(verification and verification.verified) and independent,
    f"verifier={verification.method} verified={verification.verified} evidence={verification.evidence} cache={FAHRENHEIT}",
)

# ---------------------------------------------------------------- step 10
STATE["plan"] = FAIL_PLAN
failed_run = runtime.run("convert an impossible value", session_id="dev-session", allow_writes=True)
check(
    "10a handle failure",
    failed_run.status.value == "failed" and failed_run.error_code in ("tool_execution_failed", "step_failed") and "absolute zero" in (failed_run.error or ""),
    f"status={failed_run.status.value} code={failed_run.error_code} error={failed_run.error!r}",
)

# recovery: a worker claims the run and dies; the lease expires and another finishes it
STATE["plan"] = PLAN
record = runtime.submit("convert 37C and keep the result", "dev-session", allow_writes=True)
claimed = store.claim("worker-A", lease_s=1)
later = datetime.now(timezone.utc) + timedelta(seconds=5)
recovered = store.claim("worker-B", lease_s=1, now=later)
reclaimed_by = recovered.locked_by if recovered else None
finished = runtime.executor.execute(recovered, __import__("sphinx_agent_runtime.worker", fromlist=["context_for"]).context_for(recovered)) if recovered else None
check(
    "10b recover state",
    claimed is not None and finished is not None and finished.status.value == "succeeded",
    f"first_claim={claimed.locked_by if claimed else None} reclaimed_by={reclaimed_by} "
    f"attempts={store.get(record.run_id).attempt_count} status={finished.status.value if finished else None}",
)

check("provider calls", STATE["calls"] >= 2, f"calls={STATE['calls']} auth_header_present={all(a.startswith('Bearer ') for a in STATE['auth'])}")
server.shutdown()
store.close()

passed = sum(1 for _n, ok, _e in RESULTS if ok)
print(f"\n{passed}/{len(RESULTS)} checks passed")
with open("devtest-results.json", "w", encoding="utf-8") as handle:
    json.dump([{"check": n, "ok": ok, "evidence": e} for n, ok, e in RESULTS], handle, indent=2)
raise SystemExit(0 if passed == len(RESULTS) else 1)
