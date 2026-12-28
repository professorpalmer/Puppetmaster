"""Regression coverage for CLI state routing when a worker has ``--cwd``."""

from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

import contextlib
import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import puppetmaster.cli._dispatch as dispatch
from puppetmaster.state import resolve_state_dir


class CliStateRoutingTests(unittest.TestCase):
    """The launcher shell and a worker workspace can be different projects."""

    @contextlib.contextmanager
    def _launcher_cwd(self, path: Path):
        old_cwd = Path.cwd()
        os.chdir(path)
        try:
            yield
        finally:
            os.chdir(old_cwd)

    def _start_detached_swarm(self, target: Path, *prefix: str) -> MagicMock:
        """Start the CLI path far enough to capture state-store/config routing."""
        detached = MagicMock(
            return_value={"job_id": "job_state_route", "launcher_pid": 4242}
        )
        store = MagicMock()
        argv = [*prefix, "swarm", "state routing", "--cwd", str(target)]
        with patch.object(dispatch, "create_store", return_value=store) as create_store, patch(
            "puppetmaster.platform_lock.is_adapter_enabled", return_value=True
        ), patch("puppetmaster.swarm_launch.detach_analysis_swarm", detached), contextlib.redirect_stdout(
            io.StringIO()
        ), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dispatch._main(argv), 0)
        self.create_store = create_store
        return detached

    def _assert_launcher_relative_state(
        self, actual: Path, launcher: Path, name: str
    ) -> None:
        """Compare path identity across symlink and Windows short-name aliases."""
        self.assertEqual(actual.name, name)
        self.assertTrue(actual.parent.samefile(launcher))

    def test_detached_swarm_uses_target_workspace_for_store_and_launcher_config(self) -> None:
        """A nested target repo must not persist under the launcher folder."""
        with TemporaryDirectory() as tmp:
            outer = Path(tmp) / "puppetmaster"
            target = outer / "Puppetmaster"
            target.mkdir(parents=True)
            with self._launcher_cwd(outer), patch(
                "puppetmaster.state.app_state_root", return_value=outer / "app-state"
            ):
                expected = resolve_state_dir(cwd=target)
                launcher_state = resolve_state_dir(cwd=outer)
                detached = self._start_detached_swarm(target)

            self.assertNotEqual(expected, launcher_state)
            self.assertEqual(self.create_store.call_args.args[1], expected)
            self.assertEqual(detached.call_args.kwargs["state_dir"], expected)
            self.assertEqual(detached.call_args.kwargs["cwd"], str(target))


if __name__ == "__main__":
    unittest.main()
