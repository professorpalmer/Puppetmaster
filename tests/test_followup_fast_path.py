from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from puppetmaster import hook_runner, invocation_gate
from puppetmaster.invocation_gate import should_delegate

_ENV: dict = {}
_KILL = {"PUPPETMASTER_FOLLOWUP_FAST_PATH": "0"}

_LONG_FOLLOWUP = (
    "Follow-up on the report the swarm produced yesterday: the summary table "
    "lists the regions in alphabetical order, but the finance team reads it by "
    "revenue, so sort the rows by total revenue descending and keep the totals "
    "row pinned at the bottom. Also rename the 'delta' column header to "
    "'change vs last quarter' and round the percentages to one decimal place. "
    "Nothing else in the report should change, and keep the existing styling."
)


class FollowupFastPathGateTests(unittest.TestCase):
    def test_followups_stay_inline(self):
        prompts = [
            "follow up: change the header color in the report the swarm produced",
            "now also add a --json flag to the command",
            "now change the default timeout to 30 seconds",
            "revise the summary the last run produced to be shorter",
            "tweak the wording in the error message you just generated",
            "same as before but use port 9000",
            "the previous job output has a bug in the date parsing, fix it",
            _LONG_FOLLOWUP,
        ]
        self.assertGreater(len(_LONG_FOLLOWUP), 380)
        for prompt in prompts:
            with self.subTest(prompt=prompt[:40]):
                d = should_delegate(prompt, env=_ENV)
                self.assertFalse(d.should_delegate)
                self.assertEqual(d.matched_signals, ("followup",))
                self.assertIn("follow-up", d.reason)
                self.assertIn("existing pilot", d.reason)

    def test_non_followup_decisions_unchanged(self):
        expected = [
            ("refactor the auth module across all files", True, "puppetmaster_start_implement"),
            ("audit the whole repo for races", True, "puppetmaster_start_review"),
            ("where is the retry policy defined", True, "puppetmaster_codegraph_search"),
            ("fix a typo in README", False, "puppetmaster_edit"),
            ("finish the module I just wrote and add tests", True, "puppetmaster_edit"),
            ("review the payment flow for risk", False, "puppetmaster_start_review"),
        ]
        for prompt, delegate, verb in expected:
            with self.subTest(prompt=prompt):
                d = should_delegate(prompt, env=_ENV)
                self.assertEqual(d.should_delegate, delegate)
                self.assertEqual(d.suggested_verb, verb)
                self.assertNotIn("followup", d.matched_signals)
                self.assertEqual(d, should_delegate(prompt, env=_KILL))



class HookDecisionLogTests(unittest.TestCase):
    _ENV = {"PUPPETMASTER_HOOK_ASSUME_TOOLS": "1"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(self._ENV, PUPPETMASTER_HOME=str(self.root))
        self.path = self.root / "invocation_decisions.jsonl"

    def _hook(self, prompt, env=None):
        return hook_runner.handle_hook(
            {"prompt": prompt}, host="cursor", event="beforeSubmitPrompt",
            env=env if env is not None else self.env,
        )

    def test_writes_one_line_without_prompt_text(self):
        prompt = "now also add a --json flag to the secret-widget command"
        self._hook(prompt)
        self.assertEqual(hook_runner.decision_log_path(self.env), self.path)
        raw = self.path.read_text(encoding="utf-8")
        lines = raw.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertNotIn("secret-widget", raw)
        rec = json.loads(lines[0])
        self.assertEqual(
            set(rec),
            {"ts", "delegate", "mode", "policy", "reason", "signals", "score", "role",
             "suggested_verb", "prompt_sha256", "prompt_chars"},
        )
        self.assertIs(rec["delegate"], False)
        self.assertEqual(rec["mode"], "pilot")
        self.assertEqual(rec["policy"], invocation_gate.GATE_POLICY_VERSION)
        self.assertEqual(rec["signals"], ["followup"])
        self.assertEqual(rec["prompt_chars"], len(prompt))
        self.assertEqual(len(rec["prompt_sha256"]), 64)
        self.assertTrue(rec["ts"].endswith("+00:00"))

    def test_unwritable_path_is_swallowed(self):
        blocker = self.root / "blocker"
        blocker.write_text("not a dir", encoding="utf-8")
        env = dict(self._ENV, PUPPETMASTER_HOME=str(blocker / "nested"))
        r = self._hook("audit the whole repo for races", env=env)
        self.assertEqual(r.action, "allow")
        self.assertTrue(r.decision.should_delegate)


if __name__ == "__main__":
    unittest.main()
