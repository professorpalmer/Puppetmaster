"""The status of a job after one worker failed, and after the user stopped it."""
from __future__ import annotations

import contextlib
import io
import sys
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from puppetmaster.cli.helpers import finalize_cli_run
from puppetmaster.delivery import delivery_verdict, unfinished_work
from puppetmaster.models import Artifact, ArtifactType, JobStatus, Task, TaskStatus
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.quality import assess_run_quality
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.store_contracts import task_binding
from puppetmaster.worker_runtime import WorkerRuntime
from puppetmaster.workers import WorkerSpec

GOOD, BAD, SLOW = "print('ok')", "import sys; sys.exit(3)", "import time; time.sleep(60)"


class _Job(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory(ignore_cleanup_errors=True) if sys.version_info >= (3, 10) else TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def spec(self, role, code, **fields):
        cwd = self.root / role  # Workers in one folder run one after the other.
        cwd.mkdir(exist_ok=True)
        return WorkerSpec(role, role, adapter="shell", payload={
            "command": [sys.executable, "-c", code], "cwd": str(cwd), "timeout_seconds": 60}, **fields)

    def run_job(self, specs, mode="inline", store_type=SQLiteSwarmStore, stop=None, running=None):
        """``(status of each role, job, result, error)``.

        ``stop(store, job)`` runs once ``running`` (default: all) slow workers run and the good ones are done.
        """
        store = store_type(self.root / f"state-{mode}-{store_type.__name__}")
        store.init()
        done = {}

        def run() -> None:
            try:
                done["result"] = Orchestrator(store).run("goal", specs=specs, worker_mode=mode)
            except RuntimeError as exc:
                done["error"] = str(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        if stop:
            slow = {spec.role for spec in specs if spec.payload["command"][2] == SLOW}
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                time.sleep(0.05)
                with contextlib.suppress(Exception):
                    job = store.latest_job()
                    tasks = store.list_tasks(job.id)
                    active = sum(task.status == TaskStatus.RUNNING for task in tasks if task.role in slow)
                    if len(tasks) == len(specs) and active == (running or len(slow)) and all(
                            task.status == TaskStatus.COMPLETE or task.role in slow or task.depends_on for task in tasks):
                        break
            stop(store, job)
        thread.join(60)
        self.assertFalse(thread.is_alive())
        job = store.latest_job()
        return {t.role: t.status for t in store.list_tasks(job.id)}, job, done.get("result"), done.get("error", "")


def stop_all(store, job):
    bindings = [task_binding(task) for task in store.list_tasks(job.id)]
    store.request_cancellation(store.session_job_ref(job.id), "stop", bindings, follow=True)


def cut_all(store, job):
    for task in store.list_tasks(job.id):
        store.cut_task(job.id, task.id)


class PartialFailureTests(_Job):
    def test_one_failed_worker_does_not_fail_the_swarm(self) -> None:
        for mode, store_type in (("inline", SQLiteSwarmStore), ("inline", SwarmStore), ("subprocess", SQLiteSwarmStore)):
            with self.subTest(mode=mode, store=store_type.__name__):
                specs = [self.spec(f"g{n}", GOOD) for n in range(3)] + [self.spec("bad", BAD)]
                tasks, job, result, error = self.run_job(specs, mode, store_type)
                self.assertEqual((job.status, tasks["bad"], error), (JobStatus.COMPLETE, TaskStatus.FAILED, ""))
                self.assertEqual(len(result.unfinished_tasks), 1)
                self.assertIn("bad ", result.unfinished_tasks[0])
                self.assertTrue(result.summary_path.is_file())

    def test_a_failure_that_other_tasks_wait_for_or_an_abort_fails_the_job(self) -> None:
        for name, fields, behind in (("a task waits", {}, True), ("abort", {"on_fail": "abort"}, False)):
            with self.subTest(name), TemporaryDirectory() as folder:
                self.root = Path(folder)
                specs = [self.spec("good", GOOD), self.spec("bad", BAD, **fields)]
                if behind:
                    specs.append(self.spec("next", GOOD, depends_on_roles=["bad"]))
                _tasks, job, _result, error = self.run_job(specs)
                self.assertEqual(job.status, JobStatus.FAILED)
                self.assertIn("incomplete tasks", error)

    def test_a_refused_review_fails_the_job(self) -> None:
        store = SwarmStore(self.root / "state")
        job = store.create_job("goal")
        good = Task(job.id, "good", "x", status=TaskStatus.COMPLETE)
        bad = Task(job.id, "bad", "x", status=TaskStatus.FAILED)
        store.save_tasks([good, bad])
        orchestrator = Orchestrator(store)
        self.assertFalse(orchestrator._should_fail_closed(job, {good.id, bad.id}))
        with mock.patch.object(orchestrator, "_failed_review_task_ids", return_value={bad.id}):
            self.assertTrue(orchestrator._should_fail_closed(job, {good.id, bad.id}))

    def test_a_daemon_job_waits_for_the_others(self) -> None:
        store = SQLiteSwarmStore(self.root / "state")
        job = store.create_job("goal")
        bad = Task(job.id, "bad", "x", status=TaskStatus.FAILED)
        good = Task(job.id, "good", "x")
        store.save_tasks([bad, good])

        def finish(_seconds) -> None:
            store.update_task_status(store.claim_task(good.id, "w", 60), TaskStatus.COMPLETE, worker_id="w")

        with mock.patch("puppetmaster.orchestrator.time.sleep", side_effect=finish) as slept:
            Orchestrator(store)._wait_for_daemon_workers(job, [bad, good])
        self.assertEqual(slept.call_count, 1)

    def test_the_partial_result_is_degraded_and_the_command_names_it(self) -> None:
        def verdict(*statuses):
            tasks = [Task("j", "r", "x", status=status) for status in statuses]
            return delivery_verdict("complete", quality="ok", **unfinished_work(tasks))["verdict"]

        self.assertEqual(verdict(TaskStatus.COMPLETE, TaskStatus.FAILED), "degraded")
        self.assertEqual(verdict(TaskStatus.COMPLETE, TaskStatus.BLOCKED), "blocked")
        self.assertEqual(verdict(TaskStatus.FAILED), "blocked")
        self.assertEqual(delivery_verdict("unheard-of", quality="ok")["verdict"], "blocked")
        self.assertEqual(verdict(TaskStatus.COMPLETE, TaskStatus.SKIPPED), "delivered")
        result = SimpleNamespace(
            job=SimpleNamespace(id="j", status=JobStatus.COMPLETE), artifacts=[], summary_path=self.root,
            mode="analysis", unfinished_tasks=["bad task_1 failed (HTTP 400)"])
        with contextlib.redirect_stderr(io.StringIO()) as printed, contextlib.redirect_stdout(io.StringIO()):
            finalize_cli_run(result)
        self.assertIn("1 worker(s) failed, the others completed: bad task_1 failed (HTTP 400)", printed.getvalue())


    def test_a_flow_branch_keeps_the_reason_of_its_failure(self) -> None:
        from puppetmaster import flow

        state = self.root / "state"
        run = flow.new_run(state, {
            "id": "f", "entry": "n", "cwd": str(self.root),
            "nodes": [{"id": "n", "kind": "shell", "command": "true"}], "edges": []}, "goal")
        run.current, run.inflight = "n", {"job_ids": []}
        flow.save_run(state, run)
        job_id, error, store = flow.JobNodeExecutor(state, worker_mode="inline")._launch(
            run, [self.spec("good", GOOD), self.spec("bad", BAD)], "key", "goal")
        self.assertEqual(store.get_job(job_id).status, JobStatus.COMPLETE)
        self.assertRegex(error, r"^bad task_\w+ failed \(.+\)$")


    def test_a_follow_up_waits_for_its_parent_and_does_not_hold_the_job(self) -> None:
        for backend in (SQLiteSwarmStore, SwarmStore):
            with self.subTest(backend.__name__):
                store = backend(self.root / backend.__name__)
                job = store.create_job("goal")
                parent, child, last = (Task(job.id, role, "x") for role in "pcl")
                child.depends_on.append(parent.id)
                last.depends_on.append(child.id)
                store.save_tasks([parent, child, last])
                orchestrator, both = Orchestrator(store), {parent.id, child.id}
                running = store.claim_task(parent.id, "w", 60)
                self.assertEqual([t.id for t in orchestrator._ready_tasks(job, both)], [parent.id])
                store.update_task_status(running, TaskStatus.FAILED, worker_id="w")
                self.assertEqual(orchestrator._ready_tasks(job, both), [])
                for role in "cl":
                    self.assertFalse(WorkerRuntime(store, job.id, role, "w2")._has_role_work())
                self.assertTrue(orchestrator._should_fail_closed(job, both))

    def test_an_abort_with_a_quota_failure_is_final(self) -> None:
        store = SwarmStore(self.root / "state")
        job = store.create_job("goal")
        good = Task(job.id, "good", "x", status=TaskStatus.COMPLETE)
        bad = Task(job.id, "bad", "x", status=TaskStatus.FAILED, payload={"failure_policy": "abort"})
        store.save_tasks([good, bad])
        store.save_artifact(Artifact(
            job_id=job.id, task_id=bad.id, type=ArtifactType.VERIFICATION, created_by="w", confidence=1.0,
            evidence=["e"], payload={"check": "run", "result": "blocked", "failure": "billing_or_quota"}))
        orchestrator = Orchestrator(store)
        self.assertFalse(orchestrator._should_fail_closed(job, {good.id, bad.id}), "the edge is not applied yet")
        store.save_task(replace(bad, payload={**bad.payload, "failure_policy_handled_generation": bad.generation}))
        self.assertEqual(orchestrator._recoverable_failure_by_task(job), {})
        self.assertTrue(orchestrator._should_fail_closed(job, {good.id, bad.id}))
        store.save_task(replace(bad, status=TaskStatus.QUEUED, payload={}))
        self.assertTrue(orchestrator._should_fail_closed(job, {good.id, bad.id}), "an old failure of a task that is stuck")

    def test_a_good_verdict_does_not_hide_a_bad_one(self) -> None:
        def artifact(task, **payload):
            return Artifact(job_id="j", task_id=task, type=ArtifactType.VERIFICATION, created_by="w",
                            confidence=1.0, evidence=[], payload=payload)

        def quality(*verdicts):
            finding = Artifact(job_id="j", task_id="a", type=ArtifactType.FINDING, created_by="w",
                               confidence=1.0, evidence=[], payload={"claim": "c"})
            edit = artifact("a", write_capable=True, worker_diff_present=True)
            return assess_run_quality([finding, edit] + [
                artifact(task, kind="worker_verdict", verdict=verdict) for task, verdict in verdicts])["quality"]

        self.assertEqual(quality(("a", "FAIL"), ("b", "PASS")), "degraded")
        self.assertEqual(quality(("a", "FAIL"), ("a", "PASS")), "ok", "a repair that passed")
        self.assertEqual(quality(("b", "PASS")), "degraded", "the editor itself gave none")


class StoppedJobTests(_Job):
    def test_a_stopped_job_reads_cancelled(self) -> None:
        for mode, store_type in (("inline", SQLiteSwarmStore), ("inline", SwarmStore), ("subprocess", SQLiteSwarmStore)):
            with self.subTest(mode=mode, store=store_type.__name__):
                specs = [self.spec("good", GOOD), self.spec("slow", SLOW),
                         self.spec("next", GOOD, depends_on_roles=["slow"])]
                tasks, job, result, error = self.run_job(specs, mode, store_type, stop_all)
                self.assertEqual((job.status, error), (JobStatus.CANCELLED, ""))
                self.assertEqual(tasks["good"], TaskStatus.COMPLETE)
                self.assertTrue(result.summary_path.is_file())
                self.assertIn("cancelled", " ".join(result.unfinished_tasks))

    def test_a_worker_that_waits_for_a_place_is_stopped_too(self) -> None:
        with mock.patch.dict("os.environ", {"PUPPETMASTER_INLINE_WORKERS": "1"}):
            tasks, job, _result, error = self.run_job(
                [self.spec(role, SLOW) for role in "abc"], stop=stop_all, running=1)
        self.assertEqual((job.status, error), (JobStatus.CANCELLED, ""))
        self.assertEqual(sorted(map(str, tasks.values())), ["failed", "queued", "queued"])

    def test_a_failure_with_nothing_done_stays_failed(self) -> None:
        store = SQLiteSwarmStore(self.root / "state")
        job = store.create_job("goal")
        bad, slow = Task(job.id, "bad", "x"), Task(job.id, "slow", "x")
        store.save_tasks([bad, slow])
        store.update_task_status(store.claim_task(bad.id, "w", 60), TaskStatus.FAILED, worker_id="w")
        running = store.claim_task(slow.id, "w2", 60)
        stop_all(store, job)
        self.assertEqual(store.stopped_tasks(job.id, store.list_tasks(job.id)), {slow.id})
        store.update_task_status(running, TaskStatus.FAILED, worker_id="w2")
        orchestrator = Orchestrator(store)
        self.assertEqual(store.stopped_tasks(job.id, store.list_tasks(job.id)), {slow.id})
        self.assertTrue(orchestrator._should_fail_closed(job, {bad.id, slow.id}))

    def test_a_stopped_job_starts_no_fallback(self) -> None:
        with mock.patch.object(Orchestrator, "_auto_fallback") as fallback:
            _tasks, job, _result, _error = self.run_job([self.spec("slow", SLOW)], stop=stop_all)
        self.assertEqual(job.status, JobStatus.CANCELLED)
        fallback.assert_not_called()

    def test_a_cut_of_each_task_is_cancelled_and_a_cut_of_one_is_not(self) -> None:
        _tasks, job, _result, _error = self.run_job([self.spec("slow", SLOW)], stop=cut_all)
        self.assertEqual(job.status, JobStatus.CANCELLED)
        tasks, job, _result, _error = self.run_job([self.spec("good", GOOD), self.spec("slow", SLOW)], stop=cut_all,
                                                   store_type=SwarmStore)
        self.assertEqual((job.status, tasks["slow"]), (JobStatus.COMPLETE, TaskStatus.SKIPPED))


if __name__ == "__main__":
    unittest.main()
