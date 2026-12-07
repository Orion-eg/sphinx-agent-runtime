"""Tool contract.

A tool declares its input schema, whether it has side effects, whether it needs
explicit human approval, and (for writes) a ``verifier`` that re-reads the
persisted state. The verifier is the reason a run can say "done" without
trusting the handler's own return value.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..errors import ToolInputError
from ..types import VerificationResult

Handler = Callable[[dict[str, Any]], dict[str, Any]]
Verifier = Callable[[dict[str, Any], dict[str, Any]], VerificationResult]

#: Absolute monotonic deadline of the tool call currently executing, set by
#: the registry inside the worker thread that runs the handler. Tools that
#: manage their own subprocesses or waits (the shell tool) read it to clamp
#: their own limits, so the process they spawned is killed AT the registry's
#: bound instead of outliving it. It is a context variable set inside the
#: worker thread precisely so it can never leak into the caller's context.
current_tool_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "sphinx_current_tool_deadline", default=None
)

_TYPE_CHECKS = {
    "object": dict,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
}


@dataclass(frozen=True)
class ToolContext:
    """Who is running the tool and what they are allowed to do."""

    session_id: str
    run_id: str
    allow_writes: bool = False
    approved: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Handler
    side_effects: bool = False
    requires_approval: bool = False
    verifier: Verifier | None = None
    timeout_s: float = 10.0
    tags: tuple[str, ...] = ()
    #: The tool's effect is safe to repeat with the same arguments (a set, not
    #: an increment). Only such a tool is retried automatically when it declares
    #: side effects; the rest fail the step instead of risking a double write.
    idempotent: bool = False
    #: The tool reads or writes data owned by one session. The executor refuses
    #: a call whose ``session_id`` argument names a different session.
    session_scoped: bool = False

    @property
    def verifiable(self) -> bool:
        return self.verifier is not None

    def inject_trusted_session(self, arguments: dict[str, Any], session_id: str) -> dict[str, Any]:
        """Fill in the run's own ``session_id`` before validation.

        For a session-scoped tool whose schema declares ``session_id``, the
        value is the run's, never the model's: the model cannot know it (the
        planner prompt says so), so requiring the model to emit it made the
        documented front door fail - the model invented a plausible value
        ("current") and the registry rightly refused it. When the argument
        is absent (or null), the trusted value is filled in here, BEFORE
        ``validate``, so a required ``session_id`` is satisfiable without
        the model supplying anything.

        A value the caller DID supply is never overwritten: if it names a
        different session, the registry's refusal (not a silent rewrite) is
        what stops the call. Tools whose schema does not declare
        ``session_id`` are untouched - the registry stamps the handler's
        copy after validation, as before, so the recorded arguments keep
        their canonical form.
        """
        if not self.session_scoped:
            return arguments
        if arguments.get("session_id") is not None:
            return arguments
        if "session_id" not in (self.input_schema.get("properties") or {}):
            return arguments
        return {**arguments, "session_id": session_id}

    def validate(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Validate against the supported JSON-schema subset and normalise defaults."""
        if not isinstance(arguments, dict):
            raise ToolInputError(f"{self.name}: arguments must be an object")
        schema = self.input_schema or {}
        props: dict[str, dict[str, Any]] = schema.get("properties") or {}
        required = schema.get("required") or []
        if schema.get("additionalProperties") is False:
            extra = set(arguments) - set(props)
            if extra:
                raise ToolInputError(f"{self.name}: unexpected argument(s) {sorted(extra)}")
        cleaned: dict[str, Any] = {}
        for key, spec in props.items():
            if key not in arguments:
                if key in required:
                    raise ToolInputError(f"{self.name}: missing required argument {key!r}")
                if "default" in spec:
                    cleaned[key] = spec["default"]
                continue
            value = arguments[key]
            expected = spec.get("type")
            if expected in _TYPE_CHECKS:
                py_type = _TYPE_CHECKS[expected]
                if isinstance(value, bool) and expected in ("integer", "number"):
                    raise ToolInputError(f"{self.name}: {key!r} must be {expected}, got bool")
                if not isinstance(value, py_type):
                    raise ToolInputError(f"{self.name}: {key!r} must be {expected}")
            if "enum" in spec and value not in spec["enum"]:
                raise ToolInputError(f"{self.name}: {key!r} must be one of {spec['enum']}")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if "minimum" in spec and value < spec["minimum"]:
                    raise ToolInputError(f"{self.name}: {key!r} below minimum")
                if "maximum" in spec and value > spec["maximum"]:
                    raise ToolInputError(f"{self.name}: {key!r} above maximum")
            if isinstance(value, str) and "maxLength" in spec and len(value) > spec["maxLength"]:
                raise ToolInputError(f"{self.name}: {key!r} longer than {spec['maxLength']}")
            cleaned[key] = value
        return cleaned

    def to_prompt_dict(self) -> dict[str, Any]:
        """Compact description a planner can read."""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "side_effects": self.side_effects,
            "requires_approval": self.requires_approval,
        }
