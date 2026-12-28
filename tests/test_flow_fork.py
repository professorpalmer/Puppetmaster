"""Map builders fork one shared session; judges stay fresh.

Codex R169/R179 (PM 1.45.1, N16 grouped, Sol 6.1 high): every cold group
builder started a fresh session and read the same contracts, rubric, world
API and checks again (178-261 s for 4 regions; native built all 16 in about
350 s). Native multiworker builders start from the pilot's context. A map
``fork: {"from": <agent>}`` gives PM builders the same start: one session
reads the shared inputs once, and each item's code builder forks it. Judges
never fork, so a review never shares a builder's context.
"""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import tempfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import flow
from puppetmaster.adapters import CodexAdapter
from puppetmaster.adapters import codex as codex_module
from puppetmaster.flow import JobNodeExecutor
from puppetmaster.models import Task
from puppetmaster.session_lease import acquire_codex_thread

from test_worker_resume import _codex_events, _run_adapter

_HOMES = tempfile.TemporaryDirectory()
_ENV = patch.dict("os.environ", {
    "CODEX_HOME": str(Path(_HOMES.name) / "codex"),
    "CLAUDE_CONFIG_DIR": str(Path(_HOMES.name) / "claude"),
    "PUPPETMASTER_HOME": str(Path(_HOMES.name) / "pm"),
})


def setUpModule() -> None:
    _ENV.start()


def tearDownModule() -> None:
    _ENV.stop()
    _HOMES.cleanup()


SOURCE = "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
FORKED = "0199a1b2-ffff-7e5f-8a9b-0c1d2e3f4a5b"



class CodexForkTests(unittest.TestCase):
    def task(self, **payload) -> Task:
        return Task(job_id="job-b", role="build", instruction="Build regions/a.py.", adapter="codex",
                    payload={"cwd": str(Path.cwd()), "model": "gpt-6.1-sol", "write_scope": ["regions/a.py"],
                             **payload})

    def record(self):
        return {"status": "resolved", "adapter": "codex", "session_id": SOURCE,
                "from_job_id": "job-prime", "from_task_id": "t-prime", "mode": "fork"}

    def test_a_fork_needs_no_thread_lease_sends_the_build_contract_and_records_its_own_thread(self):
        held = acquire_codex_thread(SOURCE)  # another job continues the source in place
        self.assertIsNotNone(held)
        stdout = _codex_events(
            {"type": "thread.started", "thread_id": FORKED},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "VERDICT: PASS - built"}},
            {"type": "turn.completed", "usage": {"input_tokens": 126420, "cached_input_tokens": 84096,
                                                 "output_tokens": 83}},
        )
        try:
            artifacts, kwargs, enrich, _ = _run_adapter(CodexAdapter(), self.task(resume=self.record()), stdout)
        finally:
            held.release()
        command = kwargs["command"]
        self.assertEqual(command[:5], ["/usr/bin/codex", "exec", "fork", SOURCE, "--json"])
        prompt = kwargs.get("stdin_data") or ""
        self.assertIn("Build mode", prompt)
        self.assertIn("Build regions/a.py.", prompt)
        enrich.assert_not_called()  # the source session already holds the shared context
        receipt = artifacts[0].payload
        self.assertEqual(receipt["resume"]["mode"], "fork")
        self.assertEqual(receipt["thread_id"], FORKED)
        self.assertFalse(receipt["ephemeral"])  # a later repair resumes the fork itself
        # The SDK total counts the copied source turns: never the attempt's own.
        self.assertEqual(receipt["sdk_usage_scope"], "session_cumulative")

    def test_fork_usage_comes_from_the_new_threads_rollout(self):
        seen = []

        def rollout_path(home, thread):
            seen.append(thread)
            return Path(f"/rollouts/{thread}.jsonl")

        stdout = _codex_events({"type": "thread.started", "thread_id": FORKED})
        with patch.object(codex_module.codex_rollout, "rollout_path", side_effect=rollout_path), \
                patch.object(codex_module.codex_rollout, "attempt_usage",
                             side_effect=lambda path, base: {"path": path, "base": sorted(base)}):
            found = codex_module._rollout_attempt_usage(Path("/home"), self.record(),
                                                        frozenset({"source-turn"}), stdout)
        self.assertEqual(seen, [FORKED])
        self.assertEqual(found, {"path": Path(f"/rollouts/{FORKED}.jsonl"), "base": ["source-turn"]})


ITEM = {"entry": "build",
        "nodes": [{"id": "build", "kind": "agent", "task": "Build {{item.id}}.", "files": "{{item.files}}"},
                  {"id": "review", "kind": "judge", "task": "Review {{item.id}}.", "files": "{{item.files}}"},
                  {"id": "done", "kind": "end", "status": "pass"}],
        "edges": [{"from": "build", "to": "review"}, {"from": "review", "to": "done", "when": "PASS"}]}


def graph(fork=True):
    groups = {"id": "groups", "kind": "map", "concurrency": 2, "graph": ITEM,
              "items": [{"id": key, "files": [f"regions/{key}.py"]} for key in ("group_00", "group_01")]}
    if fork:
        groups["fork"] = {"from": "prime"}
    return {"id": "fork-flow", "entry": "prime", "defaults": {"adapter": "codex"},
            "nodes": [{"id": "prime", "kind": "agent", "role": "explore", "task": "Read the shared inputs."},
                      groups, {"id": "done", "kind": "end", "status": "pass"}],
            "edges": [{"from": "prime", "to": "groups"}, {"from": "groups", "to": "done", "when": "ok"}]}


class FlowForkTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state, self.work = Path(self._tmp.name) / "state", Path(self._tmp.name) / "work"
        self.state.mkdir()
        (self.work / "regions").mkdir(parents=True)

    def child(self, fork_from, sessions=None):
        parent = {"run_id": "flow_parent00000", "node": "groups", "key": "group_00", "depth": 1,
                  "peer_scopes": ["regions/group_01.py"], "fork_from": fork_from}
        run = flow.new_run(self.state, {**ITEM, "defaults": {"adapter": "codex"}}, "",
                           state={"item": {"id": "group_00", "files": ["regions/group_00.py"]}},
                           parent=parent, cwd=str(self.work))
        run.sessions.update(sessions or {})
        return run

    def spec(self, run, node_id, visit=1):
        node = next(node for node in run.graph["nodes"] if node["id"] == node_id)
        return JobNodeExecutor(self.state)._spec(node_id, node, run, run.input, visit)

    def test_builders_fork_and_judges_stay_fresh(self):
        run = self.child({"job_id": "job-prime", "task_id": "t-prime"})
        build = self.spec(run, "build")
        self.assertEqual(build.payload["fork_from"], {"job_id": "job-prime", "task_id": "t-prime"})
        self.assertNotIn("resume_from", build.payload)
        self.assertIn("Build group_00.", build.instruction)  # the full task, not a delta
        review = self.spec(run, "review")
        self.assertNotIn("fork_from", review.payload)


if __name__ == "__main__":
    unittest.main()
