from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from puppetmaster import codegraph as cg

_ENV = "PUPPETMASTER_CODEGRAPH_PROVISION_TIMEOUT_SECONDS"


class ProvisionTimeoutTests(unittest.TestCase):
    def _timeout(self, raw: str) -> int:
        with patch.dict(os.environ, {_ENV: raw}, clear=False):
            return cg._provision_timeout_seconds()

    def test_provision_does_not_raise_on_infinite_timeout(self) -> None:
        cg.reset_codegraph_provisioning_state()

        def fake_which(name, *a, **k):
            if name in ("npx", "npm"):
                return "/usr/bin/" + name
            return None

        removed = (
            "PUPPETMASTER_CODEGRAPH_NODE",
            "PUPPETMASTER_CODEGRAPH_JS",
            "PUPPETMASTER_CODEGRAPH_NO_NPX",
            "PUPPETMASTER_CODEGRAPH_NO_GLOBAL_INSTALL",
        )
        try:
            with patch.object(cg.shutil, "which", side_effect=fake_which), \
                 patch.object(cg, "_cursor_codegraph_invocation", return_value=None), \
                 patch.object(cg, "_run_cli", side_effect=OSError("stub")) as run_cli, \
                 patch.dict(os.environ, {_ENV: "inf"}, clear=False):
                for var in removed:
                    os.environ.pop(var, None)
                result = cg.ensure_codegraph_provisioned()
            self.assertIsInstance(result, bool)
            for call in run_cli.call_args_list:
                self.assertEqual(call.kwargs.get("timeout"), 300)
        finally:
            cg.reset_codegraph_provisioning_state()


class PorcelainQuotedPathTests(unittest.TestCase):

    def test_quoted_escaped_quote_backslash_and_tab_are_decoded(self) -> None:
        self.assertEqual(cg._porcelain_path('?? "a\\"b\\\\c.txt"'), 'a"b\\c.txt')
        self.assertEqual(cg._porcelain_path('?? "new\\tfile.txt"'), "new\tfile.txt")

    @unittest.skipIf(shutil.which("git") is None, "git not installed")
    def test_fresh_non_ascii_untracked_file_is_not_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            target = root / "café.txt"
            target.write_text("x")
            old = target.stat().st_mtime - 1000
            os.utime(target, (old, old))
            result = cg._git_changes_since(root, old + 500, 0.0)
        self.assertIsNotNone(result)
        sample, count, _capped, _commits = result
        self.assertEqual(count, 0)
        self.assertEqual(sample, [])


class PorcelainRenameTests(unittest.TestCase):

    def test_both_sides_quoted_returns_decoded_destination(self) -> None:
        self.assertEqual(
            cg._porcelain_path('R  "a -> b.txt" -> "caf\\303\\251.txt"'),
            "café.txt",
        )


if __name__ == "__main__":
    unittest.main()
