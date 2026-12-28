"""Sizing gate: solo until the projected falloff, then hand off independent units."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic_env  # noqa: F401,E402

from puppetmaster import sizing  # noqa: E402


def plan(total, done, independent=True):
    return [sizing.Unit(str(i), "done" if i < done else "pending", independent) for i in range(total)]


class SizingDecisionTests(unittest.TestCase):

    def test_unit_count_alone_never_fans_out_before_measuring(self):
        self.assertEqual(sizing.decide(plan(16, 0), elapsed_s=0).action, sizing.STAY_SOLO)
        calibrated = dict(sizing.DEFAULT_CALIBRATION, per_unit_s=40.0)
        self.assertEqual(sizing.decide(plan(16, 0), elapsed_s=0, calibration=calibrated).action,
                         sizing.DELEGATE_UPFRONT)
        tiny = dict(sizing.DEFAULT_CALIBRATION, per_unit_s=4.0)
        self.assertEqual(sizing.decide(plan(16, 0), elapsed_s=0, calibration=tiny).action,
                         sizing.STAY_SOLO)

    def test_many_tiny_units_stay_solo_and_substantial_ones_hand_off(self):
        # 16 small modules: solo wrote them in ~70 s (about 4 s each).
        self.assertEqual(sizing.decide(plan(16, 3), elapsed_s=12).action, sizing.STAY_SOLO)
        # 16 voxel regions at ~40 s each: past the quality crossover.
        decision = sizing.decide(plan(16, 2), elapsed_s=80)
        self.assertEqual(decision.action, sizing.HANDOFF)
        self.assertIn("quality crossover", decision.reason)


class SizingInputTests(unittest.TestCase):

    def test_calibration_file_merges_by_normalized_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cal.json"
            path.write_text(json.dumps({"default": {"upfront_units": 20},
                                        "models": {"gpt-6.1-sol": {"solo_horizon_s": 2400}}}))
            cal = sizing.load_calibration("codex/gpt-6-1-sol", path=path)
            self.assertEqual((cal["solo_horizon_s"], cal["upfront_units"]), (2400, 20))
            self.assertEqual(sizing.load_calibration("other", path=path)["solo_horizon_s"],
                             sizing.DEFAULT_CALIBRATION["solo_horizon_s"])
            missing = sizing.load_calibration("x", path=Path(tmp) / "missing.json")
            self.assertEqual(missing["solo_horizon_s"], sizing.DEFAULT_CALIBRATION["solo_horizon_s"])
            self.assertEqual(set(missing["provenance"].values()), {"provisional"})


if __name__ == "__main__":
    unittest.main()
