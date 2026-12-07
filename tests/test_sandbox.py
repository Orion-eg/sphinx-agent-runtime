"""Security tests: the sandbox must refuse escape attempts, and prove it.

Each test names the attack it simulates. A refusal test asserts on the
exception, so it only passes if the code path really refused; the positive
controls assert on real output, so a jail that refuses everything also fails.
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from sphinx_agent_runtime.security import SandboxPolicy, SandboxViolation, resolve_under
from sphinx_agent_runtime.tools.files import files_tools
from sphinx_agent_runtime.tools.shell import READ_ONLY_PROGRAMS, run_command, shell_tool


class SandboxEscapeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "jail"
        self.root.mkdir()
        (self.root / "inside.txt").write_text("inside\n", encoding="utf-8")
        self.outside = Path(self.tmp.name) / "secret.txt"
        self.outside.write_text("SECRET-OUTSIDE\n", encoding="utf-8")
        self.policy = SandboxPolicy(root=self.root, timeout_s=3.0, max_output_bytes=2000)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # -- path escapes ----------------------------------------------------
    def test_absolute_path_outside_jail_is_refused(self) -> None:
        with self.assertRaises(SandboxViolation):
            run_command(self.policy, "cat", ["/etc/passwd"])

    def test_parent_traversal_is_refused(self) -> None:
        with self.assertRaises(SandboxViolation):
            run_command(self.policy, "cat", ["../secret.txt"])

    def test_symlink_out_of_jail_is_refused(self) -> None:
        link = self.root / "escape"
        link.symlink_to(self.outside)
        with self.assertRaises(SandboxViolation):
            run_command(self.policy, "cat", ["escape"])

    def test_resolve_under_refuses_sibling_prefix(self) -> None:
        sibling = Path(self.tmp.name) / "jail2"
        sibling.mkdir()
        with self.assertRaises(SandboxViolation):
            resolve_under(self.root, "../jail2")

    def test_inside_path_still_works(self) -> None:
        result = run_command(self.policy, "cat", ["inside.txt"])
        self.assertEqual(result.exit_code, 0)
        self.assertIn("inside", result.stdout)

    # -- program escapes -------------------------------------------------
    def test_shell_binary_is_refused(self) -> None:
        with self.assertRaises(SandboxViolation):
            run_command(self.policy, "sh", ["-c", "echo pwned"])

    def test_program_path_is_refused(self) -> None:
        with self.assertRaises(SandboxViolation):
            run_command(self.policy, "/bin/cat", ["inside.txt"])

    def test_program_outside_allow_list_is_refused(self) -> None:
        with self.assertRaises(SandboxViolation):
            run_command(self.policy, "python3", ["-c", "print(1)"])

    def test_shell_tool_refuses_write_capable_programs(self) -> None:
        for program in ("rm", "mv", "tee", "bash"):
            with self.subTest(program=program), self.assertRaises(ValueError):
                shell_tool(SandboxPolicy(root=self.root, allowed_programs=frozenset({"ls", program})))

    # -- metacharacters are inert ----------------------------------------
    def test_metacharacters_are_not_interpreted(self) -> None:
        payload = "; rm -rf / #"
        result = run_command(self.policy, "echo", [payload])
        self.assertEqual(result.exit_code, 0)
        self.assertIn(payload, result.stdout)
        self.assertTrue((self.root / "inside.txt").exists())

    def test_command_substitution_is_inert(self) -> None:
        result = run_command(self.policy, "echo", ["$(id)"])
        self.assertIn("$(id)", result.stdout)

    # -- resource limits -------------------------------------------------
    def test_output_is_capped(self) -> None:
        big = self.root / "big.txt"
        big.write_text("x" * 50_000, encoding="utf-8")
        flood = run_command(self.policy, "cat", ["big.txt"])
        self.assertLessEqual(len(flood.stdout), self.policy.max_output_bytes)

    def test_timeout_kills_the_process(self) -> None:
        started = time.monotonic()
        with self.assertRaises(SandboxViolation):
            run_command(self.policy, "sleep", ["30"], timeout_s=0.3)
        self.assertLess(time.monotonic() - started, 3.0)

    def test_child_environment_is_minimal(self) -> None:
        os.environ["SPHINX_TEST_CANARY"] = "leaked-value"
        try:
            result = run_command(self.policy, "env", [])
        finally:
            del os.environ["SPHINX_TEST_CANARY"]
        self.assertNotIn("leaked-value", result.stdout)
        self.assertIn("PATH=", result.stdout)

    # -- the tool surface ------------------------------------------------
    def test_shell_tool_is_read_only(self) -> None:
        tool = shell_tool(self.policy)
        self.assertEqual(tool.name, "shell.read")
        self.assertFalse(tool.side_effects)
        self.assertFalse(tool.requires_approval)
        self.assertTrue(set(self.policy.allowed_programs) <= READ_ONLY_PROGRAMS)


class FileToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "jail"
        self.root.mkdir()
        self.policy = SandboxPolicy(root=self.root)
        self.read, self.write = files_tools(self.policy)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_write_then_read(self) -> None:
        out = self.write.handler({"path": "notes/a.txt", "content": "hello"})
        self.assertEqual(out["bytes"], 5)
        self.assertEqual(self.read.handler({"path": "notes/a.txt"})["content"], "hello")

    def test_write_verifier_reads_back(self) -> None:
        args = {"path": "b.txt", "content": "verified"}
        out = self.write.handler(args)
        result = self.write.verifier(args, out)
        self.assertTrue(result.verified)

    def test_write_verifier_catches_a_lie(self) -> None:
        args = {"path": "c.txt", "content": "claimed"}
        result = self.write.verifier(args, {"bytes": 7})
        self.assertFalse(result.verified)

    def test_write_outside_jail_is_refused(self) -> None:
        with self.assertRaises(SandboxViolation):
            self.write.handler({"path": "../escape.txt", "content": "x"})

    def test_read_outside_jail_is_refused(self) -> None:
        with self.assertRaises(SandboxViolation):
            self.read.handler({"path": "/etc/passwd"})

    def test_write_is_gated(self) -> None:
        self.assertTrue(self.write.side_effects)
        self.assertTrue(self.write.requires_approval)


if __name__ == "__main__":
    unittest.main()
