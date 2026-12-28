"""Regression tests for faults that the release audit gate and a second review found in v1.51.3."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from puppetmaster import codegraph, flow
from puppetmaster.model_registry import save_registry, starter_registry
from puppetmaster.registry_sync import sync_starter_registry
from puppetmaster.routing_authority import RegistryAuthorityError, resolve_and_bind_explicit_pin



class PinHintTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name).resolve() / "models.json"
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("PUPPETMASTER_ONLY_ADAPTERS", None)

    def error(self, pin: str, adapter: str) -> str:
        with self.assertRaises(RegistryAuthorityError) as caught:
            resolve_and_bind_explicit_pin({"pinned_model": pin}, adapter=adapter, registry_path=self.path)
        return str(caught.exception)

    def test_an_entry_on_a_locked_adapter_gets_the_platform_command_first(self) -> None:
        save_registry([s for s in starter_registry() if s.adapter != "openai"], self.path)
        (self.path.parent / "platform.json").write_text(json.dumps({"disabled": ["openai"]}), encoding="utf-8")
        sync_starter_registry(self.path, apply=True)
        message = self.error("gpt-6-luna", "openai")
        self.assertIn("`puppetmaster platform enable openai`", message)
        self.assertLess(message.index("platform enable openai"), message.index("models set"))


class SecondRoundTests(unittest.TestCase):
    def test_a_path_with_a_space_at_its_end_keeps_it(self) -> None:
        self.assertEqual(codegraph._porcelain_path("?? foo "), "foo ")
        self.assertEqual(codegraph._porcelain_path(" M  lead.txt"), " lead.txt")
        self.assertEqual(codegraph._porcelain_path("R  old.txt -> new.txt"), "new.txt")


class ProvisionWithoutNpxTests(unittest.TestCase):
    def setUp(self) -> None:
        codegraph.reset_codegraph_provisioning_state()
        self.addCleanup(codegraph.reset_codegraph_provisioning_state)

    def run_with(self, install_lands: bool) -> tuple:
        calls = []
        landed = {"yes": False}

        def which(name, *args, **kwargs):
            if name == "npm":
                return "/usr/bin/npm"
            if name == codegraph.CODEGRAPH_COMMAND and landed["yes"]:
                return "/usr/bin/codegraph"
            return None

        def run_cli(command, **kwargs):
            calls.append(command)
            landed["yes"] = install_lands
            return subprocess.CompletedProcess(command, 0 if install_lands else 1, "", "")

        env = {"PUPPETMASTER_CODEGRAPH_NO_NPX": "1"}
        with mock.patch.dict(os.environ, env), mock.patch.object(codegraph.shutil, "which", side_effect=which), \
                mock.patch.object(codegraph, "_cursor_codegraph_invocation", return_value=None), \
                mock.patch.object(codegraph, "_run_cli", side_effect=run_cli):
            os.environ.pop("PUPPETMASTER_CODEGRAPH_NO_GLOBAL_INSTALL", None)
            os.environ.pop("PUPPETMASTER_CODEGRAPH_NODE", None)
            first = codegraph.ensure_codegraph_provisioned()
            second = codegraph.ensure_codegraph_provisioned()
        return first, second, calls

    def test_no_install_and_no_npx_is_false_each_time(self) -> None:
        first, second, calls = self.run_with(install_lands=False)
        self.assertEqual((first, second), (False, False))
        self.assertEqual(len(calls), 1)


@unittest.skipIf(os.name == "nt", "process groups and sessions of POSIX")
class KillTreeTests(unittest.TestCase):
    def test_a_child_in_its_own_session_ends_with_the_shell_node(self) -> None:
        with TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "child.pid"
            code = (
                "import subprocess, sys, time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)\n"
                f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
                "time.sleep(120)\n"
            )
            node = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
            try:
                deadline = time.time() + 20
                while not pidfile.exists() or not pidfile.read_text().strip():
                    self.assertLess(time.time(), deadline, "the child did not start")
                    time.sleep(0.05)
                child = int(pidfile.read_text())
                self.assertIn(child, flow.descendants(node.pid))
                self.assertTrue(flow._kill_tree(node.pid))
                node.wait(timeout=10)
                deadline = time.time() + 10
                alive = True
                while alive and time.time() < deadline:
                    try:
                        os.kill(child, 0)
                        time.sleep(0.05)
                    except ProcessLookupError:
                        alive = False
                self.assertFalse(alive, "the child in its own session is still alive")
            finally:
                for pid in (node.pid,):
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass


if __name__ == "__main__":
    unittest.main()
