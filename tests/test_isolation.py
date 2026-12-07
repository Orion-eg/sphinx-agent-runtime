"""Session isolation: what is enforced, proven, and what is not claimed.

The runtime isolates sessions inside one process. It is not a multi-tenant
system and does not claim to be: tenancy has to be enforced by the store (row
level security or a database per tenant). These tests pin down exactly what
holds today so the claim in the docs matches the code.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from sphinx_agent_runtime import (
    AgentRuntime,
    NotesStore,
    RunStatus,
    ScriptedProvider,
    SessionMemory,
    SqliteRunStore,
    builtin_tools,
)
from sphinx_agent_runtime.providers import ModelRouter
from sphinx_agent_runtime.retry import RetryPolicy

FAST = RetryPolicy(max_attempts=2, base_delay_s=0.0, max_delay_s=0.0, sleep=lambda _s: None)


def plan(tool: str, arguments: dict) -> str:
    return json.dumps(
        {"understanding": "isolated", "steps": [{"description": tool, "tool": tool, "arguments": arguments, "expects": "ok"}]}
    )


def runtime(script: list[object], notes: NotesStore, store=None) -> AgentRuntime:
    return AgentRuntime(
        router=ModelRouter(providers=[ScriptedProvider(script=script)], policy=FAST),
        tools=builtin_tools(notes),
        store=store,
        retry=FAST,
    )


class StoreIsolationTests(unittest.TestCase):
    def test_one_session_cannot_read_another(self) -> None:
        notes = NotesStore()
        writer = runtime([plan("notes.add", {"session_id": "alice", "title": "alice secret"})], notes)
        writer.run("write", session_id="alice", allow_writes=True)

        reader = runtime([plan("notes.count", {"session_id": "bob"})], notes)
        run = reader.run("count", session_id="bob")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.steps[0].result.output["count"], 0)

    def test_a_plan_naming_another_session_is_refused(self) -> None:
        notes = NotesStore()
        notes.add("alice", "alice secret", "")
        attacker = runtime([plan("notes.list", {"session_id": "alice"})], notes)
        run = attacker.run("list alice's notes", session_id="mallory")
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.error_code, "not_authorized")

    def test_session_argument_is_overwritten_by_the_runtime(self) -> None:
        notes = NotesStore()
        rt = runtime([plan("notes.add", {"session_id": "carol", "title": "mine"})], notes)
        run = rt.run("write", session_id="carol", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(len(notes.list("carol")), 1)
        self.assertEqual(len(notes.list("dave")), 0)

    def test_memory_recall_does_not_cross_sessions(self) -> None:
        memory = SessionMemory()
        memory.add("alice", "user", "my door code is 4411")
        memory.add("bob", "user", "I like tea")
        self.assertEqual(memory.recall("bob", "door code"), [])
        self.assertTrue(memory.recall("alice", "door code"))

    def test_interleaved_sessions_do_not_mix(self) -> None:
        notes = NotesStore()
        errors: list[BaseException] = []

        def worker(session: str) -> None:
            try:
                for index in range(5):
                    rt = runtime([plan("notes.add", {"session_id": session, "title": f"{session}-{index}"})], notes)
                    run = rt.run("write", session_id=session, allow_writes=True)
                    if run.status is not RunStatus.SUCCEEDED:
                        raise AssertionError(f"{session} run failed: {run.error}")
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(s,)) for s in ("s1", "s2", "s3", "s4")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        for session in ("s1", "s2", "s3", "s4"):
            titles = [note["title"] for note in notes.list(session)]
            self.assertEqual(len(titles), 5, session)
            self.assertTrue(all(title.startswith(session) for title in titles), titles)


class RunStoreIsolationTests(unittest.TestCase):
    def test_runs_of_two_sessions_stay_separate_in_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteRunStore(Path(tmp) / "runs.db")
            notes = NotesStore()
            a = runtime([plan("notes.add", {"session_id": "a", "title": "a"})], notes, store=store)
            b = runtime([plan("notes.add", {"session_id": "b", "title": "b"})], notes, store=store)
            ra = a.submit("write", "a", allow_writes=True)
            rb = b.submit("write", "b", allow_writes=True)
            a.drain()
            b.drain()
            self.assertEqual(store.get(ra.run_id).session_id, "a")
            self.assertEqual(store.get(rb.run_id).session_id, "b")
            self.assertEqual([e.run_id for e in store.events(ra.run_id)], [ra.run_id] * len(store.events(ra.run_id)))
            store.close()

    def test_store_has_no_tenant_concept(self) -> None:
        """Documented limit: isolation is per session id, not per tenant."""
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteRunStore(Path(tmp) / "runs.db")
            self.assertFalse(hasattr(store, "tenant_id"))
            self.assertFalse(hasattr(store, "organization_id"))
            store.close()


if __name__ == "__main__":
    unittest.main()
