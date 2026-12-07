"""Documentation audit + executable docs (acceptance case 11, completed).

Three gates, each naming what it prevents:

* EventEmissionTests - architecture.md listed `step.started`,
  `step.refused` and `plan.repaired` as events the runtime writes; the
  code never emitted them. They are now emitted where the thing genuinely
  happens (a step begins, a step is refused, the planner's repair round
  produced the plan), and these tests pin the emission.
* DocsAuditTests - the text contradictions of case 11 (test counts,
  `plan_invalid`, "Plans are static", retry defaults, the wheel filename,
  the fingerprint path, the missing audit-orion.md link) are corrected,
  and these tests fail if any of them drift back - including a cross-check
  that every event architecture.md names exists in the source, and that
  every stated test count equals the suite's real size.
* DocsExecutionTests - every python block in README.md, docs/quickstart.md
  and docs/providers.md that is presented as runnable is extracted and
  executed, in document order, in a prepared namespace (the `provider` /
  `key` the prose establishes). Real-model blocks run against a loopback
  OpenAI-compatible server that answers like a model, so the documented
  code path - construction, planning, tool call, verification - executes
  for real; only the network leg is local. This harness is what caught
  the README/quickstart examples calling OpenAICompatibleProvider without
  its required `name` argument (fixed in the docs; every code call site
  passes one, and the router keys providers by name, so the parameter is
  deliberately not defaulted in code).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import sphinx_agent_runtime
from sphinx_agent_runtime import (
    AgentRuntime,
    NotesStore,
    RunStatus,
    ScriptedProvider,
    ToolSpec,
    builtin_tools,
)
from sphinx_agent_runtime.errors import ConfigurationError
from sphinx_agent_runtime.providers import ModelRouter

from .helpers import fast_retry, plan_json, step
from .test_front_door import extract_python_blocks

FAST = fast_retry(max_attempts=1)
ROOT = Path(__file__).resolve().parent.parent

PLAN_JSON = plan_json(
    [step("notes.add", {"title": "note", "body": "written by the model"}, description="save the note")]
)


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _suite_test_count() -> int:
    loader = unittest.TestLoader()
    suite = loader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
    return suite.countTestCases()


# ---------------------------------------------------------------------------
# Event emission
# ---------------------------------------------------------------------------


def _runtime(script: list[object], notes: NotesStore, **kwargs: Any) -> AgentRuntime:
    return AgentRuntime(
        router=ModelRouter(providers=[ScriptedProvider(script=script)], policy=FAST),
        tools=kwargs.pop("tools", builtin_tools(notes)),
        retry=FAST,
        **kwargs,
    )


class EventEmissionTests(unittest.TestCase):
    def test_step_started_brackets_each_executed_step(self) -> None:
        notes = NotesStore()
        plan = plan_json([step("notes.add", {"title": "t"}), step("notes.count", {})])
        rt = _runtime([plan], notes)
        run = rt.run("two steps", session_id="s1", allow_writes=True)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        types = [e.type for e in rt.events(run.run_id)]
        self.assertEqual(types.count("step.started"), 2)
        self.assertEqual(types.count("step.finished"), 2)
        self.assertLess(types.index("step.started"), types.index("step.finished"))

    def test_step_refused_is_emitted_for_a_refusal(self) -> None:
        notes = NotesStore()
        plan = plan_json([step("notes.add", {"title": "t"})])
        rt = _runtime([plan], notes)
        run = rt.run("write without permission", session_id="s1", allow_writes=False)
        self.assertEqual(run.status, RunStatus.FAILED)
        events = rt.events(run.run_id)
        refused = [e for e in events if e.type == "step.refused"]
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0].detail.get("error_code"), "not_authorized")
        self.assertNotIn("status", refused[0].detail)
        # The shipped consumer's count (step.finished carries the status)
        # still sees exactly one refusal.
        self.assertEqual(len([e for e in events if e.detail.get("status") == "refused"]), 1)

    def test_plan_repaired_is_emitted_after_a_repair_round(self) -> None:
        notes = NotesStore()
        bad = plan_json([step("no.such.tool", {})])
        good = plan_json([step("notes.count", {})])
        rt = _runtime([bad, good], notes)
        run = rt.run("count", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertTrue(run.plan.repaired)
        self.assertIn("plan.repaired", [e.type for e in rt.events(run.run_id)])

    def test_plan_repaired_is_not_emitted_for_a_first_try_plan(self) -> None:
        notes = NotesStore()
        rt = _runtime([plan_json([step("notes.count", {})])], notes)
        run = rt.run("count", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertFalse(run.plan.repaired)
        self.assertNotIn("plan.repaired", [e.type for e in rt.events(run.run_id)])

    def test_plan_repaired_is_emitted_on_a_repaired_replan(self) -> None:
        def boom(_args: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("always fails")

        fail_spec = ToolSpec(
            name="always.fail",
            description="fails at execution",
            input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            handler=boom,
        )
        notes = NotesStore()
        script = [
            plan_json([step("always.fail", {})]),
            plan_json([step("no.such.tool", {})]),
            plan_json([step("notes.count", {})]),
        ]
        rt = _runtime(script, notes, tools=[*builtin_tools(notes), fail_spec], max_replans=1)
        run = rt.run("recover", session_id="s1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        types = [e.type for e in rt.events(run.run_id)]
        self.assertIn("plan.replanned", types)
        self.assertIn("plan.repaired", types)

    def test_the_repaired_flag_survives_a_store_round_trip(self) -> None:
        from sphinx_agent_runtime import SqliteRunStore

        notes = NotesStore()
        bad = plan_json([step("no.such.tool", {})])
        good = plan_json([step("notes.count", {})])
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteRunStore(Path(tmp) / "runs.db")
            rt = _runtime([bad, good], notes, store=store)
            run = rt.run("count", session_id="s1")
            back = store.get(run.run_id)
            store.close()
        self.assertTrue(back.plan.repaired)


# ---------------------------------------------------------------------------
# Text audit
# ---------------------------------------------------------------------------


class DocsAuditTests(unittest.TestCase):
    def test_no_document_names_the_nonexistent_plan_invalid_code(self) -> None:
        for rel in ["README.md", "docs/quickstart.md", "docs/tools.md"]:
            self.assertNotIn("plan_invalid", _read(rel), rel)

    def test_no_document_repeats_the_case_11_contradictions(self) -> None:
        self.assertNotIn("44 tests", _read("docs/quickstart.md"))
        architecture = _read("docs/architecture.md")
        self.assertNotIn("Plans are static", architecture)
        self.assertNotIn("5s..300s", architecture)
        self.assertIn("0.5s..8s", architecture)

    def test_readme_points_at_the_shipped_fingerprint_and_artifacts(self) -> None:
        readme = _read("README.md")
        self.assertIn("evidence/fingerprint.json", readme)
        self.assertNotIn("release/fingerprint.json", readme)
        self.assertNotIn("audit-orion", readme)
        version = sphinx_agent_runtime.__version__
        self.assertIn(f"sphinx_agent_runtime-{version}-py3-none-any.whl", readme)
        self.assertIn(f"sphinx_agent_runtime-{version}.tar.gz", readme)

    def test_version_strings_agree(self) -> None:
        pyproject = _read("pyproject.toml")
        match = re.search(r'^version = "([^"]+)"', pyproject, flags=re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), sphinx_agent_runtime.__version__)

    def test_every_event_architecture_names_is_emitted_in_the_source(self) -> None:
        architecture = _read("docs/architecture.md")
        section = architecture.split("## Events", 1)[1].split("##", 1)[0]
        named = sorted(set(re.findall(r"`([a-z]+\.[a-z_]+)`", section)))
        self.assertGreaterEqual(len(named), 10)
        source = "\n".join(
            p.read_text(encoding="utf-8") for p in (ROOT / "src").rglob("*.py")
        )
        for name in named:
            self.assertIn(f'"{name}"', source, f"architecture.md names event {name} that no code emits")

    def test_stated_test_counts_equal_the_real_suite_size(self) -> None:
        count = _suite_test_count()
        patterns = {
            "README.md": [r"tests-(\d+)%20passing", r"(\d+) tests, 8 executable", r"# (\d+) tests"],
            "docs/quickstart.md": [r"# (\d+) tests"],
            "docs/limits.md": [r"(\d+) tests exist"],
            "docs/release-checklist.md": [r"\((\d+) tests\)"],
        }
        for rel, pats in patterns.items():
            text = _read(rel)
            for pat in pats:
                match = re.search(pat, text)
                self.assertIsNotNone(match, f"{rel}: no count matching {pat!r}")
                self.assertEqual(int(match.group(1)), count, f"{rel}: stated count != suite size")


# ---------------------------------------------------------------------------
# Executable docs
# ---------------------------------------------------------------------------


class _LoopbackModelHandler(BaseHTTPRequestHandler):
    """Answers chat-completions requests the way a model would."""

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's name
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = json.dumps(
            {
                "id": "chatcmpl-loopback",
                "model": "loopback-1",
                "choices": [{"message": {"role": "assistant", "content": PLAN_JSON}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


class DocsExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackModelHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.loopback_url = f"http://127.0.0.1:{cls.server.server_address[1]}/v1"
        cls.real_provider = sphinx_agent_runtime.OpenAICompatibleProvider

        def loopback_factory(**kwargs: Any) -> Any:
            kwargs["base_url"] = cls.loopback_url
            return cls.real_provider(**kwargs)

        cls.loopback_factory = staticmethod(loopback_factory)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        sphinx_agent_runtime.OpenAICompatibleProvider = self.loopback_factory
        self.tmp = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)

    def tearDown(self) -> None:
        sphinx_agent_runtime.OpenAICompatibleProvider = self.real_provider
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def _exec(self, block: str, namespace: dict[str, Any], label: str) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            exec(compile(block, label, "exec"), namespace)  # noqa: S102 - executing the docs is the test

    def test_readme_example_runs_and_succeeds(self) -> None:
        blocks = extract_python_blocks(_read("README.md"))
        self.assertEqual(len(blocks), 1)
        namespace: dict[str, Any] = {}
        self._exec(blocks[0], namespace, "README.md block 1")
        run = namespace["run"]
        self.assertEqual(run.status.value, "succeeded")
        self.assertIn("verified evidence", run.summary)

    def test_quickstart_blocks_run_in_document_order(self) -> None:
        blocks = extract_python_blocks(_read("docs/quickstart.md"))
        self.assertEqual(len(blocks), 7)
        namespace: dict[str, Any] = {
            "provider": ScriptedProvider(responder=lambda _request: PLAN_JSON),
        }
        for index, block in enumerate(blocks[:-1]):
            self._exec(block, namespace, f"docs/quickstart.md block {index + 1}")
            if index == 0:
                # Section 4's own-goal run, against the loopback model.
                self.assertEqual(namespace["run"].status.value, "succeeded")
        # Section 7's block creates its own workspace directory; remove it.
        shutil.rmtree(namespace["workspace"], ignore_errors=True)
        # Section 10 is a configuration template: its placeholder DSN must
        # stop at the documented boundary (missing extra, or a connection
        # failure against a real driver) - never at a doc/API mismatch.
        with self.assertRaises(Exception) as ctx:  # noqa: B017 - the type is asserted below
            self._exec(blocks[-1], namespace, "docs/quickstart.md block 7")
        exc = ctx.exception
        self.assertTrue(
            isinstance(exc, ConfigurationError) or type(exc).__name__ == "OperationalError",
            f"section 10 failed at the wrong boundary: {type(exc).__name__}: {exc}",
        )

    def test_providers_blocks_run(self) -> None:
        blocks = extract_python_blocks(_read("docs/providers.md"))
        self.assertEqual(len(blocks), 2)
        namespace: dict[str, Any] = {"key": "sk-loopback-test"}
        for index, block in enumerate(blocks):
            self._exec(block, namespace, f"docs/providers.md block {index + 1}")
        self.assertIn("router", namespace)
        self.assertIn("MyProvider", namespace)


if __name__ == "__main__":
    unittest.main()
