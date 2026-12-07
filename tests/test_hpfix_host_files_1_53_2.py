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
from puppetmaster.codex_home import array_strings, table_keys  # noqa: E402
from puppetmaster.diagnostics import _agent_rules_check, _host_command_cwd_check  # noqa: E402
from puppetmaster.hook_installers import (  # noqa: E402
    _claim_command,
    _shell_safe_executable,
    executable_from_hook_command,
    install_hooks,
    merge_hermes_hooks,
    merge_hook_maps,
    owned_legacy_hook_files,
    render_claude_hooks,
    strip_hermes_hooks,
    strip_hook_maps,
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
    def test_a_first_word_that_a_shell_reads_as_an_assignment_has_quotes(self) -> None:
        self.assertEqual(_shell_safe_executable("a=b/python"), '"a=b/python"')
        self.assertEqual(executable_from_hook_command(_claim_command("a=b/python")), "a=b/python")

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

    def test_cursor_entry_is_a_registered_host(self) -> None:
        def write(home: Path) -> None:
            (home / ".cursor").mkdir()
            (home / ".cursor" / "mcp.json").write_text(
                '{"mcpServers": {"puppetmaster": {"command": "python"}}}', encoding="utf-8")

        self.assertEqual(self._status(write), "warn")

    def test_other_servers_are_not_a_registered_host(self) -> None:
        def write(home: Path) -> None:
            (home / ".cursor").mkdir()
            (home / ".cursor" / "mcp.json").write_text('{"mcpServers": {"other": {}}}', encoding="utf-8")
            (home.parent / "proj" / ".cursor").mkdir()
            (home.parent / "proj" / ".cursor" / "mcp.json").write_text("[]", encoding="utf-8")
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

    def test_a_key_that_ends_with_a_dot_is_not_a_key(self) -> None:
        self.assertIsNone(table_keys("mcp_servers.puppetmaster.= 1\n", _CODEX_TABLE))

    def test_the_first_value_wins_in_an_inline_table(self) -> None:
        text = 'mcp_servers = { puppetmaster = { x = 1, x = 2 } }\n'
        self.assertEqual(table_keys(text, _CODEX_TABLE), {"x": "1"})

    def test_an_inline_table_of_more_than_one_line(self) -> None:
        text = '[mcp_servers]\npuppetmaster = { command = "py", args = ["-m",\n"b"] }\nnext = 1\n'
        self.assertEqual(table_keys(text, _CODEX_TABLE), {"command": '"py"', "args": '["-m",\n"b"]'})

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
        self.assertEqual(table_keys(text.replace("\n", "\r\n"), _CODEX_TABLE)["command"], '"py"')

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
            '[mcp_servers.puppetmaster]\nargs = [ # note\n  "-m", "puppetmaster.mcp_server" ]\n',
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


_UTF16 = '{"mcpServers": {"KEEPME": {}}, "hooks": {}}'.encode("utf-16")


class OtherEncodingAndEmptyFileTests(unittest.TestCase):
    def test_an_install_does_not_change_a_file_that_is_not_utf8(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            mcp = root / "mcp.json"
            mcp.write_bytes(_UTF16)
            result = install_cursor_mcp(target_path=mcp, python_executable=sys.executable, skip_handshake=True)
            self.assertEqual(result.status, "error")
            self.assertEqual(mcp.read_bytes(), _UTF16)
            settings = root / ".claude" / "settings.json"
            settings.parent.mkdir()
            settings.write_bytes(_UTF16)
            self.assertEqual(install_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "error")
            self.assertEqual(settings.read_bytes(), _UTF16)

    def test_a_file_of_other_blank_characters_is_not_changed(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            mcp = root / "mcp.json"
            mcp.write_text("\u00a0\n", encoding="utf-8")
            result = install_cursor_mcp(target_path=mcp, python_executable=sys.executable, skip_handshake=True)
            self.assertEqual(result.status, "error")
            settings = root / ".claude" / "settings.json"
            settings.parent.mkdir()
            settings.write_text("\u00a0\n", encoding="utf-8")
            self.assertEqual(install_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "error")
            self.assertEqual(settings.read_text(encoding="utf-8"), "\u00a0\n")

    def test_an_install_on_a_path_that_is_a_folder_is_an_error(self) -> None:
        with TemporaryDirectory() as tmp:
            mcp = Path(tmp) / "mcp.json"
            mcp.mkdir()
            result = install_cursor_mcp(target_path=mcp, python_executable=sys.executable, skip_handshake=True)
            self.assertEqual(result.status, "error")
            self.assertTrue(mcp.is_dir())

    def test_doctor_goes_to_the_next_rules_file(self) -> None:
        def write(home: Path) -> None:
            (home.parent / "proj" / "AGENTS.md").write_bytes("puppetmaster_route_task".encode("utf-16"))
            (home / ".claude").mkdir()
            (home / ".claude" / "CLAUDE.md").write_text("puppetmaster_route_task\n", encoding="utf-8")

        self.assertEqual(AgentRulesHostTests()._status(write), "ok")

    def test_an_empty_file_is_a_missing_file(self) -> None:
        for text in ("", " \n"):
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                mcp = root / "mcp.json"
                mcp.write_text(text, encoding="utf-8")
                result = install_cursor_mcp(target_path=mcp, python_executable=sys.executable, skip_handshake=True)
                self.assertNotEqual(result.status, "error", result)
                self.assertIn("puppetmaster", json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"])
                settings = root / ".claude" / "settings.json"
                settings.parent.mkdir()
                settings.write_text(text, encoding="utf-8")
                self.assertEqual(install_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "installed")


class EventWithNoEntryOfOursTests(unittest.TestCase):
    def test_a_removal_keeps_it(self) -> None:
        ours = render_claude_hooks(sys.executable)
        event = next(iter(ours))
        for value in ([], {"command": "echo MINE"}, "text", None):
            data = {"x": 1, "hooks": {"Mine": value}}
            self.assertEqual(strip_hook_maps(data), (data, False), value)
            self.assertEqual(strip_hermes_hooks({"mine": value}), ({"mine": value}, False), value)
            both = {"x": 1, "hooks": {"Mine": value, event: list(ours[event])}}
            self.assertEqual(strip_hook_maps(both), (data, True), value)
            self.assertEqual(
                strip_hermes_hooks({"mine": value, "ours": [{"command": _claim_command("/py")}]}),
                ({"mine": value}, True), value)

    def test_a_removal_takes_our_entry_that_is_not_in_a_list(self) -> None:
        ours = {"command": _claim_command("/py")}
        group = {"matcher": "Bash", "hooks": [ours]}
        self.assertEqual(strip_hook_maps({"x": 1, "hooks": {"Stop": group}}), ({"x": 1}, True))
        self.assertEqual(strip_hermes_hooks({"mine": [], "ours": ours}), ({"mine": []}, True))

    def test_a_group_with_its_own_command_stays(self) -> None:
        ours = {"command": _claim_command("/py")}
        group = {"command": "echo MINE", "hooks": [ours]}
        merged, _ = merge_hook_maps({"hooks": {"Stop": [group]}}, {"Stop": [ours]})
        self.assertEqual(merged["hooks"]["Stop"], [{"command": "echo MINE", "hooks": []}, ours])

    def test_a_removal_with_hooks_that_are_not_an_object(self) -> None:
        for hooks in (["x"], "x", None):
            data = {"hooks": hooks}
            self.assertEqual(strip_hook_maps(data), (data, False), hooks)

    def test_a_file_with_no_hook_of_ours_is_not_written(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ".claude" / "settings.json"
            path.parent.mkdir()
            text = '{"hooks": {"Stop": []}}'
            path.write_text(text, encoding="utf-8")
            self.assertEqual(uninstall_hooks(cwd=root, targets=["claude"]).outcomes[0].status, "unchanged")
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_a_merge_keeps_a_value_that_is_not_a_list(self) -> None:
        ours = {"pre_llm_call": [{"command": _claim_command("/py")}]}
        mine = {"command": "echo MINE"}
        merged, changed = merge_hermes_hooks({"pre_llm_call": mine}, ours)
        self.assertTrue(changed)
        self.assertEqual(merged["pre_llm_call"], [mine] + ours["pre_llm_call"])
        merged, changed = merge_hook_maps({"hooks": {"pre_llm_call": mine}}, ours)
        self.assertEqual(merged["hooks"]["pre_llm_call"], [mine] + ours["pre_llm_call"])


if __name__ == "__main__":
    unittest.main()
