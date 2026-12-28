"""Flow graph runtime: validation, routing language, walker semantics, persistence."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster import flow
from puppetmaster.flow import FlowError, NodeOutcome


def graph(nodes, edges=(), **extra):
    return {"id": "test-flow", "entry": nodes[0]["id"], "defaults": {"adapter": "codex"},
            "nodes": list(nodes), "edges": list(edges), **extra}


def agent(nid, **extra):
    return {"id": nid, "kind": "agent", "task": f"do {nid}", **extra}


def judge(nid, **extra):
    return {"id": nid, "kind": "judge", "task": f"judge {nid}", **extra}


class ScriptedExecutor:
    """Returns queued outcomes per node id; records every call."""

    def __init__(self, script):
        self.script = {key: list(value) for key, value in script.items()}
        self.calls = []

    def __call__(self, node, run, prev):
        self.calls.append((node["id"], prev))
        queue = self.script.get(node["id"])
        if not queue:
            return NodeOutcome(ok=True, output=f"{node['id']} done")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item


class FlowTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name)

    def start(self, g, execute, input_text="goal", answer=None):
        run = flow.new_run(self.state, g, input_text)
        return flow.walk(self.state, run.run_id, execute=execute, answer=answer)


class ValidationTests(FlowTestCase):

    def test_problems_are_all_reported(self):
        g = {"id": "Bad_ID", "entry": "missing",
             "nodes": [{"id": "a", "kind": "agent"}, {"id": "a", "kind": "warp"},
                       {"id": "p", "kind": "parallel", "branches": ["nope"]}],
             "edges": [{"from": "a", "to": "ghost", "when": "sometimes"}, {"from": "a", "to": "a", "max": 0}]}
        problems = "\n".join(flow.validate_graph(g))
        for fragment in ("kebab-case", "duplicate node id", "kind 'warp'", "needs a task",
                         "needs an adapter", "branch 'nope'", "entry 'missing'", "ghost",
                         "'sometimes'", "max must be"):
            self.assertIn(fragment, problems)


class EdgeConditionTests(unittest.TestCase):
    def outcome(self, **kw):
        return NodeOutcome(**{"ok": True, **kw})

    def test_state_predicates_compare_numbers_numerically(self):
        state = {"coverage": "0.85", "mode": "fast", "count": 9}
        self.assertTrue(flow.edge_matches("state.coverage >= 0.8", self.outcome(), state))
        self.assertTrue(flow.edge_matches("state.count < 10", self.outcome(), state))
        self.assertFalse(flow.edge_matches("state.count > 10", self.outcome(), state))
        self.assertTrue(flow.edge_matches("state.mode = fast", self.outcome(), state))
        self.assertTrue(flow.edge_matches("state.mode != slow", self.outcome(), state))
        self.assertTrue(flow.edge_matches("state.mode ~= as", self.outcome(), state))
        self.assertFalse(flow.edge_matches("state.missing > 1", self.outcome(), state))

    def test_aggregate_verdict_precedence(self):
        self.assertEqual(flow.aggregate_verdict(["PASS", "FAIL", "PARTIAL"], [True] * 3), "FAIL")
        self.assertEqual(flow.aggregate_verdict(["PASS", "PARTIAL"], [True, True]), "PARTIAL")
        self.assertEqual(flow.aggregate_verdict(["PASS", "PASS"], [True, False]), "PARTIAL")
        self.assertEqual(flow.aggregate_verdict(["PASS", None], [True, True]), "PASS")
        self.assertIsNone(flow.aggregate_verdict([None, None], [True, True]))


class WalkTests(FlowTestCase):

    def test_judge_fail_loops_back_until_pass(self):
        g = graph([agent("build"), judge("review"), {"id": "z", "kind": "end"}],
                  [{"from": "build", "to": "review"},
                   {"from": "review", "to": "z", "when": "PASS"},
                   {"from": "review", "to": "build", "when": "FAIL"}])
        execute = ScriptedExecutor({"review": [NodeOutcome(ok=True, verdict="FAIL", output="fix x"),
                                               NodeOutcome(ok=True, verdict="PASS")]})
        run = self.start(g, execute)
        self.assertEqual(run.status, "done")
        self.assertEqual([c[0] for c in execute.calls], ["build", "review", "build", "review"])
        self.assertEqual(execute.calls[2][1], "fix x")  # the rebuild sees the judge's feedback as {{prev}}

    def test_back_edge_budget_ends_in_stuck_not_a_spin(self):
        g = graph([agent("build"), judge("review")],
                  [{"from": "build", "to": "review"},
                   {"from": "review", "to": "build", "when": "FAIL", "max": 2}])
        execute = ScriptedExecutor({"review": [NodeOutcome(ok=True, verdict="FAIL")]})
        run = self.start(g, execute)
        self.assertEqual(run.status, "stuck")
        self.assertIn("review->build taken 2 times", run.reason)
        self.assertEqual(len([c for c in execute.calls if c[0] == "build"]), 3)

    def test_retries_stop_at_a_verdict_and_retry_transport_failures(self):
        g = graph([judge("r", retries=3), agent("x")], [{"from": "r", "to": "x", "when": "FAIL"}])
        execute = ScriptedExecutor({"r": [NodeOutcome(ok=False, verdict="FAIL")]})
        self.start(g, execute)
        self.assertEqual([c[0] for c in execute.calls].count("r"), 1)

        g2 = graph([agent("a", retries=2)])
        flaky = ScriptedExecutor({"a": [NodeOutcome(ok=False, error="503"), RuntimeError("spawn"),
                                        NodeOutcome(ok=True)]})
        run = self.start(g2, flaky)
        self.assertEqual(run.status, "done")
        self.assertEqual(len(flaky.calls), 3)


class PersistenceTests(FlowTestCase):

    def test_stop_request_halts_before_the_next_node(self):
        g = graph([agent("a"), agent("b")], [{"from": "a", "to": "b"}])
        run = flow.new_run(self.state, g)

        def execute(node, current, prev):
            flow.request_stop(self.state, run.run_id)
            return NodeOutcome(ok=True)

        stopped = flow.walk(self.state, run.run_id, execute=execute)
        self.assertEqual(stopped.status, "stopped")
        # A stopped node's forced result is not recorded or routed; a restart
        # continues the same visit as a new attempt.
        self.assertEqual(stopped.steps, [])
        self.assertEqual((stopped.current, stopped.inflight["node"]), ("a", "a"))
        resumed = flow.walk(self.state, run.run_id, execute=ScriptedExecutor({}), restart=True)
        self.assertEqual(resumed.status, "done")
        self.assertEqual([step["node"] for step in resumed.steps], ["a", "b"])
        self.assertEqual(resumed.visits, {"a": 1, "b": 1})

    def test_saved_graphs_load_by_id_or_path(self):
        g = graph([agent("a")])
        path = flow.save_graph(self.state, g)
        self.assertEqual(flow.load_graph(self.state, "test-flow"), g)
        self.assertEqual(flow.load_graph(self.state, str(path)), g)
        with self.assertRaises(FlowError):
            flow.load_graph(self.state, "no-such-graph")


if __name__ == "__main__":
    unittest.main()
