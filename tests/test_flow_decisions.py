"""A build worker's decisions reach the person who signs the change.

A swarm that passes its checks still gives the person a large diff with
choices the person did not make. With ``decisions: true`` each build worker
reports those choices in a typed block, and the run merges them into one list.
"""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster import decision_record, flow
from puppetmaster.cli.commands_flow import flow_action
from puppetmaster.flow import JobNodeExecutor, NodeOutcome
from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus


def entry(choice="Store the cache as JSON", scope="interface", files=("app/cache.py",), **more):
    return {"choice": choice, "alternatives": ["SQLite"], "reason": "One reader, small data.",
            "revert": "Delete app/cache.py.", "scope": scope, "files": list(files), **more}


def reply(entries, verdict="VERDICT: PASS - built and checked"):
    return f"I built it.\n\nDECISIONS:\n{json.dumps(entries)}\n{verdict}"



class RecordTests(unittest.TestCase):

    def test_a_worker_that_gave_no_block_is_not_reported(self):
        self.assertEqual(decision_record.record(None, ["a.py"]), {"reported": False, "items": [], "dropped": 0})

    def test_the_widest_scope_is_first_and_the_order_is_fixed(self):
        results = {
            "a": {"decisions": {"reported": True, "dropped": 0, "items": [
                entry("local one", "local"), entry("interface two files", "interface", ("a.py", "b.py")),
                entry("interface one file", "interface")]}},
            "b": {"decisions": {"reported": True, "dropped": 1, "items": [
                entry("external", "external"), entry("no scope", "unclassified"),
                entry("interface not anchored", "interface", unchanged_files=["x.py"])]}},
            "c": {"decisions": {"reported": False, "dropped": 0, "items": []}},
            "judge": {"verdict": "PASS"},
        }
        full = decision_record.report(results)
        self.assertEqual([item["choice"] for item in full["items"]],
                         ["external", "no scope", "interface not anchored", "interface two files",
                          "interface one file", "local one"])
        self.assertEqual(full["by_scope"], {"external": 1, "unclassified": 1, "interface": 3, "local": 1})
        self.assertEqual((full["total"], full["missing"], full["dropped"]), (6, ["c"], 1))
        self.assertEqual(full, decision_record.report(dict(reversed(list(results.items())))))


ITEM_GRAPH = {"entry": "build",
              "nodes": [{"id": "build", "kind": "agent", "task": "Build {{item.id}}.", "files": "{{item.files}}"},
                        {"id": "done", "kind": "end", "status": "pass"}],
              "edges": [{"from": "build", "to": "done", "when": "ok"}]}


def graph(decisions=True):
    items = [{"id": key, "files": [f"units/{key}.py"]} for key in ("alpha", "beta", "gamma")]
    defaults = {"adapter": "codex", **({"decisions": True} if decisions else {})}
    return {"id": "decision-flow", "entry": "units", "defaults": defaults,
            "nodes": [{"id": "units", "kind": "map", "items": items, "concurrency": 3, "graph": ITEM_GRAPH},
                      {"id": "glue", "kind": "agent", "task": "Join the units.", "files": ["glue.py"]},
                      {"id": "done", "kind": "end", "status": "pass"}],
            "edges": [{"from": "units", "to": "glue", "when": "ok"}, {"from": "glue", "to": "done", "when": "ok"}]}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.state, self.work = root / "state", root / "work"
        self.state.mkdir()
        (self.work / "units").mkdir(parents=True)


class RunTests(Base):
    """A map of three builders and one integrate agent, with fake workers."""

    BLOCKS = {
        "alpha": [entry("alpha keeps a local cache", "local", ("units/alpha.py",))],
        "beta": [entry("beta adds the requests package", "external", ("units/beta.py",)),
                 entry("beta changes the config file format", "interface", ("units/beta.py", "units/alpha.py"))],
        "gamma": None,
        "glue": [],
    }

    def execute(self, node, run, prev):
        key = run.state.get("key") or node["id"]
        files = (run.state.get("item") or {}).get("files") or ["glue.py"]
        block = self.BLOCKS[key]
        report = None if block is None else decision_record.parse(reply(block))
        return NodeOutcome(ok=True, verdict="PASS", output="built", files=files,
                           decisions=decision_record.record(report, files))

    def walk(self):
        def spawn(state_dir, run_id):
            thread = threading.Thread(target=flow.walk, args=(state_dir, run_id), kwargs={"execute": self.execute})
            thread.start()
            self.addCleanup(thread.join, 10)

        executor = JobNodeExecutor(self.state, spawn=spawn, poll_seconds=0.02)

        def route(node, run, prev):
            return executor(node, run, prev) if node["kind"] == "map" else self.execute(node, run, prev)

        run = flow.new_run(self.state, graph(), "", cwd=str(self.work))
        run = flow.walk(self.state, run.run_id, execute=route)
        self.assertEqual(run.status, "done", run.reason)
        return run

    def test_the_run_merges_the_decisions_of_its_map_items(self):
        run = self.walk()
        body, code = flow_action(self.state, "decisions", {"run_id": run.run_id})
        self.assertEqual(code, 0)
        self.assertEqual([(item["scope"], item["item"], item["node"]) for item in body["items"]],
                         [("external", "beta", "build"), ("interface", "beta", "build"),
                          ("local", "alpha", "build")])
        self.assertEqual(body["items"][1]["unchanged_files"], ["units/alpha.py"])
        self.assertEqual(body["missing"], ["gamma/build"])
        self.assertEqual(body["by_scope"], {"external": 1, "interface": 1, "local": 1})

    def test_the_wake_summary_carries_the_compact_list(self):
        summary = flow.run_summary(self.walk())["decisions"]
        self.assertEqual((summary["total"], summary["missing"]), (3, ["gamma/build"]))
        self.assertEqual(summary["top"][0], {"scope": "external", "choice": "beta adds the requests package",
                                             "node": "build", "item": "beta", "files": ["units/beta.py"]})


class FakeStore:
    def __init__(self, tasks, artifacts):
        self.tasks, self.artifacts = tasks, artifacts

    def list_tasks(self, job_id):
        return self.tasks

    def list_artifacts(self, job_id):
        return self.artifacts


def worker_store(text, *, finding, files=("units/alpha.py",)):
    task = Task(job_id="job_1", role="build", instruction="Build.", status=TaskStatus.COMPLETE)
    receipt = {"adapter": "codex", "result": "passed"}
    artifacts = []
    if finding:
        artifacts.append(Artifact("job_1", task.id, ArtifactType.FINDING, "w", {"report": text}, 1.0, []))
    else:
        receipt["last_message"] = text
    artifacts.append(Artifact("job_1", task.id, ArtifactType.VERIFICATION, "w", receipt, 1.0, []))
    artifacts.append(Artifact("job_1", task.id, ArtifactType.PATCH, "w", {"files": list(files)}, 1.0, []))
    return FakeStore([task], artifacts)


class WorkerTests(Base):
    """The path from a worker's stored reply to the node result."""

    def run_for(self, node_decisions=None, defaults_decisions=None, role=None, kind="agent"):
        node = {"id": "build", "kind": kind, "task": "Build the unit.", "files": ["units/alpha.py"]}
        if role:
            node["role"] = role
        if node_decisions is not None:
            node["decisions"] = node_decisions
        defaults = {"adapter": "codex"}
        if defaults_decisions is not None:
            defaults["decisions"] = defaults_decisions
        graph = {"id": "one", "entry": "build", "defaults": defaults,
                 "nodes": [node, {"id": "done", "kind": "end", "status": "pass"}],
                 "edges": [{"from": "build", "to": "done", "when": "ok" if kind == "agent" else "PASS"}]}
        return flow.new_run(self.state, graph, "", cwd=str(self.work))

    def instruction(self, run):
        return JobNodeExecutor(self.state)._spec("build", run.graph["nodes"][0], run, "", 1).instruction

    def test_a_decision_that_still_stands_on_a_revision_is_not_a_decision_without_a_change(self):
        block = [entry(files=["units/alpha.py"]), entry("b", files=["units/beta.py"])]
        run = self.run_for(defaults_decisions=True)
        first = self.members(run, worker_store(reply(block), finding=True))
        self.assertEqual([item.get("unchanged_files") for item in first.decisions["items"]],
                         [None, ["units/beta.py"]])
        for turn in range(2):
            run.results["build"] = first.brief() if turn == 0 else again.brief()
            again = self.members(run, worker_store(reply(block), finding=True, files=()))
            self.assertEqual(again.files, [])
            self.assertEqual([item.get("unchanged_files") for item in again.decisions["items"]],
                             [None, ["units/beta.py"]], turn)

    def test_a_reply_longer_than_the_receipt_tail_is_read_from_its_capture(self):
        from puppetmaster.adapters._streaming import _STDOUT_TAIL_CHARS

        whole = reply([entry(files=["units/alpha.py"])], verdict="") + "\n" + "x" * (_STDOUT_TAIL_CHARS * 2)
        capture = self.state / "codex_last_message.log"
        capture.write_text(whole, encoding="utf-8")
        cases = {
            "capture file": {"stdout_truncated": True, "stdout_sidecar_path": str(capture)},
            "excerpt": {"stdout_truncated": False, "stdout_head_excerpt": whole},
        }
        for name, record in cases.items():
            store = worker_store(whole[-_STDOUT_TAIL_CHARS:], finding=False)
            receipt = next(a for a in store.list_artifacts("job_1") if "last_message" in a.payload)
            self.assertIsNone(flow.task_outcome(store, "job_1", "build").decision_report, name)
            receipt.payload["last_message_capture"] = record
            self.assertEqual(len(flow.task_outcome(store, "job_1", "build").decision_report.decisions), 1, name)
        store = worker_store(whole[-_STDOUT_TAIL_CHARS:], finding=False)
        receipt = next(a for a in store.list_artifacts("job_1") if "last_message" in a.payload)
        receipt.payload["last_message_capture"] = {"stdout_truncated": True,
                                                   "stdout_sidecar_path": str(self.state / "absent.log")}
        self.assertIsNone(flow.task_outcome(store, "job_1", "build").decision_report)

    def members(self, run, store):
        executor = JobNodeExecutor(self.state)
        executor._launch = lambda run, specs, launch_key, goal: ("job_1", None, store)
        run.current = "build"
        run.inflight = {"node": "build", "visit": 1, "attempt": 0, "job_ids": []}
        return executor(run.graph["nodes"][0], run, "")


if __name__ == "__main__":
    unittest.main()
