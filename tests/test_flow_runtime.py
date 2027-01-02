"""Flow runtime: durability, sessions, executors on real jobs, map fan-out, CLI/MCP."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import contextlib
import io
import json
import shutil
import subprocess
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import flow
from puppetmaster.flow import FlowError, JobNodeExecutor, NodeOutcome
from puppetmaster.models import Artifact, ArtifactType, JobStatus, Task, TaskStatus
from puppetmaster.sqlite_store import SQLiteSwarmStore


def graph(nodes, edges=(), **extra):
    return {"id": "rt-flow", "entry": nodes[0]["id"], "defaults": {"adapter": "codex"},
            "nodes": list(nodes), "edges": list(edges), **extra}


def agent(nid, **extra):
    return {"id": nid, "kind": "agent", "task": f"do {nid}", **extra}


def judge(nid, **extra):
    return {"id": nid, "kind": "judge", "task": f"judge {nid}", **extra}


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


class Scripted:
    def __init__(self, script=None):
        self.script = {key: list(value) for key, value in (script or {}).items()}
        self.calls = []

    def __call__(self, node, run, prev):
        self.calls.append(node["id"])
        queue = self.script.get(node["id"])
        if not queue:
            return NodeOutcome(ok=True, output=f"{node['id']} done")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        return item


def _remove_when_free(tmp: TemporaryDirectory) -> None:
    """Delete a test root once detached walkers let go of it.

    A background walker releases the run lock before its process exits. On
    Windows its open walker.log blocks the delete until then (WinError 32).
    """
    try:
        tmp.cleanup()
        return
    except PermissionError:
        pass
    # Python 3.9 cleanup() is a no-op after its first call, so retry rmtree.
    deadline = time.monotonic() + 30
    while os.path.exists(tmp.name):
        try:
            shutil.rmtree(tmp.name)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(_remove_when_free, self._tmp)
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()

    def start(self, g, execute, input_text="goal", **kw):
        run = flow.new_run(self.state, g, input_text, cwd=str(self.work), **kw)
        return flow.walk(self.state, run.run_id, execute=execute)


class WalkerSemanticsTests(Base):

    def test_judge_without_verdict_is_stuck_even_with_an_ok_edge(self):
        g = graph([judge("review"), agent("next")], [{"from": "review", "to": "next", "when": "ok"}])
        run = self.start(g, Scripted({"review": [NodeOutcome(ok=True)]}))
        self.assertEqual(run.status, "stuck")
        self.assertIn("gave no verdict", run.reason)

    def test_gate_answer_must_be_an_option_and_persists_for_templates(self):
        seen = {}
        g = graph([{"id": "ask", "kind": "gate", "question": "go?", "options": ["yes", "no"]},
                   agent("act", task="answer was {{answer}}")],
                  [{"from": "ask", "to": "act", "when": "answer=yes"}])

        def execute(node, run, prev):
            seen["task"] = flow.render(node["task"], run, prev)
            return NodeOutcome(ok=True)

        run = self.start(g, execute)
        self.assertEqual(run.status, "waiting")
        typo = flow.walk(self.state, run.run_id, execute=execute, answer="yep")
        self.assertEqual(typo.status, "waiting")
        self.assertIn('"yep" is not one of', typo.reason)
        done = flow.walk(self.state, run.run_id, execute=execute, answer="YES")
        self.assertEqual(done.status, "done")
        self.assertEqual(seen["task"], "answer was YES")

    def test_stop_on_an_idle_run_is_immediate_and_restart_clears_it(self):
        g = graph([{"id": "ask", "kind": "gate", "question": "go?"}, agent("act")], [{"from": "ask", "to": "act"}])
        run = self.start(g, Scripted())
        self.assertEqual(flow.request_stop(self.state, run.run_id).status, "stopped")
        restarted = flow.walk(self.state, run.run_id, execute=Scripted(), restart=True)
        self.assertEqual(restarted.status, "waiting")

    def test_dead_walker_is_reported_as_interrupted_and_resumes(self):
        run = flow.new_run(self.state, graph([agent("a")]), cwd=str(self.work))
        path = flow.run_path(self.state, run.run_id)
        record = json.loads(path.read_text(encoding="utf-8"))
        record["pid"] = 2 ** 22 + 12345  # no such process
        record["updated_at"] = "2026-01-01T00:00:00+00:00"  # past the start-up grace window
        path.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(flow.wait_for_event(self.state, run.run_id, timeout_seconds=1).status, "interrupted")
        self.assertEqual(flow.walk(self.state, run.run_id, execute=Scripted()).status, "done")

    def test_crashed_node_visit_is_adopted_not_repeated(self):
        g = graph([agent("a"), agent("b")], [{"from": "a", "to": "b"}])
        run = flow.new_run(self.state, g, cwd=str(self.work))
        seen = []

        class Crash(BaseException):
            pass

        def crashing(node, current, prev):
            seen.append((node["id"], current.inflight["visit"], list(current.inflight["job_ids"])))
            if node["id"] == "a" and not current.inflight["job_ids"]:
                current.inflight["job_ids"].append("job_started_before_crash")
                flow.save_run(self.state, current)
                raise Crash()
            return NodeOutcome(ok=True, job_ids=list(current.inflight["job_ids"]))

        with self.assertRaises(Crash):
            flow.walk(self.state, run.run_id, execute=crashing)
        flow.walk(self.state, run.run_id, execute=crashing)
        self.assertEqual(seen[1], ("a", 1, ["job_started_before_crash"]))
        finished = flow.load_run(self.state, run.run_id)
        self.assertEqual(finished.visits, {"a": 1, "b": 1})
        self.assertEqual(finished.steps[0]["job_ids"], ["job_started_before_crash"])

    def test_summary_is_a_delta_with_the_last_problem(self):
        g = graph([agent("a"), judge("r")], [{"from": "a", "to": "r"}])
        run = self.start(g, Scripted({"r": [NodeOutcome(ok=True, verdict="FAIL", reason="x.py:3 broken")]}))
        summary = flow.run_summary(run, since=1)
        self.assertEqual([step["node"] for step in summary["steps"]], ["r"])
        self.assertEqual(summary["last_problem"]["reason"], "x.py:3 broken")
        self.assertEqual(summary["next_since"], 2)

    def test_a_cut_aimed_at_an_earlier_visit_is_ignored(self):
        run = flow.new_run(self.state, graph([agent("a"), agent("b")], [{"from": "a", "to": "b"}]),
                           cwd=str(self.work))
        path = flow.run_path(self.state, run.run_id).with_name("cut")
        path.write_text(json.dumps({"node": "a", "visit": 1, "reason": "late"}), encoding="utf-8")

        def execute(node, current, prev):
            return NodeOutcome(ok=True)

        finished = flow.walk(self.state, run.run_id, execute=execute)
        self.assertEqual(finished.steps[0]["error"], "cut off by the user: late")
        # a stale marker for a visit that is no longer in flight never fails "b"
        path.write_text(json.dumps({"node": "a", "visit": 1, "reason": "stale"}), encoding="utf-8")
        g = graph([agent("a"), agent("b")], [{"from": "a", "to": "b"}])
        second = flow.new_run(self.state, g, cwd=str(self.work))
        flow.run_path(self.state, second.run_id).with_name("cut").write_text(
            json.dumps({"node": "b", "visit": 7, "reason": "stale"}), encoding="utf-8")
        clean = flow.walk(self.state, second.run_id, execute=execute)
        self.assertEqual(clean.status, "done")
        self.assertTrue(all(step.get("error") is None for step in clean.steps))


class HonestEndTests(Base):
    def test_failed_node_carried_to_an_implicit_end_fails_the_run(self):
        g = graph([agent("build"), {"id": "done", "kind": "end"}], [{"from": "build", "to": "done"}])
        run = self.start(g, Scripted({"build": [NodeOutcome(ok=False, error="task failed")]}))
        self.assertEqual(run.status, "failed")
        self.assertIn("build: task failed", run.reason)


class TemplateAndSafetyTests(Base):
    def run_with(self, **state):
        return flow.FlowRun(run_id="flow_000000000000", graph={}, state=state, input="in")

    def test_render_value_keeps_structured_types(self):
        run = self.run_with(item={"files": ["a.py", "b.py"], "n": 3})
        self.assertEqual(flow.render_value("{{item.files}}", run), ["a.py", "b.py"])
        self.assertEqual(flow.render_value("{{item.n}}", run), 3)
        self.assertEqual(flow.render_value("n={{item.n}}", run), "n=3")
        self.assertEqual(flow.render("{{nope}} {{input}}", run), "{{nope}} in")

    def test_shell_rendering_refuses_unsafe_values(self):
        run = self.run_with(name="region_003", evil="x; rm -rf ~")
        self.assertEqual(flow.render("check {{state.name}}", run, shell=True), "check region_003")
        with self.assertRaises(FlowError):
            flow.render("check {{state.evil}}", run, shell=True)
        with self.assertRaises(FlowError):
            flow.render("echo {{prev}}", run, "$(whoami)", shell=True)

    def test_item_feedback_keeps_only_the_items_lines(self):
        feedback = "shapes/circle.py:1 - missing __all__\nshapes/square.py:4 - wrong message\nsquare: rounding"
        self.assertEqual(flow.item_feedback(feedback, "square", ["shapes/square.py"]),
                         "shapes/square.py:4 - wrong message\nsquare: rounding")
        self.assertEqual(flow.item_feedback("general note", "square", ["shapes/square.py"]), "general note")

    def test_unowned_paths_are_reported(self):
        feedback = ("shapes/circle.py:1 - missing __all__\nshapes/__init__.py:1 - defines nothing\n"
                    "see README.md and shapes/square.py:4")
        self.assertEqual(flow.unowned_paths(feedback, {"shapes/circle.py", "shapes/square.py"}),
                         ["shapes/__init__.py"])


class ValidationV2Tests(unittest.TestCase):
    def test_map_rules(self):
        base = {"id": "m-flow", "entry": "m", "defaults": {"adapter": "codex"}}
        ok = {**base, "nodes": [{"id": "m", "kind": "map", "items": "{{state.items}}", "concurrency": 4,
                                 "node": {"kind": "agent", "task": "build {{item}}", "files": "{{item.files}}"}}]}
        self.assertEqual(flow.validate_graph(ok), [])
        no_files = {**base, "nodes": [{"id": "m", "kind": "map", "items": [], "node": {"kind": "agent", "task": "t"}}]}
        self.assertIn("needs files", "\n".join(flow.validate_graph(no_files)))
        gate = {**base, "nodes": [{"id": "m", "kind": "map", "items": [],
                                   "graph": {"entry": "g", "nodes": [{"id": "g", "kind": "gate", "question": "?"}]}}]}
        self.assertIn("cannot run inside a map", "\n".join(flow.validate_graph(gate)))
        both = {**base, "nodes": [{"id": "m", "kind": "map", "items": [], "node": {}, "graph": {}}]}
        self.assertIn("exactly one of node or graph", "\n".join(flow.validate_graph(both)))
        bad_pass = {**base, "nodes": [{"id": "m", "kind": "map", "items": [], "pass": 2,
                                       "node": {"kind": "judge", "task": "t"}}]}
        self.assertIn("pass must be", "\n".join(flow.validate_graph(bad_pass)))

    def test_parallel_code_branches_need_disjoint_files(self):
        g = {"id": "p-flow", "entry": "p", "defaults": {"adapter": "codex"},
             "nodes": [{"id": "p", "kind": "parallel", "branches": ["a", "b", "c"]},
                       {"id": "a", "kind": "agent", "task": "t", "files": ["x.py"]},
                       {"id": "b", "kind": "agent", "task": "t", "files": ["x.py"]},
                       {"id": "c", "kind": "agent", "task": "t"}]}
        problems = "\n".join(flow.validate_graph(g))
        self.assertIn("both own 'x.py'", problems)
        self.assertIn("'c' needs files", problems)


class SpecTests(Base):
    def make_run(self, g, **kw):
        return flow.new_run(self.state, g, "the goal", cwd=str(self.work), **kw)

    def spec(self, run, key, visit=1, prev=""):
        node = next(item for item in run.graph["nodes"] if item["id"] == key)
        return JobNodeExecutor(self.state)._spec(key, node, run, prev, visit)

    def test_judge_is_read_only_with_a_verdict_contract(self):
        run = self.make_run(graph([judge("review", task="Review {{input}}")]))
        spec = self.spec(run, "review")
        self.assertTrue(spec.payload["read_only"])
        self.assertEqual(spec.payload["sandbox"], "read-only")
        self.assertEqual(spec.payload["permission_mode"], "plan")
        self.assertTrue(spec.payload["terminal_verdict"])
        self.assertIn("Review the goal", spec.instruction)
        self.assertIn("VERDICT: FAIL - <what is wrong, file:line>", spec.instruction)
        self.assertEqual(spec.role, "review")
        self.assertFalse(spec.payload["ephemeral"])

    def test_builder_gets_write_scope_from_templated_files(self):
        g = graph([agent("build", files="{{state.files}}", model="gpt-5.6-luna")], state={"files": ["src/a.py"]})
        spec = self.spec(self.make_run(g), "build")
        self.assertEqual(spec.payload["sandbox"], "workspace-write")
        self.assertEqual(spec.payload["write_scope"], ["src/a.py"])
        self.assertEqual(spec.payload["model"], "gpt-5.6-luna")
        self.assertEqual(spec.payload["cwd"], str(self.work.resolve()))
        self.assertIn("VERDICT: PASS - <what you built and checked>", spec.instruction)

    def test_revisit_resumes_the_session_with_only_the_feedback(self):
        run = self.make_run(graph([agent("build"), judge("review")], [{"from": "build", "to": "review"}]))
        run.sessions = {"build": {"job_id": "job_1", "task_id": "task_1"},
                        "review": {"job_id": "job_2", "task_id": "task_2"}}
        spec = self.spec(run, "build", visit=2, prev="x.py:3 off by one")
        self.assertEqual(spec.payload["resume_from"], {"job_id": "job_1", "task_id": "task_1"})
        delta = spec.payload["resume_prompt"]
        self.assertIn("Revision 2", delta)
        self.assertIn("x.py:3 off by one", delta)
        self.assertNotIn("do build", delta)
        review = self.spec(run, "review", visit=2)
        self.assertIn("confirm the problems you flagged are fixed", review.payload["resume_prompt"])
        self.assertIn("judge review", review.payload["resume_prompt"])

    def test_escalated_repair_starts_fresh_on_the_strong_model(self):
        g = graph([agent("build", model="gpt-6-luna", escalate_model="gpt-6.1-sol"), judge("review")],
                  [{"from": "build", "to": "review"}], defaults={"adapter": "codex", "model": "gpt-6.1-sol"})
        run = self.make_run(g)
        self.assertEqual(self.spec(run, "build").payload["model"], "gpt-6-luna")
        run.sessions = {"build": {"job_id": "j", "task_id": "t", "adapter": "codex", "model": "gpt-6-luna"},
                        "review": {"job_id": "j", "task_id": "u", "adapter": "codex", "model": "gpt-6.1-sol"}}
        repair = self.spec(run, "build", visit=2, prev="x.py:3 off by one")
        self.assertEqual(repair.payload["model"], "gpt-6.1-sol")
        self.assertNotIn("resume_from", repair.payload)
        self.assertIn("do build", repair.instruction)
        self.assertIn("x.py:3 off by one", repair.instruction)
        review = self.spec(run, "review", visit=2)
        self.assertEqual(review.payload["model"], "gpt-6.1-sol")
        self.assertEqual(review.payload["resume_from"]["task_id"], "u")


class TaskOutcomeTests(Base):
    def test_latest_attempt_verdict_report_files_and_usage(self):
        store = SQLiteSwarmStore(self.state)
        store.init()
        job = store.create_job("g")
        task = Task(job_id=job.id, role="build", instruction="i", status=TaskStatus.COMPLETE, adapter="codex")
        store.save_tasks([task])

        def art(kind, payload, at, evidence=("e",)):
            return Artifact(job_id=job.id, task_id=task.id, type=kind, created_by="w", confidence=0.9,
                            evidence=list(evidence), payload=payload, created_at=at)

        store.save_artifacts([
            art(ArtifactType.VERIFICATION, {"check": "c", "result": "failed", "adapter": "cursor",
                                            "tokens_in": 5, "tokens_out": 1}, "2026-10-05T10:00:00+00:00"),
            art(ArtifactType.FINDING, {"claim": "old attempt report"}, "2026-10-05T10:00:00+00:00"),
            art(ArtifactType.VERIFICATION, {"check": "c", "kind": "worker_verdict", "verdict": "FAIL",
                                            "reason": "old", "result": "failed"}, "2026-10-05T10:00:00+00:00"),
            art(ArtifactType.VERIFICATION, {"check": "c", "result": "passed", "adapter": "codex",
                                            "tokens_in": 900, "tokens_out": 40, "real_cost_usd": 0.01,
                                            "last_message": "built\nVERDICT: PASS - all checks pass"},
                "2026-10-05T10:05:00+00:00"),
            art(ArtifactType.FINDING, {"claim": "Built a.py", "report": "Built a.py; checks pass"},
                "2026-10-05T10:05:00+00:00"),
            art(ArtifactType.PATCH, {"change": "c", "files": ["a.py"]}, "2026-10-05T10:05:00+00:00"),
        ])
        outcome = flow.task_outcome(store, job.id, "build")
        self.assertTrue(outcome.ok)
        self.assertEqual((outcome.verdict, outcome.reason), ("PASS", "all checks pass"))
        self.assertEqual(outcome.output, "Built a.py; checks pass")
        self.assertEqual(outcome.files, ["a.py"])
        self.assertEqual(outcome.usage["tokens_in"], 900)
        self.assertEqual(outcome.usage["cost_usd"], 0.01)
        self.assertEqual(outcome.task_id, task.id)


class JobIntegrationTests(Base):
    """Real Orchestrator jobs with the shell adapter: no model spend."""

    def shell_node(self, nid, code, kind="agent", **extra):
        return {"id": nid, "kind": kind, "adapter": "shell", "task": f"{nid} task",
                "payload": {"command": py(code), "timeout_seconds": 30}, **extra}

    def executor(self):
        return JobNodeExecutor(self.state, worker_mode="inline", poll_seconds=0.05)

    def test_relaunching_a_visit_adopts_the_existing_job(self):
        from puppetmaster.orchestrator import Orchestrator

        real_run = Orchestrator.run

        def create_only(self_, goal, specs=None, on_job_created=None, launch_key=None, **kw):
            job, created = self_.store.create_or_get_job(goal, launch_key=launch_key,
                                                         launch_fingerprint="fp")
            if created:
                self_.store.save_tasks([Task(job_id=job.id, role=spec.role, instruction=spec.instruction,
                                             adapter=spec.adapter, payload=spec.payload) for spec in specs])
            on_job_created(job)

        g = graph([self.shell_node("build", "print('VERDICT: PASS - ok')")])
        with patch.object(Orchestrator, "run", create_only):
            run = self.start(g, self.executor())
        self.assertEqual(run.status, "done", run.reason)
        store = SQLiteSwarmStore(self.state)
        job = store.get_job(run.steps[0]["job_ids"][0])
        self.assertEqual(job.status, JobStatus.COMPLETE)
        events = [event["event"] for event in store.read_events(job.id)]
        self.assertIn("job.adopted", events)
        self.assertIsNotNone(real_run)

    def test_unsafe_shell_substitution_fails_the_node(self):
        g = graph([{"id": "a", "kind": "set", "values": {"x": "a; rm -rf /"}},
                   {"id": "check", "kind": "shell", "command": "echo {{state.x}}"}],
                  [{"from": "a", "to": "check"}])
        run = self.start(g, self.executor())
        self.assertEqual(run.status, "failed")
        self.assertIn("not safe in a shell command", run.steps[-1]["error"])

    def test_parallel_reruns_only_the_branch_the_feedback_names(self):
        # Outside the workspace: a counter in it is a write outside b's scope.
        flaky = self.root / "flaky"
        b_code = ("import pathlib;p=pathlib.Path(%r);n=int(p.read_text()) if p.exists() else 0;"
                  "p.write_text(str(n+1));print('VERDICT: PASS - b ok' if n else 'VERDICT: FAIL - b broken')"
                  % str(flaky))
        g = graph([{"id": "fan", "kind": "parallel", "branches": ["a", "b"]},
                   self.shell_node("a", "print('VERDICT: PASS - a ok')", files=["a.py"]),
                   self.shell_node("b", b_code, files=["b.py"]),
                   {"id": "done", "kind": "end"}],
                  [{"from": "fan", "to": "done", "when": "PASS"},
                   {"from": "fan", "to": "fan", "when": "FAIL"}])
        run = self.start(g, self.executor())
        self.assertEqual(run.status, "done", run.reason)
        first, second = run.steps[0], run.steps[1]
        self.assertEqual(first["verdict"], "FAIL")
        self.assertIn("b: b broken", first["reason"])
        self.assertEqual(second["verdict"], "PASS")
        store = SQLiteSwarmStore(self.state)
        rerun_roles = [task.role for job_id in second["job_ids"] for task in store.list_tasks(job_id)]
        self.assertEqual(rerun_roles, ["b"])

    def test_build_review_repair_loop_on_real_jobs(self):
        counter = self.work / "reviews"
        review = ("import pathlib;p=pathlib.Path(%r);n=int(p.read_text()) if p.exists() else 0;"
                  "p.write_text(str(n+1));print('VERDICT: FAIL - x.py:1 wrong' if n==0 else 'VERDICT: PASS - fixed')"
                  % str(counter))
        g = graph([self.shell_node("build", "print('built\\nVERDICT: PASS - ok')", files=["x.py"]),
                   self.shell_node("review", review, kind="judge"),
                   {"id": "done", "kind": "end"}],
                  [{"from": "build", "to": "review"},
                   {"from": "review", "to": "done", "when": "PASS"},
                   {"from": "review", "to": "build", "when": "FAIL"}])
        run = self.start(g, self.executor())
        self.assertEqual(run.status, "done", run.reason)
        self.assertEqual([step["node"] for step in run.steps], ["build", "review", "build", "review", "done"])
        self.assertEqual([step.get("verdict") for step in run.steps[:4]], ["PASS", "FAIL", "PASS", "PASS"])
        jobs = [step["job_ids"][0] for step in run.steps[:4]]
        self.assertEqual(len(set(jobs)), 4)  # one durable job per node visit
        store = SQLiteSwarmStore(self.state)
        keys = {store.get_job(job_id).launch_key for job_id in jobs}
        self.assertEqual(len(keys), 4)
        self.assertIn("build", run.sessions)
        # The second build visit asked to resume the first (shell has no sessions,
        # so the worker ran fresh and recorded why).
        second = [task for task in store.list_tasks(jobs[2])][0]
        self.assertEqual(second.payload["resume_from"]["task_id"], run.steps[0] and
                         store.list_tasks(jobs[0])[0].id)



class ProcessFactoryTests(Base):
    """A host-supplied popen binds every shell and walker process it creates."""

    def factory(self):
        launched = []

        def popen(args, **kwargs):
            process = subprocess.Popen(args, **kwargs)
            group = os.getpgid(process.pid) if os.name != "nt" else None
            launched.append({"args": args, "kwargs": kwargs, "pid": process.pid, "group": group})
            return process
        return launched, popen

    @unittest.skipIf(os.name == "nt", "process groups are POSIX here")
    def test_a_detached_child_stays_in_the_bound_group_and_dies_on_timeout(self):
        launched, popen = self.factory()
        marker = self.work / "child.pid"
        g = graph([{"id": "slow", "kind": "shell", "timeoutMs": 800,
                    "command": f"sleep 30 & echo $! > '{marker}'; sleep 30"}])
        run = self.start(g, JobNodeExecutor(self.state, worker_mode="inline", poll_seconds=0.05,
                                            popen=popen))
        self.assertEqual(run.status, "failed")
        self.assertIn("timed out", run.steps[0]["error"])
        child = int(marker.read_text().strip())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("the backgrounded child outlived its node")


class MapTests(Base):
    def setUp(self):
        super().setUp()
        self.live = 0
        self.peak = 0
        self.lock = threading.Lock()
        self.child_calls = []

    def item_executor(self, fail_once=()):
        failed = set()

        def execute(node, run, prev):
            key = run.state["key"]
            with self.lock:
                self.live += 1
                self.peak = max(self.peak, self.live)
                self.child_calls.append((key, run.input, run.continued_from))
            time.sleep(0.05)
            with self.lock:
                self.live -= 1
            if key in fail_once and key not in failed:
                failed.add(key)
                return NodeOutcome(ok=True, verdict="FAIL", reason=f"{key} broken",
                                   files=[f"regions/{key}.py"])
            return NodeOutcome(ok=True, verdict="PASS", output=f"{key} built", files=[f"regions/{key}.py"])

        return execute

    def map_executor(self, item_execute):
        def spawn(state_dir, run_id):
            thread = threading.Thread(target=flow.walk, args=(state_dir, run_id), kwargs={"execute": item_execute})
            thread.start()
            self.addCleanup(thread.join, 10)

        return JobNodeExecutor(self.state, spawn=spawn, poll_seconds=0.02)

    def map_graph(self, **map_extra):
        return graph([{"id": "regions", "kind": "map", "items": "{{state.regions}}", "concurrency": 2,
                       "node": {"kind": "judge", "task": "check {{item.id}}"}, **map_extra},
                      {"id": "done", "kind": "end"}],
                     [{"from": "regions", "to": "done", "when": "PASS"},
                      {"from": "regions", "to": "regions", "when": "FAIL"}],
                     state={"regions": [{"id": "r1"}, {"id": "r2"}, {"id": "r3"}, {"id": "r4"}]})

    def test_map_fans_out_bounded_and_repairs_only_failing_items(self):
        run = self.start(self.map_graph(), self.map_executor(self.item_executor(fail_once={"r3"})))
        self.assertEqual(run.status, "done", run.reason)
        self.assertLessEqual(self.peak, 2)
        first, second = run.steps[0], run.steps[1]
        self.assertEqual(first["verdict"], "FAIL")
        self.assertEqual(first["items"], {"done": 4})
        self.assertIn("r3", run.results["regions"]["items"])
        reruns = [call for call in self.child_calls[4:]]
        self.assertEqual([call[0] for call in reruns], ["r3"])
        first_r3 = flow.load_run(self.state, flow.load_run(self.state, run.run_id).results["regions"]["items"]["r3"]["run_id"])
        self.assertIsNotNone(first_r3.continued_from)  # the repair continued r3's own child flow
        self.assertEqual(second["verdict"], "PASS")
        self.assertEqual(run.outputs["regions"].splitlines()[0], "map regions: 4/4 items passed")

    def test_an_item_whose_node_failed_does_not_pass_even_if_its_flow_ended(self):
        g = graph([{"id": "m", "kind": "map", "items": ["a1", "b2"],
                    "graph": {"entry": "build",
                              "nodes": [{"id": "build", "kind": "agent", "task": "t", "files": ["src/{{item}}.py"]},
                                        {"id": "ok", "kind": "end"}],
                              "edges": [{"from": "build", "to": "ok"}]}}])

        def item_execute(node, run, prev):
            if run.state["key"] == "b2":
                return NodeOutcome(ok=False, error="task failed: gate write_scope")
            return NodeOutcome(ok=True, verdict="PASS")

        run = self.start(g, self.map_executor(item_execute))
        self.assertEqual(run.status, "failed")
        items = run.results["m"]["items"]
        self.assertTrue(items["a1"]["ok"])
        self.assertFalse(items["b2"]["ok"])
        self.assertEqual(items["b2"]["status"], "failed")
        self.assertIn("build: task failed: gate write_scope", run.reason)

    def test_follow_up_run_continues_only_named_items(self):
        first = self.start(self.map_graph(), self.map_executor(self.item_executor()))
        self.child_calls.clear()
        follow = flow.new_run(self.state, self.map_graph(), "make r2 taller", continue_from=first.run_id)
        finished = flow.walk(self.state, follow.run_id, execute=self.map_executor(self.item_executor()))
        self.assertEqual(finished.status, "done", finished.reason)
        self.assertEqual([call[0] for call in self.child_calls], ["r2"])
        self.assertEqual(self.child_calls[0][1], "make r2 taller")
        self.assertIsNotNone(self.child_calls[0][2])



    def test_a_cut_stops_running_items_and_starts_no_more(self):
        release, started = threading.Event(), []

        def execute(node, run, prev):
            with self.lock:
                started.append(run.state["key"])
            release.wait(5)
            return NodeOutcome(ok=True, verdict="PASS")

        run = flow.new_run(self.state, self.map_graph(), cwd=str(self.work))
        run.inflight = {"node": "regions", "visit": 1, "attempt": 0, "job_ids": []}
        flow.save_run(self.state, run)

        def cut_once_two_run():
            deadline = time.monotonic() + 5
            while len(started) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            flow.cut_node(self.state, run.run_id, "enough")
            release.set()

        cutter = threading.Thread(target=cut_once_two_run)
        cutter.start()
        self.addCleanup(cutter.join, 10)
        outcome = self.map_executor(execute)._run_map(run.graph["nodes"][0], run, "")
        self.assertFalse(outcome.ok)
        self.assertEqual(sorted(started), ["r1", "r2"])
        statuses = {flow.load_run(self.state, child).status for child in run.inflight["children"].values()}
        self.assertEqual(statuses, {"stopped"})

    def test_a_cut_before_items_start_creates_none(self):
        run = flow.new_run(self.state, self.map_graph(), cwd=str(self.work))
        run.inflight = {"node": "regions", "visit": 1, "attempt": 0, "job_ids": []}
        flow.save_run(self.state, run)
        flow.cut_node(self.state, run.run_id, "enough")
        outcome = self.map_executor(self.item_executor())._run_map(run.graph["nodes"][0], run, "")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error, "cut off by the user: enough")
        self.assertEqual(run.inflight.get("children") or {}, {})
        self.assertEqual(self.child_calls, [])


class ReviewFixTests(Base):
    """Regressions for the pre-release adversarial review."""

    def item_map(self, items, files_template, **extra):
        return graph([{"id": "m", "kind": "map", "items": items,
                       "node": {"kind": "agent", "task": "t", "files": [files_template]}, **extra}])

    def test_a_typo_in_map_items_fails_instead_of_passing_empty(self):
        run = self.start(self.item_map("{{state.regionz}}", "src/{{item}}.py"),
                         JobNodeExecutor(self.state, spawn=lambda *a: None, poll_seconds=0.01))
        self.assertEqual(run.status, "failed")
        self.assertIn("resolved to nothing", run.steps[0]["error"])
        empty = self.start(self.item_map([], "src/{{item}}.py"),
                           JobNodeExecutor(self.state, spawn=lambda *a: None, poll_seconds=0.01))
        self.assertEqual(empty.status, "done")

    def test_list_files_in_a_list_template_keep_disjoint_items_apart(self):
        # A real pilot graph: "files": ["{{item.files}}"] with list items. The
        # inner list became the string "['regions/...', ...]", whose glob
        # prefix is empty, so every pair of items "overlapped".
        items = [
            {"id": "group_00", "files": ["regions/region_000.py", "renders/region_000/*", "reports/group_00/*"]},
            {"id": "group_01", "files": ["regions/region_001.py", "renders/region_001/*", "reports/group_01/*"]},
        ]
        child = self.item_map(items, "{{item.files}}")["nodes"][0]
        shape = flow._child_graph_shape(child)
        scopes = flow._item_scopes(shape, ["group_00", "group_01"], items)
        self.assertEqual(scopes["group_00"], items[0]["files"])
        flow._check_disjoint("m", scopes)

        items[1]["files"].append("renders/*")
        with self.assertRaisesRegex(flow.FlowError, "overlapping files: 'renders/region_000/\\*' and 'renders/\\*'"):
            flow._check_disjoint("m", flow._item_scopes(shape, ["group_00", "group_01"], items))

    def test_an_unsafe_item_value_in_a_map_shell_fails_before_any_worker(self):
        # R55: the check used {{item.regions}} (a list). Each refusal took the
        # fail edge back to build, so correct code was rebuilt twice.
        spawned = []
        g = graph([{"id": "m", "kind": "map",
                    "items": [{"id": "g0", "regions": ["region_000", "region_004"]}],
                    "graph": {"entry": "build",
                              "nodes": [{"id": "build", "kind": "agent", "task": "t", "files": ["src/{{item.id}}.py"]},
                                        {"id": "check", "kind": "shell",
                                         "command": "python3 judge.py {{item.regions}}"}],
                              "edges": [{"from": "build", "to": "check"},
                                        {"from": "check", "to": "build", "when": "fail", "max": 2}]}}])
        run = self.start(g, JobNodeExecutor(self.state, spawn=lambda *a: spawned.append(a), poll_seconds=0.01))
        self.assertEqual(run.status, "failed")
        self.assertIn("graph-error", run.reason)
        self.assertIn('["state"]["item"]["regions"]', run.reason)
        self.assertEqual(spawned, [])

    def test_a_host_program_runs_the_shell_commands(self):
        command = 'echo "a  b" && exit 3'
        code = "import os, sys; print('host', os.getcwd() == sys.argv[1], sys.argv[-1]); sys.exit(4)"
        host = json.dumps([sys.executable, "-c", code, os.path.realpath(self.work)])

        def walked(program):
            run = flow.new_run(self.state, graph([{"id": "step", "kind": "shell", "command": command}]), cwd=str(self.work))
            with patch.dict(os.environ, {"PUPPETMASTER_FLOW_SHELL": program}):
                return flow.walk(self.state, run.run_id, execute=JobNodeExecutor(self.state))

        run = walked(host)
        self.assertEqual((run.steps[0]["error"], run.outputs["step"].strip()), ("exit 4", f"host True {command}"))
        self.assertIn("JSON list", walked("sh -c").reason)

    def test_a_short_time_limit_is_named_exactly(self):
        command = f'"{sys.executable}" -c "import time;time.sleep(60)"'
        g = graph([{"id": "slow", "kind": "shell", "command": command, "timeoutMs": 300}])
        run = flow.new_run(self.state, g, cwd=str(self.work))
        finished = flow.walk(self.state, run.run_id, execute=JobNodeExecutor(self.state))
        self.assertEqual(finished.steps[0]["error"], "timed out after 0.3s")

    def test_cut_kills_a_shell_command_and_takes_the_fail_edge(self):
        g = graph([{"id": "slow", "kind": "shell", "command": f'"{sys.executable}" -c "import time;time.sleep(60)"'},
                   {"id": "after", "kind": "set", "values": {"routed": "yes"}}],
                  [{"from": "slow", "to": "after", "when": "fail"}])
        run = flow.new_run(self.state, g, cwd=str(self.work))

        def cut_when_running():
            for _ in range(100):
                if (flow.load_run(self.state, run.run_id).inflight or {}).get("shell"):
                    flow.cut_node(self.state, run.run_id, "too slow")
                    return
                time.sleep(0.05)

        thread = threading.Thread(target=cut_when_running)
        thread.start()
        finished = flow.walk(self.state, run.run_id, execute=JobNodeExecutor(self.state))
        thread.join()
        self.assertEqual(finished.status, "done")
        self.assertIn("cut off by the user: too slow", finished.steps[0]["error"])
        self.assertEqual(finished.state["routed"], "yes")

    def test_feedback_reaches_a_fresh_start_and_retries_get_a_continue_prompt(self):
        run = flow.new_run(self.state, graph([agent("build", resume=False)]), "goal", cwd=str(self.work))
        executor = JobNodeExecutor(self.state)
        node = run.graph["nodes"][0]
        fresh = executor._spec("build", node, run, "x.py:3 off by one", 2)
        self.assertNotIn("resume_from", fresh.payload)
        self.assertIn("This is revision 2", fresh.instruction)
        self.assertIn("x.py:3 off by one", fresh.instruction)
        run.graph["nodes"][0].pop("resume")
        run.sessions["build"] = {"job_id": "j", "task_id": "t", "run_id": run.run_id, "visit": 2, "attempt": 0}
        retry = executor._spec("build", run.graph["nodes"][0], run, "x.py:3 off by one", 2)
        self.assertIn("previous attempt at this task stopped", retry.payload["resume_prompt"])

    def test_a_continued_run_with_a_changed_task_and_no_input_sends_the_task(self):
        """Codex 1.35.0 report: the updated node task reached the job goal, but
        the resumed worker got an empty "Follow-up request:" on stdin."""
        first = flow.new_run(self.state, graph([agent("build", task="add the login page")]), "",
                             cwd=str(self.work))
        executor = JobNodeExecutor(self.state)
        first.inflight = {"node": "build", "visit": 1, "attempt": 0, "job_ids": []}
        with patch.object(JobNodeExecutor, "_launch", return_value=("j_build", None, None)), \
                patch.object(flow, "task_outcome",
                             return_value=flow.NodeOutcome(ok=True, task_id="t_build")):
            executor(first.graph["nodes"][0], first, "")
        self.assertIn("task_sha", first.sessions["build"])
        flow._finish(self.state, first, "done", "ok")

        def follow_prompt(task, text=""):
            g = graph([agent("build", task=task)])
            follow = flow.new_run(self.state, g, text, continue_from=first.run_id, cwd=str(self.work))
            return executor._spec("build", follow.graph["nodes"][0], follow, "", 1).payload["resume_prompt"]

        changed = follow_prompt("add the account-notification settings page")
        self.assertIn("Your task changed. The updated task:\nadd the account-notification settings page", changed)
        self.assertNotIn("Follow-up request:", changed)

        same = follow_prompt("add the login page")
        self.assertIn("Do the same task again", same)
        self.assertIn("add the login page", same)

        request_only = follow_prompt("add the login page", "also handle empty input")
        self.assertIn("Follow-up request:\nalso handle empty input", request_only)
        self.assertNotIn("Your task changed", request_only)
        self.assertNotIn("Do the same task again", request_only)

        both = follow_prompt("add the signup page", "reuse the form helper")
        self.assertIn("Follow-up request:\nreuse the form helper", both)
        self.assertIn("The updated task:\nadd the signup page", both)

    def test_nested_flow_start_is_refused_inside_a_worker(self):
        from puppetmaster.cli.commands_flow import flow_action

        with patch.dict(os.environ, {"PUPPETMASTER_WORKER": "1"}), self.assertRaises(ValueError):
            flow_action(self.state, "run", {"graph": graph([agent("a")])})
        with patch.dict(os.environ, {"PUPPETMASTER_WORKER": "1"}):
            body, _ = flow_action(self.state, "list", {})
        self.assertIn("runs", body)


class CliAndMcpTests(Base):
    def cli(self, *argv):
        from puppetmaster.cli import main

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--state-dir", str(self.state), *argv])
        return code, out.getvalue()

    def write_graph(self, g):
        path = self.root / "graph.json"
        path.write_text(json.dumps(g), encoding="utf-8")
        return str(path)

    def shell_graph(self, verdict="PASS"):
        return {"id": "cli-flow", "entry": "check", "cwd": str(self.work),
                "nodes": [{"id": "check", "kind": "shell",
                           "command": f'"{sys.executable}" -c "print(\'VERDICT: {verdict} - cli\')"'},
                          {"id": "ask", "kind": "gate", "question": "ship?", "options": ["yes"]},
                          {"id": "done", "kind": "end"}],
                "edges": [{"from": "check", "to": "ask", "when": "PASS"},
                          {"from": "ask", "to": "done", "when": "answer=yes"}]}

    def test_cli_validate_run_answer_status_list(self):
        path = self.write_graph(self.shell_graph())
        self.assertEqual(self.cli("flow", "validate", path)[0], 0)
        code, text = self.cli("flow", "run", path, "--foreground", "--input", "x")
        body = json.loads(text)
        self.assertEqual((code, body["status"]), (4, "waiting"))
        self.assertEqual(body["gate"]["question"], "ship?")
        code, text = self.cli("flow", "resume", body["run_id"], "--answer=yes")
        self.assertEqual((code, json.loads(text)["status"]), (0, "done"))
        code, text = self.cli("flow", "status", body["run_id"], "--since", "1")
        self.assertEqual([step["node"] for step in json.loads(text)["steps"]], ["ask", "done"])
        self.assertEqual(json.loads(self.cli("flow", "list")[1])["runs"][0]["run_id"], body["run_id"])

    def test_mcp_flow_tool(self):
        from puppetmaster.mcp_server import call_tool

        base = {"state_dir": str(self.state), "cwd": str(self.work)}
        result = call_tool("puppetmaster_flow", {**base, "action": "validate", "graph": self.shell_graph()})
        self.assertTrue(json.loads(result["content"][0]["text"])["valid"])
        started = json.loads(call_tool("puppetmaster_flow", {**base, "action": "run", "graph": self.shell_graph(),
                                                             "wait": True, "timeout_seconds": 60})["content"][0]["text"])
        self.assertEqual(started["status"], "waiting", started)
        call_tool("puppetmaster_flow", {**base, "action": "resume", "run_id": started["run_id"], "answer": "yes"})
        final = json.loads(call_tool("puppetmaster_flow", {**base, "action": "wait", "run_id": started["run_id"],
                                                           "timeout_seconds": 60})["content"][0]["text"])
        self.assertEqual(final["status"], "done", final)
        bad = call_tool("puppetmaster_flow", {**base, "action": "status", "run_id": "../x"})
        self.assertTrue(bad.get("isError"))



class SecondPassTests(Base):
    """Process identity for walkers and shell orphans; launches, adopt and validation."""

    def sleeper(self) -> subprocess.Popen:
        kwargs = {"creationflags": 0x00000200} if os.name == "nt" else {"start_new_session": True}
        process = subprocess.Popen(py("import time; time.sleep(60)"), **kwargs)
        reaper = threading.Thread(target=process.wait, daemon=True)
        reaper.start()

        def cleanup():
            if process.returncode is None:
                try:
                    process.kill()
                except OSError:
                    pass
            reaper.join(5)

        self.addCleanup(cleanup)
        return process

    def shell_run(self, command, **extra):
        node = {"id": "sh", "kind": "shell", "command": command, **extra}
        run = flow.new_run(self.state, graph([node]), cwd=str(self.work))
        run.inflight = {"node": "sh", "visit": 1, "attempt": 0, "job_ids": []}
        flow.save_run(self.state, run)
        return run, run.graph["nodes"][0]

    def test_the_spawn_marker_counts_only_for_the_process_it_names(self):
        from puppetmaster.proc_identity import process_identity

        child = self.sleeper()
        identity = process_identity(child.pid)
        if identity is None:
            self.skipTest("no process identity on this platform")
        run = flow.new_run(self.state, graph([agent("a")]), cwd=str(self.work))
        marker = flow._marker(self.state, run.run_id, "walker.pid")
        for at, proc, alive in ((time.time(), identity, True), (time.time(), "a-later-process", False),
                                (time.time() - 3600, identity, False)):
            marker.write_text(json.dumps({"pid": child.pid, "at": at, "proc": proc}), encoding="utf-8")
            self.assertEqual(flow.walker_alive(self.state, run.run_id), alive, proc)

    def test_a_resumed_shell_node_kills_its_own_orphan_and_runs_again(self):
        from puppetmaster.proc_identity import process_identity

        orphan = self.sleeper()
        identity = process_identity(orphan.pid)
        if identity is None:
            self.skipTest("no process identity on this platform")
        run, node = self.shell_run("echo again")
        run.inflight["shell"] = {"pid": orphan.pid, "proc": identity}
        outcome = JobNodeExecutor(self.state)._run_shell(node, run, "")
        self.assertTrue(outcome.ok, outcome.error)
        self.assertIn("again", outcome.output)
        orphan.wait(5)
        self.assertIsNotNone(orphan.returncode)

    def test_a_pid_that_now_names_another_process_is_left_alone(self):
        from puppetmaster.liveness import _pid_alive

        other = self.sleeper()
        run, node = self.shell_run("echo fine")
        run.inflight["shell"] = {"pid": other.pid, "proc": "a-command-that-died"}
        started = time.monotonic()
        outcome = JobNodeExecutor(self.state)._run_shell(node, run, "")
        self.assertTrue(outcome.ok, outcome.error)
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(_pid_alive(other.pid))

    def test_waiting_out_an_unidentified_orphan_still_honours_a_stop(self):
        from puppetmaster.liveness import _pid_alive

        orphan = self.sleeper()
        run, node = self.shell_run("echo never", timeoutMs=60_000)
        run.inflight["shell"] = {"pid": orphan.pid}  # recorded before identities existed
        flow._marker(self.state, run.run_id, "stop").write_text("now", encoding="utf-8")
        started = time.monotonic()
        outcome = JobNodeExecutor(self.state)._run_shell(node, run, "")
        self.assertEqual(outcome.error, "stopped by request")
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(_pid_alive(orphan.pid))

    def test_a_launch_that_creates_no_job_reports_its_own_error(self):
        from puppetmaster.orchestrator import Orchestrator

        store = SQLiteSwarmStore(self.state)
        store.init()
        earlier = store.create_job("attempt 0", launch_key="flow:x:a:1:0")
        run = flow.new_run(self.state, graph([agent("a")]), cwd=str(self.work))
        run.inflight = {"node": "a", "visit": 1, "attempt": 1, "job_ids": [earlier.id]}
        with patch.object(Orchestrator, "run", side_effect=RuntimeError("boom")):
            job_id, error, _ = JobNodeExecutor(self.state)._launch(run, [], "flow:x:a:1:1", "goal")
        self.assertIsNone(job_id)
        self.assertEqual(error, "RuntimeError: boom")


class AdoptTests(Base):
    def test_adopt_drives_a_dead_coordinators_queued_tasks(self):
        from puppetmaster.orchestrator import Orchestrator

        store = SQLiteSwarmStore(self.state)
        store.init()
        job = store.create_job("orphaned job")
        store.save_tasks([Task(job_id=job.id, role="check", instruction="i", adapter="shell",
                               payload={"command": py("print('ok')"), "cwd": str(self.work)})])
        result = Orchestrator(store).adopt(job.id, worker_mode="inline")
        self.assertEqual(result.job.status, JobStatus.COMPLETE)
        self.assertEqual(store.list_tasks(job.id)[0].status, TaskStatus.COMPLETE)
        again = Orchestrator(store).adopt(job.id, worker_mode="inline")
        self.assertEqual(again.job.status, JobStatus.COMPLETE)




if __name__ == "__main__":
    unittest.main()



# The 1.43.1 build contract, frozen: ``finish`` off must send exactly this.
_BUILD_CONTRACT_1_43_1 = (
    "Build mode: you are a full-edit worker in this repository. Deliver working "
    "files, not a description of them: create and edit the files the task "
    "assigns you, and leave every other file alone; other workers own them.",
    "Work in a build-check loop: make the change, run the checks the task names "
    "(or the most relevant tests), read the results and fix what fails. Passing "
    "checks are the floor, not the finish: when the task asks for quality the "
    "checks do not measure and time remains, improve it and run the checks again.",
)



class SupervisorTimeoutTests(Base):
    """A flow build node with no ``timeout_seconds`` must outlive its adapter.

    R68 (1.43.2): the supervisor guessed 30 s for an omitted timeout, so the
    base was 90 s and the hard cap 270 s, while Codex applies 600 s. Four real
    build workers were killed at 270 s before their adapter could time out.
    """

    def _bounds(self, node):
        from puppetmaster.orchestrator import Orchestrator

        g = graph([node], defaults={"adapter": "codex"})
        run = flow.new_run(self.state, g, "goal", cwd=str(self.work))
        spec = JobNodeExecutor(self.state)._spec(node["id"], run.graph["nodes"][0], run, "", 1)
        task = Task(job_id="j", role=spec.role, instruction=spec.instruction,
                    adapter=spec.adapter, payload=dict(spec.payload))
        base = Orchestrator._worker_wait_timeout([task])
        return task, base, Orchestrator._worker_hard_cap([task], base)

    def test_omitted_timeout_waits_for_the_codex_adapter(self):
        from puppetmaster.adapters.codex import CodexAdapter

        task, base, cap = self._bounds(agent("build", files=["a.py"]))
        self.assertNotIn("timeout_seconds", task.payload)
        self.assertEqual((base, cap), (630, 1890))
        self.assertGreater(base, CodexAdapter().timeout_for(task))
