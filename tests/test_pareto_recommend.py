"""Issue #107: default routing must not pick raw GPT-5 across streams.

Ranking can be global (Agent Arena Pareto). Availability is per lane:
(adapter, provider). Cursor GPT-5.6 Sol must not imply Codex GPT-5.4 mini
or retire an agentic openai-codex GPT-5 row. unittest only.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401


def _spec(**kwargs):
    from puppetmaster.model_registry import ModelSpec

    defaults = dict(
        billing="plan",
        input_per_mtok_usd=1.0,
        output_per_mtok_usd=6.0,
        tags=["tools", "cursor"],
        capability_score=90,
    )
    defaults.update(kwargs)
    if "adapter_model_name" not in defaults:
        defaults["adapter_model_name"] = defaults["id"].split("/", 1)[-1]
    if "adapter" not in defaults:
        defaults["adapter"] = defaults["id"].split("/", 1)[0]
    return ModelSpec(**defaults)



class PriorGenerationFilterTests(unittest.TestCase):

    def test_presence_pool_does_not_resurrect_gpt5_after_luna_tried(self) -> None:
        from puppetmaster.pareto_recommend import filter_prior_generation
        from puppetmaster.router import NoEligibleModelError, TaskSignals, route_task

        gpt5 = _spec(
            id="cursor/gpt-5",
            adapter_model_name="gpt-5",
            input_per_mtok_usd=0.0,
            output_per_mtok_usd=0.0,
        )
        luna = _spec(id="cursor/gpt-5.6-luna", adapter_model_name="gpt-5.6-luna")
        kept, rejected = filter_prior_generation([gpt5], presence=[gpt5, luna])
        self.assertEqual(kept, [])
        self.assertEqual(rejected[0][0].id, gpt5.id)
        with self.assertRaises(NoEligibleModelError):
            route_task(
                TaskSignals(instruction="implement a feature", role="implement"),
                [gpt5],
                policy="cheap",
                generation_presence=[gpt5, luna],
            )



class ModelsRecommendCliTests(unittest.TestCase):

    def test_recommend_dry_run_does_not_write(self) -> None:
        from puppetmaster.cli.commands_models import _run_models_recommend
        from puppetmaster.model_registry import save_registry

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            save_registry(
                [
                    _spec(id="cursor/gpt-5", adapter_model_name="gpt-5"),
                    _spec(id="cursor/gpt-5.6-luna", adapter_model_name="gpt-5.6-luna"),
                ],
                path,
            )
            args = SimpleNamespace(
                json=True,
                write=False,
                available=None,
                stamp_scores=False,
                no_stamp_effort=True,
            )
            buf_stdout = __import__("io").StringIO()
            from contextlib import redirect_stdout

            with redirect_stdout(buf_stdout):
                rc = _run_models_recommend(args, path)
            self.assertEqual(rc, 0)
            payload = json.loads(buf_stdout.getvalue())
            self.assertIn("cursor/gpt-5", payload["report"]["disabled_prior_generation"])
            from puppetmaster.model_registry import load_registry

            still = {spec.id: spec for spec in load_registry(path)}
            self.assertTrue(still["cursor/gpt-5"].enabled)


if __name__ == "__main__":
    unittest.main()
