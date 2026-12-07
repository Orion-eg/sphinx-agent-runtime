"""Plain data types shared by every layer of the runtime.

Nothing here imports a model SDK, a database driver or a web framework, so the
types stay usable from a test, a CLI, a worker or a notebook.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class RunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    REFUSED = "refused"


class ToolOutcome(str, Enum):
    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"
    REFUSED = "refused"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class Message:
    role: str
    content: str

    def as_dict(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


@dataclass(frozen=True)
class Goal:
    """What the user asked for, in their own words."""

    text: str
    session_id: str
    run_id: str = field(default_factory=lambda: new_id("run"))
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PlanStep:
    index: int
    description: str
    tool: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    expects: str = ""
    # Argument names the model supplied that validation dropped because the
    # tool's schema does not declare them (and does not refuse them either:
    # additionalProperties is not False). Dropping is the canonical-form
    # rule - the validated dict is the step's arguments - but it is not
    # silent: the names are recorded here, persisted with the plan, and
    # repeated in the step.finished event, so a tool author debugging a
    # missing argument can see exactly what was thrown away.
    dropped_arguments: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plan:
    goal: str
    understanding: str
    steps: tuple[PlanStep, ...]
    provider: str = ""
    model: str = ""
    # True when this plan is the product of the planner's repair round (the
    # first reply failed validation and was corrected). Recorded so the
    # executor can emit the plan.repaired event the docs have always
    # listed; plans produced on the first attempt carry False.
    repaired: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "understanding": self.understanding,
            "provider": self.provider,
            "model": self.model,
            # Only written when True, so older payloads stay byte-identical.
            **({"repaired": True} if self.repaired else {}),
            "steps": [
                {
                    "index": s.index,
                    "description": s.description,
                    "tool": s.tool,
                    "arguments": s.arguments,
                    "expects": s.expects,
                    # Only written when non-empty, so payloads from before
                    # the field existed stay byte-identical.
                    **({"dropped_arguments": list(s.dropped_arguments)} if s.dropped_arguments else {}),
                }
                for s in self.steps
            ],
        }


@dataclass(frozen=True)
class ToolCall:
    tool: str
    arguments: dict[str, Any]
    step_index: int | None = None
    call_id: str = field(default_factory=lambda: new_id("call"))


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    tool: str
    outcome: ToolOutcome
    output: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    error_code: str | None = None
    duration_ms: int = 0
    arguments: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.outcome is ToolOutcome.OK


@dataclass(frozen=True)
class VerificationResult:
    """The outcome of an independent check, never of the tool's own claim."""

    verified: bool
    method: str
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StepRecord:
    index: int
    description: str
    tool: str | None
    status: StepStatus
    result: ToolResult | None = None
    verification: VerificationResult | None = None
    note: str = ""
    # True when a replan replaced the plan generation this record belongs
    # to. The record stays in the run's history - evidence is never deleted -
    # but the final verdict is taken from the plan that replaced it. Only a
    # FAILED record that triggered a replan is ever marked; a refusal is
    # never superseded (see execution/verifier.summarize).
    superseded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "description": self.description,
            "tool": self.tool,
            "status": self.status.value,
            "result": None
            if self.result is None
            else {
                "call_id": self.result.call_id,
                "tool": self.result.tool,
                "outcome": self.result.outcome.value,
                "output": self.result.output,
                "error": self.result.error,
                "error_code": self.result.error_code,
                "duration_ms": self.result.duration_ms,
                "arguments": self.result.arguments,
            },
            "verification": None
            if self.verification is None
            else {
                "verified": self.verification.verified,
                "method": self.verification.method,
                "detail": self.verification.detail,
                "evidence": self.verification.evidence,
            },
            "note": self.note,
            "superseded": self.superseded,
        }


@dataclass
class RunRecord:
    run_id: str
    session_id: str
    goal: str
    status: RunStatus
    attempt_count: int = 0
    max_attempts: int = 3
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    available_at: datetime = field(default_factory=utcnow)
    locked_at: datetime | None = None
    locked_by: str | None = None
    lock_token: str | None = None
    plan: Plan | None = None
    steps: list[StepRecord] = field(default_factory=list)
    cursor: int = 0
    replans: int = 0
    summary: str = ""
    error: str | None = None
    error_code: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "goal": self.goal,
            "status": self.status.value,
            "attempt_count": self.attempt_count,
            "max_attempts": self.max_attempts,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "started_at": None if self.started_at is None else self.started_at.isoformat(),
            "finished_at": None if self.finished_at is None else self.finished_at.isoformat(),
            "available_at": self.available_at.isoformat(),
            "locked_at": None if self.locked_at is None else self.locked_at.isoformat(),
            "locked_by": self.locked_by,
            "lock_token": self.lock_token,
            "cursor": self.cursor,
            "replans": self.replans,
            "summary": self.summary,
            "error": self.error,
            "error_code": self.error_code,
            "plan": None if self.plan is None else self.plan.to_dict(),
            "steps": [s.to_dict() for s in self.steps],
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class Event:
    run_id: str
    type: str
    detail: dict[str, Any] = field(default_factory=dict)
    at: datetime = field(default_factory=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "type": self.type,
            "detail": self.detail,
            "at": self.at.isoformat(),
        }
