from __future__ import annotations

import unittest

from puppetmaster.rate_limit_headers import parse_rate_limit_headers

NOW = 1767225600.0  # 2026-01-01T00:00:00Z


class Rfc3339ResetTests(unittest.TestCase):
    def test_anthropic_rfc3339_reset_blocks_exhausted_window(self) -> None:
        snap = parse_rate_limit_headers(
            {
                "anthropic-ratelimit-requests-remaining": "0",
                "anthropic-ratelimit-requests-reset": "2026-01-01T00:01:00Z",
            },
            now=NOW,
        )
        self.assertIsNotNone(snap)
        self.assertEqual(snap.requests.reset_at, NOW + 60.0)
        self.assertEqual(snap.blocking_reset_at(now=NOW), NOW + 60.0)
        self.assertTrue(snap.is_exhausted(now=NOW))


if __name__ == "__main__":
    unittest.main()
