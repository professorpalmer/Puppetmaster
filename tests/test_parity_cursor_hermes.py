"""Cursor SDK and Hermes adapters match the shared CLI worker contract."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401,E402

from puppetmaster.adapters._streaming import StreamedProcess  # noqa: E402
from puppetmaster.adapters.cursor import CursorAdapter  # noqa: E402
from puppetmaster.adapters.hermes import HermesAdapter  # noqa: E402
from puppetmaster.models import ArtifactType, Task  # noqa: E402

CLEAN = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
REPORT = json.dumps({"artifacts": [{"type": "finding", "claim": "Inspected", "evidence": ["a.py:1"]}]})
CURSOR_STDOUT = json.dumps({"status": "finished", "result": REPORT, "usage": {"inputTokens": 5, "outputTokens": 3}})
RESUME = {"status": "unavailable", "adapter": "cursor", "reason": "cursor workers never resume"}


def _run(adapter, task: Task, stdout: str, **streamed):
    completed = StreamedProcess(
        returncode=streamed.pop("returncode", 0), stdout=stdout, stderr="", **streamed
    )
    with patch("puppetmaster.adapters.resolve_command", side_effect=lambda name: f"/usr/bin/{name}"), patch(
        "puppetmaster.adapters.worktree_guard", return_value=None
    ), patch("puppetmaster.adapters.git_snapshot", side_effect=[CLEAN, CLEAN]), patch(
        "puppetmaster.adapters.run_streamed_subprocess", return_value=completed
    ) as run, patch(
        "puppetmaster.adapters.enrich_prompt_with_codegraph", side_effect=lambda prompt, **_: (prompt, False)
    ), patch(
        "puppetmaster.adapters.with_repo_census", side_effect=lambda prompt, cwd: prompt
    ), patch(
        "puppetmaster.adapters.prune_hermes_tool_sessions", return_value=None
    ), patch("puppetmaster.adapters.cursor.cursor_runner", return_value=Path("/runner.mjs")):
        artifacts = adapter.run(task, "goal", "worker")
    return artifacts, run


def _task(adapter: str, implement: bool, **payload) -> Task:
    base = {"cwd": str(Path.cwd()), "allow_dirty": True, "analyze_retry": False}
    if implement:
        base["mode"] = "implement"
    return Task(job_id="job", id="task", role="builder" if implement else "explore",
                instruction="Build a.py.", adapter=adapter, payload={**base, **payload})


CASES = (
    (CursorAdapter, "cursor", CURSOR_STDOUT),
    (HermesAdapter, "hermes", REPORT),
)


def _receipt(artifacts):
    return next(a for a in artifacts if a.type == ArtifactType.VERIFICATION).payload


class OutputLimitTests(unittest.TestCase):
    """F9, F19, F20, F21, F22: every Cursor and Hermes path enforces max_output_bytes."""

    def test_cap_hit_is_a_blocked_receipt_not_a_timeout(self) -> None:
        for adapter_type, name, stdout in CASES:
            for implement in (True, False):
                with self.subTest(adapter=name, implement=implement):
                    artifacts, run = _run(
                        adapter_type(), _task(name, implement, max_output_bytes=100), stdout,
                        returncode=None, timed_out=True, output_limit_hit=True,
                    )
                    receipt = _receipt(artifacts)
                    self.assertEqual(receipt["result"], "blocked")
                    self.assertEqual(receipt["failure"], "runtime_budget_exceeded")
                    self.assertEqual(receipt["max_output_bytes"], 100)
                    self.assertIn("tool output", receipt["counted_stream"])
                    self.assertEqual(run.call_count, 1)


class ResumeRecordTests(unittest.TestCase):
    """F25: a fresh run records why a requested resume did not happen."""

    def test_receipts_carry_the_resume_record(self) -> None:
        for adapter_type, name, stdout in CASES:
            for implement in (True, False):
                for timed_out in (False, True):
                    with self.subTest(adapter=name, implement=implement, timed_out=timed_out):
                        artifacts, _ = _run(adapter_type(), _task(name, implement, resume=dict(RESUME)), stdout,
                                            returncode=None if timed_out else 0, timed_out=timed_out)
                        self.assertEqual(_receipt(artifacts).get("resume"), RESUME)


if __name__ == "__main__":
    unittest.main()
