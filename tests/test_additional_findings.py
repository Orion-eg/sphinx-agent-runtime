"""Additional findings sweep (Muse review section 5, items 2-7 leftovers).

Each test names the finding it resolves:

* 5.3 - serialisation round-trip lost ``ToolResult.call_id`` / ``tool``:
  ``StepRecord.to_dict`` never wrote them while ``record_from_dict`` read
  them, so every persisted step result came back with empty identity.
* 5.5 - ``sandbox.looks_like_path`` was dead code (superseded by the
  per-program argument validator): removed, and this test keeps it gone.
* 5.6 - the registry silently dropped undeclared arguments for schemas
  without ``additionalProperties: False``. Formally resolved, NOT by
  refusing by default: Phase 3 pinned the canonical-form rule (the
  validated dict IS the step's arguments; a schema that tolerates extras
  drops them) in ``test_replan_normalization.py``, and existing tests are
  not edited in this programme. The resolution: refusal stays available
  and is what every built-in tool declares; the tolerant mode's drop is
  no longer silent - the plan step records the dropped names and the
  step.finished event repeats them.
* router wart (review section 6) - on ``ProviderRateLimitError`` the
  router cooled the provider and then kept retrying it within the same
  call, inside the cooldown it had just set. A rate-limited provider is
  now cooled and skipped for the rest of the call, like auth/quota.
* Phase 4 leftover - ``AgentRuntime.run()`` spent a fixed drain budget
  that other runs could consume and returned a mid-flight snapshot of its
  own run. It now waits for its own run's terminal state.
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from sphinx_agent_runtime import (
    AgentRuntime,
    AllProvidersFailedError,
    ModelRouter,
    ProviderRateLimitError,
    RunRecord,
    RunStatus,
    ScriptedProvider,
    SqliteRunStore,
    StepRecord,
    StepStatus,
    ToolCall,
    ToolContext,
    ToolOutcome,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    VerificationResult,
)
from sphinx_agent_runtime.errors import ToolInputError
from sphinx_agent_runtime.security import sandbox as sandbox_module
from sphinx_agent_runtime.state.memory_store import MemoryRunStore
from sphinx_agent_runtime.state.serialize import record_from_dict, record_to_dict
from sphinx_agent_runtime.types import TERMINAL_STATUSES

from .helpers import fast_retry, plan_json, step

FAST = fast_retry(max_attempts=1)
FAST3 = fast_retry(max_attempts=3)


def _record_with_result() -> RunRecord:
    result = ToolResult(
        call_id="call_abc123",
        tool="notes.add",
        outcome=ToolOutcome.OK,
        output={"id": "note-1"},
        arguments={"title": "t"},
        duration_ms=7,
    )
    record = RunRecord(run_id="run-1", session_id="s1", goal="g", status=RunStatus.SUCCEEDED)
    record.steps.append(
        StepRecord(index=0, description="add", tool="notes.add", status=StepStatus.SUCCEEDED, result=result)
    )
    return record


class SerialisationRoundTripTests(unittest.TestCase):
    def test_call_id_and_tool_survive_a_dict_round_trip(self) -> None:
        back = record_from_dict(record_to_dict(_record_with_result()))
        result = back.steps[0].result
        self.assertIsNotNone(result)
        self.assertEqual(result.call_id, "call_abc123")
        self.assertEqual(result.tool, "notes.add")

    def test_call_id_and_tool_survive_a_sqlite_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteRunStore(Path(tmp) / "runs.db")
            store.create(_record_with_result())
            back = store.get("run-1")
            store.close()
        self.assertIsNotNone(back)
        result = back.steps[0].result
        self.assertEqual(result.call_id, "call_abc123")
        self.assertEqual(result.tool, "notes.add")

    def test_payloads_written_before_the_fields_existed_still_load(self) -> None:
        data = record_to_dict(_record_with_result())
        del data["steps"][0]["result"]["call_id"]
        del data["steps"][0]["result"]["tool"]
        back = record_from_dict(data)
        self.assertEqual(back.steps[0].result.call_id, "")
        self.assertEqual(back.steps[0].result.tool, "")


class DeadCodeTests(unittest.TestCase):
    def test_looks_like_path_is_removed(self) -> None:
        self.assertFalse(hasattr(sandbox_module, "looks_like_path"))


def tolerant_spec(calls: list[dict[str, Any]]) -> ToolSpec:
    """A write tool whose schema does NOT set additionalProperties."""

    def handler(args: dict[str, Any]) -> dict[str, Any]:
        calls.append(dict(args))
        return {"name": args["name"]}

    def verify(args: dict[str, Any], _out: dict[str, Any]) -> VerificationResult:
        return VerificationResult(bool(calls), "rec.add", "re-read the recorded calls")

    return ToolSpec(
        name="rec.add",
        description="records a named item; tolerates undeclared arguments",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "maxLength": 50}},
            "required": ["name"],
        },
        handler=handler,
        side_effects=True,
        verifier=verify,
    )


class DroppedArgumentsTests(unittest.TestCase):
    def test_validate_drops_undeclared_keys_for_a_tolerant_schema(self) -> None:
        spec = tolerant_spec([])
        self.assertEqual(spec.validate({"name": "n", "junk": 1}), {"name": "n"})

    def test_validate_refuses_undeclared_keys_when_the_schema_forbids_them(self) -> None:
        spec = tolerant_spec([])
        strict = ToolSpec(
            name=spec.name,
            description=spec.description,
            input_schema={**spec.input_schema, "additionalProperties": False},
            handler=spec.handler,
            side_effects=True,
            verifier=spec.verifier,
        )
        with self.assertRaises(ToolInputError):
            strict.validate({"name": "n", "junk": 1})

    def test_the_drop_is_recorded_on_the_plan_step_and_the_event(self) -> None:
        calls: list[dict[str, Any]] = []
        plan = plan_json([step("rec.add", {"name": "n", "junk": 1, "extra": "x"})])
        rt = AgentRuntime(
            router=ModelRouter(providers=[ScriptedProvider(script=[plan])], policy=FAST),
            tools=[tolerant_spec(calls)],
            retry=FAST,
        )
        run = rt.run("record it", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(calls, [{"name": "n"}], "the handler must never see undeclared keys")
        self.assertEqual(run.plan.steps[0].dropped_arguments, ("extra", "junk"))
        finished = [e for e in rt.events(run.run_id) if e.type == "step.finished"]
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0].detail.get("dropped_arguments"), ["extra", "junk"])

    def test_dropped_arguments_survive_a_store_round_trip(self) -> None:
        calls: list[dict[str, Any]] = []
        plan = plan_json([step("rec.add", {"name": "n", "junk": 1})])
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteRunStore(Path(tmp) / "runs.db")
            rt = AgentRuntime(
                router=ModelRouter(providers=[ScriptedProvider(script=[plan])], policy=FAST),
                tools=[tolerant_spec(calls)],
                store=store,
                retry=FAST,
            )
            run = rt.run("record it", session_id="s1", allow_writes=True)
            back = store.get(run.run_id)
            store.close()
        self.assertEqual(back.plan.steps[0].dropped_arguments, ("junk",))

    def test_a_strict_schema_rejects_the_plan_before_any_execution(self) -> None:
        from sphinx_agent_runtime import NotesStore, builtin_tools

        notes = NotesStore()
        plan = plan_json([step("notes.add", {"title": "t", "junk": 1})])
        rt = AgentRuntime(
            router=ModelRouter(providers=[ScriptedProvider(script=[plan, plan])], policy=FAST),
            tools=builtin_tools(notes),
            retry=FAST,
        )
        run = rt.run("add", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.FAILED)
        # ToolInputError is the ValidationError subclass for bad arguments;
        # its code is what the run records.
        self.assertEqual(run.error_code, "tool_input_invalid")
        self.assertEqual(notes.count("s1"), 0)

    def test_registry_level_drop_also_never_reaches_the_handler(self) -> None:
        calls: list[dict[str, Any]] = []
        registry = ToolRegistry([tolerant_spec(calls)])
        ctx = ToolContext(session_id="s1", run_id="r1", allow_writes=True)
        result = registry.execute(ToolCall(tool="rec.add", arguments={"name": "n", "junk": 1}), ctx)
        self.assertEqual(result.outcome, ToolOutcome.OK)
        self.assertEqual(calls, [{"name": "n"}])
        self.assertEqual(result.arguments, {"name": "n"})


class RateLimitRouterTests(unittest.TestCase):
    def _req(self):
        from sphinx_agent_runtime import ProviderRequest
        from sphinx_agent_runtime.types import Message

        return ProviderRequest(messages=(Message("user", "hi"),))

    def test_rate_limited_provider_is_not_retried_within_the_call(self) -> None:
        a = ScriptedProvider(name="a", script=[ProviderRateLimitError("slow down"), "from a"])
        b = ScriptedProvider(name="b", script=["from b"])
        router = ModelRouter(providers=[a, b], policy=FAST3)
        completion = router.complete(self._req())
        self.assertEqual(completion.text, "from b")
        self.assertEqual(len(a.calls), 1, "a rate-limited provider must not be retried inside its cooldown")
        self.assertIn("a", router.cooling())

    def test_a_single_rate_limited_provider_fails_after_one_attempt(self) -> None:
        a = ScriptedProvider(
            name="a",
            script=[ProviderRateLimitError("slow down"), ProviderRateLimitError("still"), "never reached"],
        )
        router = ModelRouter(providers=[a], policy=FAST3)
        with self.assertRaises(AllProvidersFailedError):
            router.complete(self._req())
        self.assertEqual(len(a.calls), 1)
        self.assertIn("a", router.cooling())

    def test_transient_errors_still_retry_the_same_provider(self) -> None:
        from sphinx_agent_runtime import ProviderTransientError

        a = ScriptedProvider(name="a", script=[ProviderTransientError("blip"), "second try"])
        router = ModelRouter(providers=[a], policy=FAST3)
        self.assertEqual(router.complete(self._req()).text, "second try")
        self.assertEqual(len(a.calls), 2)


def _slow_ping_spec() -> ToolSpec:
    def slow_ping(_args: dict[str, Any]) -> dict[str, Any]:
        time.sleep(0.1)
        return {"ok": True}

    return ToolSpec(
        name="slow.ping",
        description="sleeps, then answers",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        handler=slow_ping,
    )


class RunTerminalStateTests(unittest.TestCase):
    def test_run_drains_a_backlog_until_its_own_run_is_terminal(self) -> None:
        # The deterministic form of the defect: a queue of older runs eats
        # the old fixed drain budget (max_attempts=1 -> 8 iterations), so
        # run() returned its own run still QUEUED. run() must keep working
        # until its own record is terminal.
        spec = _slow_ping_spec()
        plan = plan_json([step("slow.ping", {})])
        rt = AgentRuntime(
            router=ModelRouter(providers=[ScriptedProvider(default=plan)], policy=FAST),
            tools=[spec],
            store=MemoryRunStore(),
            retry=FAST,
        )
        for index in range(20):
            rt.submit(f"backlog {index}", session_id="backlog")
        record = rt.run("mine", session_id="mine")
        self.assertEqual(record.status, RunStatus.SUCCEEDED)

    def test_run_returns_its_own_terminal_record_under_concurrent_drainers(self) -> None:
        # Phase 4's leftover shape: 12 runtimes share one store; every
        # run() drains shared work, so a fixed iteration budget is spent on
        # other runs and the old run() handed back a RUNNING snapshot.
        spec = _slow_ping_spec()
        store = MemoryRunStore()
        count = 12
        barrier = threading.Barrier(count)
        results: dict[int, RunRecord] = {}
        errors: list[BaseException] = []

        def worker(index: int) -> None:
            try:
                plan = plan_json([step("slow.ping", {})])
                rt = AgentRuntime(
                    router=ModelRouter(providers=[ScriptedProvider(script=[plan])], policy=FAST),
                    tools=[spec],
                    store=store,
                    retry=FAST,
                )
                barrier.wait(timeout=10)
                results[index] = rt.run("ping", session_id=f"s{index}")
            except BaseException as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), count)
        for index, record in results.items():
            self.assertIn(record.status, TERMINAL_STATUSES, f"run {index} returned mid-flight")
            self.assertEqual(record.status, RunStatus.SUCCEEDED, f"run {index}")


if __name__ == "__main__":
    unittest.main()
