"""Opt-in per-job isolation for full-edit verbs.

Field report (2026-09-30): implement workers edit the caller's checkout in
place (behind a clean-tree guard), so three parallel workers needed worktrees
made by hand, and one launched against the live checkout would have raced the
caller's own edits. ``isolate`` gives each job its own worktree and branch.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from puppetmaster.isolated_worktree import create_isolated_worktree


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class IsolatedWorktreeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.repo = root / "repo"
        (self.repo / "webapp" / "node_modules" / "pkg").mkdir(parents=True)
        (self.repo / ".venv").mkdir()
        (self.repo / "webapp" / "app.ts").write_text("export {}\n")
        (self.repo / ".gitignore").write_text("node_modules/\n.venv/\n")
        _git(self.repo, "init", "-q")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        self.state = root / "state"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_each_job_gets_its_own_branch_and_checkout_from_head(self) -> None:
        first = create_isolated_worktree(str(self.repo / "webapp"), self.state)
        second = create_isolated_worktree(str(self.repo / "webapp"), self.state)
        self.assertNotEqual(first["branch"], second["branch"])
        self.assertNotEqual(first["worktree"], second["worktree"])
        self.assertTrue(first["cwd"].endswith("webapp"))
        self.assertTrue((Path(first["cwd"]) / "app.ts").exists())
        self.assertEqual(_git(Path(first["worktree"]), "rev-parse", "HEAD"), _git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(_git(self.repo, "status", "--porcelain"), "")

    def test_ignored_dependency_dirs_are_linked_not_copied(self) -> None:
        made = create_isolated_worktree(str(self.repo), self.state)
        worktree = Path(made["worktree"])
        self.assertTrue(os.path.islink(worktree / "webapp" / "node_modules"))
        self.assertTrue((worktree / "webapp" / "node_modules" / "pkg").is_dir())
        self.assertTrue(os.path.islink(worktree / ".venv"))
        self.assertEqual(_git(worktree, "status", "--porcelain"), "")

    @staticmethod
    def _sleep_with(sleep):
        # Only the clock of this module: subprocess sleeps too while it waits for git.
        return patch("puppetmaster.isolated_worktree.time", SimpleNamespace(sleep=sleep, strftime=time.strftime))

    def _half_made_entry(self) -> tuple[Path, str]:
        """The entry of another worktree, as it is while its git still writes it."""
        create_isolated_worktree(str(self.repo), self.state)
        (entry,) = (self.repo / ".git" / "worktrees").iterdir()
        whole = (entry / "commondir").read_text()
        (entry / "commondir").write_text("")
        return entry / "commondir", whole

    def test_waits_for_a_worktree_that_another_git_makes_at_that_moment(self) -> None:
        commondir, whole = self._half_made_entry()
        pauses: list[float] = []

        def other_git_goes_on(seconds: float) -> None:
            pauses.append(seconds)
            if len(pauses) == 2:
                commondir.write_text(whole)

        with self._sleep_with(other_git_goes_on):
            made = create_isolated_worktree(str(self.repo), self.state)
        self.assertEqual(len(pauses), 2)
        self.assertTrue((Path(made["worktree"]) / "webapp" / "app.ts").exists())
        self.assertEqual(_git(Path(made["worktree"]), "branch", "--show-current"), made["branch"])
        self.assertEqual(_git(self.repo, "rev-parse", made["branch"]), made["base"])

    def test_an_entry_that_stays_broken_is_an_error(self) -> None:
        self._half_made_entry()
        pauses: list[float] = []
        with self._sleep_with(pauses.append):
            with self.assertRaisesRegex(ValueError, "commondir"):
                create_isolated_worktree(str(self.repo), self.state)
        self.assertEqual(pauses, [0.05, 0.1, 0.2, 0.4, 0.8])

    def test_a_folder_name_with_pattern_characters_keeps_its_link_out_of_git(self) -> None:
        (self.repo / "a[1]" / "node_modules").mkdir(parents=True)
        (self.repo / "a[1]" / "x").write_text("x")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "names")
        made = create_isolated_worktree(str(self.repo), self.state)
        self.assertIn("a[1]/node_modules", made["linked"])
        self.assertEqual(_git(Path(made["worktree"]), "status", "--porcelain"), "")

    def test_a_rule_of_the_user_with_no_newline_after_it_stays_whole(self) -> None:
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("# mine\n*.log")
        create_isolated_worktree(str(self.repo), self.state)
        create_isolated_worktree(str(self.repo), self.state)
        self.assertEqual(sorted(exclude.read_text().splitlines()),
                         ["# mine", "*.log", "/.venv", "/webapp/node_modules"])

    def test_refuses_outside_a_git_checkout(self) -> None:
        with self.assertRaises(ValueError):
            create_isolated_worktree(self._tmp.name, self.state)


if __name__ == "__main__":
    unittest.main()


class FullEditVerbIsolationTest(unittest.TestCase):
    def test_isolate_retargets_the_job_cwd_and_reports_the_branch(self) -> None:
        from puppetmaster.mcp_server import _full_edit_workspace

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "a.txt").write_text("a\n")
            _git(repo, "init", "-q")
            _git(repo, "add", "-A")
            _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
            args = {"cwd": str(repo), "isolate": True, "state_dir": str(Path(tmp) / "state")}
            self.assertIsNone(_full_edit_workspace(args))
            self.assertNotEqual(args["cwd"], str(repo))
            self.assertTrue(Path(args["cwd"], "a.txt").exists())
            self.assertTrue(args["_isolation"]["branch"].startswith("pm/implement-"))

    def test_isolate_outside_a_repo_is_a_clear_tool_error(self) -> None:
        from puppetmaster.mcp_server import _full_edit_workspace

        with tempfile.TemporaryDirectory() as tmp:
            result = _full_edit_workspace({"cwd": tmp, "isolate": True, "state_dir": str(Path(tmp) / "s")})
            self.assertTrue(result and result.get("isError"))
