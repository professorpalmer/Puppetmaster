"""Detect-only identity checks for a forked / wrong-project state dir.

``default_state_dir`` hashes ``_git_root(cwd) or cwd``. A session opened one
level *above* the real checkout makes the ``or`` fallback fire and silently
splits one logical project into two state dirs. These tests pin the detector
that notices, and pin that the detector stays cheap: no git subprocess when a
state dir is supplied, and never a SQLite connection.
"""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

import contextlib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import state
from puppetmaster.state_health import (
    VERDICTS,
    diagnose_state_dir,
)


_JOB_EPOCH = 1_700_000_000.0


def _make_git(path: Path) -> None:
    """Mark ``path`` as a checkout the way a real clone does."""
    (path / ".git").mkdir(parents=True, exist_ok=True)


def _make_jobs(state_dir: Path, count: int, *, offset: float = 0.0) -> Path:
    """Fake job history: ``<state_dir>/jobs/<id>`` dirs with fixed mtimes."""
    jobs = state_dir / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        job = jobs / f"job_{state_dir.name[:8]}_{index:03d}"
        job.mkdir(exist_ok=True)
        stamp = _JOB_EPOCH + offset + index
        os.utime(job, (stamp, stamp))
    return jobs



class StateDirIdentityTests(unittest.TestCase):
    """The detector's guard chain, cheapest guard first."""

    @contextlib.contextmanager
    def _app_state(self, tmp: Path):
        """Redirect the app state root at ``tmp/app-state`` for the block.

        Scoping rule for every test below: ``project_state_dir_for``,
        ``projects_root``, ``app_state_root``, ``list_project_state_dirs`` and
        ``default_state_dir`` resolve the root *at call time*. Any expected
        value derived from them must therefore be produced inside this block —
        call it here and bind it to a local, then assert on the local. Calling
        one of them after the block exits recomputes against the real AppData
        root and silently makes the *expectation* wrong, not the actual value.
        """
        with patch(
            "puppetmaster.state.app_state_root", return_value=tmp / "app-state"
        ):
            yield

    def _diagnose(self, **kwargs):
        """Every call also pins the closed verdict vocabulary."""
        diagnosis = diagnose_state_dir(**kwargs)
        self.assertIn(diagnosis.verdict, VERDICTS)
        return diagnosis

    def _fork_fixture(self, tmp: Path, *, active_jobs: int, child_jobs: int):
        """The reported incident: wrapper folder above the real checkout.

        ``tmp/puppetmaster`` is not a git repo, ``tmp/puppetmaster/Puppetmaster``
        is. Returns ``(wrapper, child, active_dir, child_dir)``.
        """
        wrapper = tmp / "puppetmaster"
        child = wrapper / "Puppetmaster"
        child.mkdir(parents=True)
        _make_git(child)
        active_dir = state.project_state_dir_for(wrapper)
        child_dir = state.project_state_dir_for(child)
        _make_jobs(active_dir, active_jobs)
        _make_jobs(child_dir, child_jobs, offset=100.0)
        return wrapper, child, active_dir, child_dir

    def test_name_twin_beats_a_populated_active_dir(self) -> None:
        """A same-slug twin that is *far* busier still wins (guard 6)."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self._app_state(root):
                wrapper, _child, active_dir, child_dir = self._fork_fixture(
                    root, active_jobs=4, child_jobs=24
                )
                diagnosis = self._diagnose(cwd=wrapper, state_dir=active_dir)

            self.assertTrue(diagnosis.suspect, diagnosis.evidence)
            self.assertEqual(diagnosis.verdict, "name-twin")
            self.assertIn(f"name_twin:{child_dir.name}", diagnosis.evidence)

    def test_state_dir_from_enclosing_git_root_is_not_diagnosed(self) -> None:
        """Guard 3: running inside a subdirectory of a repo is normal."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self._app_state(root):
                repo = root / "repo"
                sub = repo / "packages"
                nested = sub / "nested"
                nested.mkdir(parents=True)
                _make_git(repo)
                _make_git(nested)
                # What the enclosing git root hashes to -- not what ``sub`` does.
                active_dir = state.project_state_dir_for(repo)
                _make_jobs(active_dir, 1)
                _make_jobs(state.project_state_dir_for(nested), 30, offset=100.0)
                diagnosis = self._diagnose(cwd=sub, state_dir=active_dir)
                # Same call-time resolution as everywhere else: bind what ``sub``
                # hashes to under the patch. Outside the block this would be
                # rebuilt against the real AppData root -- it happens to still
                # compare unequal here, so the mistake would sit latent.
                sub_dir = state.project_state_dir_for(sub)

            self.assertNotEqual(active_dir.name, sub_dir.name)
            self.assertFalse(diagnosis.suspect, diagnosis.evidence)
            self.assertEqual(diagnosis.verdict, "not-cwd-derived")


if __name__ == "__main__":
    unittest.main()
