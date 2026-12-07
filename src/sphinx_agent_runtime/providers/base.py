"""The provider contract.

A provider is anything that can turn a list of chat messages into text. The
runtime never imports a vendor SDK: it talks to this protocol, so adding a
provider is a ~40 line adapter and swapping one never touches the engine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ..errors import (
    ProviderAuthError,
    ProviderError,
    ProviderQuotaError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTransientError,
)
from ..types import Message


@dataclass(frozen=True)
class Completion:
    text: str
    provider: str
    model: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderRequest:
    messages: tuple[Message, ...]
    temperature: float = 0.0
    max_tokens: int = 1024
    json_mode: bool = False
    timeout_s: float = 30.0


@runtime_checkable
class Provider(Protocol):
    """Minimal surface every model provider must implement."""

    name: str

    def complete(self, request: ProviderRequest) -> Completion:  # pragma: no cover - protocol
        ...


def classify_status(status: int, body: str) -> ProviderError:
    """Map an HTTP failure onto the retry taxonomy.

    Retryable: 408, 409, 425, 429, 5xx, capacity/quota messages that are
    per-minute. Not retryable on the same provider: 401/403 (credentials),
    402 / "out of credit" (billing period), 400/404/422 (bad request).
    """
    lowered = (body or "").lower()
    if status in (401, 403):
        return ProviderAuthError(f"provider rejected credentials (HTTP {status})")
    if status == 402 or any(t in lowered for t in ("out of credit", "insufficient_quota", "insufficient quota")):
        return ProviderQuotaError(f"provider account out of credit (HTTP {status})")
    if status == 429 or any(
        t in lowered
        for t in ("rate limit", "rate_limit", "too many requests", "requests per", "capacity", "overloaded")
    ):
        return ProviderRateLimitError(f"provider rate limited (HTTP {status})")
    if status in (408, 409, 425) or 500 <= status <= 599:
        return ProviderTransientError(f"provider temporarily unavailable (HTTP {status})")
    return ProviderResponseError(f"provider request failed (HTTP {status}): {body[:200]}")
