"""Registry + guarded execution.

``execute`` never raises for a tool-level problem: it returns a ``ToolResult``
with an explicit outcome so the run record always shows what happened. The
only exceptions that escape are programming errors, which is what you want in
a test.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable
from typing import Any

from ..errors import ApprovalRequiredError, NotAuthorizedError, ToolInputError, UnknownToolError
from ..types import ToolCall, ToolOutcome, ToolResult
from .base import ToolContext, ToolSpec, current_tool_deadline


class ToolRegistry:
    def __init__(self, tools: Iterable[ToolSpec] = ()) -> None:
        self._tools: dict[str, ToolSpec] = {}
        for spec in tools:
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name!r} already registered")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        try:
            return self._tools[name]
        except KeyError:
            raise UnknownToolError(f"unknown tool {name!r}") from None

    def names(self) -> list[str]:
        return sorted(self._tools)

    def specs(self) -> list[ToolSpec]:
        return [self._tools[n] for n in self.names()]

    def prompt_catalog(self) -> list[dict[str, Any]]:
        return [s.to_prompt_dict() for s in self.specs()]

    @staticmethod
    def check(spec: ToolSpec, ctx: ToolContext) -> None:
        """Raise when the context may not run this tool."""
        if spec.requires_approval and spec.name not in ctx.approved:
            raise ApprovalRequiredError(f"tool {spec.name!r} needs explicit approval")
        if spec.side_effects and not ctx.allow_writes:
            raise NotAuthorizedError(f"tool {spec.name!r} writes state and writes are disabled for this run")

    def execute(self, call: ToolCall, ctx: ToolContext, *, deadline_s: float | None = None) -> ToolResult:
        """Run one tool call under its declared timeout.

        ``deadline_s`` is an optional caller-supplied bound (the executor
        passes the run budget's remaining wall time); the effective bound is
        the smaller of it and ``ToolSpec.timeout_s``. Enforcement: the
        handler runs in a bounded worker thread - see ``_invoke`` for what
        "stopping" a tool honestly means per tool kind.
        """
        started = time.monotonic()
        try:
            spec = self.get(call.tool)
        except UnknownToolError as exc:
            return self._result(call, ToolOutcome.REFUSED, started, error=str(exc), code=exc.code)
        try:
            self.check(spec, ctx)
        except (ApprovalRequiredError, NotAuthorizedError) as exc:
            return self._result(call, ToolOutcome.REFUSED, started, error=str(exc), code=exc.code)
        try:
            # The trusted session is injected BEFORE validation, so a
            # session-scoped call that omits session_id (the normal case:
            # the model is told to omit it) validates against the run's own
            # session instead of failing a required-field check. A supplied
            # value is never overwritten - the mismatch refusal below is
            # what a conflicting value meets.
            arguments = spec.validate(spec.inject_trusted_session(call.arguments, ctx.session_id))
        except ToolInputError as exc:
            return self._result(call, ToolOutcome.ERROR, started, error=str(exc), code=exc.code)
        handler_arguments = arguments
        if spec.session_scoped:
            named = arguments.get("session_id")
            if named is not None and named != ctx.session_id:
                # A plan that names another session is either confused or
                # hostile; either way it gets no data.
                return self._result(
                    call,
                    ToolOutcome.REFUSED,
                    started,
                    error=f"{spec.name}: session_id {named!r} is not this run's session",
                    code="not_authorized",
                )
            if named != ctx.session_id:
                # The handler runs with the run's session stamped on, but the
                # recorded arguments stay the validated dict - the canonical
                # form the planner produced. Recording the stamped copy made
                # a session-scoped step's signature differ from its plan
                # signature whenever the schema did not declare session_id,
                # so a replan could not recognise the step as already done.
                handler_arguments = {**arguments, "session_id": ctx.session_id}
        bound = spec.timeout_s
        if deadline_s is not None:
            bound = float(deadline_s) if bound is None else min(float(bound), float(deadline_s))
        if bound is not None:
            bound = max(0.0, bound)
        output, failure, timed_out = self._invoke(spec, handler_arguments, bound, started)
        if timed_out:
            return self._result(
                call,
                ToolOutcome.TIMEOUT,
                started,
                error=f"{spec.name}: exceeded its time limit of {bound:g}s and was stopped",
                code="tool_timeout",
                arguments=arguments,
            )
        if failure is not None:
            if isinstance(failure, TimeoutError):
                return self._result(call, ToolOutcome.TIMEOUT, started, error=str(failure), code="tool_timeout")
            if isinstance(failure, Exception):
                return self._result(
                    call,
                    ToolOutcome.ERROR,
                    started,
                    error=f"{type(failure).__name__}: {failure}",
                    code="tool_execution_failed",
                )
            raise failure  # a BaseException (e.g. KeyboardInterrupt) is not a tool failure
        if not isinstance(output, dict):
            return self._result(
                call,
                ToolOutcome.ERROR,
                started,
                error="tool returned a non-object result",
                code="tool_bad_output",
            )
        return self._result(call, ToolOutcome.OK, started, output=output, arguments=arguments)

    @staticmethod
    def _invoke(
        spec: ToolSpec, arguments: dict[str, Any], bound: float | None, started: float
    ) -> tuple[Any, BaseException | None, bool]:
        """Run a handler under a wall-clock bound.

        Returns ``(output, failure, timed_out)``; exceptions are captured and
        reclassified by the caller so a threaded handler classifies exactly
        like an inline one.

        What "stopping" means, honestly, per tool kind - Python threads
        cannot be killed safely, and this runtime does not pretend otherwise:

        * subprocess-backed tools (the shell tool): the handler reads the
          deadline from ``current_tool_deadline`` and its process group is
          SIGKILLed at the bound - the work really stops, children included.
        * in-process Python handlers: the runtime stops WAITING at the
          bound, records a timeout, and discards the late result when the
          abandoned daemon thread eventually returns. The thread itself is
          not (and cannot safely be) killed; a handler that must be
          hard-stoppable belongs behind a subprocess or must poll
          ``current_tool_deadline`` cooperatively.

        With no bound at all the handler runs inline, exactly as before.
        """
        if bound is None:
            try:
                return spec.handler(arguments), None, False
            except BaseException as exc:  # noqa: BLE001 - reclassified by the caller
                return None, exc, False
        box: dict[str, Any] = {}

        def target() -> None:
            # Set inside the worker thread: a fresh thread starts with an
            # empty context, so the deadline can never leak to the caller.
            token = current_tool_deadline.set(started + bound)
            try:
                box["output"] = spec.handler(arguments)
            except BaseException as exc:  # noqa: BLE001 - reclassified by the caller
                box["error"] = exc
            finally:
                current_tool_deadline.reset(token)

        thread = threading.Thread(target=target, name=f"sphinx-tool-{spec.name}", daemon=True)
        thread.start()
        thread.join(bound)
        if thread.is_alive():
            return None, None, True
        return box.get("output"), box.get("error"), False

    @staticmethod
    def _result(
        call: ToolCall,
        outcome: ToolOutcome,
        started: float,
        *,
        output: dict[str, Any] | None = None,
        error: str | None = None,
        code: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> ToolResult:
        return ToolResult(
            call_id=call.call_id,
            tool=call.tool,
            outcome=outcome,
            output=output or {},
            error=error,
            error_code=code,
            duration_ms=int((time.monotonic() - started) * 1000),
            arguments=dict(arguments or {}),
        )
