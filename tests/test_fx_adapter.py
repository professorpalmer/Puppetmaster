"""Tests for the fx CLI worker adapter.

Hermetic: the subprocess, git snapshots, and sidecar capture are patched through
the ``puppetmaster.adapters`` facade, so nothing here spawns fx or touches a real
repository. The one place we deliberately do not mock is the JSON contract, which
was captured from a real ``fx ask --json`` run.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.adapters._streaming import StreamedProcess
from puppetmaster.adapters.fx import (
    DISABLE_MCP_ENV,
    FxAdapter,
    WORKER_DEPTH_ENV,
    _FX_READ_ONLY_PREAMBLE,
    build_fx_command,
    parse_fx_result,
)
from puppetmaster.models import ArtifactType, Task


# The exact shape a real `fx ask --json` run emits, captured from the built binary.
REAL_FX_RESULT = (
    '{"output":"OK","final_output":"OK","exit_code":0,'
    '"model":"deepseek/deepseek-v4.1-flash","session_id":"",'
    '"steps":0,"tool_calls":[],"usage":{"input_tokens":19859,"output_tokens":2}}'
)


def _task(**payload) -> Task:
    return Task(
        job_id="job_fx",
        role="implement",
        instruction="Fix the flaky resize test",
        adapter="fx",
        payload=dict(payload),
    )


def _snapshot_has_diff(snapshot: dict) -> bool:
    return bool(
        str(snapshot.get("diff") or "").strip()
        or snapshot.get("changed_files")
        or snapshot.get("untracked_files")
    )


class FxCommandBuilderTests(unittest.TestCase):

    def test_full_access_is_opt_in_only(self) -> None:
        cmd = build_fx_command(executable=["fx"], permission_mode="full-access")
        self.assertIn("--full-access", cmd)
        self.assertNotIn("--auto", cmd)


class FxWriteCapablePrepareTests(unittest.TestCase):
    def _prepare(self, **payload):
        adapter = FxAdapter()
        task = _task(cwd="/tmp", disable_codegraph=True, **payload)
        with mock.patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/fx"), \
             mock.patch("puppetmaster.adapters.with_repo_census", side_effect=lambda p, cwd: p), \
             mock.patch(
                 "puppetmaster.adapters.enrich_prompt_with_codegraph",
                 side_effect=lambda prompt, **kw: (prompt, False),
             ):
            prepared = adapter._prepare_cli_invocation(
                task, "goal", "worker_1", Path("/tmp"), "/usr/bin/fx"
            )
        self.assertIsInstance(prepared, object)
        return prepared

    def test_implement_default_is_write_capable(self) -> None:
        prepared = self._prepare()
        self.assertTrue(prepared.extras["write_capable"])
        self.assertFalse(prepared.extras["read_only_intent"])
        self.assertEqual(prepared.extras["enforcement"], "cli")
        stdin = prepared.subprocess_kwargs["stdin_data"]
        self.assertFalse(str(stdin).startswith(_FX_READ_ONLY_PREAMBLE))


class FxResultParsingTests(unittest.TestCase):

    def test_parses_result_wrapped_in_noise(self) -> None:
        noisy = f"starting fx\n{REAL_FX_RESULT}\ndone\n"
        parsed = parse_fx_result(noisy)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["model"], "deepseek/deepseek-v4.1-flash")


class FxNestingGuardTests(unittest.TestCase):
    def test_inner_fx_worker_is_blocked(self) -> None:
        adapter = FxAdapter()
        with mock.patch.dict(os.environ, {WORKER_DEPTH_ENV: "1"}):
            artifacts = adapter._prepare_cli_invocation(
                _task(), "goal", "worker_1", Path("/tmp"), "/usr/bin/fx"
            )
        self.assertIsInstance(artifacts, list)
        assert isinstance(artifacts, list)
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0].type, ArtifactType.VERIFICATION)
        self.assertEqual(artifacts[0].payload["failure"], "nested_fx_worker")
        self.assertEqual(artifacts[0].payload["result"], "blocked")
        self.assertEqual(artifacts[0].payload["depth"], 1)


class FxLifecycleTests(unittest.TestCase):
    """Full snapshot -> guard -> CLI -> artifact path with the facade patched."""

    def _patch_facade(self, stdout: str, returncode: int = 0, timed_out: bool = False):
        before = {
            "sha": "base000",
            "tree": "tree-base",
            "changed_files": [],
            "untracked_files": [],
            "diff": "",
        }
        after = {
            "sha": "head111",
            "tree": "tree-head",
            "changed_files": ["puppetmaster/foo.py"],
            "untracked_files": [],
            "diff": "diff --git a/puppetmaster/foo.py b/puppetmaster/foo.py\n+x = 1\n",
            "worker_diff": None,
        }
        completed = StreamedProcess(
            returncode=returncode,
            stdout=stdout,
            stderr="",
            timed_out=timed_out,
            live_log_path=None,
        )
        return before, after, completed

    def test_success_run_records_tokens_and_patch(self) -> None:
        before, after, completed = self._patch_facade(REAL_FX_RESULT)
        adapter = FxAdapter()
        with mock.patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/fx"), \
             mock.patch("puppetmaster.adapters.with_repo_census", side_effect=lambda p, cwd: p), \
             mock.patch(
                 "puppetmaster.adapters.enrich_prompt_with_codegraph",
                 return_value=("prompt", False),
             ), \
             mock.patch("puppetmaster.adapters.worktree_guard", return_value=None), \
             mock.patch("puppetmaster.adapters.snapshot_has_diff", side_effect=_snapshot_has_diff), \
             mock.patch(
                 "puppetmaster.adapters.git_snapshot",
                 side_effect=lambda cwd, base_tree=None, **_: after if base_tree else before,
             ), \
             mock.patch(
                 "puppetmaster.adapters.run_streamed_subprocess", return_value=completed
             ), \
             mock.patch(
                 "puppetmaster.adapters.fx.capture_subprocess_stdout",
                 side_effect=lambda **kw: None,
             ):
            artifacts = adapter.run(_task(cwd="/tmp"), "goal", "worker_1")

        kinds = [a.type for a in artifacts]
        self.assertIn(ArtifactType.VERIFICATION, kinds)
        self.assertIn(ArtifactType.PATCH, kinds)

        verification = next(a for a in artifacts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verification.payload["tokens_in"], 19859)
        self.assertEqual(verification.payload["tokens_out"], 2)
        self.assertEqual(verification.payload["tokens_total"], 19861)
        self.assertEqual(verification.payload["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(verification.payload["permission_mode"], "auto")
        self.assertTrue(verification.payload["usage_reported"])
        self.assertFalse(verification.payload["result_missing"])
        self.assertIsNone(verification.payload["failure"])
        self.assertEqual(verification.payload["base_sha"], "base000")
        self.assertEqual(verification.payload["head_sha"], "head111")

    def test_unparseable_output_is_flagged_not_silently_passed(self) -> None:
        before, after, completed = self._patch_facade("not json", returncode=0)
        adapter = FxAdapter()
        with mock.patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/fx"), \
             mock.patch("puppetmaster.adapters.with_repo_census", side_effect=lambda p, cwd: p), \
             mock.patch(
                 "puppetmaster.adapters.enrich_prompt_with_codegraph",
                 return_value=("prompt", False),
             ), \
             mock.patch("puppetmaster.adapters.worktree_guard", return_value=None), \
             mock.patch("puppetmaster.adapters.snapshot_has_diff", side_effect=_snapshot_has_diff), \
             mock.patch(
                 "puppetmaster.adapters.git_snapshot",
                 side_effect=lambda cwd, base_tree=None, **_: after if base_tree else before,
             ), \
             mock.patch(
                 "puppetmaster.adapters.run_streamed_subprocess", return_value=completed
             ), \
             mock.patch(
                 "puppetmaster.adapters.fx.capture_subprocess_stdout",
                 side_effect=lambda **kw: None,
             ):
            artifacts = adapter.run(_task(cwd="/tmp"), "goal", "worker_1")

        verification = next(a for a in artifacts if a.type == ArtifactType.VERIFICATION)
        self.assertTrue(verification.payload["result_missing"])
        self.assertEqual(verification.payload["failure"], "fx_unparseable_result")
        self.assertNotEqual(verification.payload["result"], "passed")

    def test_nonzero_exit_is_a_failure_even_with_a_valid_result(self) -> None:
        failing = REAL_FX_RESULT.replace('"exit_code":0', '"exit_code":1')
        before, after, completed = self._patch_facade(failing, returncode=1)
        adapter = FxAdapter()
        with mock.patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/fx"), \
             mock.patch("puppetmaster.adapters.with_repo_census", side_effect=lambda p, cwd: p), \
             mock.patch(
                 "puppetmaster.adapters.enrich_prompt_with_codegraph",
                 return_value=("prompt", False),
             ), \
             mock.patch("puppetmaster.adapters.worktree_guard", return_value=None), \
             mock.patch("puppetmaster.adapters.snapshot_has_diff", side_effect=_snapshot_has_diff), \
             mock.patch(
                 "puppetmaster.adapters.git_snapshot",
                 side_effect=lambda cwd, base_tree=None, **_: after if base_tree else before,
             ), \
             mock.patch(
                 "puppetmaster.adapters.run_streamed_subprocess", return_value=completed
             ), \
             mock.patch(
                 "puppetmaster.adapters.fx.capture_subprocess_stdout",
                 side_effect=lambda **kw: None,
             ):
            artifacts = adapter.run(_task(cwd="/tmp"), "goal", "worker_1")

        verification = next(a for a in artifacts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verification.payload["result"], "failed")
        self.assertEqual(verification.payload["failure"], "fx_exit_code")

    def _run(self, stdout: str, *, returncode: int = 0, timed_out: bool = False, **payload):
        before, after, completed = self._patch_facade(stdout, returncode=returncode, timed_out=timed_out)
        with mock.patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/fx"), \
             mock.patch("puppetmaster.adapters.with_repo_census", side_effect=lambda p, cwd: p), \
             mock.patch("puppetmaster.adapters.enrich_prompt_with_codegraph", return_value=("prompt", False)), \
             mock.patch("puppetmaster.adapters.worktree_guard", return_value=None), \
             mock.patch("puppetmaster.adapters.snapshot_has_diff", side_effect=_snapshot_has_diff), \
             mock.patch("puppetmaster.adapters.git_snapshot",
                        side_effect=lambda cwd, base_tree=None, **_: after if base_tree else before), \
             mock.patch("puppetmaster.adapters.run_streamed_subprocess", return_value=completed), \
             mock.patch("puppetmaster.adapters.fx.capture_subprocess_stdout", side_effect=lambda **kw: None):
            artifacts = FxAdapter().run(_task(cwd="/tmp", **payload), "goal", "worker_1")
        return next(a for a in artifacts if a.type == ArtifactType.VERIFICATION).payload

    def test_requested_model_is_forwarded_via_environment_not_argv(self) -> None:
        before, after, completed = self._patch_facade(REAL_FX_RESULT)
        adapter = FxAdapter()
        captured: dict = {}

        def _spy(**kwargs):
            captured.update(kwargs)
            return completed

        with mock.patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/fx"), \
             mock.patch("puppetmaster.adapters.with_repo_census", side_effect=lambda p, cwd: p), \
             mock.patch(
                 "puppetmaster.adapters.enrich_prompt_with_codegraph",
                 return_value=("prompt", False),
             ), \
             mock.patch("puppetmaster.adapters.worktree_guard", return_value=None), \
             mock.patch("puppetmaster.adapters.snapshot_has_diff", side_effect=_snapshot_has_diff), \
             mock.patch(
                 "puppetmaster.adapters.git_snapshot",
                 side_effect=lambda cwd, base_tree=None, **_: after if base_tree else before,
             ), \
             mock.patch("puppetmaster.adapters.run_streamed_subprocess", side_effect=_spy), \
             mock.patch(
                 "puppetmaster.adapters.fx.capture_subprocess_stdout",
                 side_effect=lambda **kw: None,
             ):
            adapter.run(_task(cwd="/tmp", model="some/model"), "goal", "worker_1")

        command = captured["command"]
        self.assertNotIn("some/model", command)
        self.assertEqual(captured["env"]["FX_MODEL"], "some/model")
        # The nesting counter is bumped for every spawned worker.
        self.assertEqual(captured["env"][WORKER_DEPTH_ENV], "1")
        # MCP is off by default, so the worker cannot call back into this PM.
        self.assertEqual(captured["env"][DISABLE_MCP_ENV], "1")


if __name__ == "__main__":
    unittest.main()
