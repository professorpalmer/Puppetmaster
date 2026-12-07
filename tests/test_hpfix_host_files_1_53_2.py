"""Fixes from the release audit of v1.53.2 (host files and hook commands).

- An installer does not write over a config or hook file that does not hold a
  JSON object: the content of the user stays.
- A hook command quotes an interpreter path with a character that a shell reads.
- ``doctor`` counts a Codex or Claude Code MCP entry as a registered host.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401,E402

from puppetmaster.child_python import PACKAGE_ROOT  # noqa: E402
from puppetmaster.diagnostics import _agent_rules_check  # noqa: E402
from puppetmaster.hook_installers import (  # noqa: E402
    _claim_command,
    _shell_safe_executable,
    executable_from_hook_command,
    install_hooks,
)
from puppetmaster.installers import (  # noqa: E402
    bundled_pi_package_dir,
    install_cursor_mcp,
    install_omp_mcp,
    install_pi_mcp,
)

_NOT_OBJECTS = ('["KEEPME", "data"]\n', '{"KEEPME": 1,}\n', '"KEEPME"\n')


class InstallKeepsAFileItCannotMergeTests(unittest.TestCase):
    def _check(self, path: Path, install) -> None:
        for text in _NOT_OBJECTS:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            self.assertEqual(install(), "error", text)
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_cursor_mcp(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            self._check(path, lambda: install_cursor_mcp(
                target_path=path, python_executable=sys.executable, skip_handshake=True).status)

    def test_pi_mcp(self) -> None:
        with TemporaryDirectory() as tmp:
            agent = Path(tmp) / "agent"
            self._check(agent / "mcp.json", lambda: install_pi_mcp(
                agent_dir=agent, package_dir=bundled_pi_package_dir(), python_executable=sys.executable,
                skip_handshake=True).status)

    def test_omp_mcp(self) -> None:
        with TemporaryDirectory() as tmp:
            agent = Path(tmp) / "agent"
            self._check(agent / "mcp.json", lambda: install_omp_mcp(
                agent_dir=agent, python_executable=sys.executable, skip_handshake=True).status)

    def test_project_hooks(self) -> None:
        for target, relpath in (("cursor", ".cursor/hooks.json"), ("claude", ".claude/settings.json")):
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                self._check(root / relpath, lambda: install_hooks(
                    cwd=root, targets=[target], python=sys.executable).outcomes[0].status)

    def test_codex_hooks(self) -> None:
        with TemporaryDirectory() as tmp, patch.dict(os.environ):
            os.environ.pop("CODEX_HOME", None)
            home = Path(tmp)
            self._check(home / ".codex" / "hooks.json", lambda: install_hooks(
                targets=["codex"], scope="global", home=home, python=sys.executable).outcomes[0].status)

    def test_a_missing_file_and_an_object_still_install(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(install_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "installed")
            path = root / ".claude" / "settings.json"
            path.write_text('{"env": {"A": "1"}}\n', encoding="utf-8")
            self.assertEqual(install_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "installed")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["env"], {"A": "1"})


_SHELL_NAMES = ("Program Files", "R&D(1);x", "a$HOME`b", 'q"q', "tab\there")


class HookInterpreterQuoteTests(unittest.TestCase):
    def test_a_plain_path_has_no_quotes(self) -> None:
        for exe in ("/usr/local/bin/python3", "C:/Py312/python.exe", "/opt/py-3.12_x/bin/python"):
            self.assertEqual(_shell_safe_executable(exe), exe)

    def test_a_shell_reads_the_path_as_one_word(self) -> None:
        for name in _SHELL_NAMES:
            exe = f"/opt/{name}/bin/python"
            command = _claim_command(exe)
            self.assertEqual(executable_from_hook_command(command), exe)
            self.assertEqual(len(shlex.split(command, posix=True)), 4)

    @unittest.skipIf(sys.platform == "win32" or not shutil.which("sh"), "runs a symlink through sh")
    def test_the_hook_starts_from_such_a_path(self) -> None:
        for name in _SHELL_NAMES:
            with TemporaryDirectory() as tmp, TemporaryDirectory() as state, TemporaryDirectory() as bins:
                folder = Path(bins) / name
                folder.mkdir()
                link = folder / "python"
                os.symlink(sys.executable, link)
                env = dict(os.environ, PYTHONPATH=PACKAGE_ROOT, PUPPETMASTER_STATE_DIR=state,
                           PUPPETMASTER_AUTO_INVOKE_DISABLED="1")
                result = subprocess.run(["sh", "-c", _claim_command(str(link))], cwd=tmp, input="{}", env=env,
                                        capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, (name, result.stderr[-300:]))


class AgentRulesHostTests(unittest.TestCase):
    def _status(self, write) -> str:
        with TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            root = Path(tmp) / "proj"
            home.mkdir()
            root.mkdir()
            write(home)
            env = {"HOME": str(home), "USERPROFILE": str(home)}
            with patch.dict(os.environ, env), patch.object(Path, "home", return_value=home):
                os.environ.pop("CODEX_HOME", None)
                return _agent_rules_check(root).status

    def test_no_host_is_optional(self) -> None:
        self.assertEqual(self._status(lambda home: None), "optional")

    def test_codex_entry_is_a_registered_host(self) -> None:
        def write(home: Path) -> None:
            (home / ".codex").mkdir()
            (home / ".codex" / "config.toml").write_text(
                '[mcp_servers.puppetmaster]\ncommand = "python"\n', encoding="utf-8")

        self.assertEqual(self._status(write), "warn")

    def test_claude_entry_is_a_registered_host(self) -> None:
        def write(home: Path) -> None:
            (home / ".claude.json").write_text(
                '{"mcpServers": {"puppetmaster": {"command": "python"}}}', encoding="utf-8")

        self.assertEqual(self._status(write), "warn")

    def test_other_servers_are_not_a_registered_host(self) -> None:
        def write(home: Path) -> None:
            (home / ".codex").mkdir()
            (home / ".codex" / "config.toml").write_text('[mcp_servers.other]\ncommand = "x"\n', encoding="utf-8")
            (home / ".claude.json").write_text('{"mcpServers": {"other": {}}}', encoding="utf-8")

        self.assertEqual(self._status(write), "optional")


if __name__ == "__main__":
    unittest.main()
