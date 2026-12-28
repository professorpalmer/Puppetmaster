"""Regression tests for write_scope attribution path matching.

Event paths are put in repo root form when they are recorded, and the gate
compares exact paths (bugs 56e0b53a-1 and 56e0b53a-4).
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster.gates import _gate_write_scope
from puppetmaster.models import Artifact, ArtifactType
from puppetmaster.worker_attribution import (
    RepoFrame,
    claude_tool_use_references,
    path_is_referenced,
)


def _patch(files, referenced, baseline):
    return Artifact(
        job_id="j", task_id="t", type=ArtifactType.PATCH, created_by="w",
        confidence=1.0, evidence=[],
        payload={
            "worker_delta_attributed": True,
            "files": files,
            "worker_referenced_paths": referenced,
            "baseline_dirty_paths": baseline,
        },
    )


def _gate(files, referenced, baseline):
    with TemporaryDirectory() as tmp:
        result = _gate_write_scope(
            "ws", {"scope": ["src/*"]}, [_patch(files, referenced, baseline)], Path(tmp)
        )
    detail = result.detail or {}
    return result.passed, detail.get("concurrent_changes"), detail.get("out_of_scope")


def _claude_edits(*paths):
    return json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": path}} for path in paths
    ]}})



class BaselineDirtyMatchTests(unittest.TestCase):
    """Bug 56e0b53a-4: a dirty root file does not excuse a subdirectory file."""

    def test_dirty_root_file_does_not_excuse_new_subdir_file(self) -> None:
        passed, concurrent, out = _gate(["docs/README.md"], [], ["README.md"])
        self.assertFalse(passed)
        self.assertEqual(out, ["docs/README.md"])
        self.assertIsNone(concurrent)


class SubdirectoryWorkerTests(unittest.TestCase):
    """A worker in a repo subdirectory names its files relative to its cwd."""

    def test_subdir_worker_edit_is_charged_to_the_worker(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            (repo / ".git").mkdir()
            (repo / "pkg").mkdir()
            cwd = repo / "pkg"
            refs = claude_tool_use_references(_claude_edits(str(cwd / "x.py"), "y.py"), cwd)
            self.assertEqual(refs.paths, ["pkg/x.py", "pkg/y.py"])
            self.assertTrue(path_is_referenced("pkg/x.py", refs))
            self.assertFalse(path_is_referenced("x.py", refs))
            passed, concurrent, out = _gate(["pkg/x.py"], refs.paths, ["pkg/x.py"])
        self.assertFalse(passed)
        self.assertEqual(out, ["pkg/x.py"])
        self.assertIsNone(concurrent)


class CanonicalPathTests(unittest.TestCase):
    """The repo root form of an event path."""

    def setUp(self) -> None:
        self.frame = RepoFrame(Path("/repo/pkg"), Path("/repo"))

    def test_linked_folder_above_an_absent_file(self) -> None:
        with TemporaryDirectory() as tmp:
            real = Path(tmp).resolve() / "real"
            (real / "pkg").mkdir(parents=True)
            link = Path(tmp).resolve() / "link"
            try:
                link.symlink_to(real, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("no symlinks on this host")
            frame = RepoFrame(real / "pkg", real)
            self.assertEqual(frame.canonical(str(link / "pkg" / "absent.py")), "pkg/absent.py")
            self.assertEqual(frame.canonical(str(link / "new" / "absent.py")), "new/absent.py")


if __name__ == "__main__":
    unittest.main()
