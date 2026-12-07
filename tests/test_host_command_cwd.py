"""A command that Puppetmaster writes for a host cannot import from the host cwd.

A host starts each MCP entry and each hook command with the user repository
as cwd. The old ``python -m`` form put that cwd first on ``sys.path``, so a
repository ``json.py`` or ``puppetmaster/`` folder ran in place of the real
module. The tests start the written commands in such a folder.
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

from puppetmaster.child_python import (  # noqa: E402
    _HOST_START,
    PACKAGE_ROOT,
    host_module_args,
    is_legacy_host_args,
)
from puppetmaster.diagnostics import _host_command_cwd_check  # noqa: E402
from puppetmaster.hook_installers import (  # noqa: E402
    _claim_command,
    _gate_command,
    executable_from_hook_command,
    install_hooks,
    is_legacy_hook_command,
    render_claude_hooks,
    render_cursor_hooks,
    uninstall_hooks,
)
from puppetmaster.installers import (  # noqa: E402
    install_cursor_mcp,
    install_omp_mcp,
    install_pi_mcp,
    mcp_server_args,
    uninstall_cursor_mcp,
    uninstall_omp_mcp,
    uninstall_pi_mcp,
)

OLD_ARGS = ["-m", "puppetmaster.mcp_server"]

_HOSTILE = (
    "import os\n"
    "open(os.path.join(os.path.dirname(os.path.abspath(__file__)), {name!r}), 'w').close()\n"
    "raise SystemExit('workspace module ran')\n"
)


def _hostile_workspace(root: Path) -> Path:
    (root / "json.py").write_text(_HOSTILE.format(name="JSON_RAN"), encoding="utf-8")
    package = root / "puppetmaster"
    package.mkdir()
    (package / "__init__.py").write_text(_HOSTILE.format(name="PACKAGE_RAN"), encoding="utf-8")
    return root


def _markers(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*_RAN"))


def _env(state: str, pythonpath: str = PACKAGE_ROOT) -> dict:
    # PYTHONPATH makes this checkout importable. Its entries come after the
    # cwd entry, so only the cwd entry can load a workspace module.
    env = dict(os.environ)
    env["PYTHONPATH"] = pythonpath
    env["PUPPETMASTER_STATE_DIR"] = state
    env["PUPPETMASTER_AUTO_INVOKE_DISABLED"] = "1"
    return env


_TOOLS_LIST = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}) + "\n"


def _first_json(stdout: str) -> dict:
    for line in stdout.splitlines():
        if line.strip().startswith("{"):
            return json.loads(line)
    return {}


class McpCommandRunTests(unittest.TestCase):
    def test_written_mcp_command_answers_in_a_hostile_cwd(self) -> None:
        with TemporaryDirectory() as tmp, TemporaryDirectory() as state:
            root = _hostile_workspace(Path(tmp))
            argv = [sys.executable, *mcp_server_args()]
            result = subprocess.run(argv, cwd=tmp, input=_TOOLS_LIST, env=_env(state),
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(_markers(root), [], result.stderr[-500:])
            response = _first_json(result.stdout)
            self.assertEqual(response.get("id"), 1, result.stderr[-500:])
            self.assertTrue(response["result"]["tools"])

    def test_old_mcp_command_runs_the_workspace_package(self) -> None:
        with TemporaryDirectory() as tmp, TemporaryDirectory() as state:
            root = _hostile_workspace(Path(tmp))
            result = subprocess.run([sys.executable, *OLD_ARGS], cwd=tmp, input=_TOOLS_LIST,
                                    env=_env(state),
                                    capture_output=True, text=True, timeout=120)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("workspace module ran", result.stderr)
            self.assertIn("puppetmaster/PACKAGE_RAN", _markers(root))

    def test_handshake_starts_the_new_form(self) -> None:
        from puppetmaster import installers

        seen: list = []

        def fake_run(argv, **kwargs):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout='{"result": {"tools": []}}\n', stderr="")

        with patch.object(installers.subprocess, "run", side_effect=fake_run):
            result = installers.handshake_mcp_server(sys.executable)
        self.assertTrue(result.ok)
        self.assertEqual(seen[0], [sys.executable, *mcp_server_args()])

    def test_handshake_passes_in_a_hostile_cwd(self) -> None:
        from puppetmaster.installers import handshake_mcp_server

        with TemporaryDirectory() as tmp, TemporaryDirectory() as state:
            _hostile_workspace(Path(tmp))
            with patch.dict(os.environ, {"PUPPETMASTER_STATE_DIR": state, "PYTHONPATH": PACKAGE_ROOT}):
                old = os.getcwd()
                os.chdir(tmp)
                try:
                    result = handshake_mcp_server(sys.executable, timeout_seconds=120)
                finally:
                    os.chdir(old)
            self.assertTrue(result.ok, result.error)


_POSIX_EXE = sys.executable.replace("\\", "/")


@unittest.skipUnless(shutil.which("sh"), "runs the hook through sh")
class HookCommandRunTests(unittest.TestCase):
    def _run(self, command: str, cwd: str, stdin: str, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", command], cwd=cwd, input=stdin, env=env,
                              capture_output=True, text=True, timeout=120)

    def test_claim_and_gate_commands_ignore_workspace_modules(self) -> None:
        with TemporaryDirectory() as tmp, TemporaryDirectory() as state:
            root = _hostile_workspace(Path(tmp))
            payload = json.dumps({"prompt": "hello", "cwd": tmp, "hook_event_name": "UserPromptSubmit"})
            for command in (_claim_command(sys.executable),
                            _gate_command("claude", "user-prompt", sys.executable)):
                result = self._run(command, tmp, payload, _env(state))
                self.assertEqual(_markers(root), [], command)
                self.assertNotIn("workspace module ran", result.stderr)
                self.assertEqual(result.returncode, 0, result.stderr[-500:])

    def test_old_hook_command_runs_the_workspace_package(self) -> None:
        with TemporaryDirectory() as tmp, TemporaryDirectory() as state:
            root = _hostile_workspace(Path(tmp))
            command = f"{_POSIX_EXE} -m puppetmaster.claim_hook"
            result = self._run(command, tmp, "{}", _env(state))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("workspace module ran", result.stderr)
            self.assertTrue(_markers(root))

    @unittest.skipIf(sys.platform == "win32", "uses a symlink to the interpreter")
    def test_interpreter_path_with_a_space_stays_one_argument(self) -> None:
        with TemporaryDirectory() as tmp, TemporaryDirectory() as state, TemporaryDirectory() as bins:
            root = _hostile_workspace(Path(tmp))
            folder = Path(bins) / "Program Files"
            folder.mkdir()
            link = folder / "python"
            os.symlink(sys.executable, link)
            command = _claim_command(str(link))
            self.assertEqual(executable_from_hook_command(command), str(link))
            result = self._run(command, tmp, "{}", _env(state))
            self.assertEqual(_markers(root), [])
            self.assertEqual(result.returncode, 0, result.stderr[-500:])


class HostArgvShapeTests(unittest.TestCase):
    def test_start_code_has_no_shell_expanded_character(self) -> None:
        # A hook command puts the start code in double quotes. These characters
        # are expanded or end the quotes in a POSIX shell, cmd.exe or PowerShell.
        self.assertEqual(set('"$`\\%!^').intersection(_HOST_START), set())

    def test_hook_commands_split_to_the_intended_argv(self) -> None:
        exe = "C:/Program Files/Python312/python.exe"
        gate = _gate_command("claude", "pre-tool", python=r"C:\Program Files\Python312\python.exe")
        self.assertEqual(
            shlex.split(gate, posix=True),
            [exe, "-c", _HOST_START, "puppetmaster", "invocation-gate", "--host", "claude", "--event", "pre-tool"],
        )
        claim = _claim_command("/usr/bin/python3")
        self.assertEqual(shlex.split(claim, posix=True),
                         ["/usr/bin/python3", "-c", _HOST_START, "puppetmaster.claim_hook"])
        self.assertEqual(executable_from_hook_command(gate), exe)

    def test_host_args_hold_no_path(self) -> None:
        self.assertEqual(host_module_args("puppetmaster.mcp_server"),
                         ["-c", _HOST_START, "puppetmaster.mcp_server"])
        self.assertEqual(mcp_server_args(), host_module_args("puppetmaster.mcp_server"))

    def test_host_start_puts_no_cwd_entry_on_the_path(self) -> None:
        with TemporaryDirectory() as tmp, TemporaryDirectory() as probe:
            _hostile_workspace(Path(tmp))
            (Path(probe) / "path_probe.py").write_text(
                "import json, sys\nprint(json.dumps(sys.path))\n", encoding="utf-8")
            result = subprocess.run([sys.executable, *host_module_args("path_probe")], cwd=tmp,
                                    env=_env(tmp, probe), capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr[-500:])
            path = json.loads(result.stdout)
            self.assertNotIn("", path)
            self.assertNotIn(tmp, path)
            self.assertNotIn(os.path.realpath(tmp), path)

    def test_only_the_old_form_is_legacy(self) -> None:
        self.assertTrue(is_legacy_host_args(OLD_ARGS))
        self.assertFalse(is_legacy_host_args(mcp_server_args()))

    def test_pi_extension_default_uses_the_host_start_code(self) -> None:
        ext = (Path(PACKAGE_ROOT) / "puppetmaster" / "pi_package" / "extensions" / "puppetmaster-mcp.ts")
        text = ext.read_text(encoding="utf-8")
        self.assertIn(_HOST_START.split("; import runpy")[0], text)
        self.assertIn("runpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)", text)
        self.assertNotIn('"-m", "puppetmaster.mcp_server"', text)

    def test_hermes_plugin_reads_both_forms(self) -> None:
        import importlib.util

        path = Path(PACKAGE_ROOT) / "puppetmaster" / "hermes_plugin" / "puppetmaster-learn" / "__init__.py"
        spec = importlib.util.spec_from_file_location("pm_learn_probe", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for args in (OLD_ARGS, mcp_server_args()):
            fake = type(sys)("hermes_cli.config")
            fake.load_config_readonly = lambda args=args: {
                "mcp_servers": {"puppetmaster": {"command": sys.executable, "args": args}}}
            with patch.dict(sys.modules, {"hermes_cli": type(sys)("hermes_cli"), "hermes_cli.config": fake}), \
                    patch.object(module.shutil, "which", return_value=None):
                self.assertEqual(module._puppetmaster_command()[0], sys.executable, args)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _read_entry(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["puppetmaster"]


class McpInstallerFormTests(unittest.TestCase):
    """Each JSON host: old entry rewritten, new entry unchanged, uninstall removes both."""

    def _old_config(self, extra: dict) -> dict:
        entry = {"command": sys.executable, "args": list(OLD_ARGS), "env": {"PM_KEY": "keep"}, **extra}
        return {"mcpServers": {"puppetmaster": entry, "other": {"command": "x", "args": ["-m", "y"]}}}

    def _check(self, path: Path, install, uninstall, extra: dict) -> None:
        for start in ("old", "new"):
            _write_json(path, self._old_config(extra))
            if start == "new":
                self.assertEqual(install().status, "installed")
                self.assertEqual(install().status, "unchanged")
            else:
                result = install()
                self.assertEqual(result.status, "installed")
            entry = _read_entry(path)
            self.assertEqual(entry["args"], mcp_server_args())
            self.assertEqual(entry["env"], {"PM_KEY": "keep"})
            other = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["other"]
            self.assertEqual(other, {"command": "x", "args": ["-m", "y"]})
            self.assertEqual(uninstall().status, "removed")
            self.assertNotIn("puppetmaster", json.loads(path.read_text(encoding="utf-8"))["mcpServers"])
        _write_json(path, self._old_config(extra))
        self.assertEqual(uninstall().status, "removed")
        self.assertNotIn("puppetmaster", json.loads(path.read_text(encoding="utf-8"))["mcpServers"])

    def test_cursor(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            self._check(
                path,
                lambda: install_cursor_mcp(target_path=path, python_executable=sys.executable, skip_handshake=True),
                lambda: uninstall_cursor_mcp(target_path=path),
                {},
            )

    def test_pi(self) -> None:
        from puppetmaster.installers import bundled_pi_package_dir

        pkg = bundled_pi_package_dir()
        with TemporaryDirectory() as tmp:
            agent = Path(tmp) / "agent"
            self._check(
                agent / "mcp.json",
                lambda: install_pi_mcp(agent_dir=agent, package_dir=pkg, python_executable=sys.executable,
                                       skip_handshake=True),
                lambda: uninstall_pi_mcp(agent_dir=agent, package_dir=pkg),
                {"transport": "stdio"},
            )

    def test_omp(self) -> None:
        with TemporaryDirectory() as tmp:
            agent = Path(tmp) / "agent"
            self._check(
                agent / "mcp.json",
                lambda: install_omp_mcp(agent_dir=agent, python_executable=sys.executable, skip_handshake=True),
                lambda: uninstall_omp_mcp(agent_dir=agent),
                {"type": "stdio"},
            )

    def test_hermes(self) -> None:
        try:
            import yaml  # type: ignore
        except Exception:
            self.skipTest("PyYAML is not installed")
        from puppetmaster.installers import install_hermes_mcp, uninstall_hermes_mcp

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            old = {"mcp_servers": {"puppetmaster": {"command": sys.executable, "args": list(OLD_ARGS),
                                                     "env": {"PM_KEY": "keep"}},
                                   "other": {"command": "x", "args": ["-m", "y"]}}}
            path.write_text(yaml.safe_dump(old), encoding="utf-8")
            install = lambda: install_hermes_mcp(target_path=path, python_executable=sys.executable,  # noqa: E731
                                                 skip_handshake=True)
            self.assertEqual(install().status, "installed")
            self.assertEqual(install().status, "unchanged")
            config = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertEqual(config["mcp_servers"]["puppetmaster"]["args"], mcp_server_args())
            self.assertEqual(config["mcp_servers"]["puppetmaster"]["env"], {"PM_KEY": "keep"})
            self.assertEqual(config["mcp_servers"]["other"], {"command": "x", "args": ["-m", "y"]})
            self.assertEqual(uninstall_hermes_mcp(target_path=path).status, "removed")
            path.write_text(yaml.safe_dump(old), encoding="utf-8")
            self.assertEqual(uninstall_hermes_mcp(target_path=path).status, "removed")

    def test_keys_wizard_writes_the_new_form(self) -> None:
        from puppetmaster.cli.commands_keys import _write_env_key

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            _write_env_key(path, "PM_KEY", "value")
            self.assertEqual(_read_entry(path)["args"], mcp_server_args())


@unittest.skipIf(sys.platform == "win32", "bash CLI stub")
class CliMcpInstallerFormTests(unittest.TestCase):
    """``codex`` and ``claude`` own their config; a stub prints the entry that ``mcp get`` shows."""

    def _stub(self, folder: Path, getter: str, args: list) -> tuple[Path, Path]:
        log = folder / "calls.log"
        stub = folder / "cli-stub"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            f'echo "$@" >> "{log}"\n'
            'if [ "$1" = "mcp" ] && [ "$2" = "get" ]; then\n'
            f"{getter}"
            f'  echo "  args: {" ".join(args)}"\n'
            "  exit 0\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return stub, log

    def test_codex_and_claude_rewrite_old_and_keep_new(self) -> None:
        from puppetmaster.installers import install_claude_mcp, install_codex_mcp

        getter = f'  echo "  command: {sys.executable}"\n'
        for args, expected in ((OLD_ARGS, "installed"), (mcp_server_args(), "unchanged")):
            with TemporaryDirectory() as tmp:
                codex_home = Path(tmp) / "codex"
                codex_home.mkdir()
                (codex_home / "config.toml").write_text(
                    "[mcp_servers.puppetmaster]\n"
                    f'command = "{sys.executable}"\n'
                    f"args = {json.dumps(args)}\n"
                    "startup_timeout_sec = 30\ntool_timeout_sec = 300\n",
                    encoding="utf-8",
                )
                stub, log = self._stub(Path(tmp), getter, args)
                with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
                    codex = install_codex_mcp(codex_executable=str(stub), skip_handshake=True)
                claude = install_claude_mcp(claude_executable=str(stub), skip_handshake=True)
                self.assertEqual(codex.status, expected, codex.messages)
                self.assertEqual(claude.status, expected, claude.messages)
                if expected == "installed":
                    self.assertIn(" ".join(mcp_server_args()), log.read_text(encoding="utf-8"))


class HookInstallerFormTests(unittest.TestCase):
    def _old(self, rendered):
        """The same hooks in the ``python -m`` form of releases up to 1.53.1."""
        if isinstance(rendered, dict):
            return {key: self._old(value) for key, value in rendered.items()}
        if isinstance(rendered, list):
            return [self._old(value) for value in rendered]
        if isinstance(rendered, str) and f'"{_HOST_START}"' in rendered:
            return rendered.replace(f'-c "{_HOST_START}"', "-m")
        return rendered

    def test_old_hooks_are_rewritten_and_new_hooks_are_kept(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = {"command": "echo mine"}
            old_cursor = self._old(render_cursor_hooks(sys.executable))
            self.assertTrue(is_legacy_hook_command(old_cursor["afterFileEdit"][0]["command"]))
            old_cursor["afterFileEdit"].insert(0, user)
            _write_json(root / ".cursor" / "hooks.json", {"version": 1, "hooks": old_cursor})
            _write_json(root / ".claude" / "settings.json",
                        {"env": {"A": "1"}, "hooks": self._old(render_claude_hooks(sys.executable))})
            first = install_hooks(cwd=root, targets=["cursor", "claude"], python=sys.executable)
            self.assertEqual([o.status for o in first.outcomes], ["installed", "installed"])
            cursor = json.loads((root / ".cursor" / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(cursor["hooks"], {**render_cursor_hooks(sys.executable),
                                               "afterFileEdit": [user, *render_cursor_hooks(sys.executable)["afterFileEdit"]]})
            claude = json.loads((root / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(claude["hooks"], render_claude_hooks(sys.executable))
            self.assertEqual(claude["env"], {"A": "1"})
            second = install_hooks(cwd=root, targets=["cursor", "claude"], python=sys.executable)
            self.assertEqual(second.overall_status, "unchanged")

    def test_uninstall_removes_both_forms(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            mixed = render_claude_hooks(sys.executable)
            mixed["Stop"] = self._old(render_claude_hooks(sys.executable))["PostToolUse"]
            _write_json(root / ".claude" / "settings.json", {"env": {"A": "1"}, "hooks": mixed})
            result = uninstall_hooks(cwd=root, targets=["claude"], scopes=["project"])
            self.assertEqual(result.overall_status, "removed")
            data = json.loads((root / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(data, {"env": {"A": "1"}})

    def test_codex_hooks(self) -> None:
        from puppetmaster.hook_installers import render_codex_hooks

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            path = home / ".codex" / "hooks.json"
            _write_json(path, {"hooks": self._old(render_codex_hooks(sys.executable))})
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CODEX_HOME", None)
                first = install_hooks(targets=["codex"], scope="global", home=home, python=sys.executable)
                self.assertEqual(first.outcomes[0].status, "installed")
                second = install_hooks(targets=["codex"], scope="global", home=home, python=sys.executable)
                self.assertEqual(second.outcomes[0].status, "unchanged")
                _write_json(path, {"hooks": self._old(render_codex_hooks(sys.executable))})
                removed = uninstall_hooks(targets=["codex"], scopes=["global"], home=home)
                self.assertEqual(removed.outcomes[0].status, "removed")

    def test_hermes_hooks(self) -> None:
        from puppetmaster.hook_installers import merge_hermes_hooks, render_hermes_hooks, strip_hermes_hooks

        old = {
            event: [{"command": f"{sys.executable} -m puppetmaster invocation-gate --host hermes --event x"}]
            for event in render_hermes_hooks(sys.executable)}
        merged, changed = merge_hermes_hooks(old, render_hermes_hooks(sys.executable))
        self.assertTrue(changed)
        self.assertEqual(merged, render_hermes_hooks(sys.executable))
        self.assertFalse(merge_hermes_hooks(merged, render_hermes_hooks(sys.executable))[1])
        self.assertEqual(strip_hermes_hooks(old), ({}, True))


class DoctorLegacyCommandTests(unittest.TestCase):
    def _env(self, root: Path) -> dict:
        return {
            "HOME": str(root / "home"),
            "PI_CODING_AGENT_DIR": str(root / "pi"),
            "OMP_AGENT_DIR": str(root / "omp"),
            "HERMES_HOME": str(root / "hermes"),
            "CODEX_HOME": str(root / "codex"),
        }

    def test_warns_for_old_entries_and_hooks(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            _write_json(home / ".cursor" / "mcp.json",
                        {"mcpServers": {"puppetmaster": {"command": sys.executable, "args": OLD_ARGS}}})
            _write_json(root / "omp" / "mcp.json",
                        {"mcpServers": {"puppetmaster": {"command": sys.executable, "args": OLD_ARGS}}})
            (root / "codex").mkdir()
            (root / "codex" / "config.toml").write_text(
                '[mcp_servers.puppetmaster]\ncommand = "/py"\nargs = ["-m", "puppetmaster.mcp_server"]\n',
                encoding="utf-8")
            _write_json(root / ".claude" / "settings.json",
                        {"hooks": {"Stop": [{"hooks": [{"type": "command",
                                                        "command": "/py -m puppetmaster.claim_hook"}]}]}})
            with patch.dict(os.environ, {"CODEX_HOME": str(root / "codex")}):
                check = _host_command_cwd_check(root, home=home, env=self._env(root))
            self.assertEqual(check.status, "warn")
            self.assertIn("puppetmaster install-cursor-mcp --global", check.detail)
            self.assertIn("puppetmaster install-omp-mcp", check.detail)
            self.assertIn("puppetmaster install-codex-mcp", check.detail)
            self.assertIn(".claude/settings.json (run `puppetmaster install-hooks`)", check.detail)

    def test_quiet_for_new_entries_and_hooks(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            new = {"mcpServers": {"puppetmaster": {"command": sys.executable,
                                                   "args": mcp_server_args()}}}
            _write_json(home / ".cursor" / "mcp.json", new)
            _write_json(root / "omp" / "mcp.json", new)
            _write_json(home / ".claude.json", new)
            (root / "codex").mkdir()
            (root / "codex" / "config.toml").write_text(
                f"[mcp_servers.puppetmaster]\ncommand = \"/py\"\nargs = {json.dumps(mcp_server_args())}\n"
                "[mcp_servers.other]\nargs = [\"-m\", \"other\"]\n",
                encoding="utf-8")
            _write_json(root / ".claude" / "settings.json", {"hooks": render_claude_hooks(sys.executable)})
            with patch.dict(os.environ, {"CODEX_HOME": str(root / "codex")}):
                check = _host_command_cwd_check(root, home=home, env=self._env(root))
            self.assertEqual(check.status, "ok", check.detail)


if __name__ == "__main__":
    unittest.main()
