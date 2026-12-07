"""PostgreSQL store, tested against a real PostgreSQL 16.

The server is provided by the ``pgserver`` dev dependency (a bundled PostgreSQL
binary), so this is a genuine integration test: real transactions, real
``FOR UPDATE SKIP LOCKED``, real timestamps. If the optional dependencies are
missing the test skips with a reason instead of pretending to pass.
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone

from sphinx_agent_runtime import AgentRuntime, NotesStore, RunStatus, ScriptedProvider, builtin_tools
from sphinx_agent_runtime.providers import ModelRouter
from sphinx_agent_runtime.retry import RetryPolicy
from sphinx_agent_runtime.types import Event, RunRecord

try:
    import pgserver
except ImportError:  # pragma: no cover
    pgserver = None

try:
    import psycopg  # noqa: F401
except ImportError:  # pragma: no cover
    psycopg = None

from sphinx_agent_runtime.state.postgres_store import PostgresRunStore

from .helpers import pg_available, pg_server

FAST = RetryPolicy(max_attempts=2, base_delay_s=0.0, max_delay_s=0.0, sleep=lambda _s: None)


def new_run(run_id: str = "run-1", *, session_id: str = "s1") -> RunRecord:
    return RunRecord(run_id=run_id, session_id=session_id, goal="do it", status=RunStatus.QUEUED)


@unittest.skipUnless(pg_available(), "postgres extras not installed (pip install -e '.[dev]') or SPHINX_TEST_PG_DSN")
class PostgresStoreTests(unittest.TestCase):
    server = None
    dsn = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.server = pg_server(cls._tmp.name)
        cls.dsn = cls.server.get_uri()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.server is not None:
            cls.server.cleanup()
        cls._tmp.cleanup()

    def setUp(self) -> None:
        self.store = PostgresRunStore(self.dsn)
        with self.store._conn.transaction():
            self.store._conn.execute("TRUNCATE runs, run_events")

    def tearDown(self) -> None:
        self.store.close()

    # -- contract ---------------------------------------------------------
    def test_create_and_get_round_trip(self) -> None:
        record = new_run()
        self.store.create(record)
        loaded = self.store.get("run-1")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.session_id, "s1")
        self.assertEqual(loaded.status, RunStatus.QUEUED)

    def test_duplicate_create_is_refused(self) -> None:
        self.store.create(new_run())
        with self.assertRaises(ValueError):
            self.store.create(new_run())

    def test_claim_is_exclusive(self) -> None:
        self.store.create(new_run())
        first = self.store.claim("worker-a", lease_s=60)
        second = self.store.claim("worker-b", lease_s=60)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(first.locked_by, "worker-a")
        self.assertEqual(first.attempt_count, 1)

    def test_expired_lease_is_reclaimed(self) -> None:
        self.store.create(new_run())
        first = self.store.claim("worker-a", lease_s=1)
        self.assertIsNotNone(first)
        later = datetime.now(timezone.utc) + timedelta(seconds=5)
        second = self.store.claim("worker-b", lease_s=1, now=later)
        self.assertIsNotNone(second)
        self.assertEqual(second.locked_by, "worker-b")
        self.assertEqual(second.attempt_count, 2)

    def test_lease_exhaustion_fails_the_run(self) -> None:
        record = new_run()
        record.max_attempts = 1
        self.store.create(record)
        self.store.claim("worker-a", lease_s=1)
        later = datetime.now(timezone.utc) + timedelta(seconds=5)
        claimed = self.store.claim("worker-b", lease_s=1, now=later)
        self.assertIsNone(claimed)
        failed = self.store.get("run-1")
        self.assertEqual(failed.status, RunStatus.FAILED)
        self.assertEqual(failed.error_code, "lease_exhausted")

    def test_events_are_ordered_and_scoped(self) -> None:
        self.store.create(new_run("run-1"))
        self.store.create(new_run("run-2"))
        self.store.append_event(Event(run_id="run-1", type="a"))
        self.store.append_event(Event(run_id="run-1", type="b"))
        self.store.append_event(Event(run_id="run-2", type="c"))
        self.assertEqual([e.type for e in self.store.events("run-1")], ["a", "b"])
        self.assertEqual([e.type for e in self.store.events("run-2")], ["c"])

    def test_concurrent_claims_never_double_assign(self) -> None:
        for index in range(12):
            self.store.create(new_run(f"run-{index}"))
        claimed: list[str] = []
        lock = threading.Lock()

        def worker(name: str) -> None:
            store = PostgresRunStore(self.dsn, create_schema=False)
            try:
                while True:
                    record = store.claim(name, lease_s=30)
                    if record is None:
                        return
                    with lock:
                        claimed.append(record.run_id)
            finally:
                store.close()

        threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(claimed), 12)
        self.assertEqual(len(set(claimed)), 12)

    def test_list_filters_by_session(self) -> None:
        self.store.create(new_run("run-a", session_id="alice"))
        self.store.create(new_run("run-b", session_id="bob"))
        self.assertEqual([r.run_id for r in self.store.list("alice")], ["run-a"])

    # -- the runtime on top of it ----------------------------------------
    def test_a_full_run_completes_on_postgres(self) -> None:
        import json

        plan = json.dumps(
            {
                "understanding": "count",
                "steps": [
                    {
                        "description": "count notes",
                        "tool": "notes.count",
                        "arguments": {"session_id": "s1"},
                        "expects": "a count",
                    }
                ],
            }
        )
        notes = NotesStore()
        runtime = AgentRuntime(
            router=ModelRouter(providers=[ScriptedProvider(script=[plan])], policy=FAST),
            tools=builtin_tools(notes),
            store=self.store,
            retry=FAST,
        )
        run = runtime.run("count my notes", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        stored = self.store.get(run.run_id)
        self.assertEqual(stored.status, RunStatus.SUCCEEDED)
        self.assertTrue(self.store.events(run.run_id))


if __name__ == "__main__":
    unittest.main()
