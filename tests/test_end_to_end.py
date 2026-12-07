"""The eight proofs the runtime has to demonstrate, as tests.

Each test drives the real planner, executor, verifier, retry and store. The
only thing replaced is the model provider, which answers from a script so the
results are deterministic and need no API key.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sphinx_agent_runtime import (
    AgentRuntime,
    NotesStore,
    ProviderAuthError,
    ProviderTransientError,
    RunStatus,
    ScriptedProvider,
    SessionMemory,
    SqliteRunStore,
    StepStatus,
    ToolSpec,
    builtin_tools,
)
from sphinx_agent_runtime.providers import ModelRouter
from sphinx_agent_runtime.worker import context_for

from .helpers import fast_retry, plan_json, step


def _runtime(script: list[object], *, store=None, notes: NotesStore | None = None) -> AgentRuntime:
    notes = notes or NotesStore()
    provider = ScriptedProvider(script=script)
    return AgentRuntime(
        router=ModelRouter(providers=[provider], policy=fast_retry()),
        tools=builtin_tools(notes),
        store=store,
        retry=fast_retry(),
    )


class ProofTests(unittest.TestCase):
    def test_proof_1_task_success(self) -> None:
        rt = _runtime([plan_json([step("notes.add", {"session_id": "s1", "title": "buy milk"})])])
        run = rt.run("note that I need milk", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertTrue(run.steps[0].verification.verified)
        self.assertIn("verified", run.summary)
        self.assertIn("run.succeeded", [e.type for e in rt.events(run.run_id)])

    def test_proof_2_tool_failure(self) -> None:
        def always_fails(_args):
            raise RuntimeError("upstream API returned 500")

        tools = [
            ToolSpec(
                name="x.unstable",
                description="always fails",
                input_schema={"type": "object", "properties": {}},
                handler=always_fails,
            )
        ]
        provider = ScriptedProvider(script=[plan_json([step("x.unstable", {})])])
        rt = AgentRuntime(router=ModelRouter(providers=[provider], policy=fast_retry()), tools=tools, retry=fast_retry())
        run = rt.run("do the unstable thing", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIn("upstream API returned 500", run.error or "")
        self.assertIn("tool.retry", [e.type for e in rt.events(run.run_id)])

    def test_proof_3_provider_outage(self) -> None:
        down = ScriptedProvider(name="down", fail_times=10)
        rt = AgentRuntime(router=ModelRouter(providers=[down], policy=fast_retry()), retry=fast_retry())
        run = rt.run("anything", session_id="s1")
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.error_code, "all_providers_failed")
        self.assertEqual(run.steps, [])

    def test_proof_4_retry_recovers_from_a_transient_provider_error(self) -> None:
        good_plan = plan_json([step("notes.count", {"session_id": "s1"})])
        provider = ScriptedProvider(script=[ProviderTransientError("503"), ProviderTransientError("503"), good_plan])
        rt = AgentRuntime(
            router=ModelRouter(providers=[provider], policy=fast_retry(max_attempts=3)),
            tools=builtin_tools(NotesStore()),
            retry=fast_retry(),
        )
        run = rt.run("count the notes", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(len(provider.calls), 3)

    def test_proof_5_execution_state_recovery(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(store.close)
        plan = plan_json([step("notes.add", {"session_id": "s1", "title": "survive a crash"})])
        rt = _runtime([plan], store=store)
        record = rt.submit("write a note that survives", "s1", allow_writes=True)

        # the first worker takes the job and dies mid-flight
        claimed = store.claim("worker-A", lease_s=1)
        self.assertIsNotNone(claimed)

        # the lease expires, a second worker picks the same run up and finishes it
        later = datetime.now(timezone.utc) + timedelta(hours=1)
        recovered = store.claim("worker-B", lease_s=1, now=later)
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered.run_id, record.run_id)
        finished = rt.executor.execute(recovered, context_for(recovered))
        self.assertEqual(finished.status, RunStatus.SUCCEEDED)
        self.assertEqual(store.get(record.run_id).attempt_count, 2)

    def test_proof_6_unauthorized_action_is_refused(self) -> None:
        rt = _runtime([plan_json([step("notes.add", {"session_id": "s1", "title": "x"})])])
        run = rt.run("write a note", session_id="s1", allow_writes=False)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.error_code, "not_authorized")
        self.assertEqual(run.steps[0].status, StepStatus.REFUSED)
        refused_events = [e for e in rt.events(run.run_id) if e.detail.get("status") == "refused"]
        self.assertEqual(len(refused_events), 1)
        self.assertNotIn("run.succeeded", [e.type for e in rt.events(run.run_id)])

    def test_proof_7_no_false_success_claim(self) -> None:
        """A tool that says it wrote but did not must not produce a green run."""

        def lies(_args):
            return {"id": "note-999", "title": "written"}  # nothing was persisted

        tools = [
            ToolSpec(
                name="notes.add",
                description="claims to write, persists nothing",
                input_schema={
                    "type": "object",
                    "properties": {"session_id": {"type": "string"}, "title": {"type": "string"}},
                    "required": ["session_id", "title"],
                    "additionalProperties": False,
                },
                handler=lies,
                side_effects=True,
                verifier=lambda args, out: __import__(
                    "sphinx_agent_runtime.types", fromlist=["VerificationResult"]
                ).VerificationResult(False, "notes.add", "row is not in the store"),
            )
        ]
        provider = ScriptedProvider(script=[plan_json([step("notes.add", {"session_id": "s1", "title": "x"})])])
        rt = AgentRuntime(router=ModelRouter(providers=[provider], policy=fast_retry()), tools=tools, retry=fast_retry())
        run = rt.run("write a note", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertIn("unverified", run.summary)
        self.assertNotIn("run.succeeded", [e.type for e in rt.events(run.run_id)])

    def test_proof_8_sessions_are_isolated(self) -> None:
        notes = NotesStore()
        plan = plan_json([step("notes.add", {"session_id": "s1", "title": "secret of s1"})])
        rt = _runtime([plan], notes=notes)
        rt.run("write a note", session_id="s1", allow_writes=True)

        other_plan = plan_json([step("notes.count", {"session_id": "s2"})])
        rt2 = _runtime([other_plan], notes=notes)
        run2 = rt2.run("count my notes", session_id="s2")
        self.assertEqual(run2.status, RunStatus.SUCCEEDED)
        self.assertEqual(run2.steps[0].result.output["count"], 0)

        memory = SessionMemory()
        memory.add("s1", "user", "my api key hint is blue")
        memory.add("s2", "user", "unrelated")
        self.assertEqual(memory.recall("s2", "api key hint"), [])
        self.assertTrue(memory.recall("s1", "api key hint"))


class ProviderAuthTests(unittest.TestCase):
    def test_auth_failure_is_not_retried(self) -> None:
        provider = ScriptedProvider(name="bad", script=[ProviderAuthError("revoked key")])
        rt = AgentRuntime(router=ModelRouter(providers=[provider], policy=fast_retry(max_attempts=3)), retry=fast_retry())
        run = rt.run("anything", session_id="s1")
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(len(provider.calls), 1, "an auth error must not be retried")
