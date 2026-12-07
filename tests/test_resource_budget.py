"""The sandbox's per-call process budget on a shared machine (N6).

``RLIMIT_NPROC`` is counted per real user id, not per process group, so a bare
budget of 16 stops an allow-listed program from creating its first thread on
any box where the uid already holds more than 16 tasks - a shared server, a
laptop with a browser open. ``security.sandbox.process_limit`` translates the
budget into "what this uid holds now, plus the budget", which keeps the bound
on what one tool call can spawn and removes the dependency on unrelated
processes.

Both halves are tested here: a busy uid still runs ``sort`` and ``du``, and a
child under the same limit still cannot spawn a burst.
"""

from __future__ import annotations

import os
import resource
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from sphinx_agent_runtime.security.sandbox import (
    PROCESS_LIMIT_MARGIN,
    SandboxPolicy,
    process_limit,
    user_task_count,
)
from sphinx_agent_runtime.tools.shell import run_command


def busy_threads(count: int, stop: threading.Event) -> list[threading.Thread]:
    """Hold ``count`` extra tasks under this uid, the way an unrelated service does."""
    threads = []
    for _ in range(count):
        thread = threading.Thread(target=stop.wait, daemon=True)
        thread.start()
        threads.append(thread)
    return threads


class BusyUserTests(unittest.TestCase):
    """The failure the acceptance report found on the server, as a test."""

    def test_sort_and_du_still_run_when_the_uid_is_busy(self) -> None:
        stop = threading.Event()
        threads = busy_threads(64, stop)
        self.addCleanup(stop.set)
        tmp = Path(tempfile.mkdtemp(prefix="sphinx-busy-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "data.txt").write_text("banana\napple\ncherry\n", encoding="utf-8")
        policy = SandboxPolicy(root=tmp)
        # The precondition that made this fail on the server: the uid holds far
        # more tasks than the per-call budget.
        self.assertGreater(user_task_count(), policy.max_processes)

        sorted_out = run_command(policy, "sort", ["data.txt"])
        self.assertEqual(sorted_out.exit_code, 0, sorted_out.stderr)
        self.assertEqual(sorted_out.stdout, "apple\nbanana\ncherry\n")

        du = run_command(policy, "du", ["-s", "."])
        self.assertEqual(du.exit_code, 0, du.stderr)

        stop.set()
        for thread in threads:
            thread.join(timeout=5)

    def test_limit_is_the_uid_count_plus_the_budget(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="sphinx-limit-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        policy = SandboxPolicy(root=tmp, max_processes=12)
        limits = {res: (soft, hard) for res, soft, hard in policy.limits()}
        soft, hard = limits[resource.RLIMIT_NPROC]
        self.assertEqual(soft, hard)
        self.assertGreaterEqual(soft, user_task_count() + 12)
        self.assertLessEqual(soft, user_task_count() + 12 + PROCESS_LIMIT_MARGIN)
        self.assertEqual(process_limit(12), soft)


class BurstTests(unittest.TestCase):
    """The budget still bounds what the sandboxed child can spawn."""

    @unittest.skipUnless(hasattr(os, "fork") and os.getuid() != 0, "requires POSIX non-root; RLIMIT_NPROC is ignored for root")
    def test_a_child_under_the_limit_cannot_spawn_a_burst(self) -> None:
        budget = 8
        limit = process_limit(budget)
        pid = os.fork()
        if pid == 0:  # pragma: no cover - child
            code = 0
            try:
                resource.setrlimit(resource.RLIMIT_NPROC, (limit, limit))
                spawned = 0
                for _ in range(200):
                    try:
                        child = os.fork()
                    except OSError:
                        break
                    if child == 0:  # grandchild: hold one task briefly, then leave
                        time.sleep(1.5)
                        os._exit(0)
                    spawned += 1
                code = spawned
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        spawned = os.WEXITSTATUS(status)
        # At most the budget plus the margin; 200 would mean no limit applied.
        self.assertLessEqual(spawned, budget + PROCESS_LIMIT_MARGIN + 1)
        self.assertGreaterEqual(spawned, 1)
