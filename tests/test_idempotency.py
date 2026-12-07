"""Regression tests for Phase 2 Group C: idempotency keys on submit/run.

Acceptance case 6: on rc2, submitting the same request twice created two
runs and executed the side effect twice - there was no deduplication at
any layer. These tests pin the fixed contract:

- same session + same key + same request -> the original run, always;
- same key + different request -> IdempotencyConflictError;
- keys are scoped per session and never expire;
- without a key, nothing changes (each submit is a new run).

Every test fails on the pristine rc2 tree (no ``idempotency_key``
parameter exists there).
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from sphinx_agent_runtime import (
    AgentRuntime,
    MemoryRunStore,
    ModelRouter,
    RunStatus,
    ScriptedProvider,
    SqliteRunStore,
    ToolSpec,
    VerificationResult,
)
from sphinx_agent_runtime.errors import ValidationError
from sphinx_agent_runtime.types import RunRecord, new_id

from .helpers import fast_retry, pg_available, pg_server, plan_json, step

try:
    import pgserver
except ImportError:  # pragma: no cover
    pgserver = None

try:
    import psycopg  # noqa: F401
except ImportError:  # pragma: no cover
    psycopg = None

FAST = fast_retry(max_attempts=1)
GOAL = "write the note"


class EffectLog:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.entries: list[str] = []

    def add(self, item: str) -> None:
        with self._lock:
            self.entries.append(item)

    def count(self, item: str) -> int:
        with self._lock:
            return self.entries.count(item)


def note_spec(log: EffectLog, *, fail: bool = False) -> ToolSpec:
    def handler(args: dict) -> dict:
        if fail:
            raise PermissionError("write denied by the outside world")
        log.add(args["text"])
        return {"written": args["text"]}

    def verify(args: dict, _out: dict) -> VerificationResult:
        ok = log.count(args["text"]) >= 1
        return VerificationResult(ok, "note.create", "effect log checked", {})

    return ToolSpec(
        name="note.create",
        description="append a note",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        handler=handler,
        side_effects=True,
        idempotent=False,
        verifier=verify,
    )


def make_runtime(store, log: EffectLog, *, fail: bool = False, provider=None) -> AgentRuntime:
    spec = note_spec(log, fail=fail)
    plan = plan_json([step("note.create", {"text": "hello"})])
    prov = provider or ScriptedProvider(script=[plan], default=plan)
    return AgentRuntime(
        router=ModelRouter(providers=[prov], policy=FAST),
        tools=[spec],
        store=store,
        retry=FAST,
    )


class IdempotencyTests(unittest.TestCase):
    def _stores(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sqlite = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(sqlite.close)
        return [MemoryRunStore(), sqlite]

    def test_run_twice_with_key_executes_once(self) -> None:
        for store in self._stores():
            with self.subTest(store=type(store).__name__):
                log = EffectLog()
                rt = make_runtime(store, log)
                first = rt.run(GOAL, session_id="s1", allow_writes=True, idempotency_key="order-7")
                second = rt.run(GOAL, session_id="s1", allow_writes=True, idempotency_key="order-7")
                self.assertEqual(first.status, RunStatus.SUCCEEDED)
                self.assertEqual(second.run_id, first.run_id)
                self.assertEqual(second.status, RunStatus.SUCCEEDED)
                self.assertEqual(log.count("hello"), 1)
                self.assertEqual(len(store.list(session_id="s1")), 1)

    def test_submit_replay_returns_original_in_every_state(self) -> None:
        for store in self._stores():
            with self.subTest(store=type(store).__name__):
                log = EffectLog()
                rt = make_runtime(store, log)
                queued = rt.submit(GOAL, session_id="s1", allow_writes=True, idempotency_key="k")
                replay = rt.submit(GOAL, session_id="s1", allow_writes=True, idempotency_key="k")
                self.assertEqual(replay.run_id, queued.run_id)
                self.assertEqual(replay.status, RunStatus.QUEUED)
                self.assertEqual(len(store.list(session_id="s1")), 1)

                rt.drain()
                done = rt.submit(GOAL, session_id="s1", allow_writes=True, idempotency_key="k")
                self.assertEqual(done.run_id, queued.run_id)
                self.assertEqual(done.status, RunStatus.SUCCEEDED)
                self.assertEqual(log.count("hello"), 1)

    def test_failed_run_replay_does_not_reexecute(self) -> None:
        for store in self._stores():
            with self.subTest(store=type(store).__name__):
                log = EffectLog()
                plan = plan_json([step("note.create", {"text": "hello"})])
                provider = ScriptedProvider(script=[plan], default=plan)
                rt = make_runtime(store, log, fail=True, provider=provider)
                first = rt.run(GOAL, session_id="s1", allow_writes=True, idempotency_key="k")
                self.assertEqual(first.status, RunStatus.FAILED)
                calls_after_first = len(provider.calls)
                second = rt.run(GOAL, session_id="s1", allow_writes=True, idempotency_key="k")
                self.assertEqual(second.run_id, first.run_id)
                self.assertEqual(second.status, RunStatus.FAILED)
                self.assertEqual(len(provider.calls), calls_after_first)
                self.assertEqual(len(store.list(session_id="s1")), 1)

    def test_ten_sequential_submits_create_one_run(self) -> None:
        for store in self._stores():
            with self.subTest(store=type(store).__name__):
                rt = make_runtime(store, EffectLog())
                ids = {
                    rt.submit(GOAL, session_id="s1", allow_writes=True, idempotency_key="k").run_id
                    for _ in range(10)
                }
                self.assertEqual(len(ids), 1)
                self.assertEqual(len(store.list(session_id="s1")), 1)

    def test_ten_concurrent_submits_create_one_run(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "runs.db"
        seed = SqliteRunStore(path)
        self.addCleanup(seed.close)
        memory = MemoryRunStore()
        cases = [
            (memory, lambda: memory),
            (seed, lambda: SqliteRunStore(path)),
        ]
        for store, make_store in cases:
            with self.subTest(store=type(store).__name__):
                log = EffectLog()
                barrier = threading.Barrier(10)
                results: list[str] = []
                errors: list[BaseException] = []
                lock = threading.Lock()

                def submitter(
                    _make=make_store, _log=log, _barrier=barrier, _lock=lock, _results=results, _errors=errors
                ) -> None:
                    rt = make_runtime(_make(), _log)
                    try:
                        _barrier.wait(timeout=10)
                        rec = rt.submit(GOAL, session_id="s1", allow_writes=True, idempotency_key="race")
                        with _lock:
                            _results.append(rec.run_id)
                    except BaseException as exc:  # collected and asserted below
                        with _lock:
                            _errors.append(exc)

                threads = [threading.Thread(target=submitter) for _ in range(10)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=20)
                self.assertEqual(errors, [])
                self.assertEqual(len(results), 10)
                self.assertEqual(len(set(results)), 1)
                self.assertEqual(len(store.list(session_id="s1")), 1)

                rt = make_runtime(store, log)
                rt.drain()
                self.assertEqual(log.count("hello"), 1)

    def test_same_key_different_request_conflicts(self) -> None:
        from sphinx_agent_runtime.errors import IdempotencyConflictError

        for store in self._stores():
            with self.subTest(store=type(store).__name__):
                rt = make_runtime(store, EffectLog())
                rt.submit(GOAL, session_id="s1", allow_writes=True, idempotency_key="k")
                with self.assertRaises(IdempotencyConflictError) as caught:
                    rt.submit("a different goal", session_id="s1", allow_writes=True, idempotency_key="k")
                self.assertEqual(caught.exception.code, "idempotency_conflict")
                # A different policy is a different request too.
                with self.assertRaises(IdempotencyConflictError):
                    rt.submit(GOAL, session_id="s1", allow_writes=False, idempotency_key="k")
                self.assertEqual(len(store.list(session_id="s1")), 1)

    def test_different_keys_and_sessions_are_independent(self) -> None:
        for store in self._stores():
            with self.subTest(store=type(store).__name__):
                rt = make_runtime(store, EffectLog())
                a = rt.submit(GOAL, session_id="s1", allow_writes=True, idempotency_key="k1")
                b = rt.submit(GOAL, session_id="s1", allow_writes=True, idempotency_key="k2")
                c = rt.submit(GOAL, session_id="s2", allow_writes=True, idempotency_key="k1")
                self.assertEqual(len({a.run_id, b.run_id, c.run_id}), 3)
                self.assertEqual(len(store.list(session_id="s1")), 2)
                self.assertEqual(len(store.list(session_id="s2")), 1)

    def test_without_key_every_submit_is_a_new_run(self) -> None:
        for store in self._stores():
            with self.subTest(store=type(store).__name__):
                rt = make_runtime(store, EffectLog())
                a = rt.submit(GOAL, session_id="s1", allow_writes=True)
                b = rt.submit(GOAL, session_id="s1", allow_writes=True)
                self.assertNotEqual(a.run_id, b.run_id)
                self.assertEqual(len(store.list(session_id="s1")), 2)

    def test_invalid_key_is_rejected(self) -> None:
        rt = make_runtime(MemoryRunStore(), EffectLog())
        for bad in ("", "   "):
            with self.assertRaises(ValidationError):
                rt.submit(GOAL, session_id="s1", allow_writes=True, idempotency_key=bad)

    def test_key_is_recorded_on_the_run(self) -> None:
        store = MemoryRunStore()
        rt = make_runtime(store, EffectLog())
        record = rt.submit(GOAL, session_id="s1", allow_writes=True, idempotency_key="order-9")
        self.assertEqual(record.metadata.get("idempotency_key"), "order-9")
        self.assertTrue(record.metadata.get("idempotency_request_hash"))


@unittest.skipUnless(pg_available(), "postgres extras not installed (pip install -e '.[dev]') or SPHINX_TEST_PG_DSN")
class PostgresIdempotencyTests(unittest.TestCase):
    # One server (hence one database) per test: drain() claims *any* queued
    # run in the store, so a leftover queued run from another test would be
    # executed by this test's runtime and pollute the effect counts.
    def setUp(self) -> None:
        from sphinx_agent_runtime.state.postgres_store import PostgresRunStore

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.server = pg_server(self._tmp.name)
        self.dsn = self.server.get_uri()
        self.store = PostgresRunStore(self.dsn)
        self.addCleanup(self.store.close)

    def test_store_contract_and_runtime_replay(self) -> None:
        from sphinx_agent_runtime.errors import IdempotencyConflictError

        log = EffectLog()
        rt = make_runtime(self.store, log)
        first = rt.run(GOAL, session_id="s1", allow_writes=True, idempotency_key="pg-1")
        second = rt.run(GOAL, session_id="s1", allow_writes=True, idempotency_key="pg-1")
        self.assertEqual(first.run_id, second.run_id)
        self.assertEqual(log.count("hello"), 1)
        self.assertEqual(len(self.store.list(session_id="s1")), 1)
        with self.assertRaises(IdempotencyConflictError):
            rt.submit("another goal", session_id="s1", allow_writes=True, idempotency_key="pg-1")

    def test_concurrent_store_claims_create_one_run(self) -> None:
        from sphinx_agent_runtime.state.postgres_store import PostgresRunStore

        def fresh_record() -> RunRecord:
            return RunRecord(
                run_id=new_id("run"),
                session_id="race-session",
                goal=GOAL,
                status=RunStatus.QUEUED,
                metadata={"allow_writes": True},
            )

        barrier = threading.Barrier(8)
        outcomes: list[bool] = []
        lock = threading.Lock()

        def claimer() -> None:
            own = PostgresRunStore(self.dsn)
            try:
                barrier.wait(timeout=10)
                _rec, created = own.create_idempotent(fresh_record(), key="race-key", request_hash="h" * 8)
                with lock:
                    outcomes.append(created)
            finally:
                own.close()

        threads = [threading.Thread(target=claimer) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(sorted(outcomes), [False] * 7 + [True])
        self.assertEqual(len(self.store.list(session_id="race-session")), 1)


if __name__ == "__main__":
    unittest.main()
