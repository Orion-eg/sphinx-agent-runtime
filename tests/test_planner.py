from __future__ import annotations

import unittest

from sphinx_agent_runtime import (
    ModelRouter,
    NotesStore,
    ScriptedProvider,
    ToolRegistry,
    ValidationError,
    builtin_tools,
)
from sphinx_agent_runtime.planning.planner import Planner
from sphinx_agent_runtime.types import Goal

from .helpers import fast_retry, plan_json, step


def _planner(*script: str) -> Planner:
    registry = ToolRegistry(builtin_tools(NotesStore()))
    provider = ScriptedProvider(script=list(script))
    router = ModelRouter(providers=[provider], policy=fast_retry())
    return Planner(router=router, registry=registry)


def _goal() -> Goal:
    return Goal(text="write a note", session_id="s1")


class PlannerTests(unittest.TestCase):
    def test_valid_plan_is_parsed(self) -> None:
        planner = _planner(plan_json([step("notes.add", {"session_id": "s1", "title": "t"})]))
        plan = planner.plan(_goal())
        self.assertEqual(len(plan.steps), 1)
        self.assertEqual(plan.steps[0].tool, "notes.add")
        self.assertEqual(plan.understanding, "test goal")

    def test_unknown_tool_triggers_one_repair(self) -> None:
        bad = plan_json([step("shell.exec", {"cmd": "rm -rf /"})])
        good = plan_json([step("notes.add", {"session_id": "s1", "title": "t"})])
        planner = _planner(bad, good)
        plan = planner.plan(_goal())
        self.assertEqual(plan.steps[0].tool, "notes.add")

    def test_two_bad_plans_fail_the_run(self) -> None:
        bad = plan_json([step("shell.exec", {})])
        planner = _planner(bad, bad)
        with self.assertRaises(ValidationError):
            planner.plan(_goal())

    def test_invalid_arguments_are_caught_before_execution(self) -> None:
        bad = plan_json([step("notes.add", {"session_id": "s1", "extra": True})])
        with self.assertRaises(ValidationError):
            _planner(bad, bad).plan(_goal())

    def test_step_limit_is_enforced(self) -> None:
        steps = [step("notes.list", {"session_id": "s1"}) for _ in range(12)]
        planner = Planner(
            router=ModelRouter(providers=[ScriptedProvider(script=[plan_json(steps)])], policy=fast_retry()),
            registry=ToolRegistry(builtin_tools(NotesStore())),
            max_steps=8,
        )
        with self.assertRaises(ValidationError):
            planner.plan(_goal())

    def test_non_json_reply_is_rejected(self) -> None:
        planner = _planner("I would rather chat about it.", "still chatting")
        with self.assertRaises(ValidationError):
            planner.plan(_goal())

    def test_reasoning_only_step_is_allowed(self) -> None:
        plan = _planner(plan_json([step(None, {}, "explain why this cannot be done")])).plan(_goal())
        self.assertIsNone(plan.steps[0].tool)
