"""Front door: the documented entry points work as written.

Each test names the failure it prevents (acceptance cases 10 and 11):

* case 10 - the README flow died with a real model: ``notes.add`` REQUIRES
  ``session_id``, the planner never told the model the run's session, the
  model invented "current", and the registry refused it (or failed a missing
  one at validation). The runtime now injects the run's own session BEFORE
  validation - in the planner's parse and in the registry - and the prompt
  tells the model to omit the argument. A supplied value is never
  overwritten: a conflicting one still meets the refusal, and another
  session's data stays unreachable.
* case 11a/11b - quickstart sections 8 and 9 call
  ``from_provider(..., budget=...)`` / ``from_provider(...,
  max_replans=...)``; both raised TypeError. The constructor now accepts
  and forwards them.
* case 11c - providers.md calls ``builtin_tools()`` with no argument; it
  raised TypeError. The store argument now defaults.
* case 11d - providers.md's provider example used a ``complete(messages)
  -> str`` signature the protocol does not have. The rewritten example is
  executed from the document itself and driven through the router and the
  planner.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from typing import Any

from sphinx_agent_runtime import (
    AgentRuntime,
    Budget,
    ModelRouter,
    NotesStore,
    RunStatus,
    ScriptedProvider,
    StepStatus,
    ToolCall,
    ToolContext,
    ToolOutcome,
    ToolRegistry,
    ToolSpec,
    builtin_tools,
)
from sphinx_agent_runtime.planning.planner import Planner
from sphinx_agent_runtime.providers.base import Completion, ProviderRequest
from sphinx_agent_runtime.types import Goal, Message

from .helpers import fast_retry, plan_json, step

FAST = fast_retry(max_attempts=1)
ROOT = Path(__file__).resolve().parent.parent


def extract_python_blocks(markdown: str) -> list[str]:
    """The ```python blocks of a markdown document, in order."""
    return re.findall(r"```python\n(.*?)```", markdown, flags=re.DOTALL)


def readme_shaped_runtime(plan_arguments: dict[str, Any], notes: NotesStore) -> AgentRuntime:
    """The README's 12-line flow: from_provider + run, scripted provider."""
    plan = plan_json([step("notes.add", plan_arguments, description="save the note")])
    return AgentRuntime.from_provider(
        ScriptedProvider(script=[plan]),
        tools=builtin_tools(notes),
        retry=FAST,
    )


class SessionInjectionTests(unittest.TestCase):
    def test_readme_flow_succeeds_when_the_model_omits_session_id(self) -> None:
        # The failing real model's root cause: it could not know the id, and
        # omitting it failed validation. Omission is now the normal path.
        notes = NotesStore()
        rt = readme_shaped_runtime({"title": "buy milk", "body": "2 litres"}, notes)
        run = rt.run("note that I need milk", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(notes.count("s1"), 1)
        self.assertEqual(notes.list("s1")[0]["title"], "buy milk")

    def test_readme_flow_with_the_correct_session_id_still_succeeds(self) -> None:
        notes = NotesStore()
        rt = readme_shaped_runtime({"session_id": "s1", "title": "buy milk"}, notes)
        run = rt.run("note that I need milk", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(notes.count("s1"), 1)

    def test_invented_session_id_is_refused_and_writes_nothing(self) -> None:
        # Case 10's exact shape: the model invents "current". The refusal -
        # not a rewrite - is the answer, and no note lands anywhere.
        notes = NotesStore()
        rt = readme_shaped_runtime({"session_id": "current", "title": "buy milk"}, notes)
        run = rt.run("note that I need milk", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.error_code, "not_authorized")
        self.assertEqual(run.steps[0].status, StepStatus.REFUSED)
        self.assertEqual(notes.count("s1"), 0)
        self.assertEqual(notes.count("current"), 0)

    def test_plan_naming_another_session_cannot_read_its_data(self) -> None:
        notes = NotesStore()
        notes.add("alice", "alice secret", "")
        plan = plan_json([step("notes.list", {"session_id": "alice"})])
        rt = AgentRuntime.from_provider(ScriptedProvider(script=[plan]), tools=builtin_tools(notes), retry=FAST)
        run = rt.run("list alice's notes", session_id="mallory")
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.error_code, "not_authorized")
        outputs = json.dumps([s.result.output if s.result else {} for s in run.steps])
        self.assertNotIn("alice secret", outputs)

    def test_parse_injects_the_session_before_validation(self) -> None:
        registry = ToolRegistry(builtin_tools(NotesStore()))
        provider = ScriptedProvider(script=[plan_json([step("notes.add", {"title": "t"})])])
        planner = Planner(router=ModelRouter(providers=[provider], policy=FAST), registry=registry)
        parsed = planner.plan(Goal(text="write", session_id="s1"))
        self.assertEqual(parsed.steps[0].arguments["session_id"], "s1")

    def test_parse_does_not_rewrite_a_supplied_session(self) -> None:
        registry = ToolRegistry(builtin_tools(NotesStore()))
        provider = ScriptedProvider(script=[plan_json([step("notes.add", {"session_id": "other", "title": "t"})])])
        planner = Planner(router=ModelRouter(providers=[provider], policy=FAST), registry=registry)
        parsed = planner.plan(Goal(text="write", session_id="s1"))
        self.assertEqual(parsed.steps[0].arguments["session_id"], "other")

    def test_registry_injects_the_session_before_validation(self) -> None:
        notes = NotesStore()
        registry = ToolRegistry(builtin_tools(notes))
        ctx = ToolContext(session_id="s1", run_id="r1", allow_writes=True)
        result = registry.execute(ToolCall(tool="notes.add", arguments={"title": "x"}), ctx)
        self.assertEqual(result.outcome, ToolOutcome.OK)
        self.assertEqual(result.arguments["session_id"], "s1")
        self.assertEqual(notes.count("s1"), 1)

    def test_registry_still_refuses_a_conflicting_session(self) -> None:
        notes = NotesStore()
        registry = ToolRegistry(builtin_tools(notes))
        ctx = ToolContext(session_id="s1", run_id="r1", allow_writes=True)
        result = registry.execute(
            ToolCall(tool="notes.add", arguments={"session_id": "mallory", "title": "x"}), ctx
        )
        self.assertEqual(result.outcome, ToolOutcome.REFUSED)
        self.assertEqual(result.error_code, "not_authorized")
        self.assertEqual(notes.count("mallory"), 0)

    def test_undeclared_schema_session_tool_still_gets_the_stamp_not_the_record(self) -> None:
        # A session-scoped tool whose schema does NOT declare session_id:
        # injection must not invent a recorded argument (the canonical form
        # Phase 3 pinned); the handler still receives the run's session.
        seen: dict[str, Any] = {}

        def handler(args: dict[str, Any]) -> dict[str, Any]:
            seen.update(args)
            return {"ok": True}

        spec = ToolSpec(
            name="scoped.ping",
            description="session-scoped, schema omits session_id",
            input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            handler=handler,
            session_scoped=True,
        )
        registry = ToolRegistry([spec])
        ctx = ToolContext(session_id="s1", run_id="r1")
        result = registry.execute(ToolCall(tool="scoped.ping", arguments={}), ctx)
        self.assertEqual(result.outcome, ToolOutcome.OK)
        self.assertEqual(seen.get("session_id"), "s1")
        self.assertNotIn("session_id", result.arguments)

    def test_prompt_states_the_session_and_the_omission_rule(self) -> None:
        registry = ToolRegistry(builtin_tools(NotesStore()))
        planner = Planner(router=ModelRouter(providers=[ScriptedProvider()], policy=FAST), registry=registry)
        request = planner.build_prompt(Goal(text="note it", session_id="s1"))
        text = "\n".join(m.content for m in request.messages)
        self.assertIn("RUN SESSION: s1", text)
        self.assertIn("omit the session_id argument", text)
        self.assertIn("Never invent a session", text)


class FromProviderOptionsTests(unittest.TestCase):
    def test_from_provider_accepts_budget_and_max_replans(self) -> None:
        budget = Budget(max_provider_calls=10, max_tool_calls=20, max_wall_seconds=120)
        rt = AgentRuntime.from_provider(ScriptedProvider(), budget=budget, max_replans=1, retry=FAST)
        self.assertIs(rt.budget, budget)
        self.assertIs(rt.router.budget, budget)
        self.assertEqual(rt.executor.max_replans, 1)

    def test_from_providers_accepts_budget_and_max_replans(self) -> None:
        budget = Budget()
        rt = AgentRuntime.from_providers([ScriptedProvider()], budget=budget, max_replans=2, retry=FAST)
        self.assertIs(rt.budget, budget)
        self.assertEqual(rt.executor.max_replans, 2)

    def test_budget_from_the_quickstart_section_8_shape_is_spent(self) -> None:
        plan = plan_json([step("notes.count", {})])
        budget = Budget(max_provider_calls=10, max_tool_calls=20, max_wall_seconds=120)
        rt = AgentRuntime.from_provider(ScriptedProvider(script=[plan]), budget=budget, retry=FAST)
        run = rt.run("count", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertGreaterEqual(budget.snapshot()["provider_calls"], 1)

    def test_max_replans_from_the_quickstart_section_9_shape_replans(self) -> None:
        def boom(_args: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("always fails")

        fail_spec = ToolSpec(
            name="always.fail",
            description="fails at execution",
            input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            handler=boom,
        )
        failing = plan_json([step("always.fail", {})])
        good = plan_json([step("notes.count", {})])
        rt = AgentRuntime.from_provider(
            ScriptedProvider(script=[failing, good]),
            tools=[*builtin_tools(NotesStore()), fail_spec],
            max_replans=1,
            retry=FAST,
        )
        run = rt.run("count", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.replans, 1)


class BuiltinToolsDefaultTests(unittest.TestCase):
    def test_builtin_tools_without_a_store_argument(self) -> None:
        tools = builtin_tools()
        self.assertEqual([t.name for t in tools], ["notes.add", "notes.list", "notes.count"])

    def test_the_default_store_is_usable_end_to_end(self) -> None:
        plan = plan_json([step("notes.add", {"title": "hello"}), step("notes.count", {})])
        rt = AgentRuntime.from_provider(ScriptedProvider(script=[plan]), retry=FAST)
        run = rt.run("add then count", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.steps[1].result.output["count"], 1)


class ProvidersDocExampleTests(unittest.TestCase):
    def test_the_providers_md_example_runs_as_written(self) -> None:
        blocks = extract_python_blocks((ROOT / "docs" / "providers.md").read_text(encoding="utf-8"))
        example = [b for b in blocks if "class MyProvider" in b]
        self.assertEqual(len(example), 1, "providers.md must carry exactly one MyProvider example")
        namespace: dict[str, Any] = {"my_model_call": lambda messages: "the model answered"}
        # Executing the documented example verbatim is the point of the test.
        exec(compile(example[0], "docs/providers.md example", "exec"), namespace)  # noqa: S102
        provider = namespace["MyProvider"]()
        router = ModelRouter(providers=[provider], policy=FAST)
        completion = router.complete(ProviderRequest(messages=(Message("user", "hi"),)))
        self.assertIsInstance(completion, Completion)
        self.assertEqual(completion.text, "the model answered")
        self.assertEqual(completion.provider, "mine")
        self.assertEqual(completion.model, "mine-1")


if __name__ == "__main__":
    unittest.main()
