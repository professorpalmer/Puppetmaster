"""A Claude Code run on the plan does not get an API key of the host environment."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from puppetmaster.adapters import ClaudeCodeAdapter
from puppetmaster.adapters._streaming import StreamedProcess
from puppetmaster.adapters.claude_code import claude_plan_env
from puppetmaster.models import Task
from puppetmaster.platform_billing import _claude_bedrock_enabled

CLEAN = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
HOST = {"ANTHROPIC_API_KEY": "sk-host", "ANTHROPIC_AUTH_TOKEN": "t", "CLAUDE_CODE_USE_BEDROCK": "1", "LANG": "C"}


class ClaudePlanEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)

    def _sign_in(self) -> None:
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"accountUuid": "a", "emailAddress": "a@b.c"}}), encoding="utf-8")

    def test_a_plan_run_drops_the_keys_that_win_over_the_sign_in(self) -> None:
        self._sign_in()
        self.assertEqual(claude_plan_env({"billing": "plan"}, HOST, self.home), {"LANG": "C"})
        token = {**HOST, "CLAUDE_CODE_OAUTH_TOKEN": "o"}
        self.assertEqual(claude_plan_env({"billing": "plan"}, token, self.home / "none"),
                         {"LANG": "C", "CLAUDE_CODE_OAUTH_TOKEN": "o"})

    def test_each_other_run_keeps_its_environment(self) -> None:
        self.assertEqual(claude_plan_env({"billing": "plan"}, HOST, self.home), HOST)
        self._sign_in()
        for payload in ({}, {"billing": "api"}, {"billing": "unknown"}):
            self.assertEqual(claude_plan_env(payload, HOST, self.home), HOST)

    def test_the_cli_starts_without_the_key(self) -> None:
        self._sign_in()
        done = StreamedProcess(returncode=0, stdout=json.dumps({"type": "result", "result": "ok"}),
                               stderr="", timed_out=False)
        for billing, expected in (("plan", None), ("api", "sk-host")):
            task = Task(job_id="j", role="explore", instruction="Look.", adapter="claude-code",
                        payload={"billing": billing, "read_only": True, "cwd": str(self.home),
                                 "model": "claude-opus-5-6", "pinned_model": "claude-code/claude-opus-5-6"})
            with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-host"}), patch(
                "puppetmaster.adapters.Path.home", return_value=self.home
            ), patch("puppetmaster.adapters.resolve_command", side_effect=lambda name: f"/usr/bin/{name}"), patch(
                "puppetmaster.adapters.git_snapshot", side_effect=[CLEAN, CLEAN]
            ), patch("puppetmaster.adapters.enrich_prompt_with_codegraph",
                     side_effect=lambda prompt, **_: (prompt, False)), patch(
                "puppetmaster.adapters.run_streamed_subprocess", return_value=done
            ) as run:
                ClaudeCodeAdapter().run(task, "goal", "w")
            self.assertEqual(run.call_args.kwargs["env"].get("ANTHROPIC_API_KEY"), expected, billing)


class DamagedStateTests(unittest.TestCase):
    def test_a_state_file_that_is_no_text_does_not_stop_the_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".claude.json").write_bytes(b"\xff\xfe{\x00")
            env = {"ANTHROPIC_API_KEY": "k"}
            self.assertEqual(claude_plan_env({"billing": "plan"}, env, Path(tmp)), env)

    def test_a_json_boolean_turns_bedrock_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".claude").mkdir()
            for value, on in ((True, True), (1, True), ("1", True), (False, False), (None, False), ("0", False)):
                (Path(tmp) / ".claude" / "settings.json").write_text(
                    json.dumps({"env": {"CLAUDE_CODE_USE_BEDROCK": value}}), encoding="utf-8")
                self.assertIs(_claude_bedrock_enabled({}, Path(tmp)), on, value)


if __name__ == "__main__":
    unittest.main()
