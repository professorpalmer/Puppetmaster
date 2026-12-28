from __future__ import annotations

import os
import sys
import unittest

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.jev.artifacts import build_transition_gate
from puppetmaster.jev.render import render_transition_section


class JevRenderTests(unittest.TestCase):

    def test_observe_line_names_would_and_graph(self) -> None:
        gate = build_transition_gate(
            job_id="job",
            task_id="task",
            edge="conflict_auditor",
            action="spawn",
            would_action="skip",
            acted=False,
            reason="no_pair_above_threshold",
            max_noul=0.3,
        )
        lines = render_transition_section([gate])
        self.assertEqual(lines[1], "## Jev")
        self.assertIn("would skip noul=0.30", lines[2])
        self.assertIn("ran", lines[2])


if __name__ == "__main__":
    unittest.main()
