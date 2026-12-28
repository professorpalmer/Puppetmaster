from __future__ import annotations

import os
import sys
import hermetic_env  # noqa: F401  # process-wide host-env isolation
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from puppetmaster import platform_billing


class SharedLoginProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = {"CODEX_COMMAND": str(self.tmp / "codex-wrapper"), "HOME": str(self.tmp),
                    "CODEX_HOME": str(self.tmp / "codex-home")}
        patcher = patch.dict(os.environ, {"PUPPETMASTER_APP_STATE_ROOT": str(self.tmp / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []

    def probe(self, reply):
        def runner(command, env=None):
            self.calls.append(command)
            return reply
        with patch.object(platform_billing, "_default_runner", side_effect=runner):
            return platform_billing.detect_codex_billing(env=self.env)

    def test_a_failed_probe_is_never_shared(self):
        self.probe((1, "Not logged in", ""))
        status = self.probe((0, "Logged in using ChatGPT", ""))
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(status.healthy)
