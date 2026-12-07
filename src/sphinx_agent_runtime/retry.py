"""Retry policy: one place that decides whether a failure is worth another try.

Delays are bounded exponential with optional jitter. ``sleep`` and ``clock``
are injectable so tests never actually wait.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass

from .errors import (
    ApprovalRequiredError,
    BudgetExceededError,
    NotAuthorizedError,
    ProviderAuthError,
    ProviderQuotaError,
    ProviderRateLimitError,
    ProviderTransientError,
    SphinxRuntimeError,
    ToolExecutionError,
    ToolTimeoutError,
    ValidationError,
)

_RETRYABLE = (ProviderTransientError, ProviderRateLimitError, ToolTimeoutError, ToolExecutionError)
_NEVER = (
    BudgetExceededError,
    ProviderAuthError,
    ProviderQuotaError,
    NotAuthorizedError,
    ApprovalRequiredError,
    ValidationError,
)


def is_retryable(exc: BaseException) -> bool:
    """True only for failures that another attempt can plausibly fix."""
    if isinstance(exc, _NEVER):
        return False
    return isinstance(exc, _RETRYABLE)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay_s: float = 0.5
    max_delay_s: float = 8.0
    jitter_s: float = 0.0
    sleep: Callable[[float], None] = time.sleep

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")

    def delay_for(self, attempt: int) -> float:
        """Delay before attempt number ``attempt`` (1-based)."""
        if attempt < 1:
            raise ValueError("attempt must be >= 1")
        raw = min(self.base_delay_s * (2 ** (attempt - 1)), self.max_delay_s)
        if self.jitter_s:
            raw += random.uniform(0, self.jitter_s)  # noqa: S311  # nosec B311 - jitter, not crypto
        return raw

    def run(self, fn: Callable[[], object], *, on_retry: Callable[[int, BaseException], None] | None = None):
        """Call ``fn`` until it succeeds, the policy runs out, or the error is final."""
        last: BaseException | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                return fn()
            except SphinxRuntimeError as exc:
                last = exc
                if attempt >= self.max_attempts or not is_retryable(exc):
                    raise
                if on_retry is not None:
                    on_retry(attempt, exc)
                self.sleep(self.delay_for(attempt))
        if last is None:  # pragma: no cover - loop always runs at least once
            raise RuntimeError("retry loop produced no attempt")
        raise last
