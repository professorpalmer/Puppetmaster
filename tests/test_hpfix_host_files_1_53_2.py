"""Fixes from the release audit of v1.53.2 (host files and hook commands).

- An installer does not write over a config or hook file that does not hold a
  JSON object: the content of the user stays.
- A hook command quotes an interpreter path with a character that a shell reads.
- ``doctor`` counts a Codex or Claude Code MCP entry as a registered host.

Second audit round:

- A host file that starts with a UTF-8 byte order mark is read.
- The Codex MCP table is found in each TOML form, and a line in a string is not
  a table.
- ``CODEX_HOME`` with ``~`` gives the same rules file that the installer writes.
- A hook of the user in a group that also holds our command stays.
- A hook file whose ``hooks`` are in another form is not changed.

Third audit round:

- A TOML statement is read whole: a string with three quotes in an inline
  table, a comment in an array and a value of more than one line.
- A host file that is not UTF-8 text gives an error result or is not read. An
  empty host file is a missing file.
- A removal keeps an event that holds no entry of ours. A merge keeps an
  event value that is not a list as one entry.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401,E402

from puppetmaster.codex_home import array_strings, table_keys  # noqa: E402
from puppetmaster.diagnostics import _agent_rules_check  # noqa: E402
from puppetmaster.hook_installers import (  # noqa: E402
    install_hooks,
    render_claude_hooks,
    uninstall_hooks,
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


_SHELL_NAMES = ("Program Files", "R&D(1);x", "a$HOME`b", 'q"q', "tab\there", "end space ")



_BOM = "\ufeff"
_CODEX_TABLE = ("mcp_servers", "puppetmaster")
_CODEX_FORMS = (
    '[mcp_servers.puppetmaster]\ncommand = "py"\n',
    '[mcp_servers."puppetmaster"]\ncommand = "py"\n',
    "['mcp_servers'.puppetmaster]\ncommand = \"py\"\n",
    '[ mcp_servers . puppetmaster ]\ncommand = "py"\n',
    'mcp_servers.puppetmaster.command = "py"\n',
    '[mcp_servers]\npuppetmaster.command = "py"\n',
    '[mcp_servers]\npuppetmaster = { command = "py" }\n',
    'mcp_servers = { puppetmaster = { command = "py" } }\n',
    '[mcp_servers.puppetmaster]\r\ncommand = "py"\r\n',
    '[mcp_servers]\npuppetmaster = { note = """x "y, z" w""", command = "py" }\n',
    "[mcp_servers]\npuppetmaster = { note = \'\'\'it\'s, ok\'\'\', command = \"py\" }\n",
    '[mcp_servers]\npuppetmaster = { # note\n  command = "py",\n}\n',
    _BOM + '[mcp_servers.puppetmaster]\ncommand = "py"\n',
)
_NOT_THE_CODEX_TABLE = (
    "",
    '# [mcp_servers.puppetmaster]\n',
    'note = """\n[mcp_servers.puppetmaster]\ncommand = "py"\n"""\n',
    "note = \'\'\'\nmcp_servers.puppetmaster.command = 1\n\'\'\'\n",
    '[mcp_servers.puppetmaster_2]\ncommand = "py"\n',
    '[mcp_servers.other]\npuppetmaster = "py"\n',
    '[mcp_servers]\npuppetmaster = "py"\n',
    'mcp_servers.puppetmaster = ["py"]\n',
    'mcp_servers = { puppetmaster = 1 }\n',
    'text = "[mcp_servers.puppetmaster]"\n',
)


class CodexTableFormTests(unittest.TestCase):
    def test_each_form_gives_the_keys(self) -> None:
        for text in _CODEX_FORMS:
            keys = table_keys(text.lstrip(_BOM), _CODEX_TABLE)
            self.assertEqual(keys.get("command"), '"py"', text)
            self.assertLessEqual(set(keys), {"command", "note"}, text)

    def test_the_strings_of_an_array(self) -> None:
        cases = (
            ('["-m", "x"]', ["-m", "x"]),
            ("[ '-m' , 'x' ]", ["-m", "x"]),
            ('[ # note\n  "-m", # two\n  "x",\n]', ["-m", "x"]),
            ('["""-m""", "a\\tb", "c]", 1, "late"]', ["-m", "a\tb", "c]"]),
            ('[\r\n  "-m",\r\n  "x",\r\n]', ["-m", "x"]),
            ('["-m\n", "x"]', []),
            ('["-m\\\n", "x"]', []),
            ("[]", []),
            ('"-m"', []),
            ("", []),
        )
        for value, expected in cases:
            self.assertEqual(array_strings(value), expected, value)


class CodexHomeWithTildeTests(unittest.TestCase):
    def test_doctor_reads_the_rules_file_that_the_installer_writes(self) -> None:
        from puppetmaster.rules import _install_codex_global, codex_global_rules_path

        with TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            root = Path(tmp) / "proj"
            home.mkdir()
            root.mkdir()
            env = {"HOME": str(home), "USERPROFILE": str(home), "CODEX_HOME": "~/cx"}
            with patch.dict(os.environ, env), patch.object(Path, "home", return_value=home):
                self.assertEqual(codex_global_rules_path(), home / "cx" / "AGENTS.md")
                (home / "cx").mkdir()
                (home / "cx" / "config.toml").write_text('[mcp_servers.puppetmaster]\ncommand = "py"\n',
                                                          encoding="utf-8")
                self.assertEqual(_agent_rules_check(root).status, "warn")
                _install_codex_global(dry_run=False, force=False)
                self.assertTrue((home / "cx" / "AGENTS.md").is_file())
                self.assertEqual(_agent_rules_check(root).status, "ok")


class ByteOrderMarkTests(unittest.TestCase):

    def test_hook_install_and_removal_keep_the_settings(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ".claude" / "settings.json"
            path.parent.mkdir()
            path.write_text(_BOM + '{"env": {"A": "1"}}', encoding="utf-8")
            self.assertEqual(install_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "installed")
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            self.assertEqual(data["env"], {"A": "1"})
            self.assertIn("hooks", data)
            path.write_text(_BOM + json.dumps(data), encoding="utf-8")
            self.assertEqual(uninstall_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "removed")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8-sig")), {"env": {"A": "1"}})


def _commands(entries: list) -> list:
    return [hook["command"] for entry in entries for hook in entry.get("hooks", [entry])]


class UserHookInOurGroupTests(unittest.TestCase):
    def test_install_and_removal_keep_the_hook_of_the_user(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ".claude" / "settings.json"
            install_hooks(cwd=root, targets=["claude"], python=sys.executable)
            data = json.loads(path.read_text(encoding="utf-8"))
            event = next(iter(data["hooks"]))
            mine = {"type": "command", "command": "echo MINE"}
            data["hooks"][event][0]["hooks"].append(mine)
            data["hooks"][event].append({"matcher": "Bash", "hooks": [dict(mine, command="echo ALONE")]})
            ours = len(_commands(render_claude_hooks(sys.executable)[event]))
            path.write_text(json.dumps(data), encoding="utf-8")

            install_hooks(cwd=root, targets=["claude"], python=sys.executable)
            after = _commands(json.loads(path.read_text(encoding="utf-8"))["hooks"][event])
            self.assertEqual(after.count("echo MINE"), 1)
            self.assertEqual(after.count("echo ALONE"), 1)
            self.assertEqual(len(after), ours + 2)

            self.assertEqual(uninstall_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "removed")
            left = json.loads(path.read_text(encoding="utf-8"))["hooks"]
            self.assertEqual(list(left), [event])
            self.assertEqual(_commands(left[event]), ["echo MINE", "echo ALONE"])


_UTF16 = '{"mcpServers": {"KEEPME": {}}, "hooks": {}}'.encode("utf-16")



if __name__ == "__main__":
    unittest.main()
