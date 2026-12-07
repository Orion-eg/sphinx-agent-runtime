"""Independent verification.

The rule the whole runtime is built around: a step is only "done" when
something other than the handler says so. Read-only tools are their own
evidence; a write tool must declare a verifier that re-reads persisted state.
A write with no verifier can never be certified, which is why the executor
refuses to mark such a run successful.
"""

from __future__ import annotations

import json

from ..tools.base import ToolSpec
from ..types import StepRecord, StepStatus, ToolResult, VerificationResult


def verify_step(spec: ToolSpec | None, arguments: dict, result: ToolResult) -> VerificationResult:
    if not result.ok:
        return VerificationResult(
            verified=False,
            method="not_executed",
            detail=f"tool outcome was {result.outcome.value}",
        )
    if spec is None:
        return VerificationResult(verified=False, method="unknown_tool", detail="no spec for the executed tool")
    if spec.verifier is not None:
        try:
            return spec.verifier(arguments, result.output)
        except Exception as exc:  # noqa: BLE001 - a broken verifier must not pass
            return VerificationResult(
                verified=False,
                method=spec.name,
                detail=f"verifier raised {type(exc).__name__}: {exc}",
            )
    if spec.side_effects:
        return VerificationResult(
            verified=False,
            method="no_verifier",
            detail=f"{spec.name} writes state but declares no verifier; the outcome cannot be certified",
        )
    return VerificationResult(verified=True, method="read_only", detail="read-only tool returned a result")


def summarize(steps: list[StepRecord]) -> tuple[bool, str]:
    """Build the run summary from evidence, never from the plan's intent."""
    # A refusal poisons the run wherever it appears. A refusal is never
    # replanned around and never superseded, so no later success - in any
    # plan generation - can wash it out.
    for step in steps:
        if step.status is StepStatus.REFUSED:
            reason = step.result.error if step.result and step.result.error else step.note
            return False, f"step {step.index} ({step.tool}) was refused: {reason}"
    # Records from a plan generation that a replan replaced are history, not
    # the run's result: they are excluded from the verdict (and named in the
    # summary when the run succeeds, so the failure stays visible). Without
    # this, a replan that replaced a failed step with a different, succeeding
    # step still reported the run FAILED - the superseded failure's signature
    # never reappears in the final plan, so signature matching cannot save it.
    superseded = [s for s in steps if s.superseded and s.tool is not None]
    # A replan can leave several attempts for the same work in the record. Judge
    # the outcome by the last attempt per (tool, arguments), keeping a success
    # when one exists: an earlier failure that a later attempt fixed is history,
    # not the run's result.
    by_signature: dict[str, StepRecord] = {}
    for step in steps:
        if step.tool is None or step.status is StepStatus.SKIPPED or step.superseded:
            continue
        arguments = (step.result.arguments if step.result else None) or {}
        signature = f"{step.tool}:{json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)}"
        previous = by_signature.get(signature)
        if previous is None or previous.status is not StepStatus.SUCCEEDED:
            by_signature[signature] = step
    executed = list(by_signature.values())
    if not executed:
        return False, "no tool steps were executed"
    bad = [s for s in executed if s.status is not StepStatus.SUCCEEDED]
    if bad:
        first = bad[0]
        reason = first.result.error if first.result and first.result.error else first.note
        return False, f"step {first.index} ({first.tool}) did not complete: {reason}"
    unverified = [s for s in executed if s.verification is None or not s.verification.verified]
    if unverified:
        first = unverified[0]
        detail = first.verification.detail if first.verification else "no verification recorded"
        return False, f"step {first.index} ({first.tool}) could not be verified: {detail}"
    lines = []
    for s in executed:
        evidence = s.verification.evidence if s.verification else {}
        lines.append(f"- {s.description} [{s.tool}] verified via {s.verification.method} {evidence or ''}".rstrip())
    if superseded:
        lines.append("Earlier attempts superseded by replanning (kept as history):")
        for s in superseded:
            reason = s.result.error if s.result and s.result.error else s.note
            lines.append(f"- step {s.index} ({s.tool}) failed: {reason}")
    return True, "Completed with verified evidence:\n" + "\n".join(lines)
