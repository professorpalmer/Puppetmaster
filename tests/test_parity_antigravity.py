"""Antigravity adapter parity with the Codex / Claude Code receipt contract."""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.adapters.antigravity import AntigravityAdapter
from puppetmaster.models import ArtifactType, Task

CLEAN = {"sha": "abc1234", "changed_files": [], "untracked_files": [], "tree": "t1", "diff": ""}


def _completed(stdout: str, *, returncode=0, timed_out=False) -> mock.MagicMock:
    return mock.MagicMock(returncode=returncode, stdout=stdout, stderr="",
                          timed_out=timed_out, live_log_path="/tmp/live.log")


def _run(task: Task, stdout: str, **completed):
    with mock.patch("puppetmaster.adapters.resolve_command", return_value="/usr/local/bin/agy"), \
            mock.patch("puppetmaster.adapters.git_snapshot", return_value=CLEAN), \
            mock.patch("puppetmaster.adapters.worktree_guard", return_value=None), \
            mock.patch("puppetmaster.adapters.enrich_prompt_with_codegraph",
                       side_effect=lambda prompt, **_: (prompt, False)), \
            mock.patch("puppetmaster.job_brief.resolve_job_brief_for_task",
                       return_value="JOB-BRIEF-SECTION"), \
            mock.patch("puppetmaster.adapters.run_streamed_subprocess",
                       return_value=_completed(stdout, **completed)) as run:
        artifacts = AntigravityAdapter().run(task, goal="goal", worker_id="w1")
    return artifacts, run.call_args.kwargs


def _task(**payload) -> Task:
    return Task(job_id="job-agy", id="task-agy", role="implement", instruction="Build regions/a.py.",
                payload={"allow_dirty": True, "allow_non_worktree": True, **payload})


def _verification(artifacts):
    return next(a for a in artifacts if a.type == ArtifactType.VERIFICATION)



class BuildContractTests(unittest.TestCase):
    """F45: an accept-edits worker gets the build contract and no job-wide brief."""

    def _prompt(self, **payload) -> str:
        _, kwargs = _run(_task(**payload), json.dumps({"status": "SUCCESS", "response": "ok"}))
        return json.loads(kwargs["stdin_data"].strip())["message"]["content"]

    def test_plan_worker_keeps_the_report_contract_and_the_brief(self) -> None:
        prompt = self._prompt(mode="plan")
        self.assertNotIn("Build mode", prompt)
        self.assertIn("JOB-BRIEF-SECTION", prompt)



class TimeoutConversationTests(unittest.TestCase):
    """F26: a timeout receipt records the one conversation the partial stream shows."""

    @staticmethod
    def _stream(*events) -> str:
        return "\n".join(json.dumps(e) for e in events) + "\nnot json"

    def _timeout(self, stdout: str):
        artifacts, _ = _run(_task(mode="plan"), stdout, returncode=None, timed_out=True)
        return _verification(artifacts).payload

    def test_one_observed_conversation_is_recorded(self) -> None:
        payload = self._timeout(self._stream(
            {"event": "init", "init": {"conversation_id": "conv-1"}},
            {"event": "step_update", "conversation_id": "conv-1"}))
        self.assertEqual(payload["conversation_id"], "conv-1")
        self.assertEqual(payload["failure"], "timeout")


if __name__ == "__main__":
    unittest.main()
