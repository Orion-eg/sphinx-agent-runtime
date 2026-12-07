"""Durable run store on SQLite.

Why SQLite: it is in the standard library, it survives a process crash, and it
gives real transactional claiming (``BEGIN IMMEDIATE``) so two workers cannot
run the same job. A production deployment can swap in Postgres by
reimplementing the same methods.

Concurrency contract: one instance may be shared by any number of threads -
every public operation is serialised on a per-instance lock, so the single
connection never sees interleaved transactions (a shared rc2 instance raised
``cannot start a transaction within a transaction`` under thread contention
and lost submissions). Separate instances, in one process or several, are
equally supported: ``BEGIN IMMEDIATE`` plus the busy timeout serialises
writers at the file level. The cost of sharing one instance is throughput:
operations queue on the lock instead of overlapping (measured numbers are
in docs/storage.md).
"""

from __future__ import annotations

import functools
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..errors import IdempotencyConflictError
from ..types import TERMINAL_STATUSES, Event, RunRecord, RunStatus, new_id
from .base import check_fencing
from .serialize import record_from_dict, record_to_dict

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    status        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    available_at  TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    locked_at     TEXT,
    locked_by     TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    payload       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_status_available ON runs(status, available_at);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id);
CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id    TEXT NOT NULL,
    type      TEXT NOT NULL,
    at        TEXT NOT NULL,
    detail    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, id);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    session_id   TEXT NOT NULL,
    idem_key     TEXT NOT NULL,
    run_id       TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (session_id, idem_key)
);
"""


def _synchronized(fn):  # type: ignore[no-untyped-def]
    """Hold the instance lock for a whole store operation (see __init__)."""

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        with self._lock:
            return fn(self, *args, **kwargs)

    return wrapper


class SqliteRunStore:
    def __init__(self, path: str | Path = "sphinx-runs.db") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)
        # One connection serves every thread that shares this instance (the
        # worker's heartbeat thread included), and sqlite3 connections are
        # not safe for interleaved transactions: every public operation
        # holds this lock for its whole transaction.
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> RunRecord:
        return record_from_dict(json.loads(row["payload"]))

    def _persist(self, record: RunRecord) -> None:
        self._conn.execute(
            """INSERT INTO runs (run_id, session_id, status, created_at, available_at, updated_at,
                                 locked_at, locked_by, attempt_count, payload)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(run_id) DO UPDATE SET
                   status=excluded.status,
                   available_at=excluded.available_at,
                   updated_at=excluded.updated_at,
                   locked_at=excluded.locked_at,
                   locked_by=excluded.locked_by,
                   attempt_count=excluded.attempt_count,
                   payload=excluded.payload""",
            (
                record.run_id,
                record.session_id,
                record.status.value,
                record.created_at.isoformat(),
                record.available_at.isoformat(),
                record.updated_at.isoformat(),
                None if record.locked_at is None else record.locked_at.isoformat(),
                record.locked_by,
                record.attempt_count,
                json.dumps(record_to_dict(record), ensure_ascii=False),
            ),
        )

    @_synchronized
    def create(self, record: RunRecord) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            exists = self._conn.execute("SELECT 1 FROM runs WHERE run_id=?", (record.run_id,)).fetchone()
            if exists:
                raise ValueError(f"run {record.run_id} already exists")
            self._persist(record)
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    @_synchronized
    def create_idempotent(
        self, record: RunRecord, *, key: str, request_hash: str
    ) -> tuple[RunRecord, bool]:
        # BEGIN IMMEDIATE takes the write lock up front, so the
        # check-and-insert below is atomic across processes and threads.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT run_id, request_hash FROM idempotency_keys WHERE session_id=? AND idem_key=?",
                (record.session_id, key),
            ).fetchone()
            if row is not None:
                if row["request_hash"] != request_hash:
                    raise IdempotencyConflictError(
                        f"idempotency key {key!r} in session {record.session_id!r} "
                        "was already used with a different request"
                    )
                existing = self._conn.execute(
                    "SELECT payload FROM runs WHERE run_id=?", (row["run_id"],)
                ).fetchone()
                result = self._row_to_record(existing)
                self._conn.execute("COMMIT")
                return result, False
            exists = self._conn.execute("SELECT 1 FROM runs WHERE run_id=?", (record.run_id,)).fetchone()
            if exists:
                raise ValueError(f"run {record.run_id} already exists")
            self._persist(record)
            self._conn.execute(
                "INSERT INTO idempotency_keys (session_id, idem_key, run_id, request_hash, created_at)"
                " VALUES (?,?,?,?,?)",
                (record.session_id, key, record.run_id, request_hash, record.created_at.isoformat()),
            )
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return record, True

    @_synchronized
    def get(self, run_id: str) -> RunRecord | None:
        row = self._conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return None if row is None else self._row_to_record(row)

    @_synchronized
    def update(self, record: RunRecord) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute("SELECT payload FROM runs WHERE run_id=?", (record.run_id,)).fetchone()
            if row is None:
                # Contract parity with MemoryRunStore: update never
                # creates. Silently upserting a mistyped or phantom
                # run_id would resurrect a run nobody submitted.
                raise KeyError(f"run {record.run_id} does not exist")
            check_fencing(record_from_dict(json.loads(row["payload"])), record)
            self._persist(record)
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    @_synchronized
    def renew_lease(
        self,
        run_id: str,
        *,
        worker_id: str,
        lock_token: str | None,
        lease_s: float,
        now: datetime | None = None,
    ) -> bool:
        now = now or datetime.now(timezone.utc)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute("SELECT payload FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                self._conn.execute("ROLLBACK")
                return False
            record = record_from_dict(json.loads(row["payload"]))
            if (
                record.status is not RunStatus.RUNNING
                or lock_token is None
                or record.lock_token != lock_token
                or record.locked_by != worker_id
            ):
                self._conn.execute("ROLLBACK")
                return False
            record.locked_at = now
            self._persist(record)
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return True

    @_synchronized
    def claim(self, worker_id: str, *, lease_s: float, now: datetime | None = None) -> RunRecord | None:
        now = now or datetime.now(timezone.utc)
        stale_before = (now - timedelta(seconds=lease_s)).isoformat()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            # Scan in batches until a claimable run is found or the
            # candidate set is exhausted. A single bounded batch (the rc2
            # LIMIT 5) let a block of lease-exhausted runs at the head of
            # the queue starve every claimable run behind it for a whole
            # claim pass; examined ids are excluded so rows skipped
            # without a state change cannot loop the scan forever. All of
            # it happens inside this one BEGIN IMMEDIATE transaction, so
            # the scan-and-claim is atomic against other connections.
            examined: list[str] = []
            while True:
                if examined:
                    # `marks` is a run of "?" bind placeholders generated
                    # from the length of a local list - no value is ever
                    # interpolated into the SQL text.
                    marks = ",".join("?" for _ in examined)
                    rows = self._conn.execute(
                        f"""SELECT * FROM runs
                            WHERE ((status = ? AND available_at <= ?)
                               OR (status = ? AND locked_at IS NOT NULL AND locked_at <= ?))
                              AND run_id NOT IN ({marks})
                            ORDER BY created_at ASC LIMIT 50""",  # noqa: S608  # nosec B608 - placeholders only, see above
                        (
                            RunStatus.QUEUED.value,
                            now.isoformat(),
                            RunStatus.RUNNING.value,
                            stale_before,
                            *examined,
                        ),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        """SELECT * FROM runs
                            WHERE (status = ? AND available_at <= ?)
                               OR (status = ? AND locked_at IS NOT NULL AND locked_at <= ?)
                            ORDER BY created_at ASC LIMIT 50""",
                        (
                            RunStatus.QUEUED.value,
                            now.isoformat(),
                            RunStatus.RUNNING.value,
                            stale_before,
                        ),
                    ).fetchall()
                if not rows:
                    break
                for row in rows:
                    record = self._row_to_record(row)
                    examined.append(record.run_id)
                    if record.status in TERMINAL_STATUSES:
                        continue
                    if record.attempt_count >= record.max_attempts:
                        record.status = RunStatus.FAILED
                        record.error = "worker lease expired after the maximum number of attempts"
                        record.error_code = "lease_exhausted"
                        record.finished_at = now
                        record.locked_at = None
                        record.locked_by = None
                        record.lock_token = None
                        record.updated_at = now
                        self._persist(record)
                        continue
                    record.status = RunStatus.RUNNING
                    record.attempt_count += 1
                    record.started_at = record.started_at or now
                    record.locked_at = now
                    record.locked_by = worker_id
                    record.lock_token = new_id("lock")
                    record.updated_at = now
                    self._persist(record)
                    self._conn.execute("COMMIT")
                    return record
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return None

    @_synchronized
    def append_event(self, event: Event) -> None:
        self._conn.execute(
            "INSERT INTO events (run_id, type, at, detail) VALUES (?,?,?,?)",
            (event.run_id, event.type, event.at.isoformat(), json.dumps(event.detail, ensure_ascii=False)),
        )

    @_synchronized
    def events(self, run_id: str) -> list[Event]:
        rows = self._conn.execute("SELECT * FROM events WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        return [
            Event(
                run_id=r["run_id"],
                type=r["type"],
                detail=json.loads(r["detail"]),
                at=datetime.fromisoformat(r["at"]),
            )
            for r in rows
        ]

    @_synchronized
    def list(self, session_id: str | None = None, limit: int = 50) -> list[RunRecord]:
        if session_id is None:
            rows = self._conn.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE session_id=? ORDER BY created_at DESC LIMIT ?", (session_id, limit)
            ).fetchall()
        return [self._row_to_record(r) for r in rows]
