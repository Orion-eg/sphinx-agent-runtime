"""Provider total deadline (Muse review finding: the slow-drip hole).

Each test names the failure it prevents: the OpenAI-compatible adapter
passed ``request.timeout_s`` to urllib as a PER-SOCKET-OPERATION timeout.
A server that drips one small chunk every fraction of a second resets that
timeout with every chunk, so a call declared as "1 second" was held open
for over 4 seconds in the review probe - and could be held indefinitely.

The adapter now treats ``timeout_s`` as a TOTAL deadline: the body is read
in chunks, the socket timeout is re-armed to the remaining time before each
chunk, and the deadline is checked between chunks. The router additionally
clamps each attempt's deadline to the run budget's remaining wall time.

All servers are loopback stubs (127.0.0.1, ephemeral port) - no external
network. The misbehaving behaviours are FINITE (they stop after ~8s) so
that on the unfixed tree these tests fail by their assertions instead of
hanging the suite.
"""

from __future__ import annotations

import http.server
import json
import threading
import time
import unittest
from typing import Any

from sphinx_agent_runtime import (
    AgentRuntime,
    Budget,
    ModelRouter,
    OpenAICompatibleProvider,
    ProviderRequest,
    RunStatus,
)
from sphinx_agent_runtime.errors import ProviderTransientError
from sphinx_agent_runtime.types import Message

from .helpers import fast_retry

FAST = fast_retry(max_attempts=1)

GOOD = {
    "id": "stub-1",
    "model": "stub-model",
    "choices": [{"message": {"role": "assistant", "content": "hello from stub"}}],
    "usage": {"total_tokens": 3},
}
GOOD_BODY = json.dumps(GOOD).encode()


class _StubHandler(http.server.BaseHTTPRequestHandler):
    """Behaviour is chosen per server instance via ``server.behavior``."""

    def log_message(self, *_args: Any) -> None:  # keep test output clean
        pass

    def _send_json(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        behavior = getattr(self.server, "behavior", "ok")
        try:
            if behavior == "ok":
                self._send_json(GOOD_BODY)
            elif behavior == "slow_ok":
                time.sleep(0.2)
                self._send_json(GOOD_BODY)
            elif behavior == "slow_headers":
                time.sleep(1.5)
                self._send_json(GOOD_BODY)
            elif behavior == "silent":
                time.sleep(8)  # accept, then say nothing for far too long
            elif behavior == "drip":
                # One small chunk every 0.15s: every individual socket wait
                # is short, so a per-operation timeout never fires.
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(GOOD_BODY) * 100))
                self.end_headers()
                stop = time.monotonic() + 8
                while time.monotonic() < stop:
                    self.wfile.write(GOOD_BODY[:16])
                    self.wfile.flush()
                    time.sleep(0.15)
            elif behavior == "stall":
                # Half a body, then silence: the response starts fine and
                # stops in the middle.
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(GOOD_BODY)))
                self.end_headers()
                self.wfile.write(GOOD_BODY[: len(GOOD_BODY) // 2])
                self.wfile.flush()
                time.sleep(8)
            else:  # pragma: no cover - a typo in a test should be loud
                raise AssertionError(f"unknown stub behavior {behavior!r}")
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client hung up at its deadline; that is the point


class _StubServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    behavior = "ok"


def start_stub(behavior: str) -> tuple[_StubServer, str]:
    server = _StubServer(("127.0.0.1", 0), _StubHandler)
    server.behavior = behavior
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def provider_for(url: str, name: str = "stub") -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(name=name, base_url=url, api_key="test-key", model="stub-model")


def request(timeout_s: float) -> ProviderRequest:
    return ProviderRequest(messages=(Message("user", "hi"),), timeout_s=timeout_s)


class TotalDeadlineTests(unittest.TestCase):
    def test_slow_drip_is_cut_at_the_total_deadline(self) -> None:
        server, url = start_stub("drip")
        try:
            started = time.monotonic()
            with self.assertRaises(ProviderTransientError):
                provider_for(url).complete(request(0.6))
            elapsed = time.monotonic() - started
        finally:
            server.shutdown()
        self.assertGreaterEqual(elapsed, 0.4)  # it waited for the deadline, not an instant error
        self.assertLess(elapsed, 3.0)  # and not the drip's 8s

    def test_silent_server_is_cut_at_the_deadline(self) -> None:
        server, url = start_stub("silent")
        try:
            started = time.monotonic()
            with self.assertRaises(ProviderTransientError):
                provider_for(url).complete(request(0.6))
            elapsed = time.monotonic() - started
        finally:
            server.shutdown()
        self.assertLess(elapsed, 3.0)

    def test_mid_response_stall_is_cut_at_the_deadline(self) -> None:
        server, url = start_stub("stall")
        try:
            started = time.monotonic()
            with self.assertRaises(ProviderTransientError):
                provider_for(url).complete(request(0.6))
            elapsed = time.monotonic() - started
        finally:
            server.shutdown()
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertLess(elapsed, 3.0)

    def test_response_arriving_after_the_deadline_is_refused(self) -> None:
        server, url = start_stub("slow_headers")
        try:
            started = time.monotonic()
            with self.assertRaises(ProviderTransientError):
                provider_for(url).complete(request(0.6))
            elapsed = time.monotonic() - started
        finally:
            server.shutdown()
        self.assertLess(elapsed, 3.0)

    def test_slow_but_within_deadline_succeeds(self) -> None:
        server, url = start_stub("slow_ok")
        try:
            completion = provider_for(url).complete(request(3.0))
        finally:
            server.shutdown()
        self.assertEqual(completion.text, "hello from stub")
        self.assertEqual(completion.provider, "stub")


class FailoverAfterTimeoutTests(unittest.TestCase):
    def test_router_moves_to_the_next_provider_after_a_timeout(self) -> None:
        drip_server, drip_url = start_stub("drip")
        ok_server, ok_url = start_stub("ok")
        try:
            router = ModelRouter(
                providers=[provider_for(drip_url, "drippy"), provider_for(ok_url, "healthy")],
                policy=FAST,
            )
            started = time.monotonic()
            completion = router.complete(request(0.6))
            elapsed = time.monotonic() - started
        finally:
            drip_server.shutdown()
            ok_server.shutdown()
        self.assertEqual(completion.provider, "healthy")
        self.assertEqual(completion.text, "hello from stub")
        self.assertLess(elapsed, 3.0)
        self.assertEqual([a.provider for a in router.attempts], ["drippy", "healthy"])
        self.assertFalse(router.attempts[0].ok)
        self.assertTrue(router.attempts[1].ok)


class BudgetClampsProviderDeadlineTests(unittest.TestCase):
    def test_run_budget_bounds_the_planner_call(self) -> None:
        # The planner asks for a 30s provider timeout; the run's wall budget
        # is 0.6s. Without the router clamp the drip would hold the call for
        # the stub's full 8s (and a real drip, indefinitely).
        server, url = start_stub("drip")
        try:
            rt = AgentRuntime(
                router=ModelRouter(providers=[provider_for(url)], policy=FAST),
                tools=[],
                retry=FAST,
                budget=Budget(max_wall_seconds=0.6),
            )
            started = time.monotonic()
            run = rt.run("anything", session_id="s1")
            elapsed = time.monotonic() - started
        finally:
            server.shutdown()
        self.assertEqual(run.status, RunStatus.FAILED)
        self.assertLess(elapsed, 5.0)


if __name__ == "__main__":
    unittest.main()
