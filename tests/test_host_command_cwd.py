"""A command that Puppetmaster writes for a host cannot import from the host cwd.

A host starts each MCP entry and each hook command with the user repository
as cwd. The old ``python -m`` form put that cwd first on ``sys.path``, so a
repository ``json.py`` or ``puppetmaster/`` folder ran in place of the real
module. The tests start the written commands in such a folder.
"""

from __future__ import annotations

import json
import os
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
)
from puppetmaster.diagnostics import _host_command_cwd_check  # noqa: E402
from puppetmaster.hook_installers import (  # noqa: E402
    _claim_command,
    _gate_command,
    install_hooks,
    is_legacy_hook_command,
    render_claude_hooks,
    render_cursor_hooks,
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


if __name__ == "__main__":
    unittest.main()
