"""Tests for the Antigravity CLI (agy) worker adapter."""
from __future__ import annotations

import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.adapters.antigravity import (
    DEFAULT_ANTIGRAVITY_EFFORT,
    DEFAULT_ANTIGRAVITY_MODEL,
    AntigravityAdapter,
    antigravity_stdin_data,
    build_antigravity_command,
    resolve_antigravity_model,
    resolve_antigravity_skip_permissions,
)
from puppetmaster.models import ArtifactType, Task
from puppetmaster.platform_billing import detect_antigravity_billing


class AntigravityCommandBuilderTests(unittest.TestCase):

    def test_resolve_antigravity_model(self) -> None:
        model, effort = resolve_antigravity_model({"model": "gemini-3.7-flash"})
        self.assertEqual(model, "gemini-3.7-flash")
        self.assertEqual(effort, DEFAULT_ANTIGRAVITY_EFFORT)

        model2, effort2 = resolve_antigravity_model(
            {"model": "gemini-3.7-flash", "effort": "low"}
        )
        self.assertEqual(model2, "gemini-3.7-flash")
        self.assertEqual(effort2, "low")

        model3, effort3 = resolve_antigravity_model({})
        self.assertEqual(model3, DEFAULT_ANTIGRAVITY_MODEL)
        self.assertEqual(effort3, DEFAULT_ANTIGRAVITY_EFFORT)

        model4, effort4 = resolve_antigravity_model({"model": "gemini-3.5-flash"})
        self.assertEqual(model4, "gemini-3.5-flash")
        self.assertIsNone(effort4)
        no_effort = build_antigravity_command(
            prompt="x", model="gemini-3.5-flash", effort="low"
        )
        self.assertNotIn("--effort", no_effort)

    def test_resolve_antigravity_skip_permissions_defaults(self) -> None:
        self.assertTrue(resolve_antigravity_skip_permissions({"mode": "implement"}))
        self.assertTrue(resolve_antigravity_skip_permissions({"mode": "accept-edits"}))
        self.assertFalse(resolve_antigravity_skip_permissions({"mode": "analyze"}))
        self.assertFalse(resolve_antigravity_skip_permissions({"mode": "plan"}))
        self.assertFalse(
            resolve_antigravity_skip_permissions(
                {"mode": "implement", "dangerously_skip_permissions": False}
            )
        )
        self.assertTrue(
            resolve_antigravity_skip_permissions(
                {"mode": "implement", "dangerously_skip_permissions": True}
            )
        )
        self.assertFalse(
            resolve_antigravity_skip_permissions(
                {"mode": "plan", "dangerously_skip_permissions": True}
            )
        )

    def test_extra_args_cannot_inject_print_or_mode(self) -> None:
        cmd = build_antigravity_command(
            prompt="x",
            mode="plan",
            extra_args=[
                "-p",
                "injected prompt",
                "--mode",
                "accept-edits",
                "--dangerously-skip-permissions",
                "--add-dir",
                "/tmp/escape",
                "--verbose",
            ],
        )
        self.assertNotIn("-p", cmd)
        self.assertNotIn("injected prompt", cmd)
        self.assertEqual(cmd.count("--mode"), 1)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertNotIn("/tmp/escape", cmd)
        self.assertIn("--verbose", cmd)

        equals_cmd = build_antigravity_command(
            prompt="x", extra_args=["-p=secret", "--mode=plan"]
        )
        self.assertTrue(all(not part.startswith("-p=") for part in equals_cmd))
        self.assertNotIn("--mode=plan", equals_cmd)



class AntigravityOutputParseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = AntigravityAdapter()

    def test_parse_ndjson_result_event(self) -> None:
        lines = [
            json.dumps({"event": "init", "init": {"cwd": "/tmp"}}),
            json.dumps({"event": "step_update", "step_update": {"state": "DONE"}}),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "from stream",
                        "conversation_id": "c2",
                        "usage": {"input_tokens": 9, "output_tokens": 2},
                    },
                }
            ),
        ]
        parsed = self.adapter._parse_agy_output("\n".join(lines))
        self.assertEqual(parsed["response"], "from stream")
        self.assertEqual(parsed["conversation_id"], "c2")
        self.assertEqual(parsed["usage"]["input_tokens"], 9)


class AntigravityAdapterLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = AntigravityAdapter()

    @mock.patch("puppetmaster.adapters.git_snapshot")
    @mock.patch("puppetmaster.adapters.resolve_command")
    @mock.patch("puppetmaster.adapters.run_streamed_subprocess")
    def test_run_success_with_findings(
        self,
        mock_run: mock.MagicMock,
        mock_resolve: mock.MagicMock,
        mock_snapshot: mock.MagicMock,
    ) -> None:
        mock_resolve.return_value = "/usr/local/bin/agy"
        mock_snapshot.return_value = {
            "sha": "abc1234",
            "changed_files": [],
            "untracked_files": [],
            "tree": "tree1",
        }

        raw_output = json.dumps({
            "conversation_id": "test-conv-123",
            "status": "SUCCESS",
            "response": '```json\n[{"type": "finding", "claim": "SQL injection vulnerability in auth.py", "evidence": ["auth.py:42"]}]\n```',
            "duration_seconds": 2.5,
            "num_turns": 1,
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 200,
                "thinking_tokens": 150,
                "cache_read_tokens": 50,
                "total_tokens": 1200,
            },
        })

        mock_run.return_value = mock.MagicMock(
            returncode=0,
            stdout=raw_output,
            stderr="",
            timed_out=False,
            output_limit_hit=False,
            live_log_path="/tmp/live.log",
        )

        task = Task(
            job_id="job1",
            id="task1",
            role="explore",
            instruction="Audit security",
            payload={"mode": "plan", "read_only": True},
        )
        artifacts = self.adapter.run(task, goal="Audit security", worker_id="w1")

        kwargs = mock_run.call_args.kwargs
        command = kwargs["command"]
        stdin_data = kwargs["stdin_data"]
        self.assertEqual(command[command.index("--input-format") + 1], "stream-json")
        self.assertEqual(command[command.index("--output-format") + 1], "stream-json")
        self.assertNotIn("--dangerously-skip-permissions", command)
        self.assertIn("--add-dir", command)
        self.assertEqual(
            command[command.index("--add-dir") + 1], str(Path(".").resolve())
        )
        self.assertTrue(all(not part.startswith("-p=") for part in command))
        event = json.loads(stdin_data.strip())
        self.assertEqual(event["event"], "user")
        self.assertIn("Audit security", event["message"]["content"])
        self.assertIn("Git workspace (absolute path):", event["message"]["content"])
        self.assertEqual(stdin_data, antigravity_stdin_data(event["message"]["content"]))

        self.assertTrue(len(artifacts) >= 2)
        verification = artifacts[0]
        self.assertEqual(verification.type, ArtifactType.VERIFICATION)
        self.assertEqual(verification.payload["result"], "passed")
        self.assertEqual(verification.payload["tokens_in"], 1000)
        self.assertEqual(verification.payload["tokens_out"], 200)
        self.assertEqual(verification.payload["reasoning_output_tokens"], 150)
        self.assertEqual(verification.payload["cached_input_tokens"], 50)
        self.assertEqual(verification.payload["conversation_id"], "test-conv-123")

        finding = next((a for a in artifacts if a.type == ArtifactType.FINDING), None)
        self.assertIsNotNone(finding)
        assert finding is not None
        self.assertIn("SQL injection vulnerability", finding.payload["claim"])


class AntigravityBillingTests(unittest.TestCase):
    def test_detect_antigravity_billing_api_key(self) -> None:
        with mock.patch("shutil.which", return_value="/usr/bin/agy"):
            status = detect_antigravity_billing(env={"GEMINI_API_KEY": "test-key"})
        self.assertTrue(status.healthy)
        self.assertEqual(status.billing, "api")
        self.assertIn("gemini_api_key:set", status.evidence)

    def test_detect_antigravity_billing_session(self) -> None:
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = home / ".gemini" / "antigravity-cli"
            settings.mkdir(parents=True)
            (settings / "session.json").write_text("{}", encoding="utf-8")

            status = detect_antigravity_billing(env={}, home=home)

        self.assertTrue(status.healthy)
        self.assertEqual(status.billing, "plan")
        self.assertIn("antigravity_session:present", status.evidence)

    def test_gemini_key_without_agy_is_unhealthy(self) -> None:
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch("shutil.which", return_value=None):
                status = detect_antigravity_billing(
                    env={"GEMINI_API_KEY": "test-key"}, home=home
                )

        self.assertFalse(status.healthy)
        self.assertEqual(status.billing, "unknown")
        self.assertIn("gemini_api_key:unbound", status.evidence)


class AntigravityWiringTests(unittest.TestCase):

    def test_mcp_antigravity_command_and_schema_enums(self) -> None:
        from puppetmaster.mcp_server import (
            _implement_command,
            antigravity_command,
            browser_swarm_schema,
            edit_schema,
            implement_schema,
        )

        command = antigravity_command(
            {
                "goal": "ship it",
                "cwd": "/repo",
                "model": "gemini-3.7-flash",
                "effort": "low",
            },
            implement=True,
        )
        self.assertEqual(command[0], "antigravity")
        self.assertEqual(command[command.index("--mode") + 1], "implement")
        self.assertEqual(command[command.index("--model") + 1], "gemini-3.7-flash")
        self.assertEqual(command[command.index("--effort") + 1], "low")
        self.assertEqual(
            _implement_command({"goal": "x", "cwd": "/r"}, "antigravity")[0],
            "antigravity",
        )
        self.assertIn("antigravity", implement_schema()["properties"]["adapter"]["enum"])
        self.assertIn("antigravity", edit_schema()["properties"]["adapter"]["enum"])
        self.assertNotIn(
            "antigravity", browser_swarm_schema()["properties"]["adapter"]["enum"]
        )

    def test_agy_alias_cannot_bypass_platform_lock(self) -> None:
        from puppetmaster import platform_lock
        from puppetmaster.platform_billing import detect_adapter_billing

        self.assertNotIn("agy", platform_lock.KNOWN_ADAPTERS)
        self.assertEqual(platform_lock.canonicalize_adapter("agy"), "antigravity")
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(platform_lock.ONLY_ENV, None)
            registry = Path(tmp) / "models.json"
            platform_lock.disable({"antigravity"}, registry)
            self.assertFalse(platform_lock.is_adapter_enabled("antigravity", registry))
            self.assertFalse(platform_lock.is_adapter_enabled("agy", registry))
            platform_lock.enable({"agy"}, registry)
            self.assertTrue(platform_lock.is_adapter_enabled("antigravity", registry))
            self.assertTrue(platform_lock.is_adapter_enabled("agy", registry))
        self.assertEqual(detect_adapter_billing("agy").adapter, "antigravity")


@unittest.skipUnless(
    shutil.which("agy") is not None
    and os.environ.get("PUPPETMASTER_LIVE_ANTIGRAVITY") == "1",
    "Live test requires agy CLI and PUPPETMASTER_LIVE_ANTIGRAVITY=1",
)
class AntigravityLiveExecutionTests(unittest.TestCase):
    def test_live_antigravity_gemini_37_flash_run(self) -> None:
        adapter = AntigravityAdapter()
        task = Task(
            job_id="live_job",
            id="live_task_1",
            role="explore",
            instruction="What is 7 * 8? Return a single finding in JSON with claim '56'.",
            payload={
                "model": "gemini-3.7-flash",
                "effort": "low",
                "mode": "plan",
                "read_only": True,
            },
        )
        artifacts = adapter.run(task, goal="Verify math", worker_id="live_worker")
        self.assertTrue(len(artifacts) >= 1)
        verification = artifacts[0]
        self.assertEqual(verification.payload["result"], "passed")
        self.assertEqual(verification.payload["model"], "gemini-3.7-flash")
        self.assertGreater(verification.payload["tokens_total"], 0)
        self.assertGreater(verification.payload["tokens_in"], 0)
