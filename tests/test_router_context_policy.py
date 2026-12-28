"""Adversarial TASK-002 tests for context fit and routing policy semantics.

These tests were authored against the TASK-001-completed baseline before the
TASK-002 author implementation was inspected.  They intentionally exercise
public behavior rather than private ranking helpers.
"""

from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

from puppetmaster import router
from puppetmaster.model_registry import ModelSpec


def _model(
    model_id: str,
    *,
    capability: int,
    input_cost: float,
    context_window: int = 32_000,
) -> ModelSpec:
    """Arrange a deterministic plan-billed candidate without provider probes."""
    return ModelSpec(
        id=model_id,
        adapter="cursor",
        adapter_model_name=model_id.rsplit("/", 1)[-1],
        capability_score=capability,
        input_per_mtok_usd=input_cost,
        output_per_mtok_usd=input_cost,
        context_window=context_window,
        billing="plan",
    )


class RouterContextPolicyTests(unittest.TestCase):
    def test_context_filter_reserves_output_before_selecting_cheapest_model(self) -> None:
        bargain = _model(
            "cursor/bargain", capability=60, input_cost=0.10, context_window=4_000
        )
        roomy = _model(
            "cursor/roomy", capability=70, input_cost=1.00, context_window=16_000
        )
        task = router.TaskSignals(
            instruction="verify the result",
            role="verify-runtime",
            explicit_min_capability=50,
            estimated_tokens_in=3_000,
            estimated_tokens_out=1_500,
        )
        decision = router.route_task(task, [bargain, roomy], policy="cheap")
        self.assertEqual(decision.model.id, "cursor/roomy")
        rejected_reason = dict((spec.id, why) for spec, why in decision.rejected)
        self.assertIn("context", rejected_reason["cursor/bargain"].lower())
        self.assertIn("3000", rejected_reason["cursor/bargain"])
        self.assertIn("1500", rejected_reason["cursor/bargain"])
        self.assertIn("4000", rejected_reason["cursor/bargain"])

    def test_worker_signals_count_nested_payload_and_declared_enrichment(self) -> None:
        nested_text = "nested repository context " * 400
        spec = SimpleNamespace(
            instruction="inspect",
            role="explore",
            payload={
                "context": {
                    "documents": [
                        {"body": nested_text},
                        ("secondary context", {"notes": "more evidence"}),
                    ]
                },
                "adapter_enrichment_tokens": 1_200,
            },
        )
        signals = router.signals_from_worker_spec(spec)
        estimate = router.estimate_tokens_in(signals)
        self.assertGreaterEqual(signals.payload_size_chars, len(nested_text))
        self.assertEqual(signals.adapter_enrichment_tokens, 1_200)
        un_enriched_floor = max(
            500,
            (len(spec.instruction) + signals.payload_size_chars) // 4 + 500,
        )
        self.assertGreaterEqual(estimate, un_enriched_floor + 1_200)

    def test_cheap_selects_cheapest_sufficient_model(self) -> None:
        task = router.TaskSignals(
            instruction="perform the bounded task",
            role="verify-runtime",
            explicit_min_capability=70,
            estimated_tokens_in=1_000,
            estimated_tokens_out=200,
        )
        bargain_but_weak = _model(
            "cursor/weak", capability=40, input_cost=0.01
        )
        cheapest_sufficient = _model(
            "cursor/sufficient", capability=75, input_cost=0.10
        )
        costly_frontier = _model(
            "cursor/frontier", capability=95, input_cost=1.00
        )
        decision = router.route_task(
            task,
            [bargain_but_weak, cheapest_sufficient, costly_frontier],
            policy="cheap",
        )
        self.assertEqual(decision.model.id, "cursor/sufficient")
        self.assertIn("cheapest sufficient", decision.reason.lower())
        rejected_reason = dict((spec.id, why) for spec, why in decision.rejected)
        self.assertIn("capability", rejected_reason["cursor/weak"].lower())

    def test_strict_capability_fails_closed_when_catalog_is_insufficient(self) -> None:
        task = router.TaskSignals(
            instruction="perform the critical task",
            role="verify-runtime",
            explicit_min_capability=95,
            strict_capability=True,
            estimated_tokens_in=1_000,
            estimated_tokens_out=200,
        )
        models = [
            _model("cursor/mid", capability=60, input_cost=0.10),
            _model("cursor/best", capability=85, input_cost=1.00),
        ]
        with self.assertRaisesRegex(router.NoEligibleModelError, "(?i)capability.*95"):
            router.route_task(task, models, policy="balanced")


if __name__ == "__main__":
    unittest.main()
