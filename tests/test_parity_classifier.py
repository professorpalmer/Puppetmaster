"""Adapter parity: shared failure classification and live-probe verdicts."""
from __future__ import annotations

import unittest

from puppetmaster.failure import (
    BILLING_OR_QUOTA,
    MODEL_UNAVAILABLE,
    classify_provider_failure,
)


class ProviderFourXxTests(unittest.TestCase):
    """F54: direct-provider 4xx gets the same classes as the openai adapter."""

    def test_402_is_billing_or_quota(self) -> None:
        body = '{"error":{"message":"Insufficient credits"}}'
        self.assertEqual(classify_provider_failure("http_status:402", 402, body=body), BILLING_OR_QUOTA)

    def test_other_4xx_body_uses_shared_rules(self) -> None:
        body = ('{"detail":"The \'gpt-5.6-luna-pro\' model is not supported when '
                'using Codex with a ChatGPT account."}')
        self.assertEqual(classify_provider_failure("http_status:400", 400, body=body), MODEL_UNAVAILABLE)

    def test_unclassified_4xx_keeps_the_raw_reason(self) -> None:
        self.assertEqual(
            classify_provider_failure("http_status:400", 400, body='{"error":"bad field"}'),
            "http_status:400",
        )


class LiveProbeBlockingTests(unittest.TestCase):
    """F55: an explicit auth or rate-limit diagnosis blocks every adapter."""

    def test_logged_out_codex_blocks(self) -> None:
        from puppetmaster.preflight import live_probe

        result = live_probe("codex", "gpt-5.5", prober=lambda a, m: (1, "", "You are not logged in"))
        self.assertFalse(result.ok)
        self.assertIn("live_probe:auth", result.evidence)

    def test_hermes_uses_its_own_classifier(self) -> None:
        from puppetmaster.preflight import classify_live_probe

        self.assertEqual(
            classify_live_probe("hermes", 1, "No inference provider is configured"), "auth"
        )


if __name__ == "__main__":
    unittest.main()
