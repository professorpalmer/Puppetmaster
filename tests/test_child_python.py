"""A Puppetmaster Python child cannot import modules from its cwd.

``python -m`` puts the cwd first on ``sys.path``. Each child below runs in a
user repository or worktree, so a repository ``json.py`` or ``puppetmaster/``
folder loaded in place of the real module. Each test starts the real child
argv in a hostile folder and checks that no repository file ran.
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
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



class ChildStartTests(unittest.TestCase):
    def test_mcp_run_cli_child_ignores_workspace_modules(self) -> None:
        from puppetmaster import mcp_server

        with TemporaryDirectory() as tmp, TemporaryDirectory() as state:
            root = _hostile_workspace(Path(tmp))
            with patch.dict(os.environ, {"PYTHONPATH": ""}):
                result = mcp_server.run_cli(["jobs"], {"cwd": tmp, "state_dir": state})
            self.assertEqual(_markers(root), [])
            self.assertFalse(result.get("isError"), result)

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


if __name__ == "__main__":
    unittest.main()
