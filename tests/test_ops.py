"""Operational behaviour: replanning, budgets, and safe retries.

Each test names the failure it prevents:
* a failed step should be recoverable by a bounded replan, not by a human;
* a replan must not re-run a write that already succeeded;
* a replan must not become a way around a refusal;
* a run must stop at its own cost ceiling;
* a side-effecting tool must not be retried blind after a failure.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from sphinx_agent_runtime import (
    AgentRuntime,
    Budget,
    NotesStore,
    RunStatus,
    ScriptedProvider,
    StepStatus,
    ToolSpec,
    VerificationResult,
    builtin_tools,
)
from sphinx_agent_runtime.providers import ModelRouter
from sphinx_agent_runtime.retry import RetryPolicy

FAST = RetryPolicy(max_attempts=3, base_delay_s=0.0, max_delay_s=0.0, sleep=lambda _s: None)


def plan(steps: list[dict]) -> str:
    return json.dumps({"understanding": "ops", "steps": steps})


def step(tool: str | None, args: dict | None = None, description: str = "step") -> dict:
    return {"description": description, "tool": tool, "arguments": args or {}, "expects": "ok"}


class FlakyTool:
    """A tool that fails a set number of times, then works, counting calls."""

    def __init__(self, failures: int = 1, *, side_effects: bool = False, idempotent: bool = False) -> None:
        self.failures = failures
        self.calls = 0
        self.side_effects = side_effects
        self.idempotent = idempotent

    def __call__(self, args: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("upstream 503")
        return {"ok": True}

    def spec(self, name: str = "flaky.do") -> ToolSpec:
        return ToolSpec(
            name=name,
            description="fails until it does not",
            input_schema={
                "type": "object",
                "properties": {"token": {"type": "string", "maxLength": 50}},
                "required": [],
                "additionalProperties": False,
            },
            handler=self,
            side_effects=self.side_effects,
            idempotent=self.idempotent,
            verifier=(lambda _a, _o: VerificationResult(True, "flaky.do", "checked")) if self.side_effects else None,
        )


def runtime(script: list[object], tools: list[ToolSpec], **kwargs: Any) -> AgentRuntime:
    return AgentRuntime(
        router=ModelRouter(providers=[ScriptedProvider(script=script)], policy=FAST),
        tools=tools,
        retry=FAST,
        **kwargs,
    )


class ReplanTests(unittest.TestCase):
    def test_failed_step_is_recovered_by_a_replan(self) -> None:
        # Three failures exhaust the retry ladder, so the step really fails.
        flaky = FlakyTool(failures=3)
        script = [plan([step("flaky.do")]), plan([step("flaky.do", description="retry after replan")])]
        rt = runtime(script, [flaky.spec()], max_replans=1)
        run = rt.run("do the thing", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.replans, 1)
        self.assertIn("plan.replanned", [e.type for e in rt.events(run.run_id)])

    def test_no_replan_when_the_budget_is_zero(self) -> None:
        flaky = FlakyTool(failures=5)
        script = [plan([step("flaky.do")]), plan([step("flaky.do")])]
        rt = runtime(script, [flaky.spec()], max_replans=0)
        run = rt.run("do the thing", session_id="s1")
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.replans, 0)

    def test_replan_does_not_repeat_a_write_that_succeeded(self) -> None:
        writes: list[str] = []

        def write(args: dict[str, Any]) -> dict[str, Any]:
            writes.append(args["name"])
            return {"name": args["name"]}

        def verify(args: dict[str, Any], _out: dict[str, Any]) -> VerificationResult:
            return VerificationResult(True, "notes.write", "read back", {"name": args["name"]})

        write_tool = ToolSpec(
            name="notes.write",
            description="writes once",
            input_schema={
                "type": "object",
                "properties": {"name": {"type": "string", "maxLength": 50}},
                "required": ["name"],
                "additionalProperties": False,
            },
            handler=write,
            side_effects=True,
            verifier=verify,
        )
        flaky = FlakyTool(failures=3)
        script = [
            plan([step("notes.write", {"name": "a"}), step("flaky.do")]),
            plan([step("notes.write", {"name": "a"}), step("flaky.do", description="after replan")]),
        ]
        rt = runtime(script, [write_tool, flaky.spec()], max_replans=1)
        run = rt.run("write then do", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(writes, ["a"])  # written exactly once
        skipped = [s for s in run.steps if s.status is StepStatus.SKIPPED and "replan" in (s.note or "")]
        self.assertTrue(skipped)

    def test_replan_cannot_turn_a_refusal_into_a_write(self) -> None:
        notes = NotesStore()
        script = [
            plan([step("notes.add", {"session_id": "s1", "title": "x"})]),
            plan([step("notes.add", {"session_id": "s1", "title": "x"})]),
        ]
        rt = AgentRuntime(
            router=ModelRouter(providers=[ScriptedProvider(script=script)], policy=FAST),
            tools=builtin_tools(notes),
            retry=FAST,
            max_replans=2,
        )
        run = rt.run("write a note", session_id="s1", allow_writes=False)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.error_code, "not_authorized")
        self.assertEqual(run.replans, 0)  # a refusal is not replanned around
        self.assertEqual(notes.list("s1"), [])


class BudgetTests(unittest.TestCase):
    def test_provider_call_budget_stops_the_run(self) -> None:
        rt = runtime([plan([step("notes.count", {"session_id": "s1"})])], builtin_tools(NotesStore()), budget=Budget(max_provider_calls=1))
        run = rt.run("count", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(rt.budget.provider_calls, 1)

    def test_provider_budget_exhaustion_is_reported(self) -> None:
        provider = ScriptedProvider(script=[], fail_times=10)
        rt = AgentRuntime(router=ModelRouter(providers=[provider], policy=FAST), retry=FAST, budget=Budget(max_provider_calls=2))
        run = rt.run("anything", session_id="s1")
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIn("budget", (run.error_code or "") + (run.error or ""))

    def test_tool_call_budget_stops_the_run(self) -> None:
        flaky = FlakyTool(failures=10)
        script = [plan([step("flaky.do"), step("flaky.do")])]
        rt = runtime(script, [flaky.spec()], budget=Budget(max_tool_calls=1, max_provider_calls=10))
        run = rt.run("do", session_id="s1")
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(flaky.calls, 1)

    def test_wall_clock_budget_is_enforced(self) -> None:
        rt = runtime(
            [plan([step("notes.count", {"session_id": "s1"})])],
            builtin_tools(NotesStore()),
            budget=Budget(max_wall_seconds=-1),
        )
        run = rt.run("count", session_id="s1")
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIn("budget", (run.error_code or "") + (run.error or ""))

    def test_snapshot_reports_usage_and_limits(self) -> None:
        budget = Budget(max_provider_calls=5)
        rt = runtime([plan([step("notes.count", {"session_id": "s1"})])], builtin_tools(NotesStore()), budget=budget)
        rt.run("count", session_id="s1")
        snapshot = budget.snapshot()
        self.assertEqual(snapshot["provider_calls"], 1)
        self.assertEqual(snapshot["limits"]["provider_calls"], 5)


class SafeRetryTests(unittest.TestCase):
    def test_side_effect_tool_is_not_retried_blind(self) -> None:
        flaky = FlakyTool(failures=1, side_effects=True)
        rt = runtime([plan([step("flaky.do")])], [flaky.spec()])
        run = rt.run("do", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(flaky.calls, 1)  # exactly one attempt: no double write
        self.assertIn("tool.no_retry", [e.type for e in rt.events(run.run_id)])

    def test_idempotent_side_effect_tool_is_retried(self) -> None:
        flaky = FlakyTool(failures=1, side_effects=True, idempotent=True)
        rt = runtime([plan([step("flaky.do")])], [flaky.spec()])
        run = rt.run("do", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(flaky.calls, 2)

    def test_read_only_tool_is_still_retried(self) -> None:
        flaky = FlakyTool(failures=1)
        rt = runtime([plan([step("flaky.do")])], [flaky.spec()])
        run = rt.run("do", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(flaky.calls, 2)


if __name__ == "__main__":
    unittest.main()
