from __future__ import annotations

import unittest

from sphinx_agent_runtime import NotesStore, ToolCall, ToolContext, ToolRegistry, ToolSpec, builtin_tools
from sphinx_agent_runtime.types import ToolOutcome


def _ctx(**kwargs) -> ToolContext:
    base = {"session_id": "s1", "run_id": "r1"}
    base.update(kwargs)
    return ToolContext(**base)


class ValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = ToolRegistry(builtin_tools(NotesStore()))

    def test_rejects_unknown_argument(self) -> None:
        result = self.registry.execute(
            ToolCall("notes.add", {"session_id": "s1", "title": "t", "nope": 1}), _ctx(allow_writes=True)
        )
        self.assertIs(result.outcome, ToolOutcome.ERROR)
        self.assertEqual(result.error_code, "tool_input_invalid")

    def test_rejects_missing_required_argument(self) -> None:
        result = self.registry.execute(ToolCall("notes.add", {"session_id": "s1"}), _ctx(allow_writes=True))
        self.assertEqual(result.error_code, "tool_input_invalid")

    def test_applies_defaults(self) -> None:
        result = self.registry.execute(
            ToolCall("notes.add", {"session_id": "s1", "title": "t"}), _ctx(allow_writes=True)
        )
        self.assertIs(result.outcome, ToolOutcome.OK)


class AuthorisationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = ToolRegistry(builtin_tools(NotesStore()))

    def test_write_refused_when_writes_disabled(self) -> None:
        result = self.registry.execute(ToolCall("notes.add", {"session_id": "s1", "title": "t"}), _ctx())
        self.assertIs(result.outcome, ToolOutcome.REFUSED)
        self.assertEqual(result.error_code, "not_authorized")

    def test_approval_gate(self) -> None:
        spec = ToolSpec(
            name="danger.publish",
            description="needs approval",
            input_schema={"type": "object", "properties": {}},
            handler=lambda _a: {"ok": True},
            side_effects=True,
            requires_approval=True,
        )
        registry = ToolRegistry([spec])
        refused = registry.execute(ToolCall("danger.publish", {}), _ctx(allow_writes=True))
        self.assertEqual(refused.error_code, "approval_required")
        allowed = registry.execute(
            ToolCall("danger.publish", {}), _ctx(allow_writes=True, approved=frozenset({"danger.publish"}))
        )
        self.assertIs(allowed.outcome, ToolOutcome.OK)

    def test_unknown_tool_is_refused_not_crashed(self) -> None:
        result = self.registry.execute(ToolCall("nope", {}), _ctx(allow_writes=True))
        self.assertIs(result.outcome, ToolOutcome.REFUSED)
        self.assertEqual(result.error_code, "unknown_tool")


class FailureIsolationTests(unittest.TestCase):
    def test_handler_exception_becomes_error_result(self) -> None:
        def boom(_args):
            raise RuntimeError("kaboom")

        registry = ToolRegistry(
            [
                ToolSpec(
                    name="x.boom",
                    description="raises",
                    input_schema={"type": "object", "properties": {}},
                    handler=boom,
                )
            ]
        )
        result = registry.execute(ToolCall("x.boom", {}), _ctx())
        self.assertIs(result.outcome, ToolOutcome.ERROR)
        self.assertIn("kaboom", result.error or "")
