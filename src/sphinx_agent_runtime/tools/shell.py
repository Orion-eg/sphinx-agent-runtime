"""A shell tool that cannot be talked into running a shell.

Design rules, each with a test in tests/test_sandbox.py:

* argv only - there is no shell, so ``;``, ``|``, ``$(...)`` and backticks are
  ordinary characters, not syntax;
* the program must be a bare name from a read-only allow-list, so ``/bin/sh``,
  ``python3`` and ``rm`` are refused before anything starts;
* every argument is validated against a closed per-program specification:
  flags are parsed in combined, attached and ``--flag=value`` forms, path
  operands are resolved inside the jail, flags whose value is a path or an
  output file are refused outright, and a second ``uniq`` operand (its output
  file) is refused - so ``/etc/passwd``, ``../../etc/passwd``, a symlink
  pointing outside, ``sort -oFILE`` and ``grep -f/etc/passwd`` all fail;
* the child gets a minimal environment (no inherited secrets), CPU, memory,
  file-size, descriptor and process limits, and a wall-clock timeout;
* output is capped, and the process group is killed on timeout or flood.

What this is not: a container. A read-only program that has its own network
code path could still use it. docs/security.md says so explicitly.
"""

from __future__ import annotations

import contextlib
import os
import signal

# subprocess is the point of this module; B404 is accepted with the mitigations below.
import subprocess  # nosec B404
import threading
import time
from dataclasses import dataclass
from typing import Any

from ..security.sandbox import READ_ONLY_PROGRAMS, SandboxPolicy, SandboxViolation, validate_arguments
from .base import ToolSpec, current_tool_deadline

SHELL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "program": {"type": "string", "maxLength": 40},
        "args": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 200}},
        "timeout_s": {"type": "number", "minimum": 0.1, "maximum": 10},
    },
    "required": ["program"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class ShellResult:
    program: str
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    truncated: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "program": self.program,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_s": round(self.duration_s, 3),
            "truncated": self.truncated,
        }


def _child_setup(policy: SandboxPolicy) -> Any:  # pragma: no cover - runs in the child
    def setup() -> None:
        os.setsid()
        for res, soft, hard in policy.limits():
            # A limit we cannot set must not crash the child; the others still apply.
            with contextlib.suppress(Exception):
                import resource

                resource.setrlimit(res, (soft, hard))

    return setup


def _kill(proc: subprocess.Popen) -> None:  # pragma: no cover - signal path
    with contextlib.suppress(Exception):
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=1)


def run_command(policy: SandboxPolicy, program: str, args: list[str], timeout_s: float | None = None) -> ShellResult:
    """Run one allow-listed program inside the jail."""
    policy.check_program(program)
    # Every argument is validated against the program's closed specification
    # (security/sandbox.py): flags are parsed - combined, attached and
    # --flag=value forms alike - path operands and path-valued flags are
    # jail-checked, and anything the spec cannot express is refused. The old
    # model ("skip whatever starts with '-'") let flags smuggle paths and
    # output files past the jail; see tests/test_sandbox_hardening.py.
    # Arguments are passed through unchanged so patterns keep working.
    validate_arguments(policy, program, args)
    checked = list(args)

    limit = min(timeout_s or policy.timeout_s, policy.timeout_s)
    # The registry's bound for this call (ToolSpec.timeout_s, possibly
    # tightened by the run budget) is tighter than the sandbox policy's own
    # limit whenever the two differ: clamp to it, so the process group is
    # killed AT the registry's deadline instead of outliving it in a thread
    # the runtime has already stopped waiting for.
    deadline = current_tool_deadline.get()
    if deadline is not None:
        limit = min(limit, max(0.0, deadline - time.monotonic()))
    started = time.monotonic()
    # argv list, allow-listed program, no shell, jailed cwd, limits applied in the child.
    proc = subprocess.Popen(  # noqa: S603  # nosec B603
        [program, *checked],
        cwd=str(policy.root),
        # TMPDIR is jailed too: a program that spills temporary files (sort)
        # must spill them inside the jail, not into the host's /tmp.
        env=dict(policy.env, HOME=str(policy.root), TMPDIR=str(policy.root)),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        preexec_fn=_child_setup(policy),
        close_fds=True,
    )

    # Drain both pipes in threads so a silent child cannot block the timeout
    # check, and so a flooding child cannot grow our memory without bound.
    out = bytearray()
    err = bytearray()
    state = {"truncated": False}

    def drain(stream: Any, sink: bytearray) -> None:
        while True:
            chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
            if not chunk:
                return
            room = policy.max_output_bytes - len(sink)
            if room > 0:
                sink += chunk[:room]
            if len(chunk) > room:
                state["truncated"] = True

    readers = [
        threading.Thread(target=drain, args=(proc.stdout, out), daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, err), daemon=True),
    ]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        while proc.poll() is None:
            if time.monotonic() - started > limit:
                timed_out = True
                _kill(proc)
                break
            time.sleep(0.005)
    finally:
        if proc.poll() is None:
            _kill(proc)
    for reader in readers:
        reader.join(timeout=1.0)
    for stream in (proc.stdout, proc.stderr):
        if stream:
            # The reader thread may have closed it already.
            with contextlib.suppress(Exception):
                stream.close()
    duration = time.monotonic() - started
    result = ShellResult(
        program=program,
        exit_code=proc.returncode if proc.returncode is not None else -1,
        stdout=bytes(out[: policy.max_output_bytes]).decode("utf-8", "replace"),
        stderr=bytes(err[: policy.max_output_bytes]).decode("utf-8", "replace"),
        duration_s=duration,
        truncated=bool(state["truncated"]),
    )
    if timed_out:
        raise SandboxViolation(f"command exceeded {limit}s and was killed")
    return result


def shell_tool(policy: SandboxPolicy) -> ToolSpec:
    """Build the ``shell.read`` tool for one jail.

    Raises ``ValueError`` if the policy allows a program that can write: those
    belong in a dedicated tool with a verifier, not in a generic shell.
    """
    unsafe = set(policy.allowed_programs) - READ_ONLY_PROGRAMS
    if unsafe:
        raise ValueError(
            "shell tool is read-only by design; these programs can change state and need "
            f"their own tool with a verifier: {sorted(unsafe)}"
        )

    def handler(args: dict[str, Any]) -> dict[str, Any]:
        result = run_command(policy, args["program"], list(args.get("args") or []), args.get("timeout_s"))
        if result.exit_code != 0 and not result.stdout:
            raise RuntimeError(f"{result.program} exited {result.exit_code}: {result.stderr.strip()[:300]}")
        return result.as_dict()

    return ToolSpec(
        name="shell.read",
        description=(
            "Run one read-only, allow-listed program inside the sandbox and return its output. "
            "argv only, no shell, paths confined to the sandbox root."
        ),
        input_schema=SHELL_SCHEMA,
        handler=handler,
        side_effects=False,
        requires_approval=False,
    )
