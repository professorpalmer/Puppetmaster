from __future__ import annotations

import unittest

from puppetmaster.adapters import cursor as c
from puppetmaster.models import Task


def _task() -> Task:
    return Task(job_id="j", role="r", instruction="i")


class EvidenceNullEntryTests(unittest.TestCase):

    def test_only_null_evidence_uses_adapter_fallback(self) -> None:
        art = c.cursor_artifact_from_item(
            _task(), "w", {"type": "finding", "claim": "x", "evidence": [None]}, adapter="codex"
        )
        self.assertEqual(art.evidence, ["adapter:codex"])


class ConfidenceNonFiniteTests(unittest.TestCase):

    def test_finite_confidence_keeps_clamp(self) -> None:
        self.assertEqual(c._confidence(-3), 0.0)
        self.assertEqual(c._confidence(7), 1.0)
        self.assertEqual(c._confidence("0.4"), 0.4)
        self.assertEqual(c._confidence("bad"), 0.75)



if __name__ == "__main__":
    unittest.main()
