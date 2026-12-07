from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sphinx_agent_runtime import (
    AgentRuntime,
    MemoryRunStore,
    ProviderTransientError,
    RunStatus,
    ScriptedProvider,
    SqliteRunStore,
    ValidationError,
)
from sphinx_agent_runtime.worker import Worker, context_for

from .helpers import fast_retry, plan_json, step


def _runtime(store, script: list[object]) -> AgentRuntime:
    return AgentRuntime.from_provider(ScriptedProvider(script=script), store=store, retry=fast_retry())


class StoreContractTests(unittest.TestCase):
    def _stores(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "runs.db"
        store = SqliteRunStore(path)
        self.addCleanup(store.close)
        return [MemoryRunStore(), store]

    def test_claim_is_exclusive_until_lease_expires(self) -> None:
        for store in self._stores():
            with self.subTest(store=type(store).__name__):
                rt = _runtime(store, [plan_json([step("notes.count", {"session_id": "s1"})])])
                record = rt.submit("count notes", "s1")
                first = store.claim("w1", lease_s=60)
                self.assertIsNotNone(first)
                self.assertEqual(first.locked_by, "w1")
                self.assertIsNone(store.claim("w2", lease_s=60))
                later = datetime.now(timezone.utc) + timedelta(seconds=120)
                second = store.claim("w2", lease_s=60, now=later)
                self.assertIsNotNone(second)
                self.assertEqual(second.locked_by, "w2")
                self.assertEqual(second.attempt_count, 2)
                self.assertEqual(record.run_id, second.run_id)

    def test_run_survives_a_new_store_instance(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "runs.db"
        store = SqliteRunStore(path)
        rt = _runtime(store, [plan_json([step("notes.count", {"session_id": "s1"})])])
        record = rt.submit("count notes", "s1")
        store.close()

        reopened = SqliteRunStore(path)
        self.addCleanup(reopened.close)
        loaded = reopened.get(record.run_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.goal, "count notes")
        self.assertEqual(loaded.status, RunStatus.QUEUED)


class WorkerTests(unittest.TestCase):
    def test_transient_failure_requeues_with_backoff(self) -> None:
        store = MemoryRunStore()
        rt = _runtime(store, [])
        record = rt.submit("g", "s1")

        class BoomExecutor:
            def execute(self, rec, ctx):
                raise ProviderTransientError("provider blip")

        worker = Worker(store=store, executor=BoomExecutor(), worker_id="w1", retry=fast_retry())
        self.assertTrue(worker.run_once())
        after = store.get(record.run_id)
        self.assertEqual(after.status, RunStatus.QUEUED)
        self.assertGreater(after.available_at, datetime.now(timezone.utc) - timedelta(seconds=1))
        self.assertEqual([e.type for e in store.events(record.run_id)][-1], "run.requeued")

    def test_non_retryable_failure_fails_the_run(self) -> None:
        store = MemoryRunStore()
        rt = _runtime(store, [])
        record = rt.submit("g", "s1")

        class BoomExecutor:
            def execute(self, rec, ctx):
                raise ValidationError("plan is unusable")

        worker = Worker(store=store, executor=BoomExecutor(), worker_id="w1", retry=fast_retry())
        worker.run_once()
        after = store.get(record.run_id)
        self.assertEqual(after.status, RunStatus.FAILED)
        self.assertEqual(after.error_code, "validation_error")

    def test_crashed_run_is_recovered_by_another_worker(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(store.close)
        plan = plan_json([step("notes.add", {"session_id": "s1", "title": "a"})])
        rt = _runtime(store, [plan])
        record = rt.submit("write a note", "s1", allow_writes=True)

        # worker A claims the run and dies before doing any work
        claimed = store.claim("worker-A", lease_s=1)
        self.assertIsNotNone(claimed)

        # an hour later worker B reclaims it and finishes the job
        later = datetime.now(timezone.utc) + timedelta(hours=1)
        recovered = store.claim("worker-B", lease_s=1, now=later)
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered.locked_by, "worker-B")
        finished = rt.executor.execute(recovered, context_for(recovered))
        self.assertEqual(finished.status, RunStatus.SUCCEEDED)
        self.assertIsNone(finished.locked_by)
        types = [e.type for e in store.events(record.run_id)]
        self.assertIn("run.succeeded", types)
        self.assertEqual(store.get(record.run_id).attempt_count, 2)
