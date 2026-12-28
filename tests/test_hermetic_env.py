"""Regression: unittest discover must isolate host Puppetmaster env pins."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import unittest
from pathlib import Path



class HermeticEnvIsolationTests(unittest.TestCase):
    def test_app_state_root_is_isolated_from_the_host(self):
        # Store discovery scans app_state_root()/projects. Unisolated, the suite
        # opened and wrote into the developer's real Puppetmaster state (macOS
        # has no env override), and job lookups depended on what lived there.
        from puppetmaster import state
        isolated = Path(hermetic_env._ISOLATION_TMP).resolve()
        self.assertIn(isolated, state.app_state_root().resolve().parents)
        self.assertIn(isolated, state.projects_root().resolve().parents)


if __name__ == "__main__":
    unittest.main()
