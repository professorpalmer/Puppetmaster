"""Claude Code adapter parity with the Codex and fx adapters."""

from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from puppetmaster import hook_runner
from puppetmaster.adapters import ClaudeCodeAdapter, resolve_claude_code_model
from puppetmaster.adapters._streaming import StreamedProcess
from puppetmaster.adapters.claude_code import (
    build_claude_code_command,
    claude_result_event,
    claude_session_id_from_stdout,
)
from puppetmaster.failure import claude_code_diagnosis, json_output_diagnostic
from puppetmaster.models import ArtifactType, Task
from puppetmaster.worker_attribution import json_events

_HOMES = tempfile.TemporaryDirectory()
_ENV = patch.dict(
    "os.environ",
    {
        "CLAUDE_CONFIG_DIR": str(Path(_HOMES.name) / "claude"),
        "PUPPETMASTER_HOME": str(Path(_HOMES.name) / "pm"),
    },
)


def setUpModule() -> None:
    _ENV.start()


def tearDownModule() -> None:
    _ENV.stop()
    _HOMES.cleanup()


CLEAN = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
PRIOR_SESSION = "11111111-2222-3333-4444-555555555555"
NEW_SESSION = "66666666-7777-8888-9999-000000000000"
RESULT = {
    "type": "result", "subtype": "success", "is_error": False, "session_id": NEW_SESSION,
    "result": "Built a.py.\nVERDICT: PASS - checks pass", "total_cost_usd": 0.0412,
    "usage": {"input_tokens": 10, "cache_read_input_tokens": 480, "output_tokens": 5},
}
CLAUDE_RESULT = json.dumps(RESULT)


def _stream(*events: dict) -> str:
    return "\n".join(json.dumps(event) for event in events)


def _run(task: Task, stdout: str, *, timed_out: bool = False, returncode: int = 0):
    streamed = StreamedProcess(returncode=None if timed_out else returncode, stdout=stdout,
                               stderr="", timed_out=timed_out)
    with patch("puppetmaster.adapters.resolve_command", side_effect=lambda name: f"/usr/bin/{name}"), patch(
        "puppetmaster.adapters.worktree_guard", return_value=None
    ), patch("puppetmaster.adapters.git_snapshot", side_effect=[CLEAN, CLEAN]), patch(
        "puppetmaster.adapters.run_streamed_subprocess", return_value=streamed
    ) as run, patch(
        "puppetmaster.adapters.enrich_prompt_with_codegraph", side_effect=lambda prompt, **_: (prompt, False)
    ):
        artifacts = ClaudeCodeAdapter().run(task, "goal", "worker")
    return artifacts, (run.call_args.kwargs if run.called else None)


def _task(**payload) -> Task:
    return Task(job_id="job-cc", role="builder", instruction="Build a.py.", adapter="claude-code",
                payload={"cwd": str(Path.cwd()), "allow_dirty": True, **payload})


def _flag(command: list, name: str):
    return command[command.index(name) + 1] if name in command else None


class BedrockPinTests(unittest.TestCase):
    """F16: an exact pin is never replaced by ANTHROPIC_MODEL on Bedrock."""

    SONNET = "us.anthropic.claude-sonnet-4-5-v1:0"
    OPUS = "us.anthropic.claude-opus-4-1-20250805-v1:0"

    def _env(self) -> dict:
        return {"CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_MODEL": self.SONNET}

    def test_pin_ignores_the_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            model, _ = resolve_claude_code_model(
                {"model": self.OPUS, "pinned_model": "claude-code/opus"}, env=self._env(), home=Path(tmp))
            self.assertEqual(model, self.OPUS)
            short, note = resolve_claude_code_model(
                {"model": "claude-opus-5-5", "pinned_model": "claude-code/opus-5-5"},
                env=self._env(), home=Path(tmp))
            self.assertIsNone(short)
            self.assertIn("pinned", note)
            # Unpinned work keeps the documented override.
            unpinned, _ = resolve_claude_code_model({"model": "claude-opus-5-5"}, env=self._env(), home=Path(tmp))
            self.assertEqual(unpinned, self.SONNET)

    def test_short_pin_on_bedrock_refuses_the_launch(self) -> None:
        with patch.dict("os.environ", self._env()):
            artifacts, kwargs = _run(
                _task(model="claude-opus-5-5", pinned_model="claude-code/opus-5-5"), CLAUDE_RESULT)
        self.assertIsNone(kwargs)
        self.assertEqual(artifacts[0].payload["failure"], "model_unavailable")
        self.assertIn(artifacts[0].payload["result"], ("failed", "blocked"))


class TimeoutSessionTests(unittest.TestCase):
    """F23: a timed-out run records the session id the adapter chose."""

    def test_cold_run_passes_its_own_session_id(self) -> None:
        artifacts, kwargs = _run(_task(), "", timed_out=True)
        session = _flag(kwargs["command"], "--session-id")
        self.assertEqual(str(uuid.UUID(session)), session)
        self.assertEqual(artifacts[0].payload["failure"], "timeout")
        self.assertEqual(artifacts[0].payload["session_id"], session)

    def test_resumed_run_forks_into_its_own_session_id(self) -> None:
        artifacts, kwargs = _run(_task(resume_session_id=PRIOR_SESSION), "", timed_out=True)
        command = kwargs["command"]
        index = command.index("--resume")
        self.assertEqual(command[index:index + 3], ["--resume", PRIOR_SESSION, "--fork-session"])
        session = _flag(command, "--session-id")
        self.assertNotEqual(session, PRIOR_SESSION)
        self.assertEqual(artifacts[0].payload["session_id"], session)

    def test_command_adds_session_id_only_when_given(self) -> None:
        self.assertNotIn("--session-id", build_claude_code_command(executable="claude"))
        command = build_claude_code_command(executable="claude", session_id=NEW_SESSION)
        self.assertEqual(_flag(command, "--session-id"), NEW_SESSION)


class ProviderCostTests(unittest.TestCase):
    """F36: a cold run stamps the provider cost; a resumed run never does."""

    def test_cold_api_run_stamps_real_cost(self) -> None:
        artifacts, _ = _run(_task(output_format="json", billing="api"), CLAUDE_RESULT)
        self.assertEqual(artifacts[0].payload["real_cost_usd"], 0.0412)

    def test_resumed_run_does_not_stamp_session_cumulative_cost(self) -> None:
        artifacts, _ = _run(
            _task(output_format="json", billing="api", resume_session_id=PRIOR_SESSION), CLAUDE_RESULT)
        self.assertNotIn("real_cost_usd", artifacts[0].payload)

    def test_plan_or_unknown_billing_does_not_stamp_notional_cost(self) -> None:
        for billing in ("plan", None):
            with self.subTest(billing=billing):
                artifacts, _ = _run(_task(output_format="json", billing=billing), CLAUDE_RESULT)
                self.assertNotIn("real_cost_usd", artifacts[0].payload)


class BuildContractTests(unittest.TestCase):
    """F44: a write-capable Claude worker gets the build contract."""

    def test_write_capable_worker_gets_the_build_contract(self) -> None:
        _, kwargs = _run(_task(permission_mode="acceptEdits"), CLAUDE_RESULT)
        prompt = kwargs["stdin_data"]
        self.assertIn("Build mode", prompt)
        self.assertIn("Passing checks are the floor", prompt)
        self.assertEqual(prompt.count("Reporting contract"), 1)
        self.assertIn("Your task:\nBuild a.py.", prompt)

    def test_read_only_worker_keeps_the_report_contract(self) -> None:
        _, kwargs = _run(_task(permission_mode="plan"), CLAUDE_RESULT)
        self.assertNotIn("Build mode", kwargs["stdin_data"])

    def test_receipt_stamps_write_capable(self) -> None:
        built, _ = _run(_task(permission_mode="acceptEdits"), CLAUDE_RESULT)
        self.assertIs(built[0].payload["write_capable"], True)
        timed_out, _ = _run(_task(permission_mode="acceptEdits"), "", timed_out=True)
        self.assertIs(timed_out[0].payload["write_capable"], True)
        read_only, _ = _run(_task(permission_mode="plan"), CLAUDE_RESULT)
        self.assertIs(read_only[0].payload["write_capable"], False)


class StreamAttributionTests(unittest.TestCase):
    """F47: a write-capable run streams tool use so the write_scope gate can attribute."""

    STREAM = _stream(
        {"type": "system", "subtype": "init", "session_id": NEW_SESSION},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": "pkg/a.py"}}]}},
        RESULT,
    )

    def test_write_capable_default_is_stream_json(self) -> None:
        artifacts, kwargs = _run(_task(permission_mode="acceptEdits", billing="api"), self.STREAM)
        command = kwargs["command"]
        self.assertEqual(_flag(command, "--output-format"), "stream-json")
        self.assertIn("--verbose", command)
        payload = artifacts[0].payload
        self.assertEqual(payload["worker_referenced_paths"], ["pkg/a.py"])
        self.assertEqual(payload["session_id"], NEW_SESSION)
        self.assertFalse(payload["tokens_estimated"])
        self.assertEqual(payload["real_cost_usd"], 0.0412)
        reports = [a for a in artifacts if a.type == ArtifactType.FINDING]
        self.assertTrue(any("Built a.py." in (a.payload.get("report") or "") for a in reports))

    def test_read_only_streams_and_an_explicit_format_is_kept(self) -> None:
        # Only the stream carries the plan account state (rate_limit_event).
        _, read_only = _run(_task(permission_mode="plan"), CLAUDE_RESULT)
        self.assertEqual(_flag(read_only["command"], "--output-format"), "stream-json")
        self.assertIn("--verbose", read_only["command"])
        _, explicit = _run(_task(permission_mode="acceptEdits", output_format="json"), CLAUDE_RESULT)
        self.assertEqual(_flag(explicit["command"], "--output-format"), "json")


class WorkerHookTests(unittest.TestCase):
    """F50: the pilot's host hooks do nothing inside a Puppetmaster worker."""

    TOOLS_ON = {"PUPPETMASTER_HOOK_ASSUME_TOOLS": "1"}
    BROAD = {"tool_name": "shell", "command": "rg -r TODO ./src"}

    def test_pilot_is_redirected_but_worker_is_not(self) -> None:
        pilot = hook_runner.handle_hook(self.BROAD, host="cursor", event="pre-tool", env=self.TOOLS_ON)
        self.assertEqual(pilot.action, "deny")
        worker_env = {**self.TOOLS_ON, "PUPPETMASTER_WORKER": "1"}
        with patch("puppetmaster.hook_runner.record_decision") as record:
            for payload, event in (
                (self.BROAD, "pre-tool"),
                ({"prompt": "Use Puppetmaster to audit the repo"}, "beforeSubmitPrompt"),
                ({"tool_name": "TodoWrite", "tool_input": {"todos": []}}, "PostToolUse"),
            ):
                response = hook_runner.handle_hook(payload, host="claude", event=event, env=worker_env)
                self.assertEqual(response.action, "allow")
                self.assertFalse(response.context)
        record.assert_not_called()


class LastMessageTests(unittest.TestCase):
    def test_the_result_text_is_the_last_message(self) -> None:
        artifacts, _ = _run(_task(), CLAUDE_RESULT)
        self.assertEqual(artifacts[0].payload["last_message"], RESULT["result"])

    def test_a_stream_with_no_result_has_no_last_message(self) -> None:
        for returncode in (0, 1):
            artifacts, _ = _run(_task(), _stream({"type": "system"}, {"type": "assistant"}), returncode=returncode)
            self.assertEqual(artifacts[0].payload["last_message"], "")
            self.assertNotIn('"type"', json.dumps([a.payload for a in artifacts[1:]]))

    def test_a_line_separator_in_the_text_does_not_hide_the_result(self) -> None:
        text = "Built a.py.\u2028Tests \u0085pass.\nVERDICT: PASS - ok"
        line = json.dumps({**RESULT, "result": text}, ensure_ascii=False)
        artifacts, _ = _run(_task(), _stream({"type": "system", "session_id": "s"}) + "\n" + line)
        self.assertEqual(artifacts[0].payload["last_message"], text)

    def test_a_line_separator_in_an_error_does_not_hide_its_cause(self) -> None:
        text = "Not logged in\u2028Please run /login"
        line = json.dumps({**RESULT, "is_error": True, "result": text}, ensure_ascii=False)
        artifacts, _ = _run(_task(), line, returncode=1)
        self.assertEqual(artifacts[0].payload["failure"], "not_authenticated")

    def test_the_text_of_the_worker_is_no_diagnosis(self) -> None:
        said = {"type": "result", "is_error": False, "result": "I fixed the 401 handler and rate limit"}
        for stdout in (json.dumps(said), json.dumps([said]), json.dumps([said])[:-9]):
            self.assertEqual(json_output_diagnostic(stdout, claude_code_diagnosis), "")
        self.assertEqual(json_output_diagnostic("[ERROR] not logged in", claude_code_diagnosis), "[ERROR] not logged in")
        failed = json.dumps([{**said, "is_error": True, "result": "Not logged in"}])
        self.assertIn("Not logged in", json_output_diagnostic(failed, claude_code_diagnosis))

    def test_a_stream_cut_after_its_first_event_has_no_result(self) -> None:
        artifacts, _ = _run(_task(), json.dumps({"type": "system", "session_id": "s"}))
        self.assertEqual(artifacts[0].payload["last_message"], "")
        self.assertEqual(artifacts[0].payload["result"], "failed")

    def test_the_last_result_event_is_the_result(self) -> None:
        lines = [{"type": "result", "session_id": "a"}, {"type": "result", "session_id": "b"}, {"hook": "note"}]
        stdout = _stream(*lines)
        self.assertEqual(claude_result_event(stdout)["session_id"], "b")
        self.assertEqual(claude_session_id_from_stdout(stdout), "b")

    def test_a_line_that_no_reader_can_take_is_skipped(self) -> None:
        bad = ["not json", '{"n": ' + "9" * 5000 + "}", '{"a":' * 100000, "[1, null]"]
        self.assertEqual(json_events("\n".join([*bad, '{"type": "x"}'])), [{"type": "x"}])
        self.assertEqual(json_events('[{"type": "a"}, {"type": "b"}]'), [{"type": "a"}, {"type": "b"}])

    def test_plain_text_output_is_the_message(self) -> None:
        artifacts, _ = _run(_task(output_format="text"), "Built a.py.\nVERDICT: PASS - ok")
        self.assertIn("Built a.py.", artifacts[0].payload["last_message"])


class ErrorResultTests(unittest.TestCase):
    """F60: an is_error result fails the run even when the CLI exits 0."""

    def test_is_error_result_with_exit_zero_fails(self) -> None:
        error = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                 "session_id": NEW_SESSION, "result": "API Error: 429 rate_limit_error",
                 "usage": {"input_tokens": 1, "output_tokens": 0}}
        artifacts, _ = _run(_task(output_format="json"), json.dumps(error), returncode=0)
        payload = artifacts[0].payload
        self.assertEqual(payload["result"], "failed")
        self.assertEqual(payload["failure"], "rate_limit")


if __name__ == "__main__":
    unittest.main()


def _limit_event(status: str, window: str = "seven_day", **extra) -> dict:
    """A ``rate_limit_event`` in the shape Claude Code 2.1.337 sends (probed 2026-12-09)."""
    info = {"status": status, "resetsAt": 1796958000, "rateLimitType": window,
            "overageStatus": "rejected", "isUsingOverage": False,
            "unifiedWindows": {window: {"utilization": 0.42, "resetsAt": 1796958000, "status": status}}}
    info.update(extra)
    return {"type": "rate_limit_event", "rate_limit_info": info, "session_id": NEW_SESSION}


class PlanLimitTests(unittest.TestCase):
    """A run refused by the plan account window is an account failure, with its reset time."""

    LIMITED = {"type": "result", "subtype": "error_during_execution", "is_error": True,
               "session_id": NEW_SESSION, "result": "API Error: 429 usage_limit_reached",
               "usage": {"input_tokens": 1, "output_tokens": 0}}

    def test_rejected_window_is_an_account_failure_with_its_reset_time(self) -> None:
        artifacts, _ = _run(_task(permission_mode="plan"),
                            _stream(_limit_event("rejected"), self.LIMITED), returncode=1)
        payload = artifacts[0].payload
        self.assertEqual(payload["result"], "failed")
        # rate_limit would re-route to another Claude model on the same spent sign-in.
        self.assertEqual(payload["failure"], "billing_or_quota")
        self.assertEqual(payload["rate_limit"], {"status": "rejected", "window": "seven_day",
                                                 "resets_at": 1796958000, "utilization": 0.42})
        self.assertIn("seven_day window", payload["provider_body"])
        self.assertIn("It resets at 2026-12-11 03:00 UTC.", payload["provider_body"])
        self.assertIn("claude auth login", payload["provider_body"])

    def test_a_finished_run_keeps_its_work_and_records_the_state(self) -> None:
        artifacts, _ = _run(_task(permission_mode="plan"),
                            _stream(_limit_event("rejected"), RESULT), returncode=0)
        payload = artifacts[0].payload
        self.assertEqual((payload["result"], payload["failure"]), ("passed", None))
        self.assertNotIn("provider_body", payload)
        self.assertEqual(payload["rate_limit"]["status"], "rejected")

    def test_an_allowed_window_keeps_the_old_failure_class(self) -> None:
        artifacts, _ = _run(_task(permission_mode="plan"),
                            _stream(_limit_event("allowed"), self.LIMITED), returncode=1)
        payload = artifacts[0].payload
        self.assertEqual(payload["failure"], "rate_limit")
        self.assertNotIn("provider_body", payload)
        self.assertEqual(payload["rate_limit"]["utilization"], 0.42)

    def test_fields_of_the_wrong_type_are_dropped(self) -> None:
        from puppetmaster.adapters.claude_code import claude_rate_limit_info, plan_limit_message
        event = _limit_event("rejected", resetsAt=True, rateLimitType=5)
        self.assertEqual(claude_rate_limit_info(_stream(event)), {"status": "rejected"})
        self.assertIsNone(claude_rate_limit_info('{"type": "rate_limit_event", "rate_limit_info": "x"}'))
        self.assertIsNone(claude_rate_limit_info(None))
        # The CLI text is outside input: a value that no date can hold is dropped, not raised.
        for bad in (float("inf"), float("nan"), 10 ** 20, 10 ** 400):
            raw = json.dumps(_limit_event("rejected", resetsAt=bad))
            self.assertNotIn("resets_at", claude_rate_limit_info(raw))
        long_share = json.dumps(_limit_event("rejected", unifiedWindows={"seven_day": {"utilization": 10 ** 400}}))
        self.assertNotIn("utilization", claude_rate_limit_info(long_share))
        huge = json.dumps(_limit_event("rejected", unifiedWindows={"seven_day": {"utilization": float("inf")}}))
        self.assertNotIn("utilization", claude_rate_limit_info(huge))
        self.assertEqual(plan_limit_message({"status": "rejected"}),
                         "Claude plan limit reached (usage window). Each Claude model on this sign-in "
                         "shares the limit. After an account switch, run `claude auth login`.")
        self.assertEqual(plan_limit_message({"status": "allowed_warning"}), "")


class PlanHoldTests(unittest.TestCase):
    """After a run that a spent plan window refused, no new Claude worker starts until the reset."""

    def setUp(self) -> None:
        # One account for each test: the hold key holds the account id.
        self.config = Path(_HOMES.name) / "claude"
        self.config.mkdir(parents=True, exist_ok=True)
        self._account(str(uuid.uuid4()))

    def tearDown(self) -> None:
        # Another test of this file must not read the account of this one: a hold that this test
        # left (the key holds the account id) would refuse the workers of that test.
        (self.config / ".claude.json").unlink(missing_ok=True)

    def _account(self, account: str) -> None:
        (self.config / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": account}}))

    def _refused(self, resets_at: int) -> None:
        _run(_task(permission_mode="plan"),
             _stream(_limit_event("rejected", resetsAt=resets_at), PlanLimitTests.LIMITED), returncode=1)

    def test_a_spent_window_refuses_the_next_worker_before_it_starts(self) -> None:
        import time
        reset = int(time.time()) + 3600
        self._refused(reset)
        artifacts, kwargs = _run(_task(permission_mode="plan"), _stream(RESULT))
        self.assertIsNone(kwargs)  # no CLI started
        payload = artifacts[0].payload
        self.assertEqual((payload["result"], payload["failure"]), ("failed", "billing_or_quota"))
        self.assertIn("No worker started", payload["provider_body"])
        self.assertIn("It resets at", payload["provider_body"])
        self.assertIn("status:plan-hold", artifacts[0].evidence)

    def test_a_past_reset_or_a_finished_run_starts_no_hold(self) -> None:
        import time
        self._refused(int(time.time()) - 60)
        _, kwargs = _run(_task(permission_mode="plan"), _stream(RESULT))
        self.assertIsNotNone(kwargs)
        # A run that finished with the window at rejected (overage on) is no hold.
        _run(_task(permission_mode="plan"),
             _stream(_limit_event("rejected", resetsAt=int(time.time()) + 3600), RESULT))
        _, kwargs = _run(_task(permission_mode="plan"), _stream(RESULT))
        self.assertIsNotNone(kwargs)

    def test_another_account_and_the_off_switch_are_not_held(self) -> None:
        import time
        self._refused(int(time.time()) + 3600)
        _, kwargs = _run(_task(permission_mode="plan", billing="api"), _stream(RESULT))
        self.assertIsNotNone(kwargs)
        # The API run that finished does not clear the hold of the plan window.
        _, kwargs = _run(_task(permission_mode="plan"), _stream(RESULT))
        self.assertIsNone(kwargs)
        self._account(str(uuid.uuid4()))
        _, kwargs = _run(_task(permission_mode="plan"), _stream(RESULT))
        self.assertIsNotNone(kwargs)
        self._refused(int(time.time()) + 3600)
        with patch.dict("os.environ", {"PUPPETMASTER_RATE_LIMIT_ADMISSION": "0"}):
            _, kwargs = _run(_task(permission_mode="plan"), _stream(RESULT))
        self.assertIsNotNone(kwargs)

    def test_a_reset_beyond_any_plan_window_starts_no_hold(self) -> None:
        import time
        from puppetmaster.adapters.claude_code import plan_hold_message, record_plan_window
        cwd = Path.cwd()
        now = 1_000_000.0
        record_plan_window(cwd, {"status": "rejected", "resets_at": int(now) + 9 * 24 * 3600},
                           refused=True, succeeded=False, now=now)
        self.assertEqual(plan_hold_message(cwd, now=now + 1), "")
        record_plan_window(cwd, {"status": "rejected", "resets_at": int(now) + 7 * 24 * 3600},
                           refused=True, succeeded=False, now=now)
        self.assertTrue(plan_hold_message(cwd, now=now + 1))

    def test_an_old_hold_with_an_impossible_reset_is_ignored(self) -> None:
        from puppetmaster import rate_limit_state
        from puppetmaster.adapters.claude_code import _plan_hold_key, plan_hold_message
        from puppetmaster.rate_limit_headers import RateLimitSnapshot, RateLimitWindow
        cwd = Path.cwd()
        now = 1_000_000.0
        rate_limit_state.get_rate_limit_store().upsert(
            admission_key=_plan_hold_key(cwd), provider="claude-code", now=now,
            snapshot=RateLimitSnapshot(requests=RateLimitWindow(
                kind="requests", limit=None, remaining=0, reset_at=now + 30 * 24 * 3600)))
        self.assertEqual(plan_hold_message(cwd, now=now + 1), "")

    def test_one_worker_tries_again_each_interval_and_a_finished_run_clears_the_hold(self) -> None:
        from puppetmaster.adapters.claude_code import (
            _PLAN_HOLD_PROBE_SECONDS, plan_hold_message, record_plan_window)
        cwd = Path.cwd()
        now = 1_000_000.0
        record_plan_window(cwd, {"status": "rejected", "resets_at": int(now) + 3600},
                           refused=True, succeeded=False, now=now)
        self.assertIn("No worker started", plan_hold_message(cwd, now=now + 1))
        self.assertIn("No worker started", plan_hold_message(cwd, now=now + _PLAN_HOLD_PROBE_SECONDS - 1))
        # The first worker after the interval is the probe. The next waits a full interval.
        later = now + _PLAN_HOLD_PROBE_SECONDS
        self.assertEqual(plan_hold_message(cwd, now=later), "")
        self.assertIn("No worker started", plan_hold_message(cwd, now=later + 1))
        again = later + _PLAN_HOLD_PROBE_SECONDS
        self.assertEqual(plan_hold_message(cwd, now=again), "")
        # A probe that the window refuses again keeps the hold. One that finished clears it.
        record_plan_window(cwd, {"status": "rejected", "resets_at": int(now) + 3600},
                           refused=True, succeeded=False, now=again + 2)
        self.assertIn("No worker started", plan_hold_message(cwd, now=again + 3))
        record_plan_window(cwd, {"status": "allowed"}, refused=False, succeeded=True, now=again + 4)
        self.assertEqual(plan_hold_message(cwd, now=again + 5), "")

    def test_two_workers_that_read_the_same_hold_get_one_probe(self) -> None:
        from puppetmaster import rate_limit_state
        from puppetmaster.adapters.claude_code import _PLAN_HOLD_PROBE_SECONDS, _plan_hold_key, record_plan_window
        cwd = Path.cwd()
        now = 1_000_000.0
        record_plan_window(cwd, {"status": "rejected", "resets_at": int(now) + 3600},
                           refused=True, succeeded=False, now=now)
        store = rate_limit_state.get_rate_limit_store()
        seen = store.get(_plan_hold_key(cwd)).updated_at
        later = now + _PLAN_HOLD_PROBE_SECONDS
        self.assertTrue(store.claim(_plan_hold_key(cwd), seen_updated_at=seen, now=later))
        self.assertFalse(store.claim(_plan_hold_key(cwd), seen_updated_at=seen, now=later))

    def test_a_finished_run_clears_the_hold(self) -> None:
        import time
        from puppetmaster.adapters.claude_code import plan_hold_message, record_plan_window
        cwd = Path.cwd()
        record_plan_window(cwd, {"status": "rejected", "resets_at": int(time.time()) + 3600},
                           refused=True, succeeded=False)
        self.assertTrue(plan_hold_message(cwd))
        record_plan_window(cwd, {"status": "rejected"}, refused=False, succeeded=True)
        self.assertEqual(plan_hold_message(cwd), "")
