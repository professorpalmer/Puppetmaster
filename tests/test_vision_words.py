"""A word such as "screenshot" prefers a vision model and never stops a worker."""
from __future__ import annotations

import unittest
from dataclasses import replace
from unittest import mock

from puppetmaster.model_registry import ModelSpec
from puppetmaster.role_preferences import RolePreference
from puppetmaster.router import TaskSignals, route_task

TASK = "Redesign the landing page. Read this screenshot and check the chart."


def _model(name: str, *tags: str, cost: float = 1.0, window: int = 0) -> ModelSpec:
    return ModelSpec(
        id=name, adapter="shell", adapter_model_name=name, capability_score=60,
        input_per_mtok_usd=cost, output_per_mtok_usd=cost, tags=list(tags), context_window=window,
    )


class VisionWordTests(unittest.TestCase):
    def setUp(self) -> None:
        patch = mock.patch("puppetmaster.router._load_routing_overrides", return_value={})
        patch.start()
        self.addCleanup(patch.stop)

    def _route(self, models, **signals):
        return route_task(TaskSignals(instruction=TASK, role="implement", **signals), models, policy="balanced")

    def test_no_vision_model_uses_another_one(self) -> None:
        self.assertEqual(self._route([_model("text")]).model.id, "text")

    def test_a_vision_model_with_no_detail_tag_still_wins(self) -> None:
        models = [_model("text", cost=0.01), _model("eyes", "vision")]
        for text in ("Describe the screenshot.", "Read these screenshots.", "OCR the screenshot."):
            task = TaskSignals(instruction=text, role="implement")
            self.assertEqual(route_task(task, models, policy="balanced").model.id, "eyes", text)


class RoutingRecordTests(unittest.TestCase):
    """What the record of a decision says about the models that lost."""

    def setUp(self) -> None:
        patch = mock.patch("puppetmaster.router._load_routing_overrides", return_value={})
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_strict_preference_also_limits_the_savings_reference(self) -> None:
        strong = replace(_model("strong", cost=9.0), capability_score=95)
        decision = route_task(
            TaskSignals(instruction="Fix the typo.", role="implement"), [_model("weak"), strong], policy="balanced",
            role_preferences={"implement": RolePreference(("weak",), "strict")})
        self.assertEqual((decision.model.id, decision.baseline_model_id), ("weak", "weak"))
