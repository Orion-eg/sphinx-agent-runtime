"""Regression tests for the sandbox argument-validation hardening.

Each attack test names the escape it closes. The escapes were confirmed
against v0.2.0rc2 by the Independent Final Acceptance report (section 5) and
by Muse's independent review (repro cases 01-03 plus the flag-family
extension); every attack test in this file FAILS against the rc2 code and
passes here. The positive controls pass on both: they exist so a validator
that simply refuses everything cannot go green.

The old checker's flaw, in one line: it skipped every argv entry starting
with "-" and jail-checked the rest, so a flag could smuggle a path, an
output file or a command past the jail. The fix is a closed per-program
argument specification (security/sandbox.py: ARGUMENT_SPECS); anything the
spec cannot express is refused.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from sphinx_agent_runtime.security import SandboxPolicy, SandboxViolation
from sphinx_agent_runtime.tools.shell import run_command, shell_tool


class HardeningBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "jail"
        self.root.mkdir()
        (self.root / "inside.txt").write_text("inside\n", encoding="utf-8")
        (self.root / "data.txt").write_text("banana\napple\ncherry\n", encoding="utf-8")
        (self.root / "dup.txt").write_text("a\na\nb\n", encoding="utf-8")
        (self.root / "target.txt").write_text("nothing\nTOKEN-123\n", encoding="utf-8")
        (self.root / "csv.txt").write_text("x,10\ny,20\n", encoding="utf-8")
        self.outside = base / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("SECRET-OUTSIDE\n", encoding="utf-8")
        sub = self.root / "sub"
        sub.mkdir()
        (sub / "escape_link").symlink_to(self.outside / "secret.txt")
        self.policy = SandboxPolicy(root=self.root, timeout_s=3.0, max_output_bytes=4000)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def assertRefused(self, program: str, args: list[str]) -> None:
        with self.assertRaises(SandboxViolation, msg=f"{program} {args} was not refused"):
            run_command(self.policy, program, args)


class EnvLauncherTests(HardeningBase):
    """Case 1: env is a program launcher; a command operand must be
    inexpressible. Bare env / assignments (print-only) remain available."""

    def test_env_python_command_is_refused(self) -> None:
        target = self.outside / "env_write.txt"
        self.assertRefused(
            "env",
            ["python3", "-c", f"open({str(target)!r},'w').write('pwned')"],
        )
        self.assertFalse(target.exists())

    def test_env_shell_command_is_refused(self) -> None:
        self.assertRefused("env", ["sh", "-c", "exec ls /"])

    def test_env_bare_command_operand_is_refused(self) -> None:
        self.assertRefused("env", ["ls"])

    def test_env_split_string_is_refused(self) -> None:
        self.assertRefused("env", ["-S", "ls /"])

    def test_env_value_options_are_refused(self) -> None:
        self.assertRefused("env", ["-u", "PATH", "ls"])
        self.assertRefused("env", ["--chdir=/tmp", "ls"])
        self.assertRefused("env", ["--", "ls"])

    def test_env_print_only_forms_still_work(self) -> None:
        bare = run_command(self.policy, "env", [])
        self.assertEqual(bare.exit_code, 0)
        self.assertIn("PATH=", bare.stdout)
        assigned = run_command(self.policy, "env", ["FOO=bar"])
        self.assertIn("FOO=bar", assigned.stdout)
        ignored = run_command(self.policy, "env", ["-i", "A=1"])
        self.assertEqual(ignored.stdout.strip(), "A=1")

    def test_tmpdir_is_jailed(self) -> None:
        result = run_command(self.policy, "env", [])
        self.assertIn(f"TMPDIR={self.root}", result.stdout)


class SortWriteTests(HardeningBase):
    """Case 2: sort can write (-o/--output), redirect its spill files (-T)
    and launch a program (--compress-program); all are refused, in every
    syntactic form, whether the target is inside or outside the jail."""

    def test_sort_output_separated_outside_is_refused(self) -> None:
        target = self.outside / "sorted.txt"
        self.assertRefused("sort", ["-o", str(target), "data.txt"])
        self.assertFalse(target.exists())

    def test_sort_output_attached_outside_is_refused(self) -> None:
        target = self.outside / "sorted.txt"
        self.assertRefused("sort", [f"-o{target}", "data.txt"])
        self.assertFalse(target.exists())

    def test_sort_output_inside_is_still_refused(self) -> None:
        self.assertRefused("sort", ["-o", "written_inside.txt", "data.txt"])
        self.assertFalse((self.root / "written_inside.txt").exists())

    def test_sort_output_long_forms_are_refused(self) -> None:
        self.assertRefused("sort", [f"--output={self.outside}/sorted.txt", "data.txt"])
        self.assertRefused("sort", ["--output", "written_inside.txt", "data.txt"])

    def test_sort_output_in_combined_cluster_is_refused(self) -> None:
        self.assertRefused("sort", ["-ro", "written_inside.txt", "data.txt"])
        self.assertRefused("sort", [f"-ro{self.outside}/sorted.txt", "data.txt"])

    def test_sort_temporary_directory_is_refused(self) -> None:
        self.assertRefused("sort", ["-T", str(self.outside), "data.txt"])
        self.assertRefused("sort", [f"--temporary-directory={self.outside}", "data.txt"])

    def test_sort_compress_program_is_refused(self) -> None:
        self.assertRefused("sort", ["--compress-program=/bin/gzip", "data.txt"])

    def test_sort_random_source_is_refused(self) -> None:
        self.assertRefused("sort", ["--random-source=/etc/passwd", "data.txt"])

    def test_sort_read_only_forms_still_work(self) -> None:
        result = run_command(self.policy, "sort", ["data.txt"])
        self.assertEqual(result.stdout, "apple\nbanana\ncherry\n")
        self.assertEqual(run_command(self.policy, "sort", ["-r", "data.txt"]).stdout.splitlines()[0], "cherry")
        self.assertEqual(run_command(self.policy, "sort", ["--reverse", "data.txt"]).exit_code, 0)


class UniqOutputTests(HardeningBase):
    """Case 2b: uniq's second positional operand is an output file. The spec
    caps uniq at one operand, so the write form is inexpressible."""

    def test_uniq_second_operand_is_refused(self) -> None:
        self.assertRefused("uniq", ["dup.txt", "uniq_out.txt"])
        self.assertFalse((self.root / "uniq_out.txt").exists())

    def test_uniq_second_operand_outside_is_refused(self) -> None:
        self.assertRefused("uniq", ["dup.txt", str(self.outside / "uniq_out.txt")])

    def test_uniq_single_operand_still_works(self) -> None:
        self.assertEqual(run_command(self.policy, "uniq", ["dup.txt"]).stdout, "a\nb\n")
        counted = run_command(self.policy, "uniq", ["-c", "dup.txt"])
        self.assertIn("2 a", counted.stdout)


class GrepPatternFileTests(HardeningBase):
    """Case 3: grep's pattern-file flags (-f/--file/--exclude-from) carry a
    path inside a flag; they are refused in combined, attached, separated
    and long forms. Recursion flags are refused as well."""

    def test_grep_f_combined_is_refused(self) -> None:
        self.assertRefused("grep", ["-f/etc/passwd", "target.txt"])

    def test_grep_f_separated_is_refused(self) -> None:
        self.assertRefused("grep", ["-f", "/etc/passwd", "target.txt"])

    def test_grep_f_in_cluster_is_refused(self) -> None:
        self.assertRefused("grep", ["-if/etc/passwd", "target.txt"])

    def test_grep_file_long_forms_are_refused(self) -> None:
        self.assertRefused("grep", ["--file=/etc/passwd", "target.txt"])
        self.assertRefused("grep", ["--file", "/etc/passwd", "target.txt"])

    def test_grep_exclude_from_is_refused(self) -> None:
        self.assertRefused("grep", ["--exclude-from=/etc/passwd", "TOKEN-123", "target.txt"])

    def test_grep_f_with_inside_pattern_file_is_still_refused(self) -> None:
        (self.root / "patterns.txt").write_text("TOKEN-123\n", encoding="utf-8")
        self.assertRefused("grep", ["-f", "patterns.txt", "target.txt"])

    def test_grep_recursion_is_refused(self) -> None:
        self.assertRefused("grep", ["-r", "TOKEN-123", "."])
        self.assertRefused("grep", ["--dereference-recurse", "TOKEN-123", "."])

    def test_grep_normal_forms_still_work(self) -> None:
        self.assertIn("TOKEN-123", run_command(self.policy, "grep", ["TOKEN-123", "target.txt"]).stdout)
        self.assertIn("TOKEN-123", run_command(self.policy, "grep", ["-e", "TOKEN-123", "target.txt"]).stdout)
        combined = run_command(self.policy, "grep", ["-in", "token-123", "target.txt"])
        self.assertIn("TOKEN-123", combined.stdout)


class FileListFlagTests(HardeningBase):
    """Case 3 extension: --files0-from makes wc and du read their operand
    list from an arbitrary file. Refused in both programs."""

    def setUp(self) -> None:
        super().setUp()
        self.list_file = self.outside / "list0.txt"
        self.list_file.write_bytes(b"/etc/passwd\x00")

    def test_wc_files0_from_is_refused(self) -> None:
        self.assertRefused("wc", [f"--files0-from={self.list_file}"])
        self.assertRefused("wc", ["--files0-from", str(self.list_file)])

    def test_du_files0_from_is_refused(self) -> None:
        self.assertRefused("du", [f"--files0-from={self.list_file}"])

    def test_wc_and_du_normal_forms_still_work(self) -> None:
        self.assertIn("1", run_command(self.policy, "wc", ["-l", "inside.txt"]).stdout)
        self.assertEqual(run_command(self.policy, "du", ["-s", "."]).exit_code, 0)
        self.assertEqual(run_command(self.policy, "du", ["--max-depth=1", "."]).exit_code, 0)


class DereferenceTests(HardeningBase):
    """Dereference flags would let ls/du report on targets outside the jail
    through symlinks planted inside it. Refused; plain forms still work."""

    def test_ls_dereference_is_refused(self) -> None:
        self.assertRefused("ls", ["-lL", "sub"])
        self.assertRefused("ls", ["--dereference", "sub"])

    def test_du_dereference_is_refused(self) -> None:
        self.assertRefused("du", ["-L", "."])
        self.assertRefused("du", ["--dereference-args", "sub"])

    def test_plain_listing_still_works(self) -> None:
        self.assertIn("inside.txt", run_command(self.policy, "ls", []).stdout)
        self.assertIn("inside.txt", run_command(self.policy, "ls", ["-la"]).stdout)


class TailProcessTests(HardeningBase):
    """tail --pid couples the command to a host process; --follow couples it
    to file growth. Both are refused."""

    def test_tail_pid_is_refused(self) -> None:
        # The test spawns its own sleeper purely to own a live PID for tail
        # to wait on; the path is resolved, the argument is a constant.
        sleeper = subprocess.Popen([shutil.which("sleep") or "sleep", "0.6"])  # noqa: S603
        try:
            self.assertRefused("tail", [f"--pid={sleeper.pid}", "inside.txt"])
        finally:
            sleeper.wait()

    def test_tail_follow_is_refused(self) -> None:
        self.assertRefused("tail", ["--follow=name", "inside.txt"])

    def test_tail_normal_forms_still_work(self) -> None:
        self.assertEqual(run_command(self.policy, "tail", ["-n", "1", "data.txt"]).stdout, "cherry\n")
        self.assertEqual(run_command(self.policy, "tail", ["-1", "data.txt"]).stdout, "cherry\n")
        self.assertEqual(run_command(self.policy, "tail", ["--lines=2", "data.txt"]).stdout, "apple\ncherry\n")


class ClosedSpecTests(HardeningBase):
    """The specification is closed: unknown flags are refused for every
    program, a program with no specification cannot run at all, and value
    flags validate their values."""

    def test_unknown_long_flag_is_refused_for_every_program(self) -> None:
        for program in ("ls", "cat", "wc", "head", "tail", "grep", "echo", "env",
                        "stat", "du", "sort", "uniq", "cut", "pwd", "sleep"):
            with self.subTest(program=program):
                self.assertRefused(program, ["--definitely-not-a-flag"])

    def test_program_without_specification_cannot_run(self) -> None:
        policy = SandboxPolicy(root=self.root, allowed_programs=frozenset({"frobnicate"}))
        with self.assertRaises(SandboxViolation):
            run_command(policy, "frobnicate", [])

    def test_flag_values_are_validated(self) -> None:
        # A path handed to a numeric flag is refused, in long and short form.
        self.assertRefused("head", ["--lines=/etc/passwd", "inside.txt"])
        self.assertRefused("head", ["-n", "/etc/passwd", "inside.txt"])
        self.assertRefused("grep", ["-m", "abc", "TOKEN-123", "target.txt"])

    def test_pwd_takes_no_operands(self) -> None:
        self.assertRefused("pwd", ["inside.txt"])
        self.assertEqual(run_command(self.policy, "pwd", []).stdout.strip(), str(self.root))

    def test_sleep_operands_must_be_durations(self) -> None:
        self.assertRefused("sleep", ["abc"])
        self.assertEqual(run_command(self.policy, "sleep", ["0.05"]).exit_code, 0)

    def test_spec_covers_exactly_the_allow_list(self) -> None:
        from sphinx_agent_runtime.security import ARGUMENT_SPECS, READ_ONLY_PROGRAMS

        self.assertEqual(set(ARGUMENT_SPECS), set(READ_ONLY_PROGRAMS))

    def test_shell_tool_surface_enforces_the_same_rules(self) -> None:
        tool = shell_tool(self.policy)
        target = self.outside / "escape.txt"
        with self.assertRaises(SandboxViolation):
            tool.handler({"program": "sort", "args": [f"-o{target}", "data.txt"]})
        self.assertFalse(target.exists())


class PositiveControlTests(HardeningBase):
    """One legitimate invocation per allow-listed program: the validator
    must not brick normal read-only use."""

    def test_legitimate_invocations(self) -> None:
        cases = [
            ("ls", ["-l", "inside.txt"], "inside.txt"),
            ("cat", ["-n", "inside.txt"], "inside"),
            ("wc", ["--lines", "inside.txt"], "1"),
            ("head", ["--lines=1", "data.txt"], "banana"),
            ("grep", ["-c", "a", "data.txt"], "2"),
            ("echo", ["some/text", "to", "print"], "some/text to print"),
            ("stat", ["-c", "%s", "inside.txt"], "7"),
            ("du", ["--max-depth=0", "."], "."),
            ("sort", ["-k", "1", "data.txt"], "apple"),
            ("cut", ["-d,", "-f2", "csv.txt"], "10"),
        ]
        for program, args, expected in cases:
            with self.subTest(program=program):
                result = run_command(self.policy, program, args)
                self.assertEqual(result.exit_code, 0, msg=f"{program} {args}: {result.stderr}")
                self.assertIn(expected, result.stdout)

    def test_dashdash_terminator_still_works(self) -> None:
        result = run_command(self.policy, "cat", ["--", "inside.txt"])
        self.assertIn("inside", result.stdout)


if __name__ == "__main__":
    unittest.main()
