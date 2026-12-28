"""Deterministic tests for process-local provider circuit-breaker admission."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import os
import unittest
from unittest import mock

from puppetmaster.provider_circuit import (
    DEFAULT_FAILURE_THRESHOLD,
    ProviderCircuitBreaker,
    circuit_key,
    cooldown_seconds,
    failure_threshold,
    is_admission_blocked_error,
    reset_provider_circuit_breaker,
    resolve_circuit_key,
)
from puppetmaster.providers import AssistantTurn, ProviderError

class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

def _retryable(message: str = "boom") -> ProviderError:
    return ProviderError(message, reason="timeout")


def _auth_error() -> ProviderError:
    return ProviderError("401", reason="http_status:401", status=401, body="bad key")


class CircuitConfigTests(unittest.TestCase):
    def tearDown(self) -> None:
        for name in (
            "PUPPETMASTER_PROVIDER_CIRCUIT",
            "PUPPETMASTER_PROVIDER_CIRCUIT_THRESHOLD",
            "PUPPETMASTER_PROVIDER_CIRCUIT_COOLDOWN_SECONDS",
            "PUPPETMASTER_PROVIDER_CIRCUIT_MAX_BUCKETS",
            "PUPPETMASTER_PROVIDER_CIRCUIT_CLOSED_TTL_SECONDS",
        ):
            os.environ.pop(name, None)

    def test_threshold_and_cooldown_clamped(self) -> None:
        from puppetmaster.provider_circuit import (
            closed_bucket_ttl_seconds,
            max_buckets,
        )

        os.environ["PUPPETMASTER_PROVIDER_CIRCUIT_THRESHOLD"] = "0"
        self.assertEqual(failure_threshold(), 1)
        os.environ["PUPPETMASTER_PROVIDER_CIRCUIT_THRESHOLD"] = "999"
        self.assertEqual(failure_threshold(), 100)
        os.environ["PUPPETMASTER_PROVIDER_CIRCUIT_THRESHOLD"] = "nope"
        self.assertEqual(failure_threshold(), DEFAULT_FAILURE_THRESHOLD)
        os.environ["PUPPETMASTER_PROVIDER_CIRCUIT_COOLDOWN_SECONDS"] = "0.1"
        self.assertEqual(cooldown_seconds(), 1.0)
        os.environ["PUPPETMASTER_PROVIDER_CIRCUIT_COOLDOWN_SECONDS"] = "9999"
        self.assertEqual(cooldown_seconds(), 600.0)
        os.environ["PUPPETMASTER_PROVIDER_CIRCUIT_MAX_BUCKETS"] = "0"
        self.assertEqual(max_buckets(), 1)
        os.environ["PUPPETMASTER_PROVIDER_CIRCUIT_MAX_BUCKETS"] = "999999"
        self.assertEqual(max_buckets(), 10_000)
        os.environ["PUPPETMASTER_PROVIDER_CIRCUIT_CLOSED_TTL_SECONDS"] = "0.1"
        self.assertEqual(closed_bucket_ttl_seconds(), 1.0)
        os.environ["PUPPETMASTER_PROVIDER_CIRCUIT_CLOSED_TTL_SECONDS"] = "999999"
        self.assertEqual(closed_bucket_ttl_seconds(), 86_400.0)

class ProviderCircuitBreakerUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _FakeClock()
        self.breaker = ProviderCircuitBreaker(
            clock=self.clock, threshold=3, cooldown=10.0, enabled=True,
        )
        self.key = circuit_key("anthropic", "claude", base_url="https://api.anthropic.com")

    def test_half_open_non_qualifying_closes(self) -> None:
        for _ in range(3):
            self.breaker.before_call(self.key)
            self.breaker.record_failure(self.key, _retryable())
        self.clock.advance(10.0)
        self.breaker.before_call(self.key)
        self.breaker.record_failure(self.key, _auth_error())
        self.assertEqual(self.breaker.state_for(self.key), "closed")

    def test_success_resets_consecutive_failures(self) -> None:
        self.breaker.record_failure(self.key, _retryable())
        self.breaker.record_failure(self.key, _retryable())
        self.breaker.record_success(self.key)
        self.breaker.record_failure(self.key, _retryable())
        self.breaker.record_failure(self.key, _retryable())
        self.assertEqual(self.breaker.state_for(self.key), "closed")
        self.breaker.record_failure(self.key, _retryable())
        self.assertEqual(self.breaker.state_for(self.key), "open")

    def test_hard_cap_evicts_oldest_closed_preserves_open(self) -> None:
        breaker = ProviderCircuitBreaker(
            clock=self.clock,
            threshold=1,
            cooldown=10.0,
            enabled=True,
            max_buckets=3,
            closed_ttl=10_000.0,
        )
        closed_keys = [
            circuit_key("p", f"c{i}", base_url=f"https://c{i}.example")
            for i in range(2)
        ]
        for key in closed_keys:
            breaker.before_call(key)
            breaker.record_success(key)
            self.clock.advance(1.0)
        open_key = circuit_key("p", "open", base_url="https://open.example")
        breaker.before_call(open_key)
        breaker.record_failure(open_key, _retryable())
        self.assertEqual(breaker.state_for(open_key), "open")
        self.clock.advance(1.0)
        # Inserting a fourth distinct key must evict an oldest closed bucket,
        # never the open breaker that still gates admission.
        extra = circuit_key("p", "extra", base_url="https://extra.example")
        breaker.before_call(extra)
        self.assertLessEqual(breaker.bucket_count(), 3)
        self.assertEqual(breaker.state_for(open_key), "open")
        with self.assertRaises(ProviderError):
            breaker.before_call(open_key)
        # Key isolation: a different closed key is unaffected in behavior.
        other = circuit_key("openai", "gpt", base_url="https://api.openai.com")
        breaker.before_call(other)
        self.assertEqual(breaker.state_for(other), "closed")

    def test_half_open_survives_cap_pressure(self) -> None:
        breaker = ProviderCircuitBreaker(
            clock=self.clock,
            threshold=1,
            cooldown=5.0,
            enabled=True,
            max_buckets=2,
            closed_ttl=10_000.0,
        )
        hot = circuit_key("p", "hot", base_url="https://hot.example")
        breaker.before_call(hot)
        breaker.record_failure(hot, _retryable())
        self.clock.advance(5.0)
        breaker.before_call(hot)
        self.assertEqual(breaker.state_for(hot), "half_open")
        # Flood with new keys while probe is in flight.
        for i in range(5):
            key = circuit_key("p", f"flood{i}", base_url=f"https://f{i}.example")
            breaker.before_call(key)
            breaker.record_success(key)
            self.clock.advance(0.1)
        self.assertEqual(breaker.state_for(hot), "half_open")
        with self.assertRaises(ProviderError):
            breaker.before_call(hot)
        breaker.record_success(hot)
        self.assertEqual(breaker.state_for(hot), "closed")

class CircuitKeyTests(unittest.TestCase):
    def test_resolve_includes_provider_base_url(self) -> None:
        key = resolve_circuit_key("anthropic", "claude-sonnet")
        self.assertIn("anthropic", key)
        self.assertIn("claude-sonnet", key)
        self.assertIn("api.anthropic.com", key)


class ProviderCallCircuitIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _FakeClock()
        self.breaker = ProviderCircuitBreaker(
            clock=self.clock, threshold=2, cooldown=5.0, enabled=True,
        )
        reset_provider_circuit_breaker(self.breaker)

    def tearDown(self) -> None:
        reset_provider_circuit_breaker()
        os.environ.pop("PUPPETMASTER_PROVIDER_CIRCUIT", None)

    def _adapter(self):
        from puppetmaster.adapters.agentic import AgenticAdapter

        return AgenticAdapter()

    def test_provider_call_opens_and_blocks_then_recovers(self) -> None:
        from puppetmaster.adapters import agentic

        calls = {"n": 0}

        def flaky(*, provider, model, messages, tools, extra, timeout):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise ProviderError("timed out", reason="timeout")
            return AssistantTurn(text="ok")

        with mock.patch.object(agentic, "provider_chat", side_effect=flaky), \
                mock.patch("time.sleep", lambda *_: None):
            with self.assertRaises(ProviderError) as first:
                self._adapter()._provider_call(
                    provider="anthropic",
                    model="m",
                    messages=[],
                    tools=None,
                    extra={},
                    timeout=30,
                    max_retries=0,
                )
            self.assertEqual(first.exception.reason, "timeout")

            with self.assertRaises(ProviderError) as second:
                self._adapter()._provider_call(
                    provider="anthropic",
                    model="m",
                    messages=[],
                    tools=None,
                    extra={},
                    timeout=30,
                    max_retries=0,
                )
            self.assertEqual(second.exception.reason, "timeout")

            # Circuit open — admission blocks before dialing.
            with self.assertRaises(ProviderError) as blocked:
                self._adapter()._provider_call(
                    provider="anthropic",
                    model="m",
                    messages=[],
                    tools=None,
                    extra={},
                    timeout=30,
                    max_retries=0,
                )
            self.assertTrue(is_admission_blocked_error(blocked.exception))
            self.assertEqual(calls["n"], 2)

            self.clock.advance(5.0)
            turn = self._adapter()._provider_call(
                provider="anthropic",
                model="m",
                messages=[],
                tools=None,
                extra={},
                timeout=30,
                max_retries=0,
            )
        self.assertEqual(turn.text, "ok")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(self.breaker.state_for(resolve_circuit_key("anthropic", "m")), "closed")


if __name__ == "__main__":
    unittest.main()
