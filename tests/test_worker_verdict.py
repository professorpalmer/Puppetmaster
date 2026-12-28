"""Strict worker-verdict parsing and durable storage coverage."""
from __future__ import annotations

import unittest

from puppetmaster.models import Task
from puppetmaster.adapters.cursor import cursor_result_artifacts
from puppetmaster.worker_verdict import (
    parse_terminal_verdict,
)


class WorkerVerdictTests(unittest.TestCase):

    def test_missing_malformed_or_duplicate_verdict_never_parses(self) -> None:
        for text in (
            "finished",
            "VERDICT: PASS - reason\nmore output",
            "VERDICT: PASS - one\nVERDICT: FAIL - two",
            "VERDICT: PASS reason",
            "VERDICT: MAYBE - reason",
            "VERDICT: PASS - ",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_terminal_verdict(text))

    def test_adapter_native_final_outputs_are_table_driven(self) -> None:
        for adapter in ("cursor", "claude-code", "codex", "hermes", "antigravity", "openai"):
            with self.subTest(adapter=adapter):
                task = Task(job_id="job", role="review", instruction="review", adapter=adapter)
                artifacts = cursor_result_artifacts(
                    task, "worker", "report\nVERDICT: PASS - final checks passed", adapter=adapter
                )
                self.assertEqual(
                    artifacts[-1].payload.get("kind"), "worker_verdict"
                )
                self.assertEqual(artifacts[-1].payload["adapter"], adapter)

    def test_agentic_tool_verdict_is_normalized(self) -> None:
        from puppetmaster.adapters.agentic import _items_to_artifacts

        task = Task(job_id="job", role="review", instruction="review", adapter="agentic")
        artifacts = _items_to_artifacts(
            task, "worker", [{"type": "worker_verdict", "verdict": "FAIL", "reason": "red"}]
        )
        self.assertEqual(artifacts[0].payload["kind"], "worker_verdict")
        self.assertEqual(artifacts[0].payload["result"], "failed")
