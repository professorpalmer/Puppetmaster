"""Umbrella swarm reasoning default: one payload stamp, pins win."""
from __future__ import annotations

import os
import sys
import unittest

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.swarm_reasoning import (
    apply_swarm_reasoning,
    caller_pinned_effort,
)



class CallerPinTests(unittest.TestCase):

    def test_extra_args_and_params_are_pins(self) -> None:
        self.assertEqual(
            caller_pinned_effort({"extra_args": ["--effort", "xhigh"]}),
            "xhigh",
        )
        self.assertEqual(
            caller_pinned_effort(
                {"extra_args": ["-c", "model_reasoning_effort=low"]}
            ),
            "low",
        )
        self.assertEqual(
            caller_pinned_effort(
                {"params": [{"id": "effort", "value": "high"}, {"id": "fast", "value": "true"}]}
            ),
            "high",
        )


class OverlayTests(unittest.TestCase):

    def test_claude_and_codex_dialects(self) -> None:
        claude = apply_swarm_reasoning({}, {}, adapter="claude-code")
        self.assertEqual(claude["extra_args"], ["--effort", "medium"])
        codex = apply_swarm_reasoning({}, {}, adapter="codex")
        self.assertEqual(codex["extra_args"], ["-c", "model_reasoning_effort=medium"])


if __name__ == "__main__":
    unittest.main()
