"""A word such as "screenshot" prefers a vision model and never stops a worker."""
from __future__ import annotations

import unittest
from unittest import mock

from puppetmaster.model_registry import ModelSpec
from puppetmaster.router import NoEligibleModelError, TaskSignals, has_detailed_vision_signal, route_task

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

    def test_a_vision_model_wins(self) -> None:
        models = [_model("text", cost=0.1), _model("eyes", "vision", "detailed-vision")]
        self.assertEqual(self._route(models).model.id, "eyes")

    def test_a_vision_model_with_no_room_does_not_stop_the_task(self) -> None:
        models = [_model("text", cost=0.01), _model("eyes", "vision", "detailed-vision", window=100)]
        self.assertEqual(self._route(models).model.id, "text")

    def test_a_tag_of_the_caller_stays_hard(self) -> None:
        with self.assertRaises(NoEligibleModelError):
            self._route([_model("text")], required_tags=["vision"])

    def test_a_vision_model_with_no_detail_tag_still_wins(self) -> None:
        models = [_model("text", cost=0.01), _model("eyes", "vision")]
        for text in ("Describe the screenshot.", "Read these screenshots.", "OCR the screenshot."):
            task = TaskSignals(instruction=text, role="implement")
            self.assertEqual(route_task(task, models, policy="balanced").model.id, "eyes", text)

    def test_more_than_one_picture_counts_as_detail(self) -> None:
        for text in ("describe the detailed diagrams", "read the screenshots", "all details in these images"):
            self.assertTrue(has_detailed_vision_signal(text), text)
        self.assertFalse(has_detailed_vision_signal("take screenshots of the page"))
