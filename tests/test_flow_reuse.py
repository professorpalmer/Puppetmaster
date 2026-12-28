"""Continuation reuse: an unchanged map item keeps its result on a follow-up.

Codex R157 (PM 1.44.0, N16 grouped): every follow-up rebuilt and reviewed all
four groups. The request named only revised regions, so unchanged groups
spent build and review time on revalidation (one unchanged group held the map
finish at 202 s). Opt-in ``reuse`` keeps an item whose task, declared inputs,
own files and review digests did not change.
"""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster import flow
from puppetmaster.flow import JobNodeExecutor, NodeOutcome

GROUPS = {
    "group_00": ["region_000", "region_004"],
    "group_01": ["region_001", "region_005"],
    "group_02": ["region_002", "region_006"],
    "group_03": ["region_003", "region_007"],
}
FOLLOW_UP = ("Read current contracts: region_001 and region_007 are revision 2. "
             "Apply them within the original task and preserve unaffected source.")


def items(order=None):
    keys = order or list(GROUPS)
    return [{"id": key, "regions": GROUPS[key],
             "files": [f"regions/{region}.py" for region in GROUPS[key]],
             "inputs": [f"contracts/{region}.json" for region in GROUPS[key]] + ["rubric.json"]}
            for key in keys]


def graph(order=None, reuse=True, task="Build {{item.id}}. Read each current contract."):
    groups = {"id": "groups", "kind": "map", "items": items(order), "concurrency": 4,
              "graph": {"entry": "build",
                        "nodes": [{"id": "build", "kind": "agent", "task": task, "files": "{{item.files}}"},
                                  {"id": "review", "kind": "judge", "task": "Review {{item.id}}.",
                                   "files": "{{item.files}}"},
                                  {"id": "done", "kind": "end", "status": "pass"}],
                        "edges": [{"from": "build", "to": "review"},
                                  {"from": "review", "to": "done", "when": "PASS"},
                                  {"from": "review", "to": "build", "when": "FAIL", "max": 2}]}}
    if reuse:
        groups["reuse"] = {"inputs": "{{item.inputs}}", "names": "{{item.regions}}"}
    return {"id": "reuse-flow", "entry": "groups", "defaults": {"adapter": "codex"},
            "nodes": [groups, {"id": "world", "kind": "judge", "task": "Review the world.",
                               "files": ["regions/*.py"]},
                      {"id": "done", "kind": "end", "status": "pass"}],
            "edges": [{"from": "groups", "to": "world", "when": "ok"},
                      {"from": "world", "to": "done", "when": "PASS"}]}


class ReuseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.state, self.work = root / "state", root / "work"
        self.state.mkdir()
        for key, regions in GROUPS.items():
            for region in regions:
                self.write(f"regions/{region}.py", f"# {region} v1\n")
                self.write(f"contracts/{region}.json", '{"revision": 1}')
        self.write("rubric.json", "{}")
        self.calls = []
        self.lock = threading.Lock()

    def write(self, rel, text):
        path = self.work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def execute(self, node, run, prev):
        """A builder that edits nothing and a judge whose PASS binds to the item files."""
        key = run.state.get("key")
        with self.lock:
            self.calls.append((key or node["id"], node["id"]))
        if node["kind"] == "agent":
            return NodeOutcome(ok=True, verdict="PASS", output="built", files=run.state["item"]["files"],
                               usage={"input_tokens": 100})
        scope = flow.render_files(node.get("files"), run, prev)
        outcome = NodeOutcome(ok=True, verdict="PASS", output="looks right")
        outcome.reviewed = {**flow._source_state(run.graph["cwd"], scope), "scope": scope}
        return outcome

    def executor(self):
        def spawn(state_dir, run_id):
            thread = threading.Thread(target=flow.walk, args=(state_dir, run_id), kwargs={"execute": self.execute})
            thread.start()
            self.addCleanup(thread.join, 10)

        executor = JobNodeExecutor(self.state, spawn=spawn, poll_seconds=0.02)

        def route(node, run, prev):
            return executor(node, run, prev) if node["kind"] == "map" else self.execute(node, run, prev)

        return route

    def cold(self, **kw):
        run = flow.new_run(self.state, graph(**kw), "", cwd=str(self.work))
        run = flow.walk(self.state, run.run_id, execute=self.executor())
        self.assertEqual(run.status, "done", run.reason)
        return run

    def follow(self, prior, text=FOLLOW_UP, **kw):
        self.calls.clear()
        run = flow.new_run(self.state, graph(**kw), text, cwd=str(self.work), continue_from=prior.run_id)
        return flow.walk(self.state, run.run_id, execute=self.executor())

    def built(self):
        return sorted({key for key, node in self.calls if node == "build"})

    def revise(self, *regions):
        for region in regions:
            self.write(f"contracts/{region}.json", '{"revision": 2}')

    def test_unchanged_unnamed_groups_skip_build_and_review(self):
        cold = self.cold()
        self.revise("region_001", "region_007")
        run = self.follow(cold)
        self.assertEqual(run.status, "done", run.reason)
        self.assertEqual(self.built(), ["group_01", "group_03"])
        reviewed = sorted({key for key, node in self.calls if node == "review"})
        self.assertEqual(reviewed, ["group_01", "group_03"])
        self.assertIn("world", [key for key, _ in self.calls])  # world review still runs
        found = run.results["groups"]["items"]
        self.assertTrue(found["group_00"]["reuse"]["reused"])
        self.assertEqual(found["group_00"]["reuse"]["source_run"],
                         flow.load_run(self.state, cold.run_id).results["groups"]["items"]["group_00"]["run_id"])
        self.assertEqual(found["group_00"]["reuse"]["source_parent"], cold.run_id)
        self.assertEqual(found["group_01"]["reuse"], {"reused": False, "reason": "the request names this item"})
        self.assertEqual(run.steps[0]["items"], {"done": 4, "reused": 2})
        self.assertTrue(run.outputs["groups"].startswith("map groups: 4/4 items passed (2 reused, 2 ran)"))

    def test_a_shared_input_change_runs_every_item(self):
        cold = self.cold()
        self.revise("region_001")
        self.write("rubric.json", '{"strict": true}')
        self.follow(cold)
        self.assertEqual(self.built(), sorted(GROUPS))

    def test_a_changed_task_or_output_runs_the_item(self):
        cold = self.cold()
        self.write("regions/region_000.py", "# hand edit\n")
        run = self.follow(cold, text="region_001 only")
        self.assertEqual(self.built(), ["group_00", "group_01"])
        self.assertIn("output files changed: regions/region_000.py",
                      run.results["groups"]["items"]["group_00"]["reuse"]["reason"])
        cold2 = flow.load_run(self.state, run.run_id)
        self.follow(cold2, text="region_001 only", task="Build {{item.id}} with care.")
        self.assertEqual(self.built(), sorted(GROUPS))

    def test_a_reused_item_that_changes_before_the_end_fails_the_run(self):
        cold = self.cold()
        self.revise("region_001", "region_007")
        world = self.execute

        def execute(node, run, prev):
            if node["id"] == "world":
                self.write("regions/region_002.py", "# changed after reuse\n")
            return world(node, run, prev)

        self.execute = execute
        run = self.follow(cold)
        self.assertEqual(run.status, "failed")
        self.assertIn("groups/group_02: reused result is stale: output files changed: regions/region_002.py",
                      run.reason)

    def test_prev_inside_an_entry_map_or_parallel(self):
        def entry_map(**fields):
            inner = {"entry": "build", "edges": [{"from": "build", "to": "check"}],
                     "nodes": [{"id": "build", "kind": "agent", "task": "t", **fields},
                               {"id": "check", "kind": "judge", "task": "Review {{prev}}"}]}
            return {"entry": "regions", "edges": [],
                    "nodes": [{"id": "regions", "kind": "map", "items": "{{item.regions}}", "graph": inner}]}
        # R196: a nested builder's revise made every group "read the request".
        self.assertFalse(flow._reads_request(entry_map(revise="Fix: {{prev}}")))
        self.assertTrue(flow._reads_request(entry_map(task="Do {{prev}}")))
        self.assertTrue(flow._reads_request(entry_map(revise="Fix {{input}}")))
        both = {"entry": "both", "edges": [],
                "nodes": [{"id": "both", "kind": "parallel", "branches": ["a", "b"]},
                          {"id": "a", "kind": "agent", "task": "t", "revise": "Fix: {{prev}}"},
                          {"id": "b", "kind": "agent", "task": "Do {{prev}}"}]}
        self.assertTrue(flow._reads_request(both))
        both["nodes"][2]["task"] = "t"
        self.assertFalse(flow._reads_request(both))

    def test_an_item_a_request_cannot_name_runs(self):
        decisions = flow._reuse_decisions(
            {"id": "m", "kind": "map", "reuse": {"inputs": ["rubric.json"]},
             "node": {"id": "build", "kind": "agent", "task": "t"}},
            flow.FlowRun(run_id="flow_000000000001", graph={"id": "g", "cwd": str(self.work)},
                         input="fix 1 and region_x/a.py"),
            ["1", "ab"], [{"id": "1"}, {"id": "ab", "f": 1}],
            {"1": {}, "ab": {"files": ["region_x/a.py"]}}, "")
        self.assertIn("cannot name this item", decisions["1"]["reason"])
        self.assertEqual(decisions["ab"]["reason"], "the request names this item")

    def test_validation(self):
        bad = graph()
        bad["nodes"][0]["reuse"] = {"names": "{{item.regions}}"}
        self.assertIn("map 'groups' reuse needs inputs: the files each item's result depends on",
                      flow.validate_graph(bad))
        bad["nodes"][0]["reuse"] = {"inputs": "x", "extra": 1}
        self.assertIn("map 'groups' reuse must be an object with inputs and optional names",
                      flow.validate_graph(bad))



if __name__ == "__main__":
    unittest.main()
