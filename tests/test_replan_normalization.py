"""Replan argument normalisation: one canonical form for a step's arguments.

Each test names the failure it prevents (acceptance case 5 and its family):

* the executor's already-done set is keyed by the arguments recorded on the
  step result - the VALIDATED dict, with schema defaults filled in;
* before this fix the planner validated the model's arguments and then
  stored the RAW dict, so a plan that omitted a defaulted argument produced
  a different signature than the recorded result, the replan skip check
  missed, and a completed write ran a second time.

The canonical rule proven here: the validated arguments ARE the step's
arguments - at parse, in signatures, in the done set, in the skip check and
in the recording. A completed step must never re-execute because of
default-filling, an omitted field, a dropped undeclared key, key order, or
the registry's session stamping.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from sphinx_agent_runtime import (
    AgentRuntime,
    ModelRouter,
    NotesStore,
    ScriptedProvider,
    ToolCall,
    ToolContext,
    ToolRegistry,
    ToolSpec,
    VerificationResult,
    builtin_tools,
)
from sphinx_agent_runtime.planning.planner import Planner
from sphinx_agent_runtime.types import Goal

from .helpers import fast_retry, plan_json, step

FAST = fast_retry(max_attempts=1)


def _was_skipped(run: Any, tool: str) -> bool:
    """True when the replan recorded `tool` as already completed."""
    from sphinx_agent_runtime import StepStatus

    return any(
        s.tool == tool and s.status is StepStatus.SKIPPED and "already completed" in (s.note or "")
        for s in run.steps
    )


def plan(steps: list[dict]) -> str:
    return json.dumps({"understanding": "normalisation", "steps": steps})


def fail_spec() -> ToolSpec:
    def boom(_args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("always fails")

    return ToolSpec(
        name="always.fail",
        description="fails",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        handler=boom,
    )


def ok_spec() -> ToolSpec:
    return ToolSpec(
        name="always.ok",
        description="works",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        handler=lambda _a: {"ok": True},
    )


class CountingWrite:
    """A write tool with a defaulted argument; counts its own executions."""

    def __init__(self, *, additional: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.additional = additional

    def handler(self, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(dict(args))
        return {"name": args["name"], "tag": args.get("tag")}

    def verify(self, args: dict[str, Any], _out: dict[str, Any]) -> VerificationResult:
        seen = any(c.get("name") == args.get("name") and c.get("tag") == args.get("tag") for c in self.calls)
        return VerificationResult(seen, "rec.add", "re-read the recorded calls")

    def spec(self) -> ToolSpec:
        schema: dict[str, Any] = {
            "type": "object",
            "properties": {
                "name": {"type": "string", "maxLength": 50},
                "tag": {"type": "string", "maxLength": 50, "default": "x"},
            },
            "required": ["name"],
        }
        if not self.additional:
            schema["additionalProperties"] = False
        return ToolSpec(
            name="rec.add",
            description="records a named item; 'tag' defaults to 'x'",
            input_schema=schema,
            handler=self.handler,
            side_effects=True,
            verifier=self.verify,
        )


def run_two_plans(first: list[dict], second: list[dict], tools: list[ToolSpec]) -> Any:
    rt = AgentRuntime(
        router=ModelRouter(providers=[ScriptedProvider(script=[plan(first), plan(second)])], policy=FAST),
        tools=tools,
        retry=FAST,
        max_replans=1,
    )
    return rt.run("do it, then fix what broke", session_id="s1", allow_writes=True)


class AcceptanceCaseFiveTests(unittest.TestCase):
    """The report's exact shape, on the built-in notes tools."""

    def _scenario(self, replan_args: dict[str, Any]) -> tuple[Any, NotesStore]:
        notes = NotesStore()
        tools = [*builtin_tools(notes), fail_spec(), ok_spec()]
        first = [step("notes.add", {"session_id": "s1", "title": "milk"}), step("always.fail")]
        second = [step("notes.add", replan_args), step("always.ok")]
        run = run_two_plans(first, second, tools)
        return run, notes

    def test_replan_omitting_a_defaulted_argument_does_not_repeat_the_write(self) -> None:
        run, notes = self._scenario({"session_id": "s1", "title": "milk"})  # no 'body' either time
        self.assertEqual(notes.count("s1"), 1)
        self.assertTrue(_was_skipped(run, "notes.add"))

    def test_replan_spelling_the_default_does_not_repeat_the_write(self) -> None:
        run, notes = self._scenario({"session_id": "s1", "title": "milk", "body": ""})
        self.assertEqual(notes.count("s1"), 1)
        self.assertTrue(_was_skipped(run, "notes.add"))


class CanonicalFormTests(unittest.TestCase):
    def test_default_filled_on_both_plans_executes_once(self) -> None:
        write = CountingWrite()
        run = run_two_plans(
            [step("rec.add", {"name": "n"}), step("always.fail")],
            [step("rec.add", {"name": "n"}), step("always.ok")],
            [write.spec(), fail_spec(), ok_spec()],
        )
        self.assertEqual(len(write.calls), 1)
        self.assertEqual(write.calls[0]["tag"], "x")  # the default really was applied
        self.assertTrue(_was_skipped(run, "rec.add"))

    def test_default_spelled_out_on_the_replan_executes_once(self) -> None:
        write = CountingWrite()
        run = run_two_plans(
            [step("rec.add", {"name": "n"}), step("always.fail")],
            [step("rec.add", {"name": "n", "tag": "x"}), step("always.ok")],
            [write.spec(), fail_spec(), ok_spec()],
        )
        self.assertEqual(len(write.calls), 1)
        self.assertTrue(_was_skipped(run, "rec.add"))

    def test_argument_key_order_does_not_repeat_the_write(self) -> None:
        write = CountingWrite()
        run = run_two_plans(
            [step("rec.add", {"name": "n", "tag": "y"}), step("always.fail")],
            [step("rec.add", {"tag": "y", "name": "n"}), step("always.ok")],
            [write.spec(), fail_spec(), ok_spec()],
        )
        self.assertEqual(len(write.calls), 1)
        self.assertTrue(_was_skipped(run, "rec.add"))

    def test_undeclared_key_dropped_by_validation_does_not_repeat_the_write(self) -> None:
        # Schema without additionalProperties=False: the validator drops the
        # undeclared key. Gen 0 emits it, the replan does not; the recorded
        # (validated) arguments are the same, so the write must not repeat.
        write = CountingWrite(additional=True)
        run = run_two_plans(
            [step("rec.add", {"name": "n", "junk": 1}), step("always.fail")],
            [step("rec.add", {"name": "n"}), step("always.ok")],
            [write.spec(), fail_spec(), ok_spec()],
        )
        self.assertEqual(len(write.calls), 1)
        self.assertTrue(_was_skipped(run, "rec.add"))
        self.assertNotIn("junk", write.calls[0])

    def test_different_arguments_still_execute_again(self) -> None:
        # Normalisation must not over-merge: a genuinely different write is
        # different work and runs.
        write = CountingWrite()
        run_two_plans(
            [step("rec.add", {"name": "n"}), step("always.fail")],
            [step("rec.add", {"name": "n", "tag": "other"}), step("always.ok")],
            [write.spec(), fail_spec(), ok_spec()],
        )
        self.assertEqual(len(write.calls), 2)


class ParseAndRecordingTests(unittest.TestCase):
    def test_parse_stores_the_validated_arguments(self) -> None:
        registry = ToolRegistry(builtin_tools(NotesStore()))
        provider = ScriptedProvider(script=[plan_json([step("notes.add", {"session_id": "s1", "title": "t"})])])
        planner = Planner(router=ModelRouter(providers=[provider], policy=FAST), registry=registry)
        parsed = planner.plan(Goal(text="write", session_id="s1"))
        # 'body' was omitted by the model; the stored step carries the
        # validator's default, exactly what execution will record.
        self.assertEqual(parsed.steps[0].arguments, {"session_id": "s1", "title": "t", "body": ""})

    def test_recorded_arguments_are_the_validated_dict_not_the_stamped_copy(self) -> None:
        # A session-scoped tool whose schema does NOT declare session_id: the
        # handler still receives the run's session, but the recorded
        # arguments stay the validated form (no injected key), so a plan
        # signature can match them.
        seen: list[dict[str, Any]] = []

        def handler(args: dict[str, Any]) -> dict[str, Any]:
            seen.append(dict(args))
            return {"ok": True}

        spec = ToolSpec(
            name="scoped.ping",
            description="session-scoped, schema has no session_id",
            input_schema={
                "type": "object",
                "properties": {"msg": {"type": "string", "maxLength": 20}},
                "required": ["msg"],
                "additionalProperties": False,
            },
            handler=handler,
            session_scoped=True,
        )
        registry = ToolRegistry([spec])
        result = registry.execute(
            ToolCall(tool="scoped.ping", arguments={"msg": "hi"}),
            ToolContext(session_id="s1", run_id="r1"),
        )
        self.assertTrue(result.ok)
        self.assertEqual(seen[0].get("session_id"), "s1")  # handler got the stamp
        self.assertEqual(result.arguments, {"msg": "hi"})  # recording stayed canonical


if __name__ == "__main__":
    unittest.main()
