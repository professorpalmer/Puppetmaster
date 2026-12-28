"""Fixes from the audit of the 1.55.0 changes. Each test fails on the code before its fix."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import contextlib
import io
import shutil
import subprocess
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from puppetmaster import collapse, flow, flow_review
from puppetmaster.models import JobStatus

HAS_GIT = shutil.which("git") is not None


def git(cwd, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    done = subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                          capture_output=True, text=True, encoding="utf-8", env=env)
    if done.returncode != 0:
        raise AssertionError(done.stderr)
    return done.stdout


def hunk(removed, added, path="a.py", line=1):
    return collapse.Hunk(path, line, tuple(removed), tuple(added))


class CollapseTests(unittest.TestCase):

    def test_the_old_name_of_a_pattern_is_not_the_cut_display_text(self):
        long_name = "n" * (collapse.DISPLAY_LIMIT + 50)
        hunks = [hunk([f"x = {long_name}"], ["x = short"], line=n) for n in (1, 2, 3)]
        pattern = collapse.collapse(hunks)["patterns"][0]
        self.assertEqual(pattern["old_name"], long_name)
        self.assertTrue(pattern["signature"][0]["old"].endswith(" ..."))
        two = collapse.collapse([hunk(["a . b"], ["c"], line=n) for n in (1, 2, 3)])["patterns"][0]
        self.assertIsNone(two["old_name"])

    def test_a_pattern_that_only_removes_a_name_has_no_old_name(self):
        removed = [hunk(["x = 1", "foo"], ["x = 1"], line=n) for n in (1, 2, 3)]
        self.assertIsNone(collapse.collapse(removed)["patterns"][0]["old_name"])

    def test_a_line_that_is_only_removed_or_only_added_did_not_move(self):
        removed = collapse.signature(hunk(["x = 1", "y = 2"], ["x = 1"]))
        added = collapse.signature(hunk(["x = 1"], ["x = 1", "y = 2"]))
        self.assertNotIn(collapse.PARTIAL_INDENT, removed)
        self.assertNotIn(collapse.PARTIAL_INDENT, added)


class FlowTests(unittest.TestCase):

    def test_a_finish_value_that_is_a_list_is_a_validation_problem(self):
        for value in (["improve"], {"a": 1}, 3):
            self.assertEqual(flow._effort_problems({"finish": value}, "defaults"),
                             ["defaults finish must be one of improve, criteria"])
        self.assertEqual(flow._effort_problems({"finish": "criteria"}, "defaults"), [])

    def test_a_branch_that_an_earlier_attempt_settled_adds_no_usage_to_the_retry(self):
        with TemporaryDirectory() as tmp:
            executor = flow.JobNodeExecutor(Path(tmp))
            executor._spec = lambda key, node, run, prev, visit: types.SimpleNamespace(
                instruction="x", role=key, adapter="a", payload={})
            executor._launch = lambda run, specs, key, goal: ("job1", None, None)
            calls = []

            def outcome(store, job_id, role):
                calls.append(role)
                if role == "b" and calls.count("b") == 1:
                    return flow.NodeOutcome(ok=False, error="transport")
                return flow.NodeOutcome(ok=True, verdict="PASS", usage={"tokens_in": 100})

            members = [(key, {"id": key, "kind": "agent", "task": "t"}) for key in ("a", "b")]
            run = flow.FlowRun(run_id="flow_000000000000", graph={"cwd": tmp, "nodes": []}, current="p")
            run.inflight = {"visit": 1, "attempt": 0, "job_ids": []}
            with mock.patch.object(flow, "task_outcome", outcome), mock.patch.object(flow, "save_run"):
                first = executor._run_members(run, members, "", combine=True)
                run.inflight["attempt"] = 1
                second = executor._run_members(run, members, "", combine=True)
            self.assertEqual((first.usage, second.usage, calls), ({"tokens_in": 100}, {"tokens_in": 100}, ["a", "b", "b"]))

    def test_finalize_does_not_complete_a_cancelled_job(self):
        from puppetmaster.cli._dispatch import _main
        from puppetmaster.store_factory import create_store

        for status, after in ((JobStatus.CANCELLED, JobStatus.CANCELLED), (JobStatus.RUNNING, JobStatus.COMPLETE)):
            with TemporaryDirectory() as tmp:
                store = create_store("file", Path(tmp))
                store.init()
                job = store.create_job("g")
                store.update_job_status(job.id, status)
                with contextlib.redirect_stdout(io.StringIO()):
                    _main(["--state-dir", tmp, "--backend", "file", "finalize", job.id])
                self.assertEqual(store.get_job(job.id).status, after)

    def test_watch_stops_at_each_terminal_status(self):
        from puppetmaster.cli._dispatch import _main
        from puppetmaster.store_factory import create_store

        for status in (JobStatus.CANCELLED, JobStatus.STALLED):
            with TemporaryDirectory() as tmp:
                store = create_store("file", Path(tmp))
                store.init()
                job = store.create_job("g")
                store.update_job_status(job.id, status)
                sleeps = []
                with mock.patch("time.sleep", sleeps.append), contextlib.redirect_stdout(io.StringIO()):
                    _main(["--state-dir", tmp, "--backend", "file", "watch", job.id, "--ticks", "5", "--interval", "1"])
                self.assertEqual(sleeps, [], status)


class ReviewPageTests(unittest.TestCase):
    def test_a_step_that_did_not_complete_is_not_shown_as_pass(self):
        self.assertEqual(flow_review._result({"ok": False, "verdict": "PASS"}), "failed")
        self.assertEqual(flow_review._result({"ok": True, "verdict": "FAIL"}), "FAIL")
        self.assertEqual(flow_review._result({"ok": True}), "ok")

    def test_one_decision_with_no_diff_is_one_decision(self):
        report = {"run_id": "r", "status": "done", "reason": "", "changes": None, "not_verified": [],
                  "read_first": [], "evidence": [], "signoff": {"state": "none"},
                  "decisions": {"total": 1, "items": [], "missing": [], "dropped": 0, "by_scope": {}},
                  "counts": {"decisions": 1}}
        self.assertIn("No diff is available. To read: 1 decision.", flow_review.render_markdown(report))

    def test_a_check_on_the_fail_edge_of_a_builder_is_not_a_check_of_its_success(self):
        nodes = [{"id": "build", "kind": "agent"}, {"id": "triage", "kind": "judge"}, {"id": "done", "kind": "end"},
                 {"id": "check", "kind": "shell"}]
        only_fail = {"nodes": nodes, "edges": [{"from": "build", "to": "triage", "when": "fail"},
                                               {"from": "build", "to": "done", "when": "ok"}]}
        self.assertFalse(flow_review._has_check_after(only_fail, "build"))
        repair = {"nodes": nodes, "edges": [{"from": "build", "to": "check", "when": "ok"},
                                            {"from": "check", "to": "build", "when": "fail"}]}
        self.assertTrue(flow_review._has_check_after(repair, "build"))

    def test_a_record_that_is_not_a_run_is_a_missing_record(self):
        with TemporaryDirectory() as tmp:
            path = flow.run_path(Path(tmp), "flow_000000000000")
            path.parent.mkdir(parents=True)
            path.write_text("[1, 2]", encoding="utf-8")
            self.assertIsNone(flow_review._load(Path(tmp), "flow_000000000000"))


if __name__ == "__main__":
    unittest.main()
