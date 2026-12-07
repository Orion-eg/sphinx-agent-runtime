"""In-memory store: fast, thread-safe, and gone when the process is.

Concurrency contract (same as the durable stores): one instance may be
shared by any number of threads; every operation is serialised on the
instance lock. Records are snapshots - ``create``/``update`` store a deep
copy and ``get``/``list``/``claim`` return deep copies - so mutating a
record you hold never rewrites stored state behind the store's back (in
particular, a stale owner cannot bypass fencing by mutating an object it
obtained before losing its lease). Persist a change by calling ``update``.
"""

from __future__ import annotations

import copy
import threading
from datetime import datetime, timedelta, timezone

from ..errors import IdempotencyConflictError
from ..types import TERMINAL_STATUSES, Event, RunRecord, RunStatus, new_id
from .base import check_fencing


class MemoryRunStore:
    def __init__(self) -> None:
        self._runs: dict[str, RunRecord] = {}
        self._events: dict[str, list[Event]] = {}
        self._idem: dict[tuple[str, str], tuple[str, str]] = {}
        self._lock = threading.Lock()

    def create(self, record: RunRecord) -> None:
        with self._lock:
            if record.run_id in self._runs:
                raise ValueError(f"run {record.run_id} already exists")
            self._runs[record.run_id] = copy.deepcopy(record)

    def create_idempotent(
        self, record: RunRecord, *, key: str, request_hash: str
    ) -> tuple[RunRecord, bool]:
        with self._lock:
            existing = self._idem.get((record.session_id, key))
            if existing is not None:
                run_id, stored_hash = existing
                if stored_hash != request_hash:
                    raise IdempotencyConflictError(
                        f"idempotency key {key!r} in session {record.session_id!r} "
                        "was already used with a different request"
                    )
                return copy.deepcopy(self._runs[run_id]), False
            if record.run_id in self._runs:
                raise ValueError(f"run {record.run_id} already exists")
            self._runs[record.run_id] = copy.deepcopy(record)
            self._idem[(record.session_id, key)] = (record.run_id, request_hash)
            return record, True

    def get(self, run_id: str) -> RunRecord | None:
        with self._lock:
            stored = self._runs.get(run_id)
            return None if stored is None else copy.deepcopy(stored)

    def update(self, record: RunRecord) -> None:
        with self._lock:
            stored = self._runs.get(record.run_id)
            if stored is None:
                raise KeyError(f"run {record.run_id} does not exist")
            check_fencing(stored, record)
            self._runs[record.run_id] = copy.deepcopy(record)

    def claim(self, worker_id: str, *, lease_s: float, now: datetime | None = None) -> RunRecord | None:
        now = now or datetime.now(timezone.utc)
        stale_before = now - timedelta(seconds=lease_s)
        with self._lock:
            candidates = sorted(self._runs.values(), key=lambda r: r.created_at)
            for record in candidates:
                if record.status in TERMINAL_STATUSES:
                    continue
                claimable = (record.status is RunStatus.QUEUED and record.available_at <= now) or (
                    record.status is RunStatus.RUNNING
                    and record.locked_at is not None
                    and record.locked_at <= stale_before
                )
                if not claimable:
                    continue
                if record.attempt_count >= record.max_attempts:
                    # Lease-exhausted: fail this candidate and KEEP
                    # SCANNING. Returning None here (the rc2 behaviour)
                    # let one dead run at the head of the queue starve
                    # every claimable run behind it for a whole pass.
                    record.status = RunStatus.FAILED
                    record.error = "worker lease expired after the maximum number of attempts"
                    record.error_code = "lease_exhausted"
                    record.finished_at = now
                    record.locked_at = None
                    record.locked_by = None
                    record.lock_token = None
                    record.updated_at = now
                    continue
                record.status = RunStatus.RUNNING
                record.attempt_count += 1
                record.started_at = record.started_at or now
                record.locked_at = now
                record.locked_by = worker_id
                record.lock_token = new_id("lock")
                record.updated_at = now
                # The claimant gets its own copy: two workers in one process
                # must not share one mutable record, or fencing could not
                # tell a stale owner from the current one.
                return copy.deepcopy(record)
        return None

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
        with self._lock:
            record = self._runs.get(run_id)
            if record is None or record.status is not RunStatus.RUNNING:
                return False
            if lock_token is None or record.lock_token != lock_token:
                return False
            if record.locked_by != worker_id:
                return False
            record.locked_at = now
            return True

    def append_event(self, event: Event) -> None:
        with self._lock:
            self._events.setdefault(event.run_id, []).append(event)

    def events(self, run_id: str) -> list[Event]:
        with self._lock:
            return copy.deepcopy(self._events.get(run_id, []))

    def list(self, session_id: str | None = None, limit: int = 50) -> list[RunRecord]:
        with self._lock:
            rows = [
                copy.deepcopy(r)
                for r in self._runs.values()
                if session_id is None or r.session_id == session_id
            ]
        return sorted(rows, key=lambda r: r.created_at, reverse=True)[:limit]
