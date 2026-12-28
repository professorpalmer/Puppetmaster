"""Per-role routing_policy defaults for analysis swarms (WAVE G)."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import unittest

from puppetmaster.workers import (
    ANALYSIS_NO_EDIT_PAYLOAD,
    WorkerSpec,
    analysis_auto_route_payload,
    payload_forbids_writes,
    spec_edits_files,
)

# Expected role → policy map for built-in analysis roles (OMP modelRoles.task
# analogue). Policies only — never pin frontier model ids.
_EXPECTED_DEFAULT_WORKER_POLICIES = {
    "explore": "cheap",
    "architect": "balanced",
    "implement": "balanced",
    "redteam": "quality",
    "test": "cheap",
}

class DefaultRoleRoutingPolicyTests(unittest.TestCase):

    def test_analysis_no_edit_payload_forbids_writes_with_stray_implement_mode(self) -> None:
        """Shared ANALYSIS_NO_EDIT_PAYLOAD wins over mode=implement; bare implement still edits."""
        analysis_payload = {**analysis_auto_route_payload("implement"), "mode": "implement"}
        for key, value in ANALYSIS_NO_EDIT_PAYLOAD.items():
            self.assertEqual(analysis_payload.get(key), value, key)
        self.assertTrue(payload_forbids_writes(analysis_payload))
        self.assertFalse(
            spec_edits_files(
                WorkerSpec(
                    role="implement",
                    instruction="plan the change",
                    adapter="cursor",
                    payload=analysis_payload,
                )
            )
        )

        implement_payload = {"mode": "implement"}
        self.assertFalse(payload_forbids_writes(implement_payload))
        self.assertTrue(
            spec_edits_files(
                WorkerSpec(
                    role="impl",
                    instruction="edit files",
                    adapter="cursor",
                    payload=implement_payload,
                )
            )
        )



if __name__ == "__main__":
    unittest.main()
