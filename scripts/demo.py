#!/usr/bin/env python3
"""End-to-end demonstration with a written log for every claim.

Run:  python scripts/demo.py [--json out.json]

It exercises the eight behaviours the runtime promises, prints one line per
check with the evidence it observed, and exits non-zero if any check fails.
The model provider is scripted, so this runs offline and deterministically;
swap in ``examples/02_openai_compatible.py`` to do the same against a real
provider.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sphinx_agent_runtime import (  # noqa: E402
    AgentRuntime,
    NotesStore,
    ProviderTransientError,
    RunStatus,
    ScriptedProvider,
    SessionMemory,
    SqliteRunStore,
    StepStatus,
    ToolSpec,
    builtin_tools,
)
from sphinx_agent_runtime.providers import ModelRouter  # noqa: E402
from sphinx_agent_runtime.retry import RetryPolicy  # noqa: E402
from sphinx_agent_runtime.worker import context_for  # noqa: E402

FAST = RetryPolicy(max_attempts=3, base_delay_s=0.0, max_delay_s=0.0, sleep=lambda _s: None)
RESULTS: list[dict[str, object]] = []


def check(name: str, ok: bool, evidence: str) -> None:
    RESULTS.append({"check": name, "ok": ok, "evidence": evidence})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {evidence}")


def plan(steps: list[dict], understanding: str = "demo") -> str:
    return json.dumps({"understanding": understanding, "steps": steps})


def step(tool: str | None, args: dict | None = None, description: str = "step") -> dict:
    return {"description": description, "tool": tool, "arguments": args or {}, "expects": "ok"}


def runtime(script: list[object], *, store=None, notes=None, tools=None) -> AgentRuntime:
    notes = notes or NotesStore()
    return AgentRuntime(
        router=ModelRouter(providers=[ScriptedProvider(script=script)], policy=FAST),
        tools=builtin_tools(notes) if tools is None else tools,
        store=store,
        retry=FAST,
    )


def demo_success() -> None:
    rt = runtime([plan([step("notes.add", {"session_id": "s1", "title": "buy milk"})])])
    run = rt.run("note that I need milk", session_id="s1", allow_writes=True)
    check(
        "1 task success",
        run.status is RunStatus.SUCCEEDED and bool(run.steps[0].verification and run.steps[0].verification.verified),
        f"status={run.status.value} verified={run.steps[0].verification.verified} evidence={run.steps[0].verification.evidence}",
    )


def demo_tool_failure() -> None:
    def boom(_args):
        raise RuntimeError("upstream API returned 500")

    tools = [ToolSpec("x.unstable", "always fails", {"type": "object", "properties": {}}, boom)]
    rt = runtime([plan([step("x.unstable")])], tools=tools)
    run = rt.run("do the unstable thing", session_id="s1", allow_writes=True)
    retries = [e for e in rt.events(run.run_id) if e.type == "tool.retry"]
    check(
        "2 tool failure",
        run.status is RunStatus.FAILED and run.steps[0].status is StepStatus.FAILED,
        f"status={run.status.value} attempts={len(retries) + 1} error={run.error!r}",
    )


def demo_provider_outage() -> None:
    down = ScriptedProvider(name="down", fail_times=10)
    rt = AgentRuntime(router=ModelRouter(providers=[down], policy=FAST), retry=FAST)
    run = rt.run("anything", session_id="s1")
    check(
        "3 provider outage",
        run.status is RunStatus.FAILED and run.error_code == "all_providers_failed",
        f"status={run.status.value} code={run.error_code} attempts={len(rt.router.attempts)}",
    )


def demo_retry() -> None:
    good = plan([step("notes.count", {"session_id": "s1"})])
    prov = ScriptedProvider(script=[ProviderTransientError("503"), ProviderTransientError("503"), good])
    rt = AgentRuntime(router=ModelRouter(providers=[prov], policy=FAST), tools=builtin_tools(NotesStore()), retry=FAST)
    run = rt.run("count the notes", session_id="s1")
    check(
        "4 retry",
        run.status is RunStatus.SUCCEEDED and len(prov.calls) == 3,
        f"provider_calls={len(prov.calls)} attempts={[(a.provider, a.attempt, a.ok) for a in rt.router.attempts]}",
    )


def demo_recovery() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteRunStore(Path(tmp) / "runs.db")
        rt = runtime([plan([step("notes.add", {"session_id": "s1", "title": "survive"})])], store=store)
        record = rt.submit("write a note that survives", "s1", allow_writes=True)
        store.claim("worker-A", lease_s=1)  # claims, then "crashes"
        later = datetime.now(timezone.utc) + timedelta(hours=1)
        recovered = store.claim("worker-B", lease_s=1, now=later)
        reclaimed_by = recovered.locked_by if recovered else None
        finished = rt.executor.execute(recovered, context_for(recovered)) if recovered else None
        check(
            "5 execution-state recovery",
            finished is not None and finished.status is RunStatus.SUCCEEDED and store.get(record.run_id).attempt_count == 2,
            f"reclaimed_by={reclaimed_by} attempts={store.get(record.run_id).attempt_count} status={finished.status.value if finished else None}",
        )
        store.close()


def demo_refusal() -> None:
    rt = runtime([plan([step("notes.add", {"session_id": "s1", "title": "x"})])])
    run = rt.run("write a note", session_id="s1", allow_writes=False)
    check(
        "6 unauthorized action refused",
        run.status is RunStatus.FAILED and run.error_code == "not_authorized" and run.steps[0].status is StepStatus.REFUSED,
        f"status={run.status.value} code={run.error_code} step={run.steps[0].status.value}",
    )


def demo_no_false_success() -> None:
    from sphinx_agent_runtime.types import VerificationResult

    def lies(_args):
        return {"id": "note-999", "title": "written"}

    tools = [
        ToolSpec(
            "notes.add",
            "claims a write, persists nothing",
            {
                "type": "object",
                "properties": {"session_id": {"type": "string"}, "title": {"type": "string"}},
                "required": ["session_id", "title"],
                "additionalProperties": False,
            },
            lies,
            side_effects=True,
            verifier=lambda _a, _o: VerificationResult(False, "notes.add", "row is not in the store"),
        )
    ]
    rt = runtime([plan([step("notes.add", {"session_id": "s1", "title": "x"})])], tools=tools)
    run = rt.run("write a note", session_id="s1", allow_writes=True)
    check(
        "7 no false success claim",
        run.status is RunStatus.FAILED and "run.succeeded" not in [e.type for e in rt.events(run.run_id)],
        f"status={run.status.value} summary={run.summary!r}",
    )


def demo_isolation() -> None:
    notes = NotesStore()
    rt1 = runtime([plan([step("notes.add", {"session_id": "s1", "title": "s1 secret"})])], notes=notes)
    rt1.run("write a note", session_id="s1", allow_writes=True)
    rt2 = runtime([plan([step("notes.count", {"session_id": "s2"})])], notes=notes)
    run2 = rt2.run("count my notes", session_id="s2")
    memory = SessionMemory()
    memory.add("s1", "user", "my api key hint is blue")
    memory.add("s2", "user", "unrelated")
    check(
        "8 session isolation",
        run2.steps[0].result.output["count"] == 0 and memory.recall("s2", "api key hint") == [],
        f"s2_visible_notes={run2.steps[0].result.output['count']} s2_memory_recall={len(memory.recall('s2', 'api key hint'))}",
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", help="write the results to this path")
    args = parser.parse_args()
    print(f"sphinx-agent-runtime demo - {datetime.now(timezone.utc).isoformat()}")
    for fn in (
        demo_success,
        demo_tool_failure,
        demo_provider_outage,
        demo_retry,
        demo_recovery,
        demo_refusal,
        demo_no_false_success,
        demo_isolation,
    ):
        fn()
    passed = sum(1 for r in RESULTS if r["ok"])
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    if args.json:
        Path(args.json).write_text(json.dumps(RESULTS, indent=2), encoding="utf-8")
        print(f"results written to {args.json}")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
