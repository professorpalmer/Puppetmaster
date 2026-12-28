from __future__ import annotations

import unittest

from puppetmaster.acceptance_criteria import (
    MAX_CRITERION_CHARS,
    criterion_status_records,
)


def _rows(criteria, reported):
    rows = criterion_status_records(criteria, reported)
    return [(r["criterion"], r["status"], r["evidence"]) for r in rows]


class ReportedMarkerEchoTests(unittest.TestCase):

    def test_long_echo_matches_cut_criterion(self) -> None:
        text = "x" * (MAX_CRITERION_CHARS + 50)
        self.assertEqual(
            _rows(
                [text],
                [{"criterion": "- " + text, "status": "passed", "evidence": "ok"}],
            ),
            [("x" * MAX_CRITERION_CHARS, "passed", "ok")],
        )


if __name__ == "__main__":
    unittest.main()
