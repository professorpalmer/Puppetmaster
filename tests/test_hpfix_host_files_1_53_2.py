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
from puppetmaster.codex_home import table_keys  # noqa: E402
from puppetmaster.diagnostics import _agent_rules_check, _host_command_cwd_check  # noqa: E402
from puppetmaster.hook_installers import (  # noqa: E402
    _claim_command,
    _shell_safe_executable,
    executable_from_hook_command,
    install_hooks,
    merge_hermes_hooks,
    owned_legacy_hook_files,
    render_claude_hooks,
    strip_hermes_hooks,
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


_SHELL_NAMES = ("Program Files", "R&D(1);x", "a$HOME`b", 'q"q', "tab\there", "end space ")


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
    _BOM + '[mcp_servers.puppetmaster]\ncommand = "py"\n',
)
_NOT_THE_CODEX_TABLE = (
    "",
    '# [mcp_servers.puppetmaster]\n',
    'note = """\n[mcp_servers.puppetmaster]\ncommand = "py"\n"""\n',
    "note = \'\'\'\nmcp_servers.puppetmaster.command = 1\n\'\'\'\n",
    '[mcp_servers.puppetmaster_2]\ncommand = "py"\n',
    '[mcp_servers.other]\npuppetmaster = "py"\n',
    'text = "[mcp_servers.puppetmaster]"\n',
)


class CodexTableFormTests(unittest.TestCase):
    def test_each_form_gives_the_keys(self) -> None:
        for text in _CODEX_FORMS:
            self.assertEqual(table_keys(text.lstrip(_BOM), _CODEX_TABLE), {"command": '"py"'}, text)

    def test_other_text_is_not_the_table(self) -> None:
        for text in _NOT_THE_CODEX_TABLE:
            self.assertIsNone(table_keys(text, _CODEX_TABLE), text)

    def test_the_first_value_wins_and_a_lower_table_has_no_key(self) -> None:
        text = (
            '[mcp_servers.puppetmaster]\nargs = ["-c", "x"] # note\nenv = { A = "1" }\n'
            '[mcp_servers.puppetmaster.tools]\nargs = ["-m"]\n'
        )
        keys = table_keys(text, _CODEX_TABLE)
        self.assertEqual(sorted(keys), ["args", "env"])
        self.assertTrue(keys["args"].startswith('["-c", "x"]'))

    def test_a_value_of_more_than_one_line_keeps_its_lines(self) -> None:
        text = '[mcp_servers.puppetmaster]\nargs = [\n  "-c",\n]\nnote = """\nargs = 1\n"""\ncommand = "py"\n'
        self.assertEqual(table_keys(text, _CODEX_TABLE), {
            "args": '[\n  "-c",\n]', "note": '"""\nargs = 1\n"""', "command": '"py"'})

    def test_doctor_counts_each_form_as_a_host(self) -> None:
        status = AgentRulesHostTests()._status
        for text in _CODEX_FORMS:
            def write(home: Path, text: str = text) -> None:
                (home / ".codex").mkdir()
                (home / ".codex" / "config.toml").write_text(text, encoding="utf-8")

            self.assertEqual(status(write), "warn", text)
        for text in _NOT_THE_CODEX_TABLE:
            def write_other(home: Path, text: str = text) -> None:
                (home / ".codex").mkdir()
                (home / ".codex" / "config.toml").write_text(text, encoding="utf-8")

            self.assertEqual(status(write_other), "optional", text)

    def test_doctor_finds_an_old_entry_in_each_form(self) -> None:
        old = (
            '[mcp_servers."puppetmaster"]\ncommand = "/py"\nargs = ["-m", "puppetmaster.mcp_server"]\n',
            "mcp_servers.puppetmaster.args = [ '-m', 'puppetmaster.mcp_server' ]\n",
            '[mcp_servers]\npuppetmaster = { command = "/py", args = ["-m", "puppetmaster.mcp_server"] }\n',
            _BOM + '[mcp_servers.puppetmaster]\nargs = ["-m", "puppetmaster.mcp_server"]\n',
            '[mcp_servers.puppetmaster]\nargs = [\n  "-m",\n  "puppetmaster.mcp_server",\n]\ncommand = "/py"\n',
        )
        quiet = (
            '[mcp_servers.puppetmaster]\nargs = ["-c", "code", "-m"]\n',
            'note = """\n[mcp_servers.puppetmaster]\nargs = ["-m", "puppetmaster.mcp_server"]\n"""\n',
            '[mcp_servers.other]\nargs = ["-m", "puppetmaster.mcp_server"]\n',
        )
        for texts, expected in ((old, "warn"), (quiet, "ok")):
            for text in texts:
                with TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / "codex").mkdir()
                    (root / "codex" / "config.toml").write_text(text, encoding="utf-8")
                    env = {"CODEX_HOME": str(root / "codex"), "PI_CODING_AGENT_DIR": str(root / "pi"),
                           "OMP_AGENT_DIR": str(root / "omp"), "HERMES_HOME": str(root / "hermes")}
                    with patch.dict(os.environ, env):
                        check = _host_command_cwd_check(root, home=root / "home", env=env)
                    self.assertEqual(check.status, expected, (text, check.detail))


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
    def test_mcp_install_keeps_the_other_servers(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            path.write_text(_BOM + '{"mcpServers": {"other": {"command": "x"}}}', encoding="utf-8")
            result = install_cursor_mcp(target_path=path, python_executable=sys.executable, skip_handshake=True)
            self.assertNotEqual(result.status, "error", result)
            servers = json.loads(path.read_text(encoding="utf-8-sig"))["mcpServers"]
            self.assertEqual(sorted(servers), ["other", "puppetmaster"])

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

    def test_doctor_reads_such_host_files(self) -> None:
        def claude(home: Path) -> None:
            (home / ".claude.json").write_text(
                _BOM + '{"mcpServers": {"puppetmaster": {"command": "python"}}}', encoding="utf-8")

        self.assertEqual(AgentRulesHostTests()._status(claude), "warn")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ".claude" / "settings.json"
            path.parent.mkdir()
            old = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/py -m puppetmaster.claim_hook"}]}]}}
            path.write_text(_BOM + json.dumps(old), encoding="utf-8")
            self.assertEqual(len(owned_legacy_hook_files(root, root / "home")), 1)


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

    def test_a_second_install_changes_nothing(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            install_hooks(cwd=root, targets=["claude", "cursor"], python=sys.executable)
            again = install_hooks(cwd=root, targets=["claude", "cursor"], python=sys.executable)
            self.assertEqual([outcome.status for outcome in again.outcomes], ["unchanged", "unchanged"])

    def test_hermes_entries(self) -> None:
        ours = {"pre_llm_call": [{"command": _claim_command("/py")}]}
        existing = {"pre_llm_call": [{"command": "echo MINE"}, {"command": "/old -m puppetmaster.claim_hook"}]}
        merged, changed = merge_hermes_hooks(existing, ours)
        self.assertTrue(changed)
        self.assertEqual(_commands(merged["pre_llm_call"]), ["echo MINE", _claim_command("/py")])
        stripped, changed = strip_hermes_hooks(merged)
        self.assertTrue(changed)
        self.assertEqual(stripped, {"pre_llm_call": [{"command": "echo MINE"}]})


class HooksInAnotherFormTests(unittest.TestCase):
    def test_the_file_is_not_changed(self) -> None:
        for hooks in ('["KEEPME"]', '{"Stop": {"KEEPME": 1}}', '"KEEPME"', '{"Stop": "KEEPME"}'):
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / ".claude" / "settings.json"
                path.parent.mkdir()
                text = '{"hooks": %s}\n' % hooks
                path.write_text(text, encoding="utf-8")
                self.assertEqual(install_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "error", hooks)
                self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_an_event_with_no_list_still_installs(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ".claude" / "settings.json"
            path.parent.mkdir()
            path.write_text('{"hooks": {"Stop": null, "Other": []}}', encoding="utf-8")
            self.assertEqual(install_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "installed")


if __name__ == "__main__":
    unittest.main()
