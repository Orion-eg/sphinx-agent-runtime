"""Exception hierarchy for the runtime.

Every error carries a machine-readable ``code`` so a caller (or the worker)
can decide between retrying, asking a human, or failing the run.
"""

from __future__ import annotations


class SphinxRuntimeError(Exception):
    """Base class for every error raised by the runtime."""

    code = "runtime_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


# --- configuration / usage errors (never retried) -------------------------


class ConfigurationError(SphinxRuntimeError):
    code = "configuration_error"


class BudgetExceededError(SphinxRuntimeError):
    """A run hit one of its own ceilings (calls, tokens, wall clock)."""

    code = "budget_exceeded"


class ValidationError(SphinxRuntimeError):
    code = "validation_error"


class UnknownToolError(ValidationError):
    code = "unknown_tool"


class ToolInputError(ValidationError):
    code = "tool_input_invalid"


# --- authorisation --------------------------------------------------------


class NotAuthorizedError(SphinxRuntimeError):
    """Raised when a run attempts an action its policy does not allow."""

    code = "not_authorized"


class ApprovalRequiredError(SphinxRuntimeError):
    """Raised when a tool needs explicit human approval before it may run."""

    code = "approval_required"


# --- tool execution -------------------------------------------------------


class ToolError(SphinxRuntimeError):
    code = "tool_error"


class ToolExecutionError(ToolError):
    code = "tool_execution_failed"


class ToolTimeoutError(ToolError):
    code = "tool_timeout"


class VerificationError(SphinxRuntimeError):
    """A tool or step claimed an outcome that could not be verified."""

    code = "verification_failed"


# --- model providers ------------------------------------------------------


class ProviderError(SphinxRuntimeError):
    code = "provider_error"


class ProviderTransientError(ProviderError):
    """Retryable: network blip, 5xx, timeout, capacity."""

    code = "provider_transient"


class ProviderRateLimitError(ProviderTransientError):
    code = "provider_rate_limited"


class ProviderAuthError(ProviderError):
    """Not retryable on this provider: bad or revoked credentials."""

    code = "provider_auth"


class ProviderQuotaError(ProviderError):
    """Not retryable on this provider: out of credit for the period."""

    code = "provider_quota"


class ProviderResponseError(ProviderError):
    """The provider answered, but not with something usable."""

    code = "provider_bad_response"


class AllProvidersFailedError(ProviderError):
    code = "all_providers_failed"


# --- run lifecycle --------------------------------------------------------


class RunNotFoundError(SphinxRuntimeError):
    code = "run_not_found"


class RunStateError(SphinxRuntimeError):
    code = "run_state_error"


class IdempotencyConflictError(ValidationError):
    """An idempotency key was replayed with a *different* request payload.

    Same key + same payload returns the original run; same key + different
    payload is a caller bug and is rejected rather than silently resolved.
    """

    code = "idempotency_conflict"


class LeaseLostError(RunStateError):
    """A worker wrote (or tried to renew) a run whose lease it no longer owns.

    Raised by a store when the record's claim token no longer matches the
    stored one: another worker has taken the run over, so this worker's
    writes are fenced off instead of overwriting the new owner's state.
    """

    code = "lease_lost"


class StepBudgetExceeded(SphinxRuntimeError):
    code = "step_budget_exceeded"
