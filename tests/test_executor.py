from __future__ import annotations

import unittest

from sphinx_agent_runtime import (
    NotesStore,
    RunStatus,
    ScriptedProvider,
    StepStatus,
    ToolRegistry,
    ToolSpec,
    builtin_tools,
)
from sphinx_agent_runtime.execution.executor import Executor
from sphinx_agent_runtime.execution.verifier import summarize, verify_step
from sphinx_agent_runtime.planning.planner import Planner
from sphinx_agent_runtime.providers import ModelRouter
from sphinx_agent_runtime.tools.base import ToolContext
from sphinx_agent_runtime.types import Plan, PlanStep, RunRecord, ToolOutcome, ToolResult

from .helpers import fast_retry, plan_json, step


class VerifierTests(unittest.TestCase):
    def test_write_without_verifier_cannot_be_certified(self) -> None:
        spec = ToolSpec(
            name="x.write",
            description="writes, no verifier",
            input_schema={"type": "object", "properties": {}},
            handler=lambda _a: {"ok": True},
            side_effects=True,
        )
        result = ToolResult("c1", "x.write", ToolOutcome.OK, {"ok": True})
        verification = verify_step(spec, {}, result)
        self.assertFalse(verification.verified)
        self.assertEqual(verification.method, "no_verifier")

    def test_failed_tool_is_never_verified(self) -> None:
        result = ToolResult("c1", "notes.add", ToolOutcome.ERROR, error="nope")
        self.assertFalse(verify_step(None, {}, result).verified)

    def test_summary_refuses_to_report_success_without_evidence(self) -> None:
        from sphinx_agent_runtime.types import StepRecord

        record = StepRecord(index=0, description="d", tool="notes.add", status=StepStatus.SUCCEEDED)
        ok, summary = summarize([record])
        self.assertFalse(ok)
        self.assertIn("could not be verified", summary)


class ExecutorTests(unittest.TestCase):
    def _executor(self, script: list[object], tools=None) -> tuple[Executor, ToolRegistry]:
        store = NotesStore()
        registry = ToolRegistry(tools if tools is not None else builtin_tools(store))
        router = ModelRouter(providers=[ScriptedProvider(script=script)], policy=fast_retry())
        planner = Planner(router=router, registry=registry)
        return Executor(registry=registry, planner=planner, retry=fast_retry()), registry

    def _record(self, allow_writes: bool = True) -> RunRecord:
        return RunRecord(
            run_id="r1",
            session_id="s1",
            goal="g",
            status=RunStatus.QUEUED,
            metadata={"allow_writes": allow_writes, "approved": []},
        )

    def test_success_path_records_verified_step(self) -> None:
        executor, _ = self._executor([plan_json([step("notes.add", {"session_id": "s1", "title": "t"})])])
        record = executor.execute(self._record(), ToolContext("s1", "r1", allow_writes=True))
        self.assertIs(record.status, RunStatus.SUCCEEDED)
        self.assertTrue(record.steps[0].verification.verified)

    def test_tool_error_fails_the_run(self) -> None:
        def boom(_args):
            raise RuntimeError("tool is broken")

        tools = [
            ToolSpec(
                name="x.boom",
                description="always fails",
                input_schema={"type": "object", "properties": {}},
                handler=boom,
            )
        ]
        executor, _ = self._executor([plan_json([step("x.boom", {})])], tools=tools)
        record = executor.execute(self._record(), ToolContext("s1", "r1", allow_writes=True))
        self.assertIs(record.status, RunStatus.FAILED)
        self.assertIs(record.steps[0].status, StepStatus.FAILED)
        self.assertEqual(record.error_code, "step_failed")

    def test_refusal_is_not_retried_and_fails_the_run(self) -> None:
        executor, _ = self._executor([plan_json([step("notes.add", {"session_id": "s1", "title": "t"})])])
        record = executor.execute(self._record(), ToolContext("s1", "r1", allow_writes=False))
        self.assertIs(record.status, RunStatus.FAILED)
        self.assertIs(record.steps[0].status, StepStatus.REFUSED)
        self.assertEqual(record.error_code, "not_authorized")

    def test_transient_tool_failure_is_retried_then_succeeds(self) -> None:
        calls = {"n": 0}

        def flaky(args):
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("temporary")
            return {"value": 1}

        tools = [
            ToolSpec(
                name="x.flaky",
                description="fails twice",
                input_schema={"type": "object", "properties": {}},
                handler=flaky,
            )
        ]
        executor, _ = self._executor([plan_json([step("x.flaky", {})])], tools=tools)
        record = executor.execute(self._record(), ToolContext("s1", "r1", allow_writes=True))
        self.assertIs(record.status, RunStatus.SUCCEEDED)
        self.assertEqual(calls["n"], 3)

    def test_resume_skips_completed_steps(self) -> None:
        plan = Plan(
            goal="g",
            understanding="u",
            steps=(
                PlanStep(0, "first", "notes.add", {"session_id": "s1", "title": "a"}),
                PlanStep(1, "second", "notes.add", {"session_id": "s1", "title": "b"}),
            ),
        )
        executor, registry = self._executor([])
        record = self._record()
        record.plan = plan
        record.cursor = 1  # pretend step 0 already ran before the crash
        record = executor.execute(record, ToolContext("s1", "r1", allow_writes=True))
        self.assertIs(record.status, RunStatus.SUCCEEDED)
        self.assertEqual(len(record.steps), 1)
        self.assertEqual(record.steps[0].description, "second")
