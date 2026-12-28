"""Operator worker-effort profile: default and enforced effort for unpinned workers."""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from test_flow_runtime import Base, agent, graph, judge
from puppetmaster import flow
from puppetmaster.adapters.codex import build_codex_exec_command
from puppetmaster.flow import JobNodeExecutor
from puppetmaster.model_registry import ModelSpec, save_registry
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.store_factory import create_store
from puppetmaster.swarm_reasoning import (
    WorkerEffortError,
    WorkerEffortProfile,
    apply_swarm_reasoning,
)

HIGH = {"PUPPETMASTER_WORKER_EFFORT": "high"}
ENFORCE_HIGH = {"PUPPETMASTER_WORKER_EFFORT": "high", "PUPPETMASTER_WORKER_EFFORT_POLICY": "enforce"}


class ProfileTests(unittest.TestCase):

    def test_precedence_and_provenance(self) -> None:
        cases = (
            (WorkerEffortProfile(), {}, "medium", None, "swarm_default"),
            (WorkerEffortProfile("high"), {}, "high", None, "operator_default"),
            (WorkerEffortProfile("high"), {"reasoning_effort": "low"}, "low", "low", "caller"),
            (WorkerEffortProfile("high", True), {}, "high", None, "operator_enforced"),
            (WorkerEffortProfile("high", True), {"reasoning_effort": "high"}, "high", "high", "operator_enforced"),
        )
        for profile, caller, effort, requested, source in cases:
            with self.subTest(profile=profile, caller=caller):
                merged = apply_swarm_reasoning({}, caller, adapter="codex", profile=profile)
                self.assertEqual((merged["reasoning_effort"], merged["requested_reasoning_effort"],
                                  merged["reasoning_effort_source"]), (effort, requested, source))
                self.assertEqual(merged["extra_args"], ["-c", f"model_reasoning_effort={effort}"])


class StockTaskTests(Base):
    """Flow agent, judge and resumed visits through the real task creation."""

    def setUp(self) -> None:
        super().setUp()
        self.registry = self.root / "models.json"
        save_registry([ModelSpec(id="codex/sol", adapter="codex", adapter_model_name="sol",
                                 capability_score=100, billing="plan")], self.registry)
        self.store = create_store("file", self.root / ".puppetmaster")
        self.store.init()
        g = graph([agent("build"), judge("check")],
                  defaults={"adapter": "codex", "model": "sol",
                            "payload": {"registry_path": str(self.registry)}})
        self.run = flow.new_run(self.state, g, "goal", cwd=str(self.work))
        self.executor = JobNodeExecutor(self.state)

    def tasks(self, env: dict) -> dict:
        nodes = {node["id"]: node for node in self.run.graph["nodes"]}
        self.run.sessions["build"] = {"job_id": "job-prior", "task_id": "task-prior"}
        specs = [self.executor._spec("build", nodes["build"], self.run, "", 1),
                 self.executor._spec("build", nodes["build"], self.run, "fix it", 2),
                 self.executor._spec("check", nodes["check"], self.run, "built", 1)]
        self.assertNotIn("reasoning_effort", specs[0].payload)
        self.assertIn("resume_from", specs[1].payload)
        with patch.dict(os.environ, env):
            job = self.store.create_job("effort profile")
            created = Orchestrator(self.store)._create_tasks(job, specs)
        return {name: task.payload for name, task in zip(("cold", "resumed", "judge"), created)}

    def test_operator_default_reaches_every_worker_and_the_cli(self) -> None:
        for name, payload in self.tasks(HIGH).items():
            with self.subTest(task=name):
                self.assertEqual(payload["reasoning_effort"], "high")
                self.assertIsNone(payload["requested_reasoning_effort"])
                self.assertEqual(payload["reasoning_effort_source"], "operator_default")
                command = build_codex_exec_command(executable=["codex"], model=payload["model"],
                                                   extra_args=payload["extra_args"])
                self.assertIn("model_reasoning_effort=high", command)
                self.assertNotIn("model_reasoning_effort=medium", command)

    def test_enforced_profile_refuses_a_conflicting_node_before_launch(self) -> None:
        self.run.graph["nodes"][1]["effort"] = "low"
        with self.assertRaisesRegex(WorkerEffortError, "requested low"):
            self.tasks(ENFORCE_HIGH)
        with patch.dict(os.environ, ENFORCE_HIGH):
            problems = flow.validate_graph(graph([agent("a", effort="low"), agent("b", escalate=True)],
                                                 defaults={"adapter": "codex", "lanes": {"judge": "high"}}))
        self.assertTrue(any("node 'a' effort low conflicts" in p for p in problems))
        self.assertTrue(any("node 'b' escalate conflicts" in p for p in problems))
        self.assertFalse(any("defaults" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
