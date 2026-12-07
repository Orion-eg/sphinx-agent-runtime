from __future__ import annotations

import unittest

from sphinx_agent_runtime import (
    AllProvidersFailedError,
    ModelRouter,
    ProviderAuthError,
    ProviderQuotaError,
    ProviderRateLimitError,
    ProviderRequest,
    ProviderTransientError,
    ScriptedProvider,
)
from sphinx_agent_runtime.providers.base import classify_status
from sphinx_agent_runtime.types import Message

from .helpers import fast_retry


def _req() -> ProviderRequest:
    return ProviderRequest(messages=(Message("user", "hi"),))


class ClassifyStatusTests(unittest.TestCase):
    def test_maps_statuses_to_the_retry_taxonomy(self) -> None:
        self.assertIsInstance(classify_status(401, ""), ProviderAuthError)
        self.assertIsInstance(classify_status(402, ""), ProviderQuotaError)
        self.assertIsInstance(classify_status(429, ""), ProviderRateLimitError)
        self.assertIsInstance(classify_status(503, ""), ProviderTransientError)
        self.assertIsInstance(classify_status(429, "insufficient_quota"), ProviderQuotaError)

    def test_rate_limit_body_wins_over_plain_400(self) -> None:
        self.assertIsInstance(classify_status(400, "rate limit reached"), ProviderRateLimitError)


class RouterTests(unittest.TestCase):
    def test_first_provider_answers(self) -> None:
        a = ScriptedProvider(name="a", script=["from a"])
        b = ScriptedProvider(name="b", script=["from b"])
        router = ModelRouter(providers=[a, b], policy=fast_retry())
        self.assertEqual(router.complete(_req()).text, "from a")
        self.assertEqual(b.calls, [])

    def test_transient_failure_retries_then_succeeds(self) -> None:
        a = ScriptedProvider(name="a", script=[ProviderTransientError("blip"), "second try"])
        router = ModelRouter(providers=[a], policy=fast_retry())
        self.assertEqual(router.complete(_req()).text, "second try")
        self.assertEqual(len(a.calls), 2)

    def test_failover_to_second_provider_when_first_is_down(self) -> None:
        a = ScriptedProvider(name="a", script=[ProviderTransientError("down"), ProviderTransientError("down"), ProviderTransientError("down")])
        b = ScriptedProvider(name="b", script=["from b"])
        router = ModelRouter(providers=[a, b], policy=fast_retry())
        self.assertEqual(router.complete(_req()).text, "from b")
        self.assertEqual([x.provider for x in router.attempts], ["a", "a", "a", "b"])

    def test_auth_error_cools_the_provider_and_skips_it_next_time(self) -> None:
        a = ScriptedProvider(name="a", script=[ProviderAuthError("bad key")])
        b = ScriptedProvider(name="b", script=["from b", "from b"])
        now = [1000.0]
        router = ModelRouter(providers=[a, b], policy=fast_retry(), cooldown_s=60, clock=lambda: now[0])
        router.complete(_req())
        self.assertIn("a", router.cooling())
        router.complete(_req())
        self.assertEqual(len(a.calls), 1, "cooling provider must not be called again")
        self.assertEqual(len(b.calls), 2)

    def test_all_providers_down_raises_and_keeps_attempts(self) -> None:
        a = ScriptedProvider(name="a", fail_times=10)
        b = ScriptedProvider(name="b", fail_times=10)
        router = ModelRouter(providers=[a, b], policy=fast_retry(max_attempts=2))
        with self.assertRaises(AllProvidersFailedError) as ctx:
            router.complete(_req())
        self.assertIn("a#", str(ctx.exception))
        self.assertIn("b#", str(ctx.exception))
        self.assertEqual(len(router.attempts), 4)

    def test_router_rejects_duplicate_provider_names(self) -> None:
        with self.assertRaises(ValueError):
            ModelRouter(providers=[ScriptedProvider(name="x"), ScriptedProvider(name="x")])
