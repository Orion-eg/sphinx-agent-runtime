"""The public facade most projects use.

    runtime = AgentRuntime.from_provider(OpenAICompatibleProvider(...))
    run = runtime.run("add a note saying hello", session_id="s1", allow_writes=True)
    print(run.status, run.summary)

Nothing here hides a step: ``run`` is submit + drain, and the record it returns
carries the plan, every tool result, every verification and every event.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Sequence
from typing import Any

from .budget import Budget
from .execution.executor import Executor
from .memory.context import SessionMemory
from .planning.planner import Planner
from .providers.base import Provider
from .providers.router import ModelRouter
from .retry import RetryPolicy
from .state.memory_store import MemoryRunStore
from .tools.base import ToolSpec
from .tools.builtin import NotesStore, builtin_tools
from .tools.registry import ToolRegistry
from .types import TERMINAL_STATUSES, Goal, RunRecord, RunStatus
from .worker import Worker, context_for


class AgentRuntime:
    def __init__(
        self,
        *,
        router: ModelRouter,
        tools: Iterable[ToolSpec] = (),
        store: Any | None = None,
        memory: SessionMemory | None = None,
        retry: RetryPolicy | None = None,
        max_steps: int = 8,
        worker_id: str = "worker-1",
        lease_s: float = 60.0,
        budget: Budget | None = None,
        max_replans: int = 0,
    ) -> None:
        self.registry = ToolRegistry(tools)
        self.router = router
        self.store = store if store is not None else MemoryRunStore()
        self.memory = memory if memory is not None else SessionMemory()
        self.retry = retry or RetryPolicy()
        self.planner = Planner(router=self.router, registry=self.registry, max_steps=max_steps)
        self.budget = budget
        if budget is not None and self.router.budget is None:
            self.router.budget = budget
        self.executor = Executor(
            registry=self.registry,
            planner=self.planner,
            retry=self.retry,
            memory=self.memory,
            store=self.store,
            budget=budget,
            max_replans=max_replans,
        )
        self.worker = Worker(
            store=self.store,
            executor=self.executor,
            worker_id=worker_id,
            lease_s=lease_s,
            retry=self.retry,
        )

    # -- construction helpers ------------------------------------------------

    @classmethod
    def from_provider(
        cls,
        provider: Provider,
        *,
        tools: Iterable[ToolSpec] | None = None,
        store: Any | None = None,
        retry: RetryPolicy | None = None,
        max_steps: int = 8,
        budget: Budget | None = None,
        max_replans: int = 0,
    ) -> AgentRuntime:
        notes = NotesStore()
        return cls(
            router=ModelRouter(providers=[provider], policy=retry or RetryPolicy()),
            tools=list(tools) if tools is not None else builtin_tools(notes),
            store=store,
            retry=retry,
            max_steps=max_steps,
            budget=budget,
            max_replans=max_replans,
        )

    @classmethod
    def from_providers(
        cls,
        providers: Sequence[Provider],
        *,
        tools: Iterable[ToolSpec] | None = None,
        store: Any | None = None,
        retry: RetryPolicy | None = None,
        max_steps: int = 8,
        budget: Budget | None = None,
        max_replans: int = 0,
    ) -> AgentRuntime:
        notes = NotesStore()
        return cls(
            router=ModelRouter(providers=list(providers), policy=retry or RetryPolicy()),
            tools=list(tools) if tools is not None else builtin_tools(notes),
            store=store,
            retry=retry,
            max_steps=max_steps,
            budget=budget,
            max_replans=max_replans,
        )

    # -- lifecycle -----------------------------------------------------------

    def submit(
        self,
        goal: str,
        session_id: str,
        *,
        allow_writes: bool = False,
        approved: Iterable[str] = (),
        max_attempts: int = 3,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> RunRecord:
        """Queue a run for ``goal``.

        With ``idempotency_key``, the submission is deduplicated *per
        session*: replaying the same key with the same request (goal,
        attempts, policy) returns the original run instead of creating a
        new one - whatever state that run is in. Replaying the key with a
        different request raises ``IdempotencyConflictError``. Keys do not
        expire. Without a key, every submit creates a new run.
        """
        if not goal.strip():
            raise ValueError("goal must not be empty")
        if not session_id:
            raise ValueError("session_id is required")
        meta = dict(metadata or {})
        meta["allow_writes"] = bool(allow_writes)
        meta["approved"] = sorted(set(approved))
        record = RunRecord(
            run_id=Goal(text=goal, session_id=session_id).run_id,
            session_id=session_id,
            goal=goal,
            status=RunStatus.QUEUED,
            max_attempts=max_attempts,
            metadata=meta,
        )
        if idempotency_key is not None:
            return self._submit_idempotent(record, goal, idempotency_key)
        self.store.create(record)
        self.memory.add(session_id, "user", goal)
        return record

    def _submit_idempotent(self, record: RunRecord, goal: str, key: str) -> RunRecord:
        from .errors import ConfigurationError, ValidationError
        from .state.serialize import idempotency_request_hash

        if not isinstance(key, str) or not key.strip():
            raise ValidationError("idempotency_key must be a non-empty string")
        create_idempotent = getattr(self.store, "create_idempotent", None)
        if create_idempotent is None:
            raise ConfigurationError(
                f"{type(self.store).__name__} does not support idempotent submission"
            )
        request_hash = idempotency_request_hash(
            goal=goal, max_attempts=record.max_attempts, metadata=record.metadata
        )
        record.metadata["idempotency_key"] = key
        record.metadata["idempotency_request_hash"] = request_hash
        record, created = create_idempotent(record, key=key, request_hash=request_hash)
        if created:
            self.memory.add(record.session_id, "user", goal)
        return record

    def drain(self, *, max_iterations: int = 100) -> int:
        """Run every claimable job. Returns how many runs were executed."""
        executed = 0
        for _ in range(max_iterations):
            if not self.worker.run_once():
                break
            executed += 1
        return executed

    def run(
        self,
        goal: str,
        session_id: str,
        *,
        allow_writes: bool = False,
        approved: Iterable[str] = (),
        max_attempts: int = 3,
        idempotency_key: str | None = None,
    ) -> RunRecord:
        record = self.submit(
            goal,
            session_id,
            allow_writes=allow_writes,
            approved=approved,
            max_attempts=max_attempts,
            idempotency_key=idempotency_key,
        )
        # run() returns THIS run's terminal record. The old shape spent a
        # fixed drain budget (max_attempts * 4 + 4 worker iterations) and
        # returned whatever state the run happened to be in: under
        # concurrent drainers those iterations are shared work, so they
        # could all be spent executing OTHER runs and the caller got a
        # mid-flight snapshot (queued/running) of a run that later
        # succeeded - a return value that misstates the outcome. Loop on
        # the record's own state instead: execute while claimable work
        # exists; when none does, this run is either being executed by
        # another worker or waiting out a lease/backoff, so poll briefly
        # and look again. drain() keeps the bounded, non-blocking contract
        # for callers that want it.
        while True:
            record = self.get(record.run_id)
            if record.status in TERMINAL_STATUSES:
                return record
            if not self.worker.run_once():
                time.sleep(0.05)

    # -- reads ---------------------------------------------------------------

    def get(self, run_id: str) -> RunRecord:
        record = self.store.get(run_id)
        if record is None:
            raise KeyError(f"run {run_id} not found")
        return record

    def events(self, run_id: str) -> list[Any]:
        return self.store.events(run_id)

    def history(self, session_id: str, limit: int = 50) -> list[RunRecord]:
        return self.store.list(session_id=session_id, limit=limit)

    def execute_claimed(self, run_id: str) -> RunRecord:
        """Execute a run that is already claimed (used by tests and the demo)."""
        record = self.get(run_id)
        return self.executor.execute(record, context_for(record))
