"""Usage quality survives the ledger, pricing keeps unknown counts unknown,
and failure classification needs an explicit credential diagnosis."""

from __future__ import annotations

import json
import unittest

import hermetic_env  # noqa: F401
from puppetmaster.cost import price_job
from puppetmaster.model_registry import ModelSpec
from puppetmaster.models import Artifact, ArtifactType



def _usage_artifact(task_id: str, **payload) -> Artifact:
    return Artifact(job_id="j", task_id=task_id, type=ArtifactType.VERIFICATION, created_by="test",
                    confidence=1.0, evidence=[], payload=dict(payload, model="m"))


class PresencePricingTests(unittest.TestCase):
    def _price(self, billing: str, **payload):
        spec = ModelSpec(id="codex/m", adapter="codex", adapter_model_name="m", billing=billing,
                         input_per_mtok_usd=1, output_per_mtok_usd=2)
        return price_job([_usage_artifact("t", **payload)], [spec]).tasks[0]

    def test_unknown_billable_count_is_unpriced_not_zero(self) -> None:
        for payload, unknown in (({"tokens_in": None, "tokens_out": 10}, ["tokens_in"]),
                                 ({"tokens_in": 10, "tokens_out": None}, ["tokens_out"]),
                                 ({"tokens_in": 10, "tokens_out": 1, "cached_input_tokens": None},
                                  ["cached_input_tokens"])):
            with self.subTest(payload=payload):
                task = self._price("api", **payload)
                self.assertFalse(task.priced)
                self.assertIsNone(task.api_equivalent_cost_usd)
                self.assertEqual(task.usage_unknown, unknown)

    def test_cache_over_input_is_invalid_and_unpriced(self) -> None:
        task = self._price("api", tokens_in=100, tokens_out=1, cached_input_tokens=300)
        self.assertFalse(task.priced)
        self.assertEqual(task.usage_invalid, ["cached_exceeds_input"])


class TranscriptIsNotDiagnosisTests(unittest.TestCase):
    """Claude Code, Cursor and Antigravity stdout is the worker's own JSON output."""

    CHATTER = ("Fixed the 401 handler and the login flow; added rate limit backoff, "
               "a network timeout and an api key check. Billing quota tests pass.")

    def test_claude_code_transcript_is_not_a_failure_class(self) -> None:
        from puppetmaster.failure import (claude_code_diagnosis, classify_claude_code_failure,
                                          json_output_diagnostic)

        def classify(*events):
            stdout = "\n".join(json.dumps(e) for e in events)
            return classify_claude_code_failure("\n" + json_output_diagnostic(stdout, claude_code_diagnosis))

        said = {"type": "assistant", "message": {"content": [{"type": "text", "text": self.CHATTER}]}}
        tool = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "permission denied"}]}}
        self.assertEqual(classify(said, tool, {"type": "result", "subtype": "error_max_turns", "is_error": True}),
                         "unknown")
        self.assertEqual(classify(said, {"type": "result", "subtype": "success", "is_error": False,
                                         "result": self.CHATTER}), "unknown")
        self.assertEqual(classify(said, {"type": "result", "subtype": "success", "is_error": True,
                                         "result": "Invalid API key · Please run /login"}), "not_authenticated")
        self.assertEqual(classify({"type": "assistant", "error": "rate_limit", "message": {}}), "rate_limit")


if __name__ == "__main__":
    unittest.main()
