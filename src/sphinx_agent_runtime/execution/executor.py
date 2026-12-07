"""The run loop: plan -> select tool -> execute -> record -> verify.

Everything the run does is written to the record after every step, so a crash
resumes from ``record.cursor`` instead of starting over. A step that cannot be
verified stops the run: the runtime never reports success it cannot show.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from ..budget import Budget
from ..errors import BudgetExceededError, LeaseLostError, RunStateError, SphinxRuntimeError
from ..memory.context import SessionMemory
from ..planning.planner import Planner
from ..retry import RetryPolicy
from ..tools.base import ToolContext
from ..tools.registry import ToolRegistry
from ..types import (
    Event,
    Goal,
    RunRecord,
    RunStatus,
    StepRecord,
    StepStatus,
    ToolCall,
    ToolOutcome,
)
from .verifier import summarize, verify_step

_RETRYABLE_OUTCOMES = {ToolOutcome.ERROR, ToolOutcome.TIMEOUT}


def step_signature(tool: str | None, arguments: dict[str, Any]) -> str:
    """Identity of a step for replanning: same tool, same arguments."""
    return f"{tool}:{json.dumps(arguments, sort_keys=True, ensure_ascii=False)}"


@dataclass
class Executor:
    registry: ToolRegistry
    planner: Planner
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    memory: SessionMemory | None = None
    store: Any | None = None  # anything with append_event(); optional
    budget: Budget | None = None
    max_replans: int = 0
    # Set by the worker for the duration of one execution: returns False once
    # the worker's lease is known to be lost, so the run stops before its next
    # step instead of doing work whose results would be fenced off anyway.
    lease_check: Callable[[], bool] | None = None

    def _check_lease(self, record: RunRecord) -> None:
        if self.lease_check is not None and not self.lease_check():
            raise LeaseLostError(
                f"worker lost the lease for run {record.run_id}; aborting before further work"
            )

    def _event(self, record: RunRecord, kind: str, detail: dict[str, Any] | None = None) -> None:
        if self.store is not None:
            self.store.append_event(Event(run_id=record.run_id, type=kind, detail=detail or {}))

    def _persist(self, record: RunRecord) -> None:
        record.updated_at = datetime.now(timezone.utc)
        if self.store is not None:
            self.store.update(record)

    def execute(self, record: RunRecord, ctx: ToolContext) -> RunRecord:
        self._check_lease(record)
        now = datetime.now(timezone.utc)
        record.status = RunStatus.RUNNING
        record.started_at = record.started_at or now
        self._persist(record)

        if record.plan is None:
            context_block = ""
            if self.memory is not None:
                context_block = self.memory.context_block(record.session_id, record.goal)
            plan = self.planner.plan(
                goal=Goal(text=record.goal, session_id=record.session_id, run_id=record.run_id),
                context_block=context_block,
            )
            record.plan = plan
            record.cursor = 0
            self._event(
                record,
                "plan.created",
                {"provider": plan.provider, "model": plan.model, "steps": len(plan.steps)},
            )
            if plan.repaired:
                self._event(
                    record,
                    "plan.repaired",
                    {"provider": plan.provider, "model": plan.model},
                )
            self._persist(record)
        plan = record.plan
        if plan is None:  # a run in execution always carries its plan
            raise RunStateError("run has no plan to execute")

        done = {step_signature(s.tool, (s.result.arguments if s.result else {}) or {}) for s in record.steps if s.status is StepStatus.SUCCEEDED}
        while record.cursor < len(plan.steps):
            self._check_lease(record)
            step = plan.steps[record.cursor]
            if step.tool is not None and step_signature(step.tool, step.arguments) in done:
                # A replan may repeat work that already succeeded; re-running a
                # write would duplicate it, so the step is recorded as skipped.
                record.steps.append(
                    StepRecord(
                        index=step.index,
                        description=step.description,
                        tool=step.tool,
                        status=StepStatus.SKIPPED,
                        note="already completed before the replan",
                    )
                )
                record.cursor += 1
                self._persist(record)
                continue
            if step.tool is None:
                record.steps.append(
                    StepRecord(
                        index=step.index,
                        description=step.description,
                        tool=None,
                        status=StepStatus.SKIPPED,
                        note=step.expects or "reasoning-only step",
                    )
                )
                record.cursor += 1
                self._persist(record)
                continue

            self._event(record, "step.started", {"index": step.index, "tool": step.tool})
            call = ToolCall(tool=step.tool, arguments=dict(step.arguments), step_index=step.index)
            result = self._execute_with_retry(record, call, ctx)
            try:
                spec = self.registry.get(step.tool)
            except SphinxRuntimeError:
                spec = None
            verification = verify_step(spec, result.arguments or call.arguments, result)

            if result.outcome is ToolOutcome.REFUSED:
                status = StepStatus.REFUSED
                note = result.error or "refused by policy"
            elif not result.ok:
                status = StepStatus.FAILED
                note = result.error or f"tool outcome {result.outcome.value}"
            elif not verification.verified:
                status = StepStatus.FAILED
                note = f"unverified: {verification.detail}"
            else:
                status = StepStatus.SUCCEEDED
                note = verification.detail

            record.steps.append(
                StepRecord(
                    index=step.index,
                    description=step.description,
                    tool=step.tool,
                    status=status,
                    result=result,
                    verification=verification,
                    note=note,
                )
            )
            record.cursor += 1
            self._persist(record)
            finished_detail: dict[str, Any] = {
                "index": step.index,
                "tool": step.tool,
                "outcome": result.outcome.value,
                "status": status.value,
                "verified": verification.verified,
            }
            if step.dropped_arguments:
                # Arguments the model supplied that validation dropped (see
                # PlanStep.dropped_arguments): named in the audit trail so
                # the drop is never silent.
                finished_detail["dropped_arguments"] = list(step.dropped_arguments)
            self._event(record, "step.finished", finished_detail)
            if status is StepStatus.REFUSED:
                # A dedicated event for the refusal, so the audit trail can
                # be filtered on the one outcome that must never be hidden.
                # (No "status" key here on purpose: step.finished already
                # carries it, and consumers count refusals from there.)
                self._event(
                    record,
                    "step.refused",
                    {"index": step.index, "tool": step.tool, "error": note, "error_code": result.error_code},
                )
            if status is not StepStatus.REFUSED and self.budget is not None:
                try:
                    self.budget.check_deadline()
                except BudgetExceededError as exc:
                    # The step record stands - it shows what the tool did -
                    # but a run whose wall-clock budget is exhausted cannot
                    # be reported a success, and budget exhaustion is not
                    # replanned around. (A refusal skips this check: the
                    # refusal branch below owns its classification.)
                    return self._finish(record, failed=True, error=str(exc), error_code=exc.code)
            if status in (StepStatus.FAILED, StepStatus.REFUSED):
                if status is StepStatus.FAILED and record.replans < self.max_replans:
                    record.replans += 1
                    failure = f"step {step.index} ({step.tool}) failed: {note}"
                    succeeded = [
                        f"already done: {s.description} [{s.tool}]"
                        for s in record.steps
                        if s.status is StepStatus.SUCCEEDED
                    ]
                    context_block = "\n".join([failure, *succeeded])
                    new_plan = self.planner.plan(
                        goal=Goal(text=record.goal, session_id=record.session_id, run_id=record.run_id),
                        context_block=context_block,
                    )
                    # The failed record that triggered this replan belongs to
                    # a plan generation that no longer exists. It stays in
                    # the history - evidence is never deleted - but it is
                    # marked superseded so the final summary judges the run
                    # by the final plan, not by the abandoned one. (Execution
                    # stops at the first failure of a generation, so the
                    # triggering record is the last one appended. A refusal
                    # never reaches this branch and is never superseded.)
                    trigger = record.steps[-1]
                    if trigger.status is StepStatus.FAILED:
                        record.steps[-1] = replace(trigger, superseded=True)
                    record.plan = new_plan
                    plan = new_plan
                    record.cursor = 0
                    done = {
                        step_signature(s.tool, (s.result.arguments if s.result else {}) or {})
                        for s in record.steps
                        if s.status is StepStatus.SUCCEEDED
                    }
                    self._persist(record)
                    self._event(
                        record,
                        "plan.replanned",
                        {"replan": record.replans, "steps": len(new_plan.steps), "reason": failure},
                    )
                    if new_plan.repaired:
                        self._event(
                            record,
                            "plan.repaired",
                            {"provider": new_plan.provider, "model": new_plan.model},
                        )
                    continue
                return self._finish(record, failed=True)

        return self._finish(record, failed=False)

    def _execute_with_retry(self, record: RunRecord, call: ToolCall, ctx: ToolContext):
        attempt = 0
        while True:
            self._check_lease(record)
            attempt += 1
            if self.budget is not None:
                self.budget.spend_tool_call()
            # The tool's bound is the smaller of its declared timeout and the
            # budget's remaining wall time: a tool may not outlive the run
            # that pays for it.
            result = self.registry.execute(
                call, ctx, deadline_s=(self.budget.remaining_s() if self.budget is not None else None)
            )
            retryable = result.outcome in _RETRYABLE_OUTCOMES
            if retryable:
                spec = None
                try:
                    spec = self.registry.get(call.tool)
                except SphinxRuntimeError:
                    spec = None
                # A tool that changes state is not retried unless it declares its
                # effect repeatable: a timeout after the write landed would
                # otherwise run the write twice.
                if spec is not None and spec.side_effects and not spec.idempotent:
                    self._event(
                        record,
                        "tool.no_retry",
                        {"tool": call.tool, "reason": "side effect without idempotency declaration"},
                    )
                    return result
            if not retryable or attempt >= self.retry.max_attempts:
                return result
            delay = self.retry.delay_for(attempt)
            self._event(
                record,
                "tool.retry",
                {
                    "tool": call.tool,
                    "attempt": attempt,
                    "outcome": result.outcome.value,
                    "error": result.error,
                    "delay_s": delay,
                },
            )
            self.retry.sleep(delay)

    def _finish(
        self, record: RunRecord, *, failed: bool, error: str | None = None, error_code: str | None = None
    ) -> RunRecord:
        ok, summary = summarize(record.steps)
        record.finished_at = datetime.now(timezone.utc)
        if ok and not failed:
            record.status = RunStatus.SUCCEEDED
            record.summary = summary
            record.error = None
            record.error_code = None
            self._event(record, "run.succeeded", {"steps": len(record.steps)})
        else:
            refused = [s for s in record.steps if s.status is StepStatus.REFUSED]
            record.status = RunStatus.FAILED
            record.summary = summary
            record.error = error if error is not None else summary
            record.error_code = error_code or (
                (refused[0].result.error_code if refused[0].result else "refused")
                if refused
                else "step_failed"
            )
            self._event(record, "run.failed", {"error": record.error, "code": record.error_code})
        record.locked_at = None
        record.locked_by = None
        self._persist(record)
        return record
