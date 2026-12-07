"""Worker: claim a run under a lease, execute it, requeue on transient failure.

Two workers can share one store safely: claiming is transactional, the
executing worker renews its lease from a heartbeat thread while it works,
and every claim carries a fencing token - a worker whose lease was lost
cannot write the run's state any more, so a slow worker and its replacement
never both record results. A lease that stops being renewed is reclaimable,
which is what makes crash recovery work without a supervisor process.

The honest limit: fencing governs *recorded* state. A tool call already in
flight at the moment a lease is lost cannot be un-executed; it lands, and
the stale worker is stopped before its next step and before it can record
the outcome. Renewal makes that window small (a third of the lease by
default); it cannot make it zero for a single blocking call that outlives
several renewal intervals without the store being reachable.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .errors import LeaseLostError, SphinxRuntimeError
from .execution.executor import Executor
from .retry import RetryPolicy, is_retryable
from .tools.base import ToolContext
from .types import Event, RunRecord, RunStatus


def context_for(record: RunRecord) -> ToolContext:
    """Rebuild the tool policy from the record so a resumed run keeps it."""
    meta = record.metadata or {}
    approved = frozenset(meta.get("approved") or ())
    return ToolContext(
        session_id=record.session_id,
        run_id=record.run_id,
        allow_writes=bool(meta.get("allow_writes", False)),
        approved=approved,
    )


@dataclass
class Worker:
    store: Any
    executor: Executor
    worker_id: str = "worker-1"
    lease_s: float = 60.0
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    # How often the heartbeat renews the lease during execution. Defaults to
    # a third of the lease, so two consecutive missed beats still leave the
    # lease alive.
    heartbeat_interval_s: float | None = None

    def heartbeat(self, record: RunRecord) -> bool:
        """Renew the lease on a claimed run. False means ownership is lost."""
        renew = getattr(self.store, "renew_lease", None)
        if renew is not None and record.lock_token is not None:
            now = datetime.now(timezone.utc)
            ok = renew(
                record.run_id,
                worker_id=self.worker_id,
                lock_token=record.lock_token,
                lease_s=self.lease_s,
                now=now,
            )
            if ok:
                record.locked_at = now
            return bool(ok)
        # Stores without renew_lease keep the pre-fencing behaviour: bump the
        # timestamp and write the record back (their update may still fence).
        record.locked_at = datetime.now(timezone.utc)
        self.store.update(record)
        return True

    def _heartbeat_loop(self, record: RunRecord, stop: threading.Event, lost: threading.Event) -> None:
        interval = self.heartbeat_interval_s
        if interval is None:
            interval = max(self.lease_s / 3.0, 0.01)
        while not stop.wait(interval):
            try:
                ok = self.heartbeat(record)
            except LeaseLostError:
                ok = False
            except Exception:  # noqa: BLE001, S112  # nosec B112 - a transient
                # store error is retried on the next beat; if the store stays
                # unreachable the lease expires and fencing, not this thread,
                # protects the run. Nothing else is safe to do here.
                continue
            if not ok:
                lost.set()
                return

    def run_once(self) -> bool:
        record = self.store.claim(self.worker_id, lease_s=self.lease_s)
        if record is None:
            return False
        self.store.append_event(
            Event(run_id=record.run_id, type="run.claimed", detail={"worker": self.worker_id})
        )
        stop = threading.Event()
        lost = threading.Event()
        beat = threading.Thread(
            target=self._heartbeat_loop,
            args=(record, stop, lost),
            daemon=True,
            name=f"sphinx-heartbeat-{record.run_id}",
        )
        beat.start()
        previous_check = getattr(self.executor, "lease_check", None)
        if hasattr(self.executor, "lease_check"):
            self.executor.lease_check = lambda: not lost.is_set()
        try:
            self.executor.execute(record, context_for(record))
        except LeaseLostError as exc:
            self._note_lease_lost(record, exc)
        except SphinxRuntimeError as exc:
            if lost.is_set():
                self._note_lease_lost(record, exc)
            else:
                try:
                    if is_retryable(exc):
                        self._requeue(record, exc)
                    else:
                        self._fail(record, exc)
                except LeaseLostError as lost_exc:
                    self._note_lease_lost(record, lost_exc)
        finally:
            stop.set()
            beat.join(timeout=2.0)
            if hasattr(self.executor, "lease_check"):
                self.executor.lease_check = previous_check
        return True

    def _note_lease_lost(self, record: RunRecord, exc: BaseException) -> None:
        # The run belongs to another worker now (or is finished). Events are
        # append-only and safe to write; the record itself is not ours.
        self.store.append_event(
            Event(
                run_id=record.run_id,
                type="run.lease_lost",
                detail={"worker": self.worker_id, "error": str(exc)},
            )
        )

    def _requeue(self, record: RunRecord, exc: BaseException) -> None:
        now = datetime.now(timezone.utc)
        delay = self.retry.delay_for(max(record.attempt_count, 1))
        record.status = RunStatus.QUEUED
        record.available_at = now + timedelta(seconds=delay)
        record.locked_at = None
        record.locked_by = None
        record.updated_at = now
        record.error = str(exc)
        record.error_code = getattr(exc, "code", "transient")
        self.store.update(record)
        self.store.append_event(
            Event(
                run_id=record.run_id,
                type="run.requeued",
                detail={"error": str(exc), "delay_s": delay, "attempt": record.attempt_count},
            )
        )

    def _fail(self, record: RunRecord, exc: BaseException) -> None:
        now = datetime.now(timezone.utc)
        record.status = RunStatus.FAILED
        record.finished_at = now
        record.updated_at = now
        record.error = str(exc)
        record.error_code = getattr(exc, "code", "run_failed")
        if not record.summary:
            record.summary = f"Failed: {exc}"
        record.locked_at = None
        record.locked_by = None
        self.store.update(record)
        self.store.append_event(
            Event(run_id=record.run_id, type="run.failed", detail={"error": str(exc), "code": record.error_code})
        )
