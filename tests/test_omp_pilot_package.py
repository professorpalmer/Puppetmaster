from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.diagnostics import (
    omp_pilot_check,
)
from puppetmaster.installers import (
    HandshakeResult,
    install_omp_mcp,
)



class OmpInstallerTests(unittest.TestCase):

    def test_handshake_failure_refuses_write(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            env = {"HOME": str(home)}
            boom = HandshakeResult(ok=False, error="nope")
            with patch("puppetmaster.installers.handshake_mcp_server", return_value=boom):
                result = install_omp_mcp(skip_handshake=False, env=env)
            self.assertEqual(result.status, "error")
            self.assertFalse((home / ".omp" / "agent" / "mcp.json").exists())

    def test_preserves_other_servers(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            env = {"HOME": str(home)}
            agent = home / ".omp" / "agent"
            agent.mkdir(parents=True)
            prior = {"mcpServers": {"other": {"command": "echo", "args": ["hi"]}}}
            (agent / "mcp.json").write_text(json.dumps(prior) + "\n", encoding="utf-8")
            result = install_omp_mcp(skip_handshake=True, env=env)
            self.assertEqual(result.status, "installed")
            mcp = json.loads((agent / "mcp.json").read_text(encoding="utf-8"))
            self.assertIn("other", mcp["mcpServers"])
            self.assertEqual(mcp["mcpServers"]["other"]["command"], "echo")


class OmpDoctorTests(unittest.TestCase):
    def _stub_omp(self, bindir, name="omp"):
        bindir.mkdir(parents=True, exist_ok=True)
        omp = bindir / name
        omp.write_text("exit 0\n", encoding="utf-8")
        return omp

    def test_healthy_when_mcp_written(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            env = {
                "HOME": str(home),
                "PATH": str(home / "empty"),
                "PUPPETMASTER_OMP_SKIP_HANDSHAKE": "1",
            }
            install_omp_mcp(skip_handshake=True, env=env)
            check = omp_pilot_check(env=env)
            self.assertEqual(check.status, "ok", check.detail)
            self.assertIn("healthy", check.detail.lower())

    def test_cli_without_mcp_is_warn_not_error(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            self._stub_omp(base / "bin")
            env = {
                "HOME": str(base / "home"),
                "PATH": str(base / "bin"),
                "OMP_COMMAND": "omp",
            }
            check = omp_pilot_check(env=env)
            self.assertEqual(check.status, "warn")
            self.assertNotEqual(check.status, "error")
            self.assertIn("install-omp-mcp", check.detail)


class OmpSetupHostTests(unittest.TestCase):
    def test_platforms_omp_is_not_a_worker_lock(self):
        from puppetmaster.cli.commands_install import _requested_host_pilots, _setup_platform_step
        args = SimpleNamespace(platforms="omp", skip_platforms=False)
        self.assertEqual(_requested_host_pilots(args), {"omp"})
        with tempfile.TemporaryDirectory() as raw:
            with patch("puppetmaster.platform_lock.default_registry_path", return_value=Path(raw) / "models.json"):
                rc = _setup_platform_step(args)
        self.assertEqual(rc, 0)
