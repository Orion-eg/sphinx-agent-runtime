"""Model gateway: several providers behind one call, with failover.

Rules the gateway enforces, all of them testable:

* providers are tried in priority order;
* a provider that answers with a transient error is retried per the policy,
  then skipped for the rest of the call;
* a provider that answers auth, quota or rate-limit errors is put in a
  cooldown and skipped for the rest of the call - in particular a
  rate-limited provider is never retried inside its own cooldown, which
  would only spend the caller's attempts against a window the provider
  has already said is closed;
* if every provider fails, the caller gets one ``AllProvidersFailedError``
  carrying every attempt, so a failure is never reported as a success.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace

from ..budget import Budget
from ..errors import (
    AllProvidersFailedError,
    ProviderAuthError,
    ProviderError,
    ProviderQuotaError,
    ProviderRateLimitError,
)
from ..retry import RetryPolicy, is_retryable
from .base import Completion, Provider, ProviderRequest


@dataclass
class ProviderAttempt:
    provider: str
    attempt: int
    ok: bool
    error: str | None = None
    error_code: str | None = None
    skipped: bool = False


@dataclass
class ModelRouter:
    providers: Sequence[Provider]
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    cooldown_s: float = 60.0
    clock: Callable[[], float] = time.monotonic
    attempts: list[ProviderAttempt] = field(default_factory=list)
    budget: Budget | None = None
    _cooling: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.providers:
            raise ValueError("ModelRouter needs at least one provider")
        names = [p.name for p in self.providers]
        if len(set(names)) != len(names):
            raise ValueError("provider names must be unique")

    def _cool(self, name: str, seconds: float) -> None:
        self._cooling[name] = self.clock() + seconds

    def _is_cooling(self, name: str) -> bool:
        until = self._cooling.get(name)
        if until is None:
            return False
        if until <= self.clock():
            del self._cooling[name]
            return False
        return True

    def cooling(self) -> dict[str, float]:
        """Seconds remaining per cooling provider (for observability)."""
        now = self.clock()
        return {k: round(v - now, 3) for k, v in self._cooling.items() if v > now}

    def complete(self, request: ProviderRequest) -> Completion:
        failures: list[ProviderAttempt] = []
        for provider in self.providers:
            if self._is_cooling(provider.name):
                attempt_row = ProviderAttempt(provider.name, 0, False, "cooling", "cooling", skipped=True)
                self.attempts.append(attempt_row)
                failures.append(attempt_row)
                continue
            for attempt in range(1, self.policy.max_attempts + 1):
                if self.budget is not None:
                    # Spend before the call: a budget that only counts afterwards
                    # lets the last call through no matter how small the limit.
                    self.budget.spend_provider_call()
                    # One deadline for the whole call: the attempt's total
                    # provider deadline is clamped to the budget's remaining
                    # wall time, so a slow provider cannot outlive the run
                    # that pays for it. (spend_provider_call has already
                    # raised if the deadline passed, so remaining is > 0.)
                    remaining = self.budget.remaining_s()
                    if remaining < request.timeout_s:
                        request = replace(request, timeout_s=max(remaining, 0.001))
                try:
                    completion = provider.complete(request)
                except ProviderError as exc:
                    row = ProviderAttempt(provider.name, attempt, False, str(exc), exc.code)
                    self.attempts.append(row)
                    failures.append(row)
                    if isinstance(exc, (ProviderAuthError, ProviderQuotaError, ProviderRateLimitError)):
                        # Cooled and done for this call. Rate limit used to
                        # fall through to the retry below: the provider was
                        # put in cooldown and then retried anyway, inside
                        # the very window it had just declared closed.
                        self._cool(provider.name, self.cooldown_s)
                        break
                    if not is_retryable(exc) or attempt >= self.policy.max_attempts:
                        break
                    self.policy.sleep(self.policy.delay_for(attempt))
                    continue
                self.attempts.append(ProviderAttempt(provider.name, attempt, True))
                if self.budget is not None:
                    usage = getattr(completion, "usage", None) or {}
                    total = usage.get("total_tokens") if isinstance(usage, dict) else None
                    if total:
                        self.budget.add_tokens(int(total))
                return completion
        raise AllProvidersFailedError(
            "every provider failed: "
            + "; ".join(f"{f.provider}#{f.attempt}:{f.error_code}" for f in failures)
        )
