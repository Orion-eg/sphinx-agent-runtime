"""Durable run store on PostgreSQL: the production storage option.

Same contract as ``SqliteRunStore`` (``create``/``get``/``update``/``claim``/
``append_event``/``events``/``list``), with one difference that matters at scale:
claiming uses ``SELECT ... FOR UPDATE SKIP LOCKED``, so any number of workers can
share the queue without stepping on each other and without a broker.

Requires the optional dependency: ``pip install "sphinx-agent-runtime[postgres]"``.
The tests run against a real PostgreSQL 16 (see tests/test_postgres_store.py).

Concurrency contract: one instance may be shared by any number of threads -
every public operation is serialised on a per-instance lock, so the single
connection never sees interleaved transactions (a shared rc2 instance
failed with ``OutOfOrderTransactionNesting`` under thread contention).
Separate instances - one per worker, any number of machines - are the
high-throughput shape: the database arbitrates via row locks and
``SKIP LOCKED``, and instances never serialise against each other.
"""

from __future__ import annotations

import functools
import json
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import ConfigurationError, IdempotencyConflictError
from ..types import TERMINAL_STATUSES, Event, RunRecord, RunStatus, new_id
from .base import check_fencing
from .serialize import record_from_dict, record_to_dict

try:  # optional dependency
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover - exercised by the skip path in tests
    psycopg = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]

#: Advisory lock held while the schema is created. ``CREATE TABLE IF NOT
#: EXISTS`` is not race-free in PostgreSQL: two sessions that create the same
#: table at the same instant collide in the catalog on
#: ``pg_type_typname_nsp_index`` and one of them raises ``UniqueViolation``.
#: Every creator takes this lock first, so the documented one-store-per-worker
#: start is safe on an empty database.
_SCHEMA_LOCK_KEY = 7340238105113

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    status        TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL,
    available_at  TIMESTAMPTZ NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL,
    locked_at     TIMESTAMPTZ,
    locked_by     TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    payload       JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_status_available ON runs(status, available_at);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id);
CREATE TABLE IF NOT EXISTS run_events (
    id      BIGSERIAL PRIMARY KEY,
    run_id  TEXT NOT NULL,
    type    TEXT NOT NULL,
    at      TIMESTAMPTZ NOT NULL,
    detail  JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_run_events_run ON run_events(run_id, id);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    session_id   TEXT NOT NULL,
    idem_key     TEXT NOT NULL,
    run_id       TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL,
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


class PostgresRunStore:
    def __init__(self, dsn: str, *, create_schema: bool = True) -> None:
        if psycopg is None:  # pragma: no cover - depends on the environment
            raise ConfigurationError(
                'PostgreSQL storage needs the optional dependency: pip install "sphinx-agent-runtime[postgres]"'
            )
        self.dsn = dsn
        # One connection serves every thread that shares this instance (the
        # worker's heartbeat thread included); psycopg connections are not
        # safe for interleaved transactions, so every public operation
        # holds this lock for its whole transaction. Separate instances
        # (one per worker) do not need it and are unaffected.
        self._lock = threading.RLock()
        self._conn = psycopg.connect(dsn, row_factory=dict_row, autocommit=False)
        if create_schema:
            with self._conn.transaction():
                # Serialise schema creation across processes (see _SCHEMA_LOCK_KEY).
                self._conn.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                self._conn.execute(_SCHEMA)

    # -- plumbing ---------------------------------------------------------
    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> PostgresRunStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @staticmethod
    def _row_to_record(row: dict[str, Any]) -> RunRecord:
        payload = row["payload"]
        return record_from_dict(json.loads(payload) if isinstance(payload, str) else payload)

    def _persist(self, record: RunRecord) -> None:
        self._conn.execute(
            """INSERT INTO runs (run_id, session_id, status, created_at, available_at, updated_at,
                                 locked_at, locked_by, attempt_count, payload)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (run_id) DO UPDATE SET
                   status = EXCLUDED.status,
                   available_at = EXCLUDED.available_at,
                   updated_at = EXCLUDED.updated_at,
                   locked_at = EXCLUDED.locked_at,
                   locked_by = EXCLUDED.locked_by,
                   attempt_count = EXCLUDED.attempt_count,
                   payload = EXCLUDED.payload""",
            (
                record.run_id,
                record.session_id,
                record.status.value,
                record.created_at,
                record.available_at,
                record.updated_at,
                record.locked_at,
                record.locked_by,
                record.attempt_count,
                json.dumps(record_to_dict(record), ensure_ascii=False),
            ),
        )

    # -- contract ---------------------------------------------------------
    @_synchronized
    def create(self, record: RunRecord) -> None:
        with self._conn.transaction():
            exists = self._conn.execute("SELECT 1 FROM runs WHERE run_id = %s", (record.run_id,)).fetchone()
            if exists:
                raise ValueError(f"run {record.run_id} already exists")
            self._persist(record)

    @_synchronized
    def create_idempotent(
        self, record: RunRecord, *, key: str, request_hash: str
    ) -> tuple[RunRecord, bool]:
        # Run row and key row are inserted in one transaction; the key
        # table's primary key is the arbiter. A concurrent claim of the
        # same key blocks on the PK until this transaction commits, then
        # fails with a unique violation and resolves to the winner below.
        try:
            with self._conn.transaction():
                exists = self._conn.execute(
                    "SELECT 1 FROM runs WHERE run_id = %s", (record.run_id,)
                ).fetchone()
                if exists:
                    raise ValueError(f"run {record.run_id} already exists")
                self._persist(record)
                self._conn.execute(
                    "INSERT INTO idempotency_keys (session_id, idem_key, run_id, request_hash, created_at)"
                    " VALUES (%s,%s,%s,%s,%s)",
                    (record.session_id, key, record.run_id, request_hash, record.created_at),
                )
            return record, True
        except Exception as exc:
            if psycopg is None or getattr(exc, "sqlstate", None) != "23505":
                raise
        row = self._conn.execute(
            "SELECT run_id, request_hash FROM idempotency_keys WHERE session_id = %s AND idem_key = %s",
            (record.session_id, key),
        ).fetchone()
        self._conn.commit()
        if row is None:
            # The violation came from the runs primary key, not the key
            # table: a concurrent create used the same run_id under a
            # different key. Report it with the contract's error, not a
            # RuntimeError about a "vanished" key.
            exists = self._conn.execute(
                "SELECT 1 FROM runs WHERE run_id = %s", (record.run_id,)
            ).fetchone()
            self._conn.commit()
            if exists:
                raise ValueError(f"run {record.run_id} already exists")
            raise RuntimeError("idempotency key vanished after a unique violation")
        if row["request_hash"] != request_hash:
            raise IdempotencyConflictError(
                f"idempotency key {key!r} in session {record.session_id!r} "
                "was already used with a different request"
            )
        existing = self.get(row["run_id"])
        if existing is None:  # pragma: no cover - key and run commit together
            raise RuntimeError("idempotency key points at a missing run")
        return existing, False

    @_synchronized
    def get(self, run_id: str) -> RunRecord | None:
        row = self._conn.execute("SELECT * FROM runs WHERE run_id = %s", (run_id,)).fetchone()
        self._conn.commit()
        return None if row is None else self._row_to_record(row)

    @_synchronized
    def update(self, record: RunRecord) -> None:
        with self._conn.transaction():
            row = self._conn.execute(
                "SELECT payload FROM runs WHERE run_id = %s FOR UPDATE", (record.run_id,)
            ).fetchone()
            if row is None:
                # Contract parity with MemoryRunStore: update never
                # creates (see SqliteRunStore.update).
                raise KeyError(f"run {record.run_id} does not exist")
            check_fencing(self._row_to_record(row), record)
            self._persist(record)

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
        with self._conn.transaction():
            row = self._conn.execute(
                "SELECT payload FROM runs WHERE run_id = %s FOR UPDATE", (run_id,)
            ).fetchone()
            if row is None:
                return False
            record = self._row_to_record(row)
            if (
                record.status is not RunStatus.RUNNING
                or lock_token is None
                or record.lock_token != lock_token
                or record.locked_by != worker_id
            ):
                return False
            record.locked_at = now
            self._persist(record)
            return True

    @_synchronized
    def claim(self, worker_id: str, *, lease_s: float, now: datetime | None = None) -> RunRecord | None:
        now = now or datetime.now(timezone.utc)
        stale_before = now - timedelta(seconds=lease_s)
        with self._conn.transaction():
            # Scan in batches until a claimable run is found or the
            # candidate set is exhausted - same reasoning as the SQLite
            # store: a single bounded batch (the rc2 LIMIT 5) let a block
            # of lease-exhausted runs at the head of the queue starve
            # every claimable run behind it for a whole claim pass.
            # Examined ids are excluded so rows skipped without a state
            # change cannot loop the scan forever.
            examined: list[str] = []
            while True:
                if examined:
                    rows = self._conn.execute(
                        """SELECT * FROM runs
                            WHERE ((status = %s AND available_at <= %s)
                               OR (status = %s AND locked_at IS NOT NULL AND locked_at <= %s))
                              AND run_id <> ALL(%s)
                            ORDER BY created_at ASC
                            FOR UPDATE SKIP LOCKED
                            LIMIT 50""",
                        (RunStatus.QUEUED.value, now, RunStatus.RUNNING.value, stale_before, examined),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        """SELECT * FROM runs
                            WHERE (status = %s AND available_at <= %s)
                               OR (status = %s AND locked_at IS NOT NULL AND locked_at <= %s)
                            ORDER BY created_at ASC
                            FOR UPDATE SKIP LOCKED
                            LIMIT 50""",
                        (RunStatus.QUEUED.value, now, RunStatus.RUNNING.value, stale_before),
                    ).fetchall()
                if not rows:
                    return None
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
                    return record

    @_synchronized
    def append_event(self, event: Event) -> None:
        with self._conn.transaction():
            self._conn.execute(
                "INSERT INTO run_events (run_id, type, at, detail) VALUES (%s,%s,%s,%s)",
                (event.run_id, event.type, event.at, json.dumps(event.detail, ensure_ascii=False)),
            )

    @_synchronized
    def events(self, run_id: str) -> list[Event]:
        rows = self._conn.execute(
            "SELECT * FROM run_events WHERE run_id = %s ORDER BY id", (run_id,)
        ).fetchall()
        self._conn.commit()
        return [
            Event(run_id=row["run_id"], type=row["type"], detail=row["detail"], at=row["at"]) for row in rows
        ]

    @_synchronized
    def list(self, session_id: str | None = None, limit: int = 50) -> list[RunRecord]:
        if session_id is None:
            rows = self._conn.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT %s", (limit,)).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE session_id = %s ORDER BY created_at DESC LIMIT %s", (session_id, limit)
            ).fetchall()
        self._conn.commit()
        return [self._row_to_record(row) for row in rows]
