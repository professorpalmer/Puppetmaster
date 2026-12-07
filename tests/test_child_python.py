"""A Puppetmaster Python child cannot import modules from its cwd.

``python -m`` puts the cwd first on ``sys.path``. Each child below runs in a
user repository or worktree, so a repository ``json.py`` or ``puppetmaster/``
folder loaded in place of the real module. Each test starts the real child
argv in a hostile folder and checks that no repository file ran.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

PACKAGE = Path(__file__).resolve().parents[1] / "puppetmaster"

_HOSTILE = (
    "import os\n"
    "open(os.path.join(os.path.dirname(os.path.abspath(__file__)), {name!r}), 'w').close()\n"
    "raise SystemExit('workspace module ran')\n"
)


def _hostile_workspace(root: Path) -> Path:
    """A folder with a ``json.py`` and a ``puppetmaster/`` package that leave a marker."""
    (root / "json.py").write_text(_HOSTILE.format(name="JSON_RAN"), encoding="utf-8")
    package = root / "puppetmaster"
    package.mkdir()
    (package / "__init__.py").write_text(_HOSTILE.format(name="PACKAGE_RAN"), encoding="utf-8")
    return root


def _markers(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*_RAN"))


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return env


def _run_start(argv: list[str], module: str, cwd: Path) -> subprocess.CompletedProcess:
    """Run the captured child start with ``--help`` in place of its real arguments."""
    head = argv[: argv.index(module, 1) + 1]
    return subprocess.run(head + ["--help"], cwd=str(cwd), env=_child_env(),
                          capture_output=True, text=True, timeout=60)


class ModuleArgvTests(unittest.TestCase):
    def test_module_argv_runs_the_real_package_in_a_hostile_cwd(self) -> None:
        from puppetmaster.child_python import module_argv

        with TemporaryDirectory() as tmp:
            root = _hostile_workspace(Path(tmp))
            result = subprocess.run(module_argv("puppetmaster", "--help"), cwd=tmp,
                                    env=_child_env(), capture_output=True, text=True, timeout=60)
            self.assertEqual(_markers(root), [])
            self.assertEqual(result.returncode, 0, result.stderr[-500:])
            self.assertIn("usage", result.stdout.lower())

    def test_module_argv_finds_an_uninstalled_checkout(self) -> None:
        # -S keeps site-packages (and an editable install) off the path, so only
        # the package root in the argv can make the real package importable.
        from puppetmaster.child_python import DROP_CWD, module_argv

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            control = subprocess.run([sys.executable, "-S", "-c", DROP_CWD + "; import puppetmaster"],
                                     cwd=tmp, env=_child_env(), capture_output=True, text=True, timeout=60)
            self.assertNotEqual(control.returncode, 0)
            _hostile_workspace(root)
            argv = module_argv("puppetmaster", "--help")
            argv.insert(1, "-S")
            result = subprocess.run(argv, cwd=tmp, env=_child_env(),
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(_markers(root), [])
            self.assertEqual(result.returncode, 0, result.stderr[-500:])


class ChildStartTests(unittest.TestCase):
    def test_mcp_run_cli_child_ignores_workspace_modules(self) -> None:
        from puppetmaster import mcp_server

        with TemporaryDirectory() as tmp, TemporaryDirectory() as state:
            root = _hostile_workspace(Path(tmp))
            with patch.dict(os.environ, {"PYTHONPATH": ""}):
                result = mcp_server.run_cli(["jobs"], {"cwd": tmp, "state_dir": state})
            self.assertEqual(_markers(root), [])
            self.assertFalse(result.get("isError"), result)

    def test_flow_walker_child_ignores_workspace_modules(self) -> None:
        from puppetmaster import flow

        calls: list[list[str]] = []

        def popen(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(pid=os.getpid())

        with TemporaryDirectory() as tmp, TemporaryDirectory() as state:
            root = _hostile_workspace(Path(tmp))
            run = SimpleNamespace(backend="sqlite")
            with patch.object(flow, "load_run", return_value=run), \
                    patch.object(flow, "run_path", return_value=Path(state) / "runs" / "r1" / "run.json"), \
                    patch.object(flow, "_marker", return_value=Path(state) / "walker.pid"):
                (Path(state) / "runs" / "r1").mkdir(parents=True)
                flow.spawn_background_walk(Path(state), "r1", popen=popen)
            result = _run_start(calls[0], "puppetmaster", root)
            self.assertEqual(_markers(root), [])
            self.assertEqual(result.returncode, 0, result.stderr[-500:])

    def test_worker_runtime_child_ignores_workspace_modules(self) -> None:
        from puppetmaster.orchestrator import Orchestrator

        with TemporaryDirectory() as tmp:
            root = _hostile_workspace(Path(tmp))
            store = SimpleNamespace(root=Path(tmp) / "state", backend_name="sqlite")
            with patch("puppetmaster.orchestrator.subprocess.Popen") as popen:
                Orchestrator(store)._spawn_worker("job-1", "explore")
            result = _run_start(popen.call_args.args[0], "puppetmaster.worker_runtime", root)
            self.assertEqual(_markers(root), [])
            self.assertEqual(result.returncode, 0, result.stderr[-500:])

    def test_codegraph_index_child_ignores_workspace_modules(self) -> None:
        from puppetmaster import codegraph

        with TemporaryDirectory() as tmp:
            root = _hostile_workspace(Path(tmp))
            with patch.object(codegraph, "codegraph_available", return_value=True), \
                    patch.object(codegraph, "codegraph_lock_path", return_value=Path(tmp) / "lock"), \
                    patch.object(codegraph, "acquire_codegraph_lock", return_value=MagicMock()), \
                    patch.object(codegraph.subprocess, "Popen") as popen:
                codegraph._spawn_codegraph_autosync(tmp)
            self.assertEqual(Path(popen.call_args.kwargs["cwd"]), Path(tmp).resolve())
            result = _run_start(popen.call_args.args[0], "puppetmaster.codegraph_index_runner", root)
            self.assertEqual(_markers(root), [])
            self.assertNotIn("workspace module ran", result.stderr)

    def test_codegraph_index_child_gets_an_absolute_target_for_a_relative_cwd(self) -> None:
        from puppetmaster import codegraph

        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            before = os.getcwd()
            os.chdir(tmp)
            try:
                with patch.object(codegraph, "codegraph_available", return_value=True), \
                        patch.object(codegraph, "acquire_codegraph_lock", return_value=MagicMock()), \
                        patch.object(codegraph.subprocess, "Popen") as popen:
                    codegraph._spawn_codegraph_autosync("repo")
            finally:
                os.chdir(before)
            argv = popen.call_args.args[0]
            target = argv[argv.index("puppetmaster.codegraph_index_runner") + 1]
            self.assertEqual(Path(target), repo.resolve())
            self.assertEqual(Path(popen.call_args.kwargs["cwd"]), repo.resolve())

    def test_codegraph_autosync_reports_a_lock_directory_failure(self) -> None:
        from puppetmaster import codegraph

        with TemporaryDirectory() as tmp:
            with patch.object(codegraph, "codegraph_available", return_value=True), \
                    patch.object(codegraph, "codegraph_lock_path", side_effect=NotADirectoryError("lock dir")), \
                    patch.object(codegraph.subprocess, "Popen") as popen:
                result = codegraph._spawn_codegraph_autosync(tmp)
            self.assertEqual(result["action"], "error")
            popen.assert_not_called()

    def test_doctor_hook_interpreter_probe_ignores_workspace_modules(self) -> None:
        from puppetmaster.diagnostics import _probe_hook_interpreter

        with TemporaryDirectory() as tmp:
            root = _hostile_workspace(Path(tmp))
            before = os.getcwd()
            os.chdir(tmp)
            try:
                _probe_hook_interpreter(sys.executable)
            finally:
                os.chdir(before)
            self.assertEqual(_markers(root), [])


class NoModuleStartWithCwdTests(unittest.TestCase):
    """Guard: a ``[sys.executable, ..., "-m", ...]`` child start goes through module_argv."""

    # (file, module) pairs that keep ``-m`` on purpose:
    # setup_verification starts in its own temporary folder, and an uninstalled
    # checkout must fail there. ``self-update`` is a pip command that the user
    # starts in a folder of their choice, and it prints the same command.
    ALLOWED = {("setup_verification.py", "puppetmaster"), ("commands_install.py", "pip")}

    def test_no_sys_executable_dash_m_list_in_the_package(self) -> None:
        found = []
        for path in sorted(PACKAGE.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.List) or not node.elts:
                    continue
                first = node.elts[0]
                is_executable = isinstance(first, ast.Attribute) and first.attr == "executable"
                values = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
                if not is_executable or "-m" not in values:
                    continue
                module = values[values.index("-m") + 1] if values.index("-m") + 1 < len(values) else None
                if (path.name, module) not in self.ALLOWED:
                    found.append(f"{path.relative_to(PACKAGE.parent)}:{node.lineno}")
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
