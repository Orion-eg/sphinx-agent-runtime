"""Run record <-> JSON. One place, so every store persists the same shape."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from ..types import (
    Plan,
    PlanStep,
    RunRecord,
    RunStatus,
    StepRecord,
    StepStatus,
    ToolOutcome,
    ToolResult,
    VerificationResult,
)


def idempotency_request_hash(*, goal: str, max_attempts: int, metadata: dict[str, Any]) -> str:
    """Stable fingerprint of one submission request.

    Two submissions are "the same request" when goal, attempt budget and the
    effective policy metadata (writes, approvals, budget, replans) match.
    Canonical JSON (sorted keys) keeps the hash independent of dict order.
    """
    canonical = json.dumps(
        {"goal": goal, "max_attempts": max_attempts, "metadata": metadata},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _dt(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def plan_from_dict(data: dict[str, Any] | None) -> Plan | None:
    if not data:
        return None
    steps = tuple(
        PlanStep(
            index=int(s["index"]),
            description=str(s["description"]),
            tool=s.get("tool"),
            arguments=dict(s.get("arguments") or {}),
            expects=str(s.get("expects") or ""),
            # Payloads written before the field existed default to none.
            dropped_arguments=tuple(s.get("dropped_arguments") or ()),
        )
        for s in data.get("steps", [])
    )
    return Plan(
        goal=str(data.get("goal", "")),
        understanding=str(data.get("understanding", "")),
        steps=steps,
        provider=str(data.get("provider", "")),
        model=str(data.get("model", "")),
        # Payloads written before the field existed default to False.
        repaired=bool(data.get("repaired", False)),
    )


def record_to_dict(record: RunRecord) -> dict[str, Any]:
    return record.to_dict()


def record_from_dict(data: dict[str, Any]) -> RunRecord:
    steps: list[StepRecord] = []
    for raw in data.get("steps", []):
        result = None
        if raw.get("result"):
            r = raw["result"]
            result = ToolResult(
                call_id=str(r.get("call_id", "")),
                tool=str(r.get("tool", "")),
                outcome=ToolOutcome(r.get("outcome", "error")),
                output=dict(r.get("output") or {}),
                error=r.get("error"),
                error_code=r.get("error_code"),
                duration_ms=int(r.get("duration_ms", 0)),
                arguments=dict(r.get("arguments") or {}),
            )
        verification = None
        if raw.get("verification"):
            v = raw["verification"]
            verification = VerificationResult(
                verified=bool(v.get("verified")),
                method=str(v.get("method", "")),
                detail=str(v.get("detail", "")),
                evidence=dict(v.get("evidence") or {}),
            )
        steps.append(
            StepRecord(
                index=int(raw["index"]),
                description=str(raw.get("description", "")),
                tool=raw.get("tool"),
                status=StepStatus(raw.get("status", "pending")),
                result=result,
                verification=verification,
                note=str(raw.get("note", "")),
                # Payloads written before the field existed default to False.
                superseded=bool(raw.get("superseded", False)),
            )
        )
    return RunRecord(
        run_id=str(data["run_id"]),
        session_id=str(data["session_id"]),
        goal=str(data["goal"]),
        status=RunStatus(data.get("status", "queued")),
        attempt_count=int(data.get("attempt_count", 0)),
        max_attempts=int(data.get("max_attempts", 3)),
        created_at=datetime.fromisoformat(data["created_at"]),
        updated_at=datetime.fromisoformat(data["updated_at"]),
        started_at=_dt(data.get("started_at")),
        finished_at=_dt(data.get("finished_at")),
        available_at=datetime.fromisoformat(data.get("available_at", data["created_at"])),
        locked_at=_dt(data.get("locked_at")),
        locked_by=data.get("locked_by"),
        lock_token=data.get("lock_token"),
        plan=plan_from_dict(data.get("plan")),
        steps=steps,
        cursor=int(data.get("cursor", 0)),
        replans=int(data.get("replans", 0)),
        summary=str(data.get("summary", "")),
        error=data.get("error"),
        error_code=data.get("error_code"),
        metadata=dict(data.get("metadata") or {}),
    )
