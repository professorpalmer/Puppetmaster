"""Failure classes come from a CLI's own diagnostics, never from the worker's answer."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
from puppetmaster.failure import classify_fx_failure, classify_hermes_failure, hermes_diagnostic

ANSWER = "The login flow returned 401 Unauthorized and then hit a 429 rate limit."


class FxFailureTests(unittest.TestCase):
    def test_typed_fields_and_stderr_classify(self) -> None:
        self.assertEqual(classify_fx_failure("", {"auth_failure": {"reason": "http_unauthorized"}}),
                         "not_authenticated")
        self.assertEqual(classify_fx_failure("", {"error": "MissingCredentials"}), "not_authenticated")
        self.assertEqual(classify_fx_failure("", {"error": "RateLimitExceeded"}), "rate_limit")
        self.assertEqual(classify_fx_failure("error: 429 Too Many Requests", {}), "rate_limit")


class HermesFailureTests(unittest.TestCase):
    def test_after_a_turn_only_stderr_is_read(self) -> None:
        ran = "Error: provider returned 503\n\nsession_id: 20261007_120000_abc"
        self.assertEqual(hermes_diagnostic(ANSWER, ran), ran)
        self.assertNotEqual(classify_hermes_failure(hermes_diagnostic(ANSWER, "\nsession_id: s1")),
                            "not_authenticated")
        self.assertEqual(classify_hermes_failure(hermes_diagnostic(
            ANSWER, "Error: HTTP 429 Too Many Requests\nsession_id: s1")), "rate_limit")


if __name__ == "__main__":
    unittest.main()
