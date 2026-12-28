"""The lean profile of a Claude Code worker: the project, not the person."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from puppetmaster.adapters import ClaudeCodeAdapter
from puppetmaster.adapters._streaming import StreamedProcess
from puppetmaster.adapters.claude_code import (
    claude_lean_args,
)
from puppetmaster.models import ArtifactType, Task

CLEAN = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
RESULT = json.dumps({
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "66666666-7777-8888-9999-000000000000",
    "result": "Built a.py.\nVERDICT: PASS - checks pass",
    "usage": {"input_tokens": 10, "cache_read_input_tokens": 480, "output_tokens": 5},
})


def _home(settings: object = None) -> Path:
    """A fake home directory. ``settings`` is the text of its settings.json, or None for no file."""
    tmp = tempfile.TemporaryDirectory()
    home = Path(tmp.name)
    home_refs.append(tmp)
    if settings is not None:
        (home / ".claude").mkdir()
        (home / ".claude" / "settings.json").write_text(str(settings), encoding="utf-8")
    return home


home_refs: list = []


def tearDownModule() -> None:
    for tmp in home_refs:
        tmp.cleanup()


class LeanArgsTests(unittest.TestCase):

    def test_caller_setting_sources_win(self) -> None:
        home = _home("{}")
        settings = str(home / ".claude" / "settings.json")
        # No user source: the settings file still goes in, so sign-in and permissions stay.
        self.assertEqual(
            claude_lean_args({"extra_args": ["--setting-sources", ""]}, env={}, home=home),
            ["--settings", settings, "--strict-mcp-config"],
        )
        self.assertEqual(
            claude_lean_args({"extra_args": ["--setting-sources=project"]}, env={}, home=home),
            ["--settings", settings, "--strict-mcp-config"],
        )
        # The user source is loaded: a second copy of its settings would run each hook twice.
        self.assertEqual(
            claude_lean_args({"extra_args": ["--setting-sources", "user, project"]}, env={}, home=home),
            ["--strict-mcp-config"],
        )


class LeanAdapterTests(unittest.TestCase):
    def _run(self, env: dict, **payload):
        task = Task(job_id="job-lean", role="builder", instruction="Build a.py.", adapter="claude-code",
                    payload={"cwd": str(Path.cwd()), "allow_dirty": True, **payload})
        streamed = StreamedProcess(returncode=0, stdout=RESULT, stderr="", timed_out=False)
        home = _home('{"hooks": {}}')
        base = {"CLAUDE_CONFIG_DIR": str(home / ".claude"), "PUPPETMASTER_HOME": str(home / "pm")}
        with patch.dict("os.environ", {**base, **env}), patch(
            "puppetmaster.adapters.resolve_command", side_effect=lambda name: f"/usr/bin/{name}"
        ), patch("puppetmaster.adapters.worktree_guard", return_value=None), patch(
            "puppetmaster.adapters.git_snapshot", side_effect=[CLEAN, CLEAN]
        ), patch("puppetmaster.adapters.run_streamed_subprocess", return_value=streamed) as run, patch(
            "puppetmaster.adapters.enrich_prompt_with_codegraph", side_effect=lambda prompt, **_: (prompt, False)
        ):
            artifacts = ClaudeCodeAdapter().run(task, "goal", "worker")
        command = run.call_args.args[0] if run.call_args.args else run.call_args.kwargs["command"]
        verification = next(a for a in artifacts if a.type == ArtifactType.VERIFICATION)
        return command, verification, home

    def test_worker_command_has_the_profile_before_the_caller_arguments(self) -> None:
        command, verification, home = self._run({}, extra_args=["--effort", "high"])
        lean = ["--setting-sources", "project,local",
                "--settings", str(home / ".claude" / "settings.json"), "--strict-mcp-config"]
        start = command.index("--setting-sources")
        self.assertEqual(command[start:start + len(lean)], lean)
        self.assertEqual(command[-2:], ["--effort", "high"])
        self.assertIn("profile:lean", verification.evidence)


if __name__ == "__main__":
    unittest.main()
