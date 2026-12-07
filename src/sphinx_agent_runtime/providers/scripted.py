"""A deterministic provider used by the tests and the offline demo.

It is not a mock of the engine: it implements the same ``Provider`` protocol
the HTTP adapters do, so the planner, executor, verifier, retry and state
layers run their real code paths against it. That is what makes the offline
proof meaningful and reproducible without any API key.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from ..errors import ProviderError, ProviderTransientError
from .base import Completion, ProviderRequest


@dataclass
class ScriptedProvider:
    """Answers from a script: a list of strings, or a callable per request.

    A scripted item may be a string (returned as the completion text), an
    exception instance (raised), or ``None`` to fall through to ``default``.
    """

    name: str = "scripted"
    script: Sequence[object] = field(default_factory=tuple)
    default: str = ""
    model: str = "scripted-1"
    calls: list[ProviderRequest] = field(default_factory=list)
    responder: Callable[[ProviderRequest], str] | None = None
    fail_times: int = 0

    def complete(self, request: ProviderRequest) -> Completion:
        self.calls.append(request)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ProviderTransientError("scripted outage")
        index = len(self.calls) - 1
        if self.responder is not None:
            text = self.responder(request)
        elif index < len(self.script):
            item = self.script[index]
            if isinstance(item, ProviderError):
                raise item
            if isinstance(item, BaseException):
                raise item
            text = self.default if item is None else str(item)
        else:
            text = self.default
        return Completion(text=text, provider=self.name, model=self.model, usage={"total_tokens": len(text) // 4})
