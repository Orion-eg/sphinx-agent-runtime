"""Verifier/replan verdict correctness: the run is judged by its FINAL plan.

Each test names the failure it prevents (Muse review finding 1):

* before this fix, ``summarize()`` judged every non-skipped step record by
  (tool, arguments) signature. A replan that REPLACED a failed step with a
  different, succeeding step left the superseded failure's signature with no
  later success, so a run that completed all of its work reported FAILED.

The aggregation rule proven here: records are executed / superseded /
skipped. Superseded records stay in the record (evidence is never deleted)
and are named in the success summary, but the verdict follows the final
plan. Two things must still fail a run no matter what a replan does: a
refusal anywhere (a refusal is never replanned around), and a real failure
in the final plan.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from sphinx_agent_runtime import (
    AgentRuntime,
    ModelRouter,
    NotesStore,
    RunStatus,
    ScriptedProvider,
    StepRecord,
    StepStatus,
    ToolOutcome,
    ToolResult,
    ToolSpec,
    VerificationResult,
    builtin_tools,
)
from sphinx_agent_runtime.execution.verifier import summarize
from sphinx_agent_runtime.state.serialize import record_from_dict

from .helpers import fast_retry, step

FAST = fast_retry(max_attempts=1)


def plan(steps: list[dict]) -> str:
    return json.dumps({"understanding": "verdict", "steps": steps})


def runtime_with(script: list[str], tools: list[ToolSpec]) -> AgentRuntime:
    return AgentRuntime(
        router=ModelRouter(providers=[ScriptedProvider(script=script)], policy=FAST),
        tools=tools,
        retry=FAST,
        max_replans=1,
    )


def always_fail() -> ToolSpec:
    def boom(_args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("always fails")

    return ToolSpec(
        name="always.fail",
        description="fails",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        handler=boom,
    )


def always_ok() -> ToolSpec:
    return ToolSpec(
        name="always.ok",
        description="works",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        handler=lambda _a: {"ok": True},
    )


class ReplanVerdictTests(unittest.TestCase):
    def test_failed_step_retried_as_the_same_step_succeeds(self) -> None:
        calls = {"n": 0}

        def flaky(_args: dict[str, Any]) -> dict[str, Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("first attempt fails")
            return {"ok": True}

        spec = ToolSpec(
            name="flaky.ok",
            description="fails once, then works",
            input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            handler=flaky,
        )
        script = [plan([step("flaky.ok")]), plan([step("flaky.ok")])]
        run = runtime_with(script, [spec]).run("retry me", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(calls["n"], 2)

    def test_failed_step_replaced_by_a_different_tool_succeeds(self) -> None:
        # The finding's exact shape: the replacement has a different tool and
        # different arguments, so signature matching cannot rescue the verdict.
        notes = NotesStore()
        tools = [always_fail(), *builtin_tools(notes)]
        script = [
            plan([step("always.fail")]),
            plan([step("notes.add", {"session_id": "s1", "title": "recovered"})]),
        ]
        run = runtime_with(script, tools).run("recover", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(notes.count("s1"), 1)
        # The earlier failure stays in the record, marked superseded, and is
        # named in the summary: history is evidence, never deleted.
        failed = [s for s in run.steps if s.status is StepStatus.FAILED]
        self.assertEqual(len(failed), 1)
        self.assertTrue(failed[0].superseded)
        self.assertIn("superseded", run.summary)
        self.assertIn("always.fail", run.summary)

    def test_successful_write_then_replan_succeeds_without_repeating(self) -> None:
        notes = NotesStore()
        tools = [*builtin_tools(notes), always_fail(), always_ok()]
        script = [
            plan([step("notes.add", {"session_id": "s1", "title": "milk"}), step("always.fail")]),
            plan([step("notes.add", {"session_id": "s1", "title": "milk"}), step("always.ok")]),
        ]
        run = runtime_with(script, tools).run("write then fix", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(notes.count("s1"), 1)

    def test_refusal_still_fails_the_run_and_is_never_replanned(self) -> None:
        notes = NotesStore()
        script = [
            plan([step("notes.add", {"session_id": "someone-else", "title": "x"})]),
            plan([step("always.ok")]),  # a replan that must never be requested
        ]
        run = runtime_with(script, [*builtin_tools(notes), always_ok()]).run(
            "write to another session", session_id="s1", allow_writes=True
        )
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.replans, 0)
        self.assertEqual(run.error_code, "not_authorized")
        refused = [s for s in run.steps if s.status is StepStatus.REFUSED]
        self.assertEqual(len(refused), 1)
        self.assertFalse(refused[0].superseded)

    def test_replan_that_fails_entirely_still_fails_the_run(self) -> None:
        script = [plan([step("always.fail")]), plan([step("always.fail")])]
        run = runtime_with(script, [always_fail()]).run("hopeless", session_id="s1")
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.replans, 1)


class SummarizeAggregationTests(unittest.TestCase):
    def _record(self, index: int, tool: str, status: StepStatus, *, superseded: bool = False) -> StepRecord:
        outcome = {
            StepStatus.SUCCEEDED: ToolOutcome.OK,
            StepStatus.FAILED: ToolOutcome.ERROR,
            StepStatus.REFUSED: ToolOutcome.REFUSED,
        }[status]
        result = ToolResult(
            call_id=f"c{index}",
            tool=tool,
            outcome=outcome,
            output={},
            error="boom" if status is not StepStatus.SUCCEEDED else None,
            error_code="not_authorized" if status is StepStatus.REFUSED else None,
            arguments={"k": index},
        )
        verification = (
            VerificationResult(True, "test", "ok") if status is StepStatus.SUCCEEDED else None
        )
        return StepRecord(
            index=index,
            description=f"step {index}",
            tool=tool,
            status=status,
            result=result,
            verification=verification,
            superseded=superseded,
        )

    def test_superseded_failure_plus_final_success_is_a_success(self) -> None:
        ok, summary = summarize(
            [
                self._record(0, "old.tool", StepStatus.FAILED, superseded=True),
                self._record(0, "new.tool", StepStatus.SUCCEEDED),
            ]
        )
        self.assertTrue(ok)
        self.assertIn("superseded", summary)
        self.assertIn("old.tool", summary)

    def test_unsuperseded_failure_still_fails(self) -> None:
        ok, _summary = summarize(
            [
                self._record(0, "old.tool", StepStatus.FAILED),
                self._record(1, "new.tool", StepStatus.SUCCEEDED),
            ]
        )
        self.assertFalse(ok)

    def test_refusal_poisons_even_with_a_later_success(self) -> None:
        ok, summary = summarize(
            [
                self._record(0, "notes.add", StepStatus.REFUSED),
                self._record(1, "always.ok", StepStatus.SUCCEEDED),
            ]
        )
        self.assertFalse(ok)
        self.assertIn("refused", summary)

    def test_refusal_poisons_even_if_marked_superseded(self) -> None:
        # Defence in depth: the executor never marks a refusal superseded,
        # but the aggregation must not trust the flag over the invariant.
        ok, _summary = summarize(
            [
                self._record(0, "notes.add", StepStatus.REFUSED, superseded=True),
                self._record(1, "always.ok", StepStatus.SUCCEEDED),
            ]
        )
        self.assertFalse(ok)

    def test_only_superseded_failures_is_not_a_success(self) -> None:
        # Everything real failed and nothing in the final plan executed:
        # there is no completed work to certify.
        ok, _summary = summarize([self._record(0, "old.tool", StepStatus.FAILED, superseded=True)])
        self.assertFalse(ok)

    def test_superseded_flag_survives_serialization(self) -> None:
        from sphinx_agent_runtime import MemoryRunStore

        store = MemoryRunStore()
        notes = NotesStore()
        tools = [always_fail(), *builtin_tools(notes)]
        script = [
            plan([step("always.fail")]),
            plan([step("notes.add", {"session_id": "s1", "title": "recovered"})]),
        ]
        rt = AgentRuntime(
            router=ModelRouter(providers=[ScriptedProvider(script=script)], policy=FAST),
            tools=tools,
            store=store,
            retry=FAST,
            max_replans=1,
        )
        run = rt.run("recover", session_id="s1", allow_writes=True)
        restored = record_from_dict(store.get(run.run_id).to_dict())
        failed = [s for s in restored.steps if s.status is StepStatus.FAILED]
        self.assertEqual(len(failed), 1)
        self.assertTrue(failed[0].superseded)


if __name__ == "__main__":
    unittest.main()
