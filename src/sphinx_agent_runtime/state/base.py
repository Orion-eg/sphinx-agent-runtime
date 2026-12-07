"""Run store contract.

A store is the only thing that knows how a run is persisted. Swapping the
in-memory store for SQLite (or your own database) must not change the engine.

Concurrency model - the supported shapes, identical for all three stores:

- **One instance, many threads: safe.** Every public operation is atomic:
  the memory store serialises on its lock and hands out deep copies; the
  durable stores serialise each operation on a per-instance lock, so their
  single connection never sees two transactions interleaved. (A shared rc2
  durable instance was *not* safe: interleaved ``BEGIN``/``COMMIT`` raised
  and submissions were lost - acceptance case 7.)
- **Many instances, one queue: safe.** Separate store objects - in one
  process or many, on one machine or several (PostgreSQL) - coordinate
  through the database itself: transactional claiming, row locks and the
  fencing token below. This is the high-throughput shape; instances never
  serialise against each other.
- **Records are snapshots.** ``create``/``update`` store the record's state
  at call time; ``get``/``list``/``claim`` return independent objects.
  Mutating a record you hold changes nothing in the store until ``update``
  is called - so a stale owner cannot rewrite state by mutating an object
  it obtained before losing its lease.
- **``update`` never creates.** Updating a run that does not exist raises
  ``KeyError`` in every store; ``create`` (or ``create_idempotent``) is
  the only way a run comes into existence.
- **``claim`` scans the whole queue.** Lease-exhausted candidates are
  failed in passing and never block the claimable runs behind them.

Two parts of the contract protect a run from its own workers:

- **Fencing.** ``claim`` stamps the record with a fresh ``lock_token`` (a
  claim epoch). ``update`` compares the incoming record's token with the
  stored one and raises :class:`LeaseLostError` on a mismatch, so a worker
  whose lease expired and whose run was reclaimed cannot overwrite the new
  owner's state. Records that were never claimed carry no token and are
  not fenced.
- **Lease renewal.** ``renew_lease`` extends ``locked_at`` for the current
  owner only (worker id and token must both match, and the run must still
  be running). It touches nothing else on the record, so it is safe to call
  from a heartbeat thread while the executor persists step progress.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from ..errors import LeaseLostError
from ..types import Event, RunRecord


def check_fencing(stored: RunRecord, incoming: RunRecord) -> None:
    """Reject ``incoming`` if the stored record is owned under a newer claim."""
    if stored.lock_token is not None and incoming.lock_token != stored.lock_token:
        raise LeaseLostError(
            f"run {incoming.run_id} is owned under a newer claim "
            f"(worker {stored.locked_by!r}); this worker's lease is stale"
        )


@runtime_checkable
class RunStore(Protocol):
    def create(self, record: RunRecord) -> None:  # pragma: no cover - protocol
        ...

    def create_idempotent(  # pragma: no cover - protocol
        self, record: RunRecord, *, key: str, request_hash: str
    ) -> tuple[RunRecord, bool]:
        """Atomically create ``record`` under an idempotency key.

        Returns ``(record, True)`` when this call created the run, or
        ``(existing, False)`` when the key was already claimed *in the same
        session* by a request with the same ``request_hash``. Raises
        ``IdempotencyConflictError`` when the key exists with a different
        hash. The check-and-insert is atomic in every store: concurrent
        claims of one key create exactly one run.
        """
        ...

    def get(self, run_id: str) -> RunRecord | None:  # pragma: no cover - protocol
        ...

    def update(self, record: RunRecord) -> None:  # pragma: no cover - protocol
        ...

    def claim(
        self, worker_id: str, *, lease_s: float, now: datetime | None = None
    ) -> RunRecord | None:  # pragma: no cover - protocol
        ...

    def renew_lease(
        self,
        run_id: str,
        *,
        worker_id: str,
        lock_token: str | None,
        lease_s: float,
        now: datetime | None = None,
    ) -> bool:  # pragma: no cover - protocol
        ...

    def append_event(self, event: Event) -> None:  # pragma: no cover - protocol
        ...

    def events(self, run_id: str) -> list[Event]:  # pragma: no cover - protocol
        ...

    def list(self, session_id: str | None = None, limit: int = 50) -> list[RunRecord]:  # pragma: no cover
        ...
