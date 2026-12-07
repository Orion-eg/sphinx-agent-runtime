"""Cost and effort ceilings for one run.

A model can loop, a tool can be slow, a retry ladder can multiply calls. A
budget makes the ceiling explicit and enforced in the same place the calls
happen, so "it ran for six hours and burned the quota" is a failure the runtime
reports, not something a caller discovers on the bill.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .errors import BudgetExceededError


@dataclass
class Budget:
    max_provider_calls: int = 40
    max_tool_calls: int = 40
    max_wall_seconds: float = 300.0
    max_tokens: int | None = None
    provider_calls: int = 0
    tool_calls: int = 0
    tokens: int = 0
    clock: object = field(default=time.monotonic)
    started_at: float = field(default_factory=time.monotonic)

    # -- checks -----------------------------------------------------------
    def spend_provider_call(self) -> None:
        self.provider_calls += 1
        if self.provider_calls > self.max_provider_calls:
            raise BudgetExceededError(
                f"provider call budget exhausted ({self.max_provider_calls} calls)",
                code="budget_provider_calls",
            )
        self._check_deadline()

    def spend_tool_call(self) -> None:
        self.tool_calls += 1
        if self.tool_calls > self.max_tool_calls:
            raise BudgetExceededError(
                f"tool call budget exhausted ({self.max_tool_calls} calls)",
                code="budget_tool_calls",
            )
        self._check_deadline()

    def add_tokens(self, tokens: int) -> None:
        self.tokens += max(0, int(tokens))
        if self.max_tokens is not None and self.tokens > self.max_tokens:
            raise BudgetExceededError(
                f"token budget exhausted ({self.max_tokens} tokens)", code="budget_tokens"
            )

    def check_deadline(self) -> None:
        """Raise BudgetExceededError if the wall-clock ceiling has passed.

        Public because enforcement is not only a spend-time concern: the
        executor checks the deadline after every tool returns, so a tool
        that overran the budget mid-execution cannot turn its result into
        a run success the budget never allowed.
        """
        self._check_deadline()

    def remaining_s(self) -> float:
        """Wall-clock seconds left before the deadline; never negative."""
        return max(0.0, self.max_wall_seconds - (time.monotonic() - self.started_at))

    def _check_deadline(self) -> None:
        elapsed = time.monotonic() - self.started_at
        if elapsed > self.max_wall_seconds:
            raise BudgetExceededError(
                f"wall-clock budget exhausted ({self.max_wall_seconds}s)", code="budget_wall_clock"
            )

    def snapshot(self) -> dict[str, object]:
        return {
            "provider_calls": self.provider_calls,
            "tool_calls": self.tool_calls,
            "tokens": self.tokens,
            "elapsed_s": round(time.monotonic() - self.started_at, 3),
            "limits": {
                "provider_calls": self.max_provider_calls,
                "tool_calls": self.max_tool_calls,
                "wall_seconds": self.max_wall_seconds,
                "tokens": self.max_tokens,
            },
        }
