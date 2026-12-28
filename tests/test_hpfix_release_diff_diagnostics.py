from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from puppetmaster import diagnostics


class RegistryStarterSyncUnreadableTests(unittest.TestCase):
    def test_non_utf8_registry_is_unreadable_warning(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "models.json"
            path.write_bytes(b"\xff\xfe[")
            check = diagnostics._registry_starter_sync_check(path)
        self.assertEqual(check.status, "warn")
        self.assertIn("registry unreadable", check.detail)


class BareCommandInCwdTests(unittest.TestCase):
    CASES = (
        ("CLAUDE_CODE_COMMAND", diagnostics._claude_code_installed),
        ("CODEX_COMMAND", diagnostics._codex_cli_installed),
        ("HERMES_COMMAND", diagnostics._hermes_cli_installed),
        ("FX_COMMAND", diagnostics._fx_cli_installed),
        ("AGY_COMMAND", diagnostics._antigravity_installed),
    )

    def setUp(self) -> None:
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(os.chdir, self._cwd)
        os.chdir(self._tmp.name)
        self.tmp = Path(self._tmp.name)

    def test_claude_check_reports_optional_for_bare_name_in_cwd(self) -> None:
        Path("zzclaude").mkdir()
        env = {"PATH": str(self.tmp / "empty"), "CLAUDE_CODE_COMMAND": "zzclaude"}
        with mock.patch.dict(os.environ, env):
            check = diagnostics._claude_code_check()
        self.assertNotEqual(check.status, "ok")

    def test_explicit_relative_path_still_counts(self) -> None:
        Path("zzcli").write_text("", encoding="utf-8")
        env = {"PATH": str(self.tmp / "empty")}
        command = "./zzcli"
        for var, probe in self.CASES:
            with self.subTest(var=var), mock.patch.dict(os.environ, {**env, var: command}):
                self.assertTrue(probe())


if __name__ == "__main__":
    unittest.main()
