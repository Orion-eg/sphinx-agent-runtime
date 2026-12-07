"""Regression tests for Phase 2 Group B: lease renewal and ownership fencing.

Acceptance case 4: on rc2, ``Worker.heartbeat()`` was never called, so a live
run whose tool outlasted ``lease_s`` was reclaimed by a second worker and its
side effect executed twice while the run reported success. These tests pin
the fixed behaviour: the lease is renewed during execution, and a stale
owner's writes are fenced off by the store.

Every test fails on the pristine rc2 tree (no lock token, no renew_lease,
no fencing, no renewal). Timing tests use real sleeps with generous margins:
lease 0.3s, rival action at ~0.5s, tools of 1.0-1.2s.
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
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
from sphinx_agent_runtime.execution.executor import Executor
from sphinx_agent_runtime.planning.planner import Planner
from sphinx_agent_runtime.tools.registry import ToolRegistry
from sphinx_agent_runtime.types import RunRecord
from sphinx_agent_runtime.worker import Worker, context_for

from .helpers import fast_retry, pg_available, pg_server, plan_json, step

FAST = fast_retry(max_attempts=1)

try:
    import pgserver
except ImportError:  # pragma: no cover
    pgserver = None

try:
    import psycopg  # noqa: F401
except ImportError:  # pragma: no cover
    psycopg = None


class SimulatedCrash(BaseException):
    """A hard process death mid-step: not an Exception, so nothing catches it."""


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


def write_spec(name: str, log: EffectLog, *, delay: float = 0.0, crash_first: bool = False) -> ToolSpec:
    state = {"crashed": False}

    def handler(_args: dict) -> dict:
        if crash_first and not state["crashed"]:
            state["crashed"] = True
            raise SimulatedCrash("worker died mid-step")
        if delay:
            time.sleep(delay)
        log.add(name)
        return {"written": name}

    def verify(_args: dict, _out: dict) -> VerificationResult:
        return VerificationResult(True, name, "effect log checked", {})

    return ToolSpec(
        name=name,
        description=f"counting write {name}",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        handler=handler,
        side_effects=True,
        idempotent=False,
        verifier=verify,
    )


def make_worker(store, worker_id: str, specs: list[ToolSpec], plan: str, *, lease_s: float, provider=None) -> Worker:
    registry = ToolRegistry(list(specs))
    prov = provider or ScriptedProvider(script=[plan], default=plan)
    planner = Planner(router=ModelRouter(providers=[prov], policy=FAST), registry=registry)
    executor = Executor(registry=registry, planner=planner, retry=FAST, store=store)
    return Worker(store=store, executor=executor, worker_id=worker_id, lease_s=lease_s, retry=FAST)


def submit(store, plan: str, specs: list[ToolSpec], goal: str = "do the write") -> RunRecord:
    rt = AgentRuntime(
        router=ModelRouter(providers=[ScriptedProvider(script=[plan], default=plan)], policy=FAST),
        tools=list(specs),
        store=store,
        retry=FAST,
    )
    return rt.submit(goal, session_id="s1", allow_writes=True)


class LeaseRenewalTests(unittest.TestCase):
    def _sqlite_pair(self) -> tuple[SqliteRunStore, SqliteRunStore, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "runs.db"
        a = SqliteRunStore(path)
        b = SqliteRunStore(path)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return a, b, path

    def test_long_tool_is_not_reclaimed_sqlite(self) -> None:
        store_a, store_b, _ = self._sqlite_pair()
        log = EffectLog()
        spec = write_spec("slow.write", log, delay=1.2)
        plan = plan_json([step("slow.write")])
        record = submit(store_a, plan, [spec])
        worker_a = make_worker(store_a, "worker-A", [spec], plan, lease_s=0.3)
        worker_b = make_worker(store_b, "worker-B", [spec], plan, lease_s=0.3)

        thread = threading.Thread(target=worker_a.run_once)
        thread.start()
        time.sleep(0.5)  # lease (0.3s) would be dead without renewal; A is mid-tool
        self.assertIsNone(store_b.claim("worker-B", lease_s=0.3))
        self.assertFalse(worker_b.run_once())
        thread.join(timeout=10)

        self.assertEqual(log.count("slow.write"), 1)
        final = store_a.get(record.run_id)
        self.assertEqual(final.status, RunStatus.SUCCEEDED)
        self.assertEqual(final.attempt_count, 1)

    def test_long_tool_is_not_reclaimed_memory(self) -> None:
        store = MemoryRunStore()
        log = EffectLog()
        spec = write_spec("slow.write", log, delay=1.0)
        plan = plan_json([step("slow.write")])
        record = submit(store, plan, [spec])
        worker_a = make_worker(store, "worker-A", [spec], plan, lease_s=0.3)
        worker_b = make_worker(store, "worker-B", [spec], plan, lease_s=0.3)

        thread = threading.Thread(target=worker_a.run_once)
        thread.start()
        time.sleep(0.5)
        self.assertFalse(worker_b.run_once())
        thread.join(timeout=10)

        self.assertEqual(log.count("slow.write"), 1)
        self.assertEqual(store.get(record.run_id).status, RunStatus.SUCCEEDED)

    def test_lease_renewed_during_provider_call(self) -> None:
        store_a, store_b, _ = self._sqlite_pair()
        log = EffectLog()
        spec = write_spec("fast.write", log)
        plan = plan_json([step("fast.write")])

        def slow_responder(_request) -> str:
            time.sleep(1.0)  # planning itself outlives the 0.3s lease
            return plan

        provider = ScriptedProvider(responder=slow_responder)
        record = submit(store_a, plan, [spec])
        worker_a = make_worker(store_a, "worker-A", [spec], plan, lease_s=0.3, provider=provider)
        worker_b = make_worker(store_b, "worker-B", [spec], plan, lease_s=0.3)

        thread = threading.Thread(target=worker_a.run_once)
        thread.start()
        time.sleep(0.5)
        self.assertFalse(worker_b.run_once())
        thread.join(timeout=10)

        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(log.count("fast.write"), 1)
        self.assertEqual(store_a.get(record.run_id).status, RunStatus.SUCCEEDED)

    def test_renew_lease_extends_and_requires_ownership(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sqlite = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(sqlite.close)
        for store in (MemoryRunStore(), sqlite):
            with self.subTest(store=type(store).__name__):
                spec = write_spec("w", EffectLog())
                plan = plan_json([step("w")])
                record = submit(store, plan, [spec])
                t0 = datetime.now(timezone.utc)
                claimed = store.claim("w1", lease_s=0.3)
                self.assertIsNotNone(claimed)
                self.assertTrue(claimed.lock_token)

                renewed_at = t0 + timedelta(seconds=0.25)
                self.assertTrue(
                    store.renew_lease(
                        record.run_id, worker_id="w1", lock_token=claimed.lock_token, lease_s=0.3, now=renewed_at
                    )
                )
                # Past the original lease, inside the renewed one: no reclaim.
                rival = store.claim("w2", lease_s=0.3, now=t0 + timedelta(seconds=0.4))
                self.assertIsNone(rival)
                # Renewal is owner-only.
                wrong_value = "not-the-claim-token"
                self.assertFalse(
                    store.renew_lease(
                        record.run_id, worker_id="w1", lock_token=wrong_value, lease_s=0.3, now=renewed_at
                    )
                )
                self.assertFalse(
                    store.renew_lease(
                        record.run_id, worker_id="w2", lock_token=claimed.lock_token, lease_s=0.3, now=renewed_at
                    )
                )

    def test_worker_heartbeat_renews_and_reports_loss(self) -> None:
        store = MemoryRunStore()
        spec = write_spec("w", EffectLog())
        plan = plan_json([step("w")])
        submit(store, plan, [spec])
        worker_a = make_worker(store, "worker-A", [spec], plan, lease_s=30)
        claimed = store.claim("worker-A", lease_s=30)
        before = claimed.locked_at
        time.sleep(0.02)
        self.assertTrue(worker_a.heartbeat(claimed))
        self.assertGreater(claimed.locked_at, before)

        later = datetime.now(timezone.utc) + timedelta(hours=2)
        reclaimed = store.claim("worker-B", lease_s=30, now=later)
        self.assertIsNotNone(reclaimed)
        self.assertFalse(worker_a.heartbeat(claimed))

    def test_concurrent_claims_have_exactly_one_winner(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "runs.db"
        seed = SqliteRunStore(path)
        self.addCleanup(seed.close)
        spec = write_spec("w", EffectLog())
        plan = plan_json([step("w")])
        memory = MemoryRunStore()
        cases = [
            (memory, lambda: memory),
            (seed, lambda: SqliteRunStore(path)),
        ]
        for store, make in cases:
            with self.subTest(store=type(store).__name__):
                record = submit(store, plan, [spec])
                barrier = threading.Barrier(8)
                results: list[object] = []
                results_lock = threading.Lock()

                def racer(index: int, _make=make, _barrier=barrier, _results=results, _lock=results_lock) -> None:
                    own = _make()
                    _barrier.wait(timeout=10)
                    got = own.claim(f"racer-{index}", lease_s=30)
                    with _lock:
                        _results.append(got)

                threads = [threading.Thread(target=racer, args=(i,)) for i in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=15)
                winners = [r for r in results if r is not None]
                self.assertEqual(len(winners), 1)
                self.assertEqual(winners[0].run_id, record.run_id)


class FencingTests(unittest.TestCase):
    def _stores(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sqlite = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(sqlite.close)
        return [MemoryRunStore(), sqlite]

    def test_stale_owner_update_is_rejected(self) -> None:
        from sphinx_agent_runtime.errors import LeaseLostError

        for store in self._stores():
            with self.subTest(store=type(store).__name__):
                spec = write_spec("w", EffectLog())
                plan = plan_json([step("w")])
                record = submit(store, plan, [spec])
                first = store.claim("worker-A", lease_s=30)
                self.assertTrue(first.lock_token)
                later = datetime.now(timezone.utc) + timedelta(hours=2)
                second = store.claim("worker-B", lease_s=30, now=later)
                self.assertIsNotNone(second)
                self.assertNotEqual(first.lock_token, second.lock_token)

                first.summary = "stale write"
                with self.assertRaises(LeaseLostError):
                    store.update(first)

                second.summary = "owner write"
                store.update(second)
                self.assertEqual(store.get(record.run_id).summary, "owner write")

    def test_stale_worker_cannot_overwrite_a_finished_run(self) -> None:
        from sphinx_agent_runtime.errors import LeaseLostError

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "runs.db"
        store_a = SqliteRunStore(path)
        store_b = SqliteRunStore(path)
        self.addCleanup(store_a.close)
        self.addCleanup(store_b.close)
        log = EffectLog()
        spec = write_spec("fast.write", log)
        plan = plan_json([step("fast.write")])
        record = submit(store_a, plan, [spec])

        stale = store_a.claim("worker-A", lease_s=30)
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        current = store_b.claim("worker-B", lease_s=30, now=later)
        worker_b = make_worker(store_b, "worker-B", [spec], plan, lease_s=30)
        finished = worker_b.executor.execute(current, context_for(current))
        self.assertEqual(finished.status, RunStatus.SUCCEEDED)

        stale.status = RunStatus.FAILED
        stale.summary = "stale failure"
        with self.assertRaises(LeaseLostError):
            store_a.update(stale)
        stored = store_a.get(record.run_id)
        self.assertEqual(stored.status, RunStatus.SUCCEEDED)
        self.assertEqual(log.count("fast.write"), 1)


class CrashRecoveryTests(unittest.TestCase):
    def test_crash_mid_execution_resumes_without_repeating_completed_steps(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "runs.db"
        store_a = SqliteRunStore(path)
        store_b = SqliteRunStore(path)
        self.addCleanup(store_a.close)
        self.addCleanup(store_b.close)
        log = EffectLog()
        first = write_spec("step.one", log)
        second = write_spec("step.two", log, crash_first=True)
        specs = [first, second]
        plan = plan_json([step("step.one"), step("step.two")])
        record = submit(store_a, plan, specs)

        worker_a = make_worker(store_a, "worker-A", specs, plan, lease_s=0.3)
        claimed = store_a.claim("worker-A", lease_s=0.3)
        with self.assertRaises(SimulatedCrash):
            worker_a.executor.execute(claimed, context_for(claimed))

        midway = store_a.get(record.run_id)
        self.assertEqual(midway.cursor, 1)
        self.assertEqual(midway.status, RunStatus.RUNNING)
        self.assertEqual(log.count("step.one"), 1)
        self.assertEqual(log.count("step.two"), 0)

        time.sleep(0.45)  # the dead worker's lease expires; no heartbeat saves it
        worker_b = make_worker(store_b, "worker-B", specs, plan, lease_s=0.3)
        self.assertTrue(worker_b.run_once())

        final = store_a.get(record.run_id)
        self.assertEqual(final.status, RunStatus.SUCCEEDED)
        self.assertEqual(final.attempt_count, 2)
        self.assertEqual(log.count("step.one"), 1)
        self.assertEqual(log.count("step.two"), 1)


@unittest.skipUnless(pg_available(), "postgres extras not installed (pip install -e '.[dev]') or SPHINX_TEST_PG_DSN")
class PostgresLeaseTests(unittest.TestCase):
    server = None
    dsn = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.server = pg_server(cls._tmp.name)
        cls.dsn = cls.server.get_uri()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def setUp(self) -> None:
        from sphinx_agent_runtime.state.postgres_store import PostgresRunStore

        self.store = PostgresRunStore(self.dsn)
        self.addCleanup(self.store.close)

    def _record(self, run_id: str) -> RunRecord:
        return RunRecord(
            run_id=run_id,
            session_id="s1",
            goal="do the write",
            status=RunStatus.QUEUED,
            metadata={"allow_writes": True},
        )

    def test_claim_renew_and_fencing(self) -> None:
        from sphinx_agent_runtime.errors import LeaseLostError
        from sphinx_agent_runtime.state.postgres_store import PostgresRunStore

        self.store.create(self._record("run-pg-fence"))
        t0 = datetime.now(timezone.utc)
        claimed = self.store.claim("w1", lease_s=0.3)
        self.assertIsNotNone(claimed)
        self.assertTrue(claimed.lock_token)
        self.assertTrue(
            self.store.renew_lease(
                "run-pg-fence",
                worker_id="w1",
                lock_token=claimed.lock_token,
                lease_s=0.3,
                now=t0 + timedelta(seconds=0.25),
            )
        )
        other = PostgresRunStore(self.dsn)
        self.addCleanup(other.close)
        self.assertIsNone(other.claim("w2", lease_s=0.3, now=t0 + timedelta(seconds=0.4)))
        second = other.claim("w2", lease_s=0.3, now=t0 + timedelta(hours=2))
        self.assertIsNotNone(second)
        claimed.summary = "stale write"
        with self.assertRaises(LeaseLostError):
            self.store.update(claimed)

    def test_long_tool_is_not_reclaimed_postgres(self) -> None:
        from sphinx_agent_runtime.state.postgres_store import PostgresRunStore

        store_b = PostgresRunStore(self.dsn)
        self.addCleanup(store_b.close)
        log = EffectLog()
        spec = write_spec("slow.write", log, delay=1.0)
        plan = plan_json([step("slow.write")])
        record = submit(self.store, plan, [spec])
        worker_a = make_worker(self.store, "worker-A", [spec], plan, lease_s=0.3)
        worker_b = make_worker(store_b, "worker-B", [spec], plan, lease_s=0.3)

        thread = threading.Thread(target=worker_a.run_once)
        thread.start()
        time.sleep(0.5)
        self.assertFalse(worker_b.run_once())
        thread.join(timeout=10)

        self.assertEqual(log.count("slow.write"), 1)
        self.assertEqual(self.store.get(record.run_id).status, RunStatus.SUCCEEDED)


if __name__ == "__main__":
    unittest.main()
