"""v1.22.32: local receipts overlay editorial capability_score.

Benton on #101 (issue stays closed): a stale editorial 90 must lose to a
live faster/higher-confidence sibling receipt. This is #28's later overlay,
not a new evidence OS. unittest only.
"""
from __future__ import annotations

import os
import sys
import unittest

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401


def _spec(**kwargs):
    from puppetmaster.model_registry import ModelSpec

    defaults = dict(
        adapter="codex",
        billing="plan",
        input_per_mtok_usd=0.0,
        output_per_mtok_usd=0.0,
    )
    defaults.update(kwargs)
    if "adapter_model_name" not in defaults:
        defaults["adapter_model_name"] = defaults["id"].split("/", 1)[-1]
    return ModelSpec(**defaults)


def _receipt(**kwargs):
    from puppetmaster.scorecards import LocalReceipt

    defaults = dict(
        adapter="codex",
        role="implement",
        success=True,
        elapsed_seconds=17.0,
        confidence=0.99,
        observed_at="2026-08-24T18:00:00+00:00",
    )
    defaults.update(kwargs)
    return LocalReceipt(**defaults)


def _signal(**kwargs):
    from puppetmaster.router import TaskSignals

    defaults = dict(instruction="implement a feature", role="implement")
    defaults.update(kwargs)
    return TaskSignals(**defaults)


class BentonEditorialNinetyTests(unittest.TestCase):
    def test_benton_editorial_90_loses_to_live_faster_higher_confidence_sibling_receipt(
        self,
    ) -> None:
        from puppetmaster.router import route_task

        gpt5 = _spec(id="codex/gpt-5", adapter_model_name="gpt-5", capability_score=90)
        luna = _spec(
            id="codex/gpt-5-6-luna",
            adapter_model_name="gpt-5.6-luna",
            capability_score=85,
        )
        receipts = [
            _receipt(
                registry_id=luna.id,
                elapsed_seconds=17.0,
                confidence=0.99,
                observed_at="2026-08-24T18:00:17+00:00",
            ),
            _receipt(
                registry_id=gpt5.id,
                elapsed_seconds=107.0,
                confidence=0.69,
                observed_at="2026-08-24T18:01:47+00:00",
            ),
            _receipt(
                registry_id=gpt5.id,
                elapsed_seconds=115.0,
                confidence=0.72,
                observed_at="2026-08-24T18:03:42+00:00",
            ),
            _receipt(
                registry_id=gpt5.id,
                elapsed_seconds=136.0,
                confidence=0.74,
                observed_at="2026-08-24T18:05:58+00:00",
            ),
            _receipt(
                registry_id=gpt5.id,
                elapsed_seconds=156.0,
                confidence=0.78,
                observed_at="2026-08-24T18:08:34+00:00",
            ),
        ]
        decision = route_task(
            _signal(),
            [gpt5, luna],
            policy="quality",
            local_receipts=receipts,
        )
        self.assertEqual(decision.model.id, luna.id)
        payload = decision.to_artifact_payload()
        self.assertEqual(payload["score_source"], "local_receipt")
        self.assertIn("local receipt", decision.reason)
        self.assertIn("17", decision.reason)
        self.assertIn("0.99", decision.reason)
        self.assertEqual(payload["score_provenance"]["source"], "local_receipt")
        self.assertEqual(payload["score_provenance"]["sample_count"], 1)
        self.assertEqual(payload["capability_score"], 85)
        rejected = {item["id"]: item["reason"] for item in payload["rejected"]}
        self.assertIn(gpt5.id, rejected)


class OverlayGuardrailTests(unittest.TestCase):

    def test_editorial_decays_when_newer_sibling_receipt_is_live(self) -> None:
        from puppetmaster.scorecards import resolve_score_authority

        gpt5 = _spec(id="codex/gpt-5", adapter_model_name="gpt-5", capability_score=90)
        luna = _spec(
            id="codex/gpt-5-6-luna",
            adapter_model_name="gpt-5.6-luna",
            capability_score=85,
        )
        receipts = [
            _receipt(
                registry_id=luna.id,
                elapsed_seconds=17.0,
                confidence=0.99,
                observed_at="2026-08-24T18:00:17+00:00",
            )
        ]
        authority = resolve_score_authority(
            gpt5, "implement", receipts=receipts, candidates=[gpt5, luna]
        )
        self.assertTrue(authority.decayed)
        self.assertLess(authority.effective, 90)
        self.assertIn("decayed", authority.note)
        self.assertIn(luna.id, authority.note)


class OverlayDisclosureTests(unittest.TestCase):

    def test_one_receipt_is_one_observation_no_average(self) -> None:
        from puppetmaster.scorecards import latest_receipt_for

        luna = _spec(id="codex/gpt-5-6-luna", adapter_model_name="gpt-5.6-luna")
        receipts = [
            _receipt(
                registry_id=luna.id,
                elapsed_seconds=17.0,
                confidence=0.99,
                observed_at="2026-08-24T18:00:17+00:00",
            ),
            _receipt(
                registry_id=luna.id,
                elapsed_seconds=40.0,
                confidence=0.80,
                observed_at="2026-08-24T17:00:00+00:00",
            ),
        ]
        latest = latest_receipt_for(luna, "implement", receipts)
        self.assertIsNotNone(latest)
        self.assertEqual(latest.elapsed_seconds, 17.0)
        self.assertEqual(latest.confidence, 0.99)


if __name__ == "__main__":
    unittest.main()
