from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.diagnostics import (
    _pi_cli_name_ok,
    _pi_cli_visible,
    pi_pilot_check,
)
from puppetmaster.installers import (
    mcp_server_args,
    HandshakeResult,
    bundled_pi_package_dir,
    install_pi_mcp,
    uninstall_pi_mcp,
)



class PiInstallerTests(unittest.TestCase):

    def test_install_is_idempotent(self) -> None:
        pkg = bundled_pi_package_dir()
        self.assertIsNotNone(pkg)
        with tempfile.TemporaryDirectory() as raw:
            agent = Path(raw) / "agent"
            first = install_pi_mcp(agent_dir=agent, package_dir=pkg, skip_handshake=True)
            self.assertEqual(first.status, "installed")
            mcp = json.loads((agent / "mcp.json").read_text(encoding="utf-8"))
            entry = mcp["mcpServers"]["puppetmaster"]
            self.assertEqual(entry["args"], mcp_server_args())
            settings = json.loads((agent / "settings.json").read_text(encoding="utf-8"))
            packed = " ".join(str(item) for item in settings["packages"])
            self.assertTrue(str(pkg.resolve()) in packed or str(pkg) in packed)
            second = install_pi_mcp(agent_dir=agent, package_dir=pkg, skip_handshake=True)
            self.assertEqual(second.status, "unchanged")
            removed = uninstall_pi_mcp(agent_dir=agent, package_dir=pkg)
            self.assertEqual(removed.status, "removed")
            third = uninstall_pi_mcp(agent_dir=agent, package_dir=pkg)
            self.assertEqual(third.status, "unchanged")

    def test_handshake_failure_refuses_write(self) -> None:
        pkg = bundled_pi_package_dir()
        with tempfile.TemporaryDirectory() as raw:
            agent = Path(raw) / "agent"
            boom = HandshakeResult(ok=False, error="nope")
            with patch("puppetmaster.installers.handshake_mcp_server", return_value=boom):
                result = install_pi_mcp(agent_dir=agent, package_dir=pkg, skip_handshake=False)
            self.assertEqual(result.status, "error")
            self.assertFalse((agent / "mcp.json").exists())


class PiDoctorTests(unittest.TestCase):
    def _stub_pi(self, bindir: Path, name: str = "pi") -> Path:
        bindir.mkdir(parents=True, exist_ok=True)
        pi = bindir / name
        pi.write_bytes(b"exit 0\n")
        pi.chmod(0o755)
        return pi

    def test_healthy_when_cli_package_and_mcp(self) -> None:
        pkg = bundled_pi_package_dir()
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            agent = base / "agent"
            self._stub_pi(base / "bin")
            install_pi_mcp(agent_dir=agent, package_dir=pkg, skip_handshake=True)
            env = {
                "PI_CODING_AGENT_DIR": str(agent),
                "PATH": str(base / "bin"),
                "PI_COMMAND": "pi",
                "PUPPETMASTER_PI_SKIP_HANDSHAKE": "1",
            }
            check = pi_pilot_check(env=env)
            self.assertEqual(check.status, "ok", check.detail)
            self.assertIn("healthy", check.detail.lower())

    def test_pi_exe_stub_is_visible(self) -> None:
        """Windows installs the real CLI as pi.exe; which('pi') can miss a stub.

        The file is named pi.exe even on Linux so the same which/PATH-scan
        logic is covered without a Windows runner.
        """
        with tempfile.TemporaryDirectory() as raw:
            bindir = Path(raw) / "bin"
            self._stub_pi(bindir, "pi.exe")
            env = {"PATH": str(bindir), "PI_COMMAND": "pi"}
            self.assertTrue(_pi_cli_visible(env))
            env_exe = {"PATH": str(bindir), "PI_COMMAND": "pi.exe"}
            self.assertTrue(_pi_cli_visible(env_exe))
            self.assertTrue(_pi_cli_name_ok("pi.exe"))
            self.assertTrue(_pi_cli_name_ok("pi"))
            self.assertTrue(_pi_cli_name_ok("pi-coding-agent"))
            self.assertFalse(_pi_cli_name_ok("pip"))
            # Incomplete (cli only) is still error, not warn-as-uninstalled.
            env_err = {
                "PI_CODING_AGENT_DIR": str(Path(raw) / "agent"),
                "PATH": str(bindir),
                "PI_COMMAND": "pi",
            }
            (Path(raw) / "agent").mkdir()
            check = pi_pilot_check(env=env_err)
            self.assertEqual(check.status, "error", check.detail)


class PiLiveE2ETests(unittest.TestCase):
    def test_live_pi_package_load(self) -> None:
        if os.environ.get("PI_LIVE_E2E") != "1":
            self.skipTest("set PI_LIVE_E2E=1 to run a live Pi package load")
        import shutil
        if shutil.which("pi") is None:
            self.skipTest("pi CLI not on PATH")
        from puppetmaster.installers import handshake_mcp_server
        result = handshake_mcp_server()
        self.assertTrue(result.ok, result.error)
        self.assertGreater(result.tool_count, 0)


if __name__ == "__main__":
    unittest.main()
