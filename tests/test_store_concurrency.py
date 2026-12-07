"""Phase 4 regression tests: the RunStore concurrency contract.

Acceptance case 7 (and Muse review finding 4) against rc2:

- One shared ``SqliteRunStore`` instance across 10 threads interleaved its
  single connection's transactions - "cannot start a transaction within a
  transaction" - and lost submissions inside ``create`` (measured on rc2
  with these shapes: 9/10 threads raised, 13 of 50 runs reached the store).
  A shared ``PostgresRunStore`` instance failed identically
  (``OutOfOrderTransactionNesting``, 10/10 raised, 0 completed).
- ``MemoryRunStore.claim`` returned ``None`` at the first lease-exhausted
  candidate instead of scanning on, so one dead run starved the queue
  behind it; the durable stores' ``LIMIT 5`` scan had the same defect in
  bounded form (7 exhausted heads: claim returned ``None``, 5/7 marked).
- The memory store handed out its live record objects, so a caller (or a
  stale owner) could rewrite stored state by mutating an object it held -
  no ``update``, no fencing check. The durable stores snapshot via
  serialisation; the contract now says every store snapshots.
- The durable stores' ``update`` silently upserted a run that was never
  created; the memory store raised ``KeyError``. The contract now says
  ``update`` never creates, in every store.

The contract these tests pin (docs/storage.md, state/base.py): a shared
instance is thread-safe by construction; separate instances coordinate
through the database; records are snapshots; claim scans the whole queue.

Core thread-safety tests use only the rc2-era public API, so on the
pristine tree they fail with the defect itself, not with missing-API
errors. Fencing assertions use ``getattr`` so a missing token fails the
test with a message instead of erroring at import time.
"""

from __future__ import annotations

import tempfile
import threading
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

try:
    from sphinx_agent_runtime.errors import LeaseLostError
except ImportError:  # pristine rc2: no fencing error exists

    class LeaseLostError(Exception):  # never raised by rc2 stores
        pass


from sphinx_agent_runtime.execution.executor import Executor
from sphinx_agent_runtime.planning.planner import Planner
from sphinx_agent_runtime.tools.registry import ToolRegistry
from sphinx_agent_runtime.types import Event, RunRecord, StepRecord, StepStatus
from sphinx_agent_runtime.worker import Worker

from .helpers import fast_retry, pg_available, pg_server, plan_json, step

FAST = fast_retry(max_attempts=1)
NOW = datetime.now(timezone.utc)

try:
    import pgserver
except ImportError:  # pragma: no cover
    pgserver = None

try:
    import psycopg  # noqa: F401
except ImportError:  # pragma: no cover
    psycopg = None

PG_MISSING = not pg_available()
if not PG_MISSING:
    from sphinx_agent_runtime import PostgresRunStore


def new_run(run_id: str, session_id: str = "s1") -> RunRecord:
    return RunRecord(run_id=run_id, session_id=session_id, goal="g", status=RunStatus.QUEUED)


def exhausted_head(run_id: str, created_seconds_ago: float) -> RunRecord:
    """A RUNNING run whose owner died with all attempts spent."""
    rec = new_run(run_id)
    rec.status = RunStatus.RUNNING
    rec.attempt_count = rec.max_attempts
    rec.locked_at = NOW - timedelta(seconds=3600)
    rec.locked_by = "dead-worker"
    rec.created_at = NOW - timedelta(seconds=created_seconds_ago)
    rec.available_at = NOW - timedelta(seconds=created_seconds_ago)
    return rec


def run_threads(targets) -> list[BaseException]:
    """Run callables on threads; return every exception they raised."""
    errors: list[BaseException] = []
    lock = threading.Lock()

    def guard(fn):
        def wrapped():
            try:
                fn()
            except BaseException as exc:  # noqa: BLE001 - collected for assertion
                with lock:
                    errors.append(exc)

        return wrapped

    threads = [threading.Thread(target=guard(fn)) for fn in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return errors


def lifecycle_worker(store, index: int, per_thread: int, done: list[str], done_lock: threading.Lock):
    """create -> claim -> update -> append_event, the case-7 shape."""

    def work() -> None:
        for j in range(per_thread):
            store.create(new_run(f"t{index}-r{j}"))
        while True:
            rec = store.claim(f"w{index}", lease_s=30)
            if rec is None:
                return
            rec.status = RunStatus.SUCCEEDED
            rec.finished_at = datetime.now(timezone.utc)
            store.update(rec)
            store.append_event(Event(run_id=rec.run_id, type="done"))
            with done_lock:
                done.append(rec.run_id)

    return work


class SharedSqliteInstanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SqliteRunStore(Path(self._tmp.name) / "runs.db")
        self.addCleanup(self.store.close)

    def test_ten_threads_one_instance_no_errors_no_losses(self) -> None:
        done: list[str] = []
        lock = threading.Lock()
        errors = run_threads([lifecycle_worker(self.store, i, 5, done, lock) for i in range(10)])
        self.assertEqual(errors, [])
        stored = self.store.list(limit=100)
        self.assertEqual(len(stored), 50)  # no submission lost inside create
        self.assertEqual(len(done), 50)
        self.assertEqual(len(set(done)), 50)  # no run claimed twice
        self.assertTrue(all(r.status is RunStatus.SUCCEEDED for r in stored))

    def test_fifty_concurrent_creates(self) -> None:
        errors = run_threads([(lambda i=i: self.store.create(new_run(f"c-{i}"))) for i in range(50)])
        self.assertEqual(errors, [])
        self.assertEqual(len(self.store.list(limit=100)), 50)


@unittest.skipIf(PG_MISSING, "postgres extras not installed (pip install -e '.[dev]')")
class SharedPostgresInstanceTests(unittest.TestCase):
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
        self.addCleanup(self.store.close)
        with self.store._conn.transaction():
            self.store._conn.execute("TRUNCATE runs, run_events")
            # The rc2 schema has no idempotency_keys table; truncate it
            # only where it exists so tests stay isolated on both trees.
            has_keys = self.store._conn.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_name = 'idempotency_keys'"
            ).fetchone()
            if has_keys:
                self.store._conn.execute("TRUNCATE idempotency_keys")

    def test_ten_threads_one_instance_no_errors_no_losses(self) -> None:
        done: list[str] = []
        lock = threading.Lock()
        errors = run_threads([lifecycle_worker(self.store, i, 5, done, lock) for i in range(10)])
        self.assertEqual(errors, [])
        stored = self.store.list(limit=100)
        self.assertEqual(len(stored), 50)
        self.assertEqual(len(done), 50)
        self.assertEqual(len(set(done)), 50)
        self.assertTrue(all(r.status is RunStatus.SUCCEEDED for r in stored))

    def test_fifty_concurrent_creates(self) -> None:
        errors = run_threads([(lambda i=i: self.store.create(new_run(f"c-{i}"))) for i in range(50)])
        self.assertEqual(errors, [])
        self.assertEqual(len(self.store.list(limit=100)), 50)


class SharedMemoryInstanceTests(unittest.TestCase):
    def test_ten_threads_one_instance(self) -> None:
        store = MemoryRunStore()
        done: list[str] = []
        lock = threading.Lock()
        errors = run_threads([lifecycle_worker(store, i, 5, done, lock) for i in range(10)])
        self.assertEqual(errors, [])
        self.assertEqual(len(store.list(limit=100)), 50)
        self.assertEqual(len(set(done)), 50)


class IdempotentConcurrencyTests(unittest.TestCase):
    """50 concurrent submissions, 10 keys x 5 duplicates: exactly 10 runs."""

    def _hammer(self, store) -> None:
        create_idempotent = getattr(store, "create_idempotent", None)
        self.assertIsNotNone(create_idempotent, "store must implement create_idempotent")
        results: list[tuple[str, bool]] = []
        lock = threading.Lock()

        def submit(slot: int) -> None:
            key = f"key-{slot % 10}"
            record, created = create_idempotent(
                new_run(f"candidate-{slot}"), key=key, request_hash="hash-1"
            )
            with lock:
                results.append((record.run_id, created))

        errors = run_threads([(lambda s=s: submit(s)) for s in range(50)])
        self.assertEqual(errors, [])
        winners = {run_id for run_id, created in results if created}
        self.assertEqual(len(winners), 10)  # exactly one creator per key
        self.assertEqual(len({run_id for run_id, _ in results}), 10)  # all resolve to winners
        self.assertEqual(len(store.list(limit=100)), 10)

    def test_memory(self) -> None:
        self._hammer(MemoryRunStore())

    def test_sqlite_shared_instance(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(store.close)
        self._hammer(store)

    @unittest.skipIf(PG_MISSING, "postgres extras not installed")
    def test_postgres_shared_instance(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = pg_server(tmp.name)
        self.addCleanup(server.cleanup)
        store = PostgresRunStore(server.get_uri())
        self.addCleanup(store.close)
        self._hammer(store)


class ClaimRaceTests(unittest.TestCase):
    """16 threads race for a single queued run: exactly one winner."""

    def _race(self, store) -> None:
        store.create(new_run("only-run"))
        barrier = threading.Barrier(16)
        claimed: list[str] = []
        lock = threading.Lock()

        def racer(i: int) -> None:
            barrier.wait(timeout=10)
            rec = store.claim(f"racer-{i}", lease_s=30)
            if rec is not None:
                with lock:
                    claimed.append(rec.run_id)

        errors = run_threads([(lambda i=i: racer(i)) for i in range(16)])
        self.assertEqual(errors, [])
        self.assertEqual(claimed, ["only-run"])

    def test_memory(self) -> None:
        self._race(MemoryRunStore())

    def test_sqlite_shared_instance(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(store.close)
        self._race(store)

    @unittest.skipIf(PG_MISSING, "postgres extras not installed")
    def test_postgres_shared_instance(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = pg_server(tmp.name)
        self.addCleanup(server.cleanup)
        store = PostgresRunStore(server.get_uri())
        self.addCleanup(store.close)
        self._race(store)


class FencingConcurrencyTests(unittest.TestCase):
    """A stale owner and the current owner update concurrently: the stale
    owner's every write is refused, the current owner's all land."""

    def _duel(self, store) -> None:
        store.create(new_run("duel"))
        t0 = datetime.now(timezone.utc)
        first = store.claim("owner-a", lease_s=1, now=t0)
        self.assertIsNotNone(first)
        self.assertIsNotNone(
            getattr(first, "lock_token", None), "claim must stamp a fencing token (Phase 2)"
        )
        # Staleness is judged against the claimer's lease_s, so the
        # reclaiming claim uses the same 1s lease owner-a was granted.
        second = store.claim("owner-b", lease_s=1, now=t0 + timedelta(seconds=5))
        self.assertIsNotNone(second)

        stale_errors: list[BaseException] = []
        owner_errors: list[BaseException] = []

        def stale_loop() -> None:
            for _ in range(20):
                try:
                    store.update(first)
                except BaseException as exc:  # noqa: BLE001
                    stale_errors.append(exc)

        def owner_loop() -> None:
            for n in range(20):
                second.metadata["counter"] = n
                try:
                    store.update(second)
                except BaseException as exc:  # noqa: BLE001
                    owner_errors.append(exc)

        threads = [threading.Thread(target=stale_loop), threading.Thread(target=owner_loop)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(owner_errors, [])
        self.assertEqual(len(stale_errors), 20)
        self.assertTrue(all(isinstance(e, LeaseLostError) for e in stale_errors))
        final = store.get("duel")
        self.assertEqual(final.locked_by, "owner-b")
        self.assertEqual(final.metadata["counter"], 19)

    def test_memory(self) -> None:
        self._duel(MemoryRunStore())

    def test_sqlite(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(store.close)
        self._duel(store)

    @unittest.skipIf(PG_MISSING, "postgres extras not installed")
    def test_postgres(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = pg_server(tmp.name)
        self.addCleanup(server.cleanup)
        store = PostgresRunStore(server.get_uri())
        self.addCleanup(store.close)
        self._duel(store)


class HeadOfLineTests(unittest.TestCase):
    """Lease-exhausted runs at the head of the queue must not starve the
    claimable runs behind them - in a single claim call."""

    def _seven_heads(self, store) -> None:
        for k in range(7):
            store.create(exhausted_head(f"head-{k}", 100 - k))
        good = new_run("behind-good")
        good.created_at = NOW - timedelta(seconds=10)
        good.available_at = NOW - timedelta(seconds=10)
        store.create(good)
        claimed = store.claim("w1", lease_s=60, now=NOW)
        self.assertIsNotNone(claimed, "one claim call must reach the claimable run")
        self.assertEqual(claimed.run_id, "behind-good")
        for k in range(7):
            self.assertEqual(store.get(f"head-{k}").status, RunStatus.FAILED)
            self.assertEqual(store.get(f"head-{k}").error_code, "lease_exhausted")

    def test_memory_single_head_does_not_starve(self) -> None:
        store = MemoryRunStore()
        store.create(exhausted_head("head-0", 100))
        good = new_run("behind-good")
        good.created_at = NOW - timedelta(seconds=50)
        good.available_at = NOW - timedelta(seconds=50)
        store.create(good)
        claimed = store.claim("w1", lease_s=60, now=NOW)
        self.assertIsNotNone(claimed, "an exhausted head must not starve the queue behind it")
        self.assertEqual(claimed.run_id, "behind-good")
        self.assertEqual(store.get("head-0").status, RunStatus.FAILED)

    def test_memory_drain_pass_reaches_queued_run(self) -> None:
        # End to end: a dead run ahead of a real submission must not make
        # Worker.run_once report "nothing to do".
        store = MemoryRunStore()
        store.create(exhausted_head("head-0", 100))
        log: list[str] = []

        def handler(_args: dict) -> dict:
            log.append("ran")
            return {"ok": True}

        spec = ToolSpec(
            name="count.write",
            description="counting write",
            input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            handler=handler,
            side_effects=True,
            idempotent=False,
            verifier=lambda _a, _o: VerificationResult(True, "count.write", "ok", {}),
        )
        plan = plan_json([step("count.write")])
        runtime = AgentRuntime(
            router=ModelRouter(providers=[ScriptedProvider(script=[plan], default=plan)], policy=FAST),
            tools=[spec],
            store=store,
            retry=FAST,
        )
        record = runtime.submit("do the write", session_id="s1", allow_writes=True)
        registry = ToolRegistry([spec])
        planner = Planner(router=ModelRouter(providers=[ScriptedProvider(script=[plan], default=plan)], policy=FAST), registry=registry)
        worker = Worker(
            store=store,
            executor=Executor(registry=registry, planner=planner, retry=FAST, store=store),
            worker_id="w1",
            lease_s=60,
            retry=FAST,
        )
        self.assertTrue(worker.run_once(), "the queued run behind the dead head must be worked")
        self.assertEqual(log, ["ran"])
        self.assertEqual(store.get(record.run_id).status, RunStatus.SUCCEEDED)
        self.assertEqual(store.get("head-0").status, RunStatus.FAILED)

    def test_sqlite_seven_heads_do_not_starve(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(store.close)
        self._seven_heads(store)

    @unittest.skipIf(PG_MISSING, "postgres extras not installed")
    def test_postgres_seven_heads_do_not_starve(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = pg_server(tmp.name)
        self.addCleanup(server.cleanup)
        store = PostgresRunStore(server.get_uri())
        self.addCleanup(store.close)
        self._seven_heads(store)


class SnapshotSemanticsTests(unittest.TestCase):
    """Records are snapshots: mutating an object you hold never rewrites
    the store. (On rc2 the memory store handed out its live objects.)"""

    def test_memory_create_stores_a_snapshot(self) -> None:
        store = MemoryRunStore()
        rec = new_run("snap-1")
        store.create(rec)
        rec.status = RunStatus.FAILED  # caller mutates its own object, no update()
        self.assertEqual(store.get("snap-1").status, RunStatus.QUEUED)

    def test_memory_get_returns_a_snapshot(self) -> None:
        store = MemoryRunStore()
        store.create(new_run("snap-2"))
        got = store.get("snap-2")
        got.status = RunStatus.FAILED
        self.assertEqual(store.get("snap-2").status, RunStatus.QUEUED)

    def test_memory_update_stores_a_snapshot(self) -> None:
        store = MemoryRunStore()
        store.create(new_run("snap-3"))
        got = store.get("snap-3")
        got.summary = "persisted"
        store.update(got)
        got.summary = "mutated after update"
        self.assertEqual(store.get("snap-3").summary, "persisted")

    def test_memory_stale_owner_cannot_mutate_the_new_owners_record(self) -> None:
        store = MemoryRunStore()
        store.create(new_run("snap-4"))
        t0 = datetime.now(timezone.utc)
        claimed_a = store.claim("owner-a", lease_s=1, now=t0)
        self.assertIsNotNone(claimed_a)
        claimed_b = store.claim("owner-b", lease_s=1, now=t0 + timedelta(seconds=5))
        self.assertIsNotNone(claimed_b)
        # The stale owner scribbles on the object it holds - no update().
        claimed_a.status = RunStatus.FAILED
        claimed_a.locked_by = "owner-a"
        stored = store.get("snap-4")
        self.assertEqual(stored.status, RunStatus.RUNNING)
        self.assertEqual(stored.locked_by, "owner-b")

    def test_sqlite_get_returns_a_snapshot(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(store.close)
        store.create(new_run("snap-5"))
        got = store.get("snap-5")
        got.status = RunStatus.FAILED
        self.assertEqual(store.get("snap-5").status, RunStatus.QUEUED)


class UpdateContractTests(unittest.TestCase):
    """update() never creates: a missing run raises KeyError in every store."""

    def test_memory(self) -> None:
        with self.assertRaises(KeyError):
            MemoryRunStore().update(new_run("ghost"))

    def test_sqlite(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(store.close)
        with self.assertRaises(KeyError):
            store.update(new_run("ghost"))
        self.assertIsNone(store.get("ghost"))

    @unittest.skipIf(PG_MISSING, "postgres extras not installed")
    def test_postgres(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = pg_server(tmp.name)
        self.addCleanup(server.cleanup)
        store = PostgresRunStore(server.get_uri())
        self.addCleanup(store.close)
        with self.assertRaises(KeyError):
            store.update(new_run("ghost"))
        self.assertIsNone(store.get("ghost"))


class ExactlyOnceWorkersTests(unittest.TestCase):
    """4 workers sharing ONE store instance drain 12 runs: 12 effects,
    each run claimed and executed exactly once (the case-7 shape at the
    worker level, heartbeat threads included)."""

    def _drain_with_workers(self, store) -> None:
        effects: list[str] = []
        effects_lock = threading.Lock()

        def handler(_args: dict) -> dict:
            with effects_lock:
                effects.append("ran")
            return {"ok": True}

        spec = ToolSpec(
            name="mark.write",
            description="marking write",
            input_schema={
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "required": ["session_id"],
                "additionalProperties": False,
            },
            handler=handler,
            side_effects=True,
            idempotent=False,
            verifier=lambda _a, _o: VerificationResult(True, "mark.write", "ok", {}),
        )
        plan = plan_json([step("mark.write", {"session_id": "s1"})])
        submitter = AgentRuntime(
            router=ModelRouter(providers=[ScriptedProvider(script=[plan], default=plan)], policy=FAST),
            tools=[spec],
            store=store,
            retry=FAST,
        )
        records = [submitter.submit(f"goal {n}", session_id="s1", allow_writes=True) for n in range(12)]

        def drain_runtime(worker_id: str) -> None:
            registry = ToolRegistry([spec])
            planner = Planner(
                router=ModelRouter(providers=[ScriptedProvider(script=[plan], default=plan)], policy=FAST),
                registry=registry,
            )
            worker = Worker(
                store=store,
                executor=Executor(registry=registry, planner=planner, retry=FAST, store=store),
                worker_id=worker_id,
                lease_s=30,
                retry=FAST,
            )
            while worker.run_once():
                pass

        errors = run_threads([(lambda i=i: drain_runtime(f"w{i}")) for i in range(4)])
        self.assertEqual(errors, [])
        self.assertEqual(len(effects), 12)
        for record in records:
            final = store.get(record.run_id)
            self.assertEqual(final.status, RunStatus.SUCCEEDED)
            self.assertEqual(final.attempt_count, 1)

    def test_sqlite_shared_instance(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SqliteRunStore(Path(tmp.name) / "runs.db")
        self.addCleanup(store.close)
        self._drain_with_workers(store)

    def test_memory_shared_instance(self) -> None:
        self._drain_with_workers(MemoryRunStore())

    @unittest.skipIf(PG_MISSING, "postgres extras not installed")
    def test_postgres_shared_instance(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = pg_server(tmp.name)
        self.addCleanup(server.cleanup)
        store = PostgresRunStore(server.get_uri())
        self.addCleanup(store.close)
        self._drain_with_workers(store)


class RestartRecoveryTests(unittest.TestCase):
    """Process restart mid-run: a fresh instance on the same database sees
    the run exactly as the dead process left it - no phantom locks, lease
    expiry still governs reclaim, progress (steps/cursor) intact."""

    def _crash_and_resume(self, open_store) -> None:
        store_a = open_store()
        store_a.create(new_run("crash-1"))
        t0 = datetime.now(timezone.utc)
        claimed = store_a.claim("worker-a", lease_s=5, now=t0)
        self.assertIsNotNone(claimed)
        claimed.steps.append(
            StepRecord(index=0, description="first step", tool="x", status=StepStatus.SUCCEEDED)
        )
        claimed.cursor = 1
        store_a.update(claimed)
        store_a.close()  # the "process" dies here

        store_b = open_store()
        try:
            resumed = store_b.get("crash-1")
            self.assertEqual(resumed.status, RunStatus.RUNNING)
            self.assertEqual(resumed.attempt_count, 1)
            self.assertEqual(resumed.cursor, 1)
            self.assertEqual(len(resumed.steps), 1)
            # Lease still live: not claimable, and no lock error either.
            self.assertIsNone(store_b.claim("worker-b", lease_s=5, now=t0 + timedelta(seconds=2)))
            # Lease expired: reclaimed with its progress intact.
            reclaimed = store_b.claim("worker-b", lease_s=5, now=t0 + timedelta(seconds=10))
            self.assertIsNotNone(reclaimed)
            self.assertEqual(reclaimed.attempt_count, 2)
            self.assertEqual(reclaimed.cursor, 1)
            self.assertEqual(len(reclaimed.steps), 1)
            # The dead worker's copy is fenced off.
            with self.assertRaises(LeaseLostError):
                store_b.update(claimed)
        finally:
            store_b.close()

    def test_sqlite_file(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "runs.db"
        self._crash_and_resume(lambda: SqliteRunStore(path))

    @unittest.skipIf(PG_MISSING, "postgres extras not installed")
    def test_postgres(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = pg_server(tmp.name)
        self.addCleanup(server.cleanup)
        dsn = server.get_uri()
        self._crash_and_resume(lambda: PostgresRunStore(dsn))


if __name__ == "__main__":
    unittest.main()


class PostgresColdStartTests(unittest.TestCase):
    """N1: four stores created at the same instant on an EMPTY database.

    ``CREATE TABLE IF NOT EXISTS`` is not race-free in PostgreSQL: two sessions
    creating the same table at the same instant collide in the catalog and one
    of them raises ``UniqueViolation`` on ``pg_type_typname_nsp_index``. One
    store per worker is the shape docs/storage.md recommends for production, so
    it is the shape that has to work against a cold database. Before the fix,
    three of four creators raised here.
    """

    @unittest.skipIf(PG_MISSING, "postgres extras not installed")
    def test_four_stores_start_at_once_and_drain_twelve_runs(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = pg_server(tmp.name)
        self.addCleanup(server.cleanup)
        dsn = server.get_uri()

        # Nothing is created before the barrier: the four creators race on an
        # empty database, which is the condition that failed.
        barrier = threading.Barrier(4)
        stores: list = []
        open_errors: list[BaseException] = []
        lock = threading.Lock()

        def open_store() -> None:
            try:
                barrier.wait(timeout=20)
                store = PostgresRunStore(dsn)
            except BaseException as exc:  # noqa: BLE001 - recorded and asserted below
                with lock:
                    open_errors.append(exc)
                return
            with lock:
                stores.append(store)

        run_threads([open_store for _ in range(4)])
        self.assertEqual(open_errors, [])
        self.assertEqual(len(stores), 4)
        for store in stores:
            self.addCleanup(store.close)

        # The documented claim (docs/storage.md): 12 runs, 4 concurrent workers,
        # 12 distinct claims, 12 effects, no duplicates.
        effects: list[str] = []
        effects_lock = threading.Lock()

        def handler(_args: dict) -> dict:
            with effects_lock:
                effects.append("ran")
            return {"ok": True}

        spec = ToolSpec(
            name="mark.write",
            description="marking write",
            input_schema={
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "required": ["session_id"],
                "additionalProperties": False,
            },
            handler=handler,
            side_effects=True,
            idempotent=False,
            verifier=lambda _a, _o: VerificationResult(True, "mark.write", "ok", {}),
        )
        plan = plan_json([step("mark.write", {"session_id": "s1"})])
        submitter = AgentRuntime(
            router=ModelRouter(providers=[ScriptedProvider(script=[plan], default=plan)], policy=FAST),
            tools=[spec],
            store=stores[0],
            retry=FAST,
        )
        records = [submitter.submit(f"goal {n}", session_id="s1", allow_writes=True) for n in range(12)]

        def drain(store, worker_id: str) -> None:
            registry = ToolRegistry([spec])
            planner = Planner(
                router=ModelRouter(providers=[ScriptedProvider(script=[plan], default=plan)], policy=FAST),
                registry=registry,
            )
            worker = Worker(
                store=store,
                executor=Executor(registry=registry, planner=planner, retry=FAST, store=store),
                worker_id=worker_id,
                lease_s=30,
                retry=FAST,
            )
            while worker.run_once():
                pass

        drain_errors = run_threads([(lambda i=i: drain(stores[i], f"w{i}")) for i in range(4)])
        self.assertEqual(drain_errors, [])
        self.assertEqual(len(effects), 12)
        for record in records:
            final = stores[0].get(record.run_id)
            self.assertEqual(final.status, RunStatus.SUCCEEDED)
            self.assertEqual(final.attempt_count, 1)
