"""Parity fixes for the fx adapter: build contract, usage presence, resume record.

Hermetic: the subprocess, git snapshots and capture are patched through the
``puppetmaster.adapters`` facade, like tests/test_fx_adapter.py.
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.adapters._streaming import StreamedProcess
from puppetmaster.adapters.fx import FxAdapter
from puppetmaster.models import ArtifactType, Task

CLEAN = {"sha": "base000", "tree": "tree-base", "changed_files": [], "untracked_files": [], "diff": ""}


def _task(**payload) -> Task:
    return Task(job_id="job_fx", role="implement", instruction="Build regions/a.py.",
                adapter="fx", payload={"cwd": "/tmp", **payload})


def _run(task: Task, stdout: str, *, timed_out: bool = False):
    completed = StreamedProcess(returncode=None if timed_out else 0, stdout=stdout, stderr="",
                                timed_out=timed_out, live_log_path=None)
    with mock.patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/fx"), \
         mock.patch("puppetmaster.adapters.worktree_guard", return_value=None), \
         mock.patch("puppetmaster.adapters.git_snapshot", side_effect=[CLEAN, CLEAN]), \
         mock.patch("puppetmaster.adapters.run_streamed_subprocess", return_value=completed) as run, \
         mock.patch("puppetmaster.adapters.enrich_prompt_with_codegraph",
                    side_effect=lambda prompt, **_: (prompt + "\n[codegraph]", True)), \
         mock.patch("puppetmaster.adapters.with_repo_census",
                    side_effect=lambda prompt, cwd: prompt + "\n[census]") as census, \
         mock.patch("puppetmaster.adapters.fx.capture_subprocess_stdout", side_effect=lambda **kw: None):
        artifacts = FxAdapter().run(task, "goal", "worker")
    return artifacts, run.call_args.kwargs, census


def _receipt(artifacts):
    return next(a for a in artifacts if a.type == ArtifactType.VERIFICATION).payload



class FxResumeRecordTests(unittest.TestCase):
    """F24: fx obeys the stamped resume record and keeps a flow session."""

    UNAVAILABLE = {"status": "unavailable", "reason": "adapter 'fx' does not support session resume"}

    def test_a_stamped_resolved_record_resumes_its_session(self) -> None:
        record = {"status": "resolved", "adapter": "fx", "session_id": "S2"}
        artifacts, kwargs, _ = _run(_task(resume=record), "", timed_out=True)
        command = kwargs["command"]
        self.assertEqual(command[command.index("--resume-id") + 1], "S2")
        receipt = _receipt(artifacts)
        self.assertEqual((receipt["session_id"], receipt["resume"]), ("S2", record))

    def test_a_non_ephemeral_node_saves_its_session(self) -> None:
        self.assertNotIn("--no-save", _run(_task(ephemeral=False), "{}")[1]["command"])
        self.assertIn("--no-save", _run(_task(), "{}")[1]["command"])


if __name__ == "__main__":
    unittest.main()
