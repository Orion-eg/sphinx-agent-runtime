"""Timeout and wall-clock budget enforcement (acceptance cases 8 and 9).

Each test names the failure it prevents:

* case 8 - ``ToolSpec.timeout_s`` was declared but never enforced: a tool
  with ``timeout_s=0.5`` whose handler slept 2.0s ran to completion and
  reported ok. The registry now runs the handler in a bounded worker thread
  and records a TIMEOUT at the bound.
* case 9 - the wall-clock Budget was only checked at spend points *before*
  a call: a 2.0s tool under a 0.5s budget produced a successful run that
  took 2.0s. The executor now passes the budget's remaining time as the
  tool's bound and re-checks the deadline after the step, so the run fails
  with ``budget_wall_clock`` instead of succeeding late.

What "stopping" means is per tool kind, and the tests reflect it honestly:
a subprocess (shell tool) is killed at the bound - process group included;
an in-process Python handler cannot be force-killed, so the runtime stops
waiting, records the timeout, and discards the late result.
"""

from __future__ import annotations

import dataclasses
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sphinx_agent_runtime import (
    AgentRuntime,
    Budget,
    ModelRouter,
    RunStatus,
    ScriptedProvider,
    ToolCall,
    ToolContext,
    ToolOutcome,
    ToolRegistry,
    ToolSpec,
    VerificationResult,
)
from sphinx_agent_runtime.errors import BudgetExceededError
from sphinx_agent_runtime.security.sandbox import SandboxPolicy, SandboxViolation
from sphinx_agent_runtime.tools.base import current_tool_deadline
from sphinx_agent_runtime.tools.shell import run_command, shell_tool

from .helpers import fast_retry, plan_json, step

FAST = fast_retry(max_attempts=1)
CTX = ToolContext(session_id="s1", run_id="r1", allow_writes=True)


def sleeper_spec(name: str, seconds: float, *, timeout_s: float, **kwargs: Any) -> ToolSpec:
    def handler(_args: dict[str, Any]) -> dict[str, Any]:
        time.sleep(seconds)
        return {"slept": seconds}

    return ToolSpec(
        name=name,
        description=f"sleeps {seconds}s",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        handler=handler,
        timeout_s=timeout_s,
        **kwargs,
    )


class ToolTimeoutTests(unittest.TestCase):
    """Acceptance case 8, at the registry where the timeout is declared."""

    def test_tool_is_stopped_at_its_declared_timeout(self) -> None:
        registry = ToolRegistry([sleeper_spec("slow.tool", 2.0, timeout_s=0.5)])
        started = time.monotonic()
        result = registry.execute(ToolCall(tool="slow.tool", arguments={}), CTX)
        elapsed = time.monotonic() - started
        self.assertIs(result.outcome, ToolOutcome.TIMEOUT)
        self.assertEqual(result.error_code, "tool_timeout")
        self.assertFalse(result.ok)
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertLess(elapsed, 1.5)  # bounded: it did NOT run the full 2.0s
        self.assertGreaterEqual(result.duration_ms, 400)

    def test_fast_tool_within_its_timeout_is_unaffected(self) -> None:
        registry = ToolRegistry([sleeper_spec("fast.tool", 0.05, timeout_s=2.0)])
        result = registry.execute(ToolCall(tool="fast.tool", arguments={}), CTX)
        self.assertTrue(result.ok)
        self.assertEqual(result.output, {"slept": 0.05})

    def test_late_result_is_discarded(self) -> None:
        finished: list[bool] = []

        def handler(_args: dict[str, Any]) -> dict[str, Any]:
            time.sleep(0.8)
            finished.append(True)
            return {"late": True}

        spec = ToolSpec(
            name="late.tool",
            description="finishes after its timeout",
            input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            handler=handler,
            timeout_s=0.3,
        )
        result = ToolRegistry([spec]).execute(ToolCall(tool="late.tool", arguments={}), CTX)
        self.assertIs(result.outcome, ToolOutcome.TIMEOUT)
        time.sleep(0.9)  # let the abandoned thread actually finish
        self.assertEqual(finished, [True])  # it ran - Python threads cannot be killed
        self.assertIs(result.outcome, ToolOutcome.TIMEOUT)  # but its result was never used
        self.assertEqual(result.output, {})

    def test_handler_exceptions_still_classify_as_before(self) -> None:
        def boom(_args: dict[str, Any]) -> dict[str, Any]:
            raise ValueError("bad things")

        def slow_boom(_args: dict[str, Any]) -> dict[str, Any]:
            raise TimeoutError("handler's own timeout")

        schema = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
        registry = ToolRegistry(
            [
                ToolSpec(name="boom.tool", description="raises", input_schema=schema, handler=boom, timeout_s=2.0),
                ToolSpec(name="slow.tool", description="raises TimeoutError", input_schema=schema, handler=slow_boom, timeout_s=2.0),
            ]
        )
        error = registry.execute(ToolCall(tool="boom.tool", arguments={}), CTX)
        self.assertIs(error.outcome, ToolOutcome.ERROR)
        self.assertEqual(error.error_code, "tool_execution_failed")
        timeout = registry.execute(ToolCall(tool="slow.tool", arguments={}), CTX)
        self.assertIs(timeout.outcome, ToolOutcome.TIMEOUT)
        self.assertEqual(timeout.error_code, "tool_timeout")

    def test_caller_deadline_tightens_the_bound(self) -> None:
        registry = ToolRegistry([sleeper_spec("slow.tool", 2.0, timeout_s=10.0)])
        started = time.monotonic()
        result = registry.execute(ToolCall(tool="slow.tool", arguments={}), CTX, deadline_s=0.4)
        elapsed = time.monotonic() - started
        self.assertIs(result.outcome, ToolOutcome.TIMEOUT)
        self.assertLess(elapsed, 1.5)


class ShellToolKillTests(unittest.TestCase):
    """Subprocess tools are really killed at the bound, children included."""

    def setUp(self) -> None:
        self.policy = SandboxPolicy(root=Path(tempfile.mkdtemp()))

    def test_run_command_honours_the_callers_deadline(self) -> None:
        token = current_tool_deadline.set(time.monotonic() + 0.3)
        try:
            started = time.monotonic()
            with self.assertRaises(SandboxViolation):
                run_command(self.policy, "sleep", ["2"])  # policy limit is 5s
            elapsed = time.monotonic() - started
        finally:
            current_tool_deadline.reset(token)
        self.assertLess(elapsed, 1.5)  # killed at ~0.3s, not the policy's 5s

    def test_shell_tool_through_the_registry_is_bounded(self) -> None:
        spec = dataclasses.replace(shell_tool(self.policy), timeout_s=0.5)
        registry = ToolRegistry([spec])
        started = time.monotonic()
        result = registry.execute(
            ToolCall(tool="shell.read", arguments={"program": "sleep", "args": ["19"]}), CTX
        )
        elapsed = time.monotonic() - started
        self.assertFalse(result.ok)
        self.assertIn(result.outcome, (ToolOutcome.TIMEOUT, ToolOutcome.ERROR))
        self.assertLess(elapsed, 2.0)
        # The process group was killed: no 'sleep 19' may outlive the call.
        # The pattern is anchored - an unanchored one also matches unrelated
        # command lines that merely contain the substring (e.g. 'sleep 190').
        deadline = time.monotonic() + 3.0
        remaining = ["leftover"]
        while time.monotonic() < deadline:
            probe = subprocess.run(
                ["pgrep", "-f", "^sleep 19$"], capture_output=True, text=True  # noqa: S607 - pgrep via PATH, test-only probe
            )
            remaining = [line for line in probe.stdout.splitlines() if line.strip()]
            if not remaining:
                break
            time.sleep(0.1)
        self.assertEqual(remaining, [])


class RetryRuleTests(unittest.TestCase):
    """A timed-out tool obeys the existing retry rule, unchanged."""

    def _runtime(self, spec: ToolSpec, *, attempts: int) -> AgentRuntime:
        return AgentRuntime(
            router=ModelRouter(
                providers=[ScriptedProvider(script=[plan_json([step(spec.name)])])],
                policy=fast_retry(max_attempts=1),
            ),
            tools=[spec],
            retry=fast_retry(max_attempts=attempts),
            max_replans=0,
        )

    def test_timed_out_write_without_idempotency_is_not_retried(self) -> None:
        calls = {"n": 0}

        def handler(_args: dict[str, Any]) -> dict[str, Any]:
            calls["n"] += 1
            time.sleep(1.0)
            return {"ok": True}

        spec = ToolSpec(
            name="slow.write",
            description="slow write",
            input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            handler=handler,
            side_effects=True,
            idempotent=False,
            timeout_s=0.3,
            verifier=lambda _a, _o: VerificationResult(True, "t", "ok"),
        )
        run = self._runtime(spec, attempts=3).run("slow write", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(calls["n"], 1)  # the timeout was NOT retried into a second write

    def test_timed_out_read_is_retried_and_can_succeed(self) -> None:
        calls = {"n": 0}

        def handler(_args: dict[str, Any]) -> dict[str, Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                time.sleep(1.0)
            return {"ok": True}

        spec = sleeper_spec("flaky.read", 0.0, timeout_s=0.3)
        spec = dataclasses.replace(spec, handler=handler)
        run = self._runtime(spec, attempts=2).run("flaky read", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(calls["n"], 2)


class BudgetDuringToolTests(unittest.TestCase):
    """Acceptance case 9: the wall-clock budget binds DURING a tool."""

    def test_budget_unit_api(self) -> None:
        budget = Budget(max_wall_seconds=0.2)
        self.assertGreater(budget.remaining_s(), 0.0)
        time.sleep(0.3)
        self.assertEqual(budget.remaining_s(), 0.0)
        with self.assertRaises(BudgetExceededError) as caught:
            budget.check_deadline()
        self.assertEqual(caught.exception.code, "budget_wall_clock")

    def test_tool_overrunning_the_budget_fails_the_run_with_the_budget_code(self) -> None:
        spec = sleeper_spec("slow.tool", 2.0, timeout_s=10.0)
        rt = AgentRuntime(
            router=ModelRouter(
                providers=[ScriptedProvider(script=[plan_json([step("slow.tool")])])], policy=FAST
            ),
            tools=[spec],
            retry=FAST,
            budget=Budget(max_wall_seconds=0.5),
            max_replans=0,
        )
        started = time.monotonic()
        run = rt.run("slow work", session_id="s1")
        elapsed = time.monotonic() - started
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertEqual(run.error_code, "budget_wall_clock")
        self.assertLess(elapsed, 1.8)  # cut at ~0.5s, not the tool's 2.0s
        self.assertIs(run.steps[-1].result.outcome, ToolOutcome.TIMEOUT)

    def test_tool_within_the_budget_still_succeeds(self) -> None:
        spec = sleeper_spec("quick.tool", 0.1, timeout_s=10.0)
        rt = AgentRuntime(
            router=ModelRouter(
                providers=[ScriptedProvider(script=[plan_json([step("quick.tool")])])], policy=FAST
            ),
            tools=[spec],
            retry=FAST,
            budget=Budget(max_wall_seconds=5.0),
            max_replans=0,
        )
        run = rt.run("quick work", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)


if __name__ == "__main__":
    unittest.main()
