"""An on_fail edge works in a real job, and a killed worker leaves no command (issues 331 and 332)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster import flow, owned_command
from puppetmaster.adapters.local import ShellAdapter
from puppetmaster.models import Artifact, ArtifactType, JobStatus, Task, TaskStatus
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.proc_identity import own_identity, process_identity
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.workers import WorkerSpec


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _wait(condition, seconds=30.0):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("the condition did not come")
        time.sleep(0.02)


class _Job(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)

    def spec(self, role, code, **fields):
        payload = {"command": [sys.executable, "-c", code], "cwd": str(self.tmp), **fields.pop("payload", {})}
        return WorkerSpec(role=role, instruction=role, adapter="shell", payload=payload, **fields)

    def counted(self, role, good_from=1, **fields):
        """A command that counts its starts, and passes from start ``good_from`` on."""
        path = str(self.tmp / role)
        return self.spec(role, (
            f"import sys; open({path!r}, 'a').write('x\\n'); "
            f"sys.exit(0 if len(open({path!r}).readlines()) >= {good_from} else 1)"
        ), **fields)

    def starts(self, role) -> int:
        path = self.tmp / role
        return len(path.read_text().splitlines()) if path.exists() else 0

    def run_job(self, specs, mode="subprocess", store_type=SQLiteSwarmStore):
        """``(status of each role, status of the job, error)``"""
        store = store_type(self.tmp / "state")
        store.init()
        error = ""
        try:
            Orchestrator(store).run("goal", specs=specs, worker_mode=mode)
        except RuntimeError as exc:
            error = str(exc)
        job = store.latest_job()
        return {task.role: task.status for task in store.list_tasks(job.id)}, job.status, error


class OnFailTests(_Job):
    def chain(self, **first):
        return [self.counted("b", **first), self.counted("c", depends_on_roles=["b"]), self.counted("d", depends_on_roles=["c"])]

    def test_a_task_that_always_fails_starts_one_time_and_n_retries(self) -> None:
        tasks, job, error = self.run_job(self.chain(good_from=99, on_fail="retry(2)"))
        self.assertEqual((self.starts("b"), self.starts("c"), job), (3, 0, JobStatus.FAILED))
        self.assertEqual(set(tasks.values()), {TaskStatus.FAILED})
        self.assertIn("incomplete tasks", error)

    def test_the_tasks_behind_a_good_retry_run(self) -> None:
        for mode, store_type in (("subprocess", SQLiteSwarmStore), ("inline", SQLiteSwarmStore),
                                 ("inline", SwarmStore)):
            with self.subTest(mode=mode, store=store_type.__name__), TemporaryDirectory() as folder:
                self.tmp = Path(folder)
                tasks, job, error = self.run_job(self.chain(good_from=3, on_fail="retry(2)"), mode, store_type)
                self.assertEqual((self.starts("b"), self.starts("c"), self.starts("d")), (3, 1, 1), error)
                self.assertEqual((set(tasks.values()), job), ({TaskStatus.COMPLETE}, JobStatus.COMPLETE))

    def test_the_tasks_behind_a_continue_run(self) -> None:
        for mode in ("subprocess", "inline"):
            with self.subTest(mode=mode), TemporaryDirectory() as folder:
                self.tmp = Path(folder)
                tasks, job, error = self.run_job(self.chain(good_from=99, on_fail="continue"), mode)
                self.assertEqual((self.starts("b"), self.starts("c"), self.starts("d")), (1, 1, 1), error)
                self.assertEqual((tasks["b"], tasks["d"], job),
                                 (TaskStatus.SKIPPED, TaskStatus.COMPLETE, JobStatus.COMPLETE))

    def test_a_job_in_which_nothing_succeeds_is_failed(self) -> None:
        tasks, job, _error = self.run_job([self.counted("b", good_from=99, on_fail="continue")], "inline")
        self.assertEqual((tasks["b"], job), (TaskStatus.SKIPPED, JobStatus.FAILED))

    def test_the_last_failure_decides_and_a_risk_does_not(self) -> None:
        for name, kinds, expected in (
            ("a risk explains it", [("not_authenticated", ArtifactType.VERIFICATION), ("auth_failed:401", ArtifactType.RISK)], True),
            ("only a risk names it", [("billing_or_quota", ArtifactType.RISK)], True),
            ("a hard risk alone", [("auth_failed:401", ArtifactType.RISK)], False),
            ("a later hard failure", [("not_authenticated", ArtifactType.VERIFICATION), ("spawn_error", ArtifactType.VERIFICATION)], False),
            ("a later recoverable one", [("spawn_error", ArtifactType.VERIFICATION), ("not_authenticated", ArtifactType.VERIFICATION)], True),
        ):
            with self.subTest(name):
                artifacts = [Artifact(job_id="j", task_id="t", type=kind, created_by="w", confidence=1.0, evidence=[],
                                      payload={"failure": failure}, created_at="2026-12-24T00:00:00+00:00")
                             for failure, kind in kinds]
                store = SwarmStore(self.tmp / "state")
                with mock.patch.object(store, "list_tasks", return_value=[]):
                    found = store._recoverable_failed_task_ids("j", artifacts=artifacts)
                self.assertEqual(found, {"t"} if expected else set())

    def test_a_failure_before_the_fallback_does_not_count(self) -> None:
        """The store and the orchestrator read the same attempt of a task."""
        store = SwarmStore(self.tmp / "state")
        store.init()
        job = store.create_job("goal")
        task = Task(job_id=job.id, role="b", instruction="b", status=TaskStatus.FAILED, payload={"fallback_attempts": 1})
        store.save_task(task)
        for second, (who, kind, payload) in enumerate((
            ("w", ArtifactType.VERIFICATION, {"check": "run", "result": "failed", "failure": "auth"}),
            ("router-fallback", ArtifactType.ROUTING, {"model_id": "m", "adapter": "a", "policy": "p", "fallback_attempt": 1}),
            ("w", ArtifactType.VERIFICATION, {"check": "run", "result": "failed"}),
        )):
            store.save_artifact(Artifact(job_id=job.id, task_id=task.id, type=kind, created_by=who, confidence=1.0,
                                         evidence=["e"], payload=payload,
                                         created_at=f"2026-12-24T00:00:0{second}+00:00"))
        self.assertEqual(store._recoverable_failed_task_ids(job.id), set())
        self.assertEqual(Orchestrator(store)._recoverable_failure_by_task(job), {})

    def test_an_empty_command_is_refused(self) -> None:
        task = Task(job_id="j", role="b", instruction="b", payload={"command": []})
        with self.assertRaisesRegex(ValueError, "list of strings"):
            ShellAdapter().run(task, "goal", "w")

    def test_abort_and_no_policy_start_one_time(self) -> None:
        for policy in ("abort", None, "retry(0)"):
            with self.subTest(policy=policy), TemporaryDirectory() as folder:
                self.tmp = Path(folder)
                _tasks, job, error = self.run_job(self.chain(good_from=99, on_fail=policy), "inline")
                self.assertEqual((self.starts("b"), self.starts("c"), job), (1, 0, JobStatus.FAILED))
                self.assertIn("incomplete tasks", error)


@unittest.skipIf(os.name == "nt", "Windows ends the commands with the job object of the worker")
class OrphanTests(_Job):
    def code(self, name="command", child="pass"):
        path = str(self.tmp / name)
        return (f"import os, subprocess, sys, time; {child}; "
                f"open({path!r}, 'w').write(f'{{os.getpid()}} {{os.getppid()}}'); time.sleep(120)")

    def pids(self, name="command"):
        path = self.tmp / name
        _wait(lambda: path.exists() and len(path.read_text().split()) == 2)
        return [int(pid) for pid in path.read_text().split()]

    def kill_the_worker(self):
        command, worker = self.pids()
        # The command can run a moment before its worker stores the record.
        _wait(lambda: any(path.stat().st_size for path in self.tmp.glob("state/jobs/*/running_commands/*.json")))
        os.kill(worker, signal.SIGKILL)
        return command

    def test_a_killed_worker_leaves_no_command_and_no_running_task(self) -> None:
        grandchild = str(self.tmp / "grandchild")
        start = (f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
                 f"start_new_session=True); open({grandchild!r}, 'w').write(str(p.pid))")
        found = []
        thread = threading.Thread(target=lambda: found.append(self.kill_the_worker()))
        thread.start()
        tasks, job, error = self.run_job([self.spec("b", self.code(child=start))])
        thread.join()
        self.assertEqual((tasks["b"], job), (TaskStatus.FAILED, JobStatus.FAILED))
        self.assertIn("exit code -9", error)
        _wait(lambda: not _alive(found[0]) and not _alive(int(Path(grandchild).read_text())))

    def test_a_killed_worker_frees_the_workspace_for_the_one_that_waits(self) -> None:
        """The supervisor waits for "a", "a" waits for the workspace, and the worker of "b" dies."""
        real_spawn, ready = Orchestrator._spawn_worker, {}

        def spawn(orchestrator, job_id, role, **options):
            if role == "a":  # It starts first, and here only when "b" holds the workspace.
                ready["b"] = real_spawn(orchestrator, job_id, "b", **options)
                self.pids()
            return ready.pop(role, None) or real_spawn(orchestrator, job_id, role, **options)

        def kill_when_a_waits() -> None:
            store = SQLiteSwarmStore(self.tmp / "state")
            self.pids()
            _wait(lambda: any(event["event"] == "edit_admission.waiting"
                              for event in store.read_events(store.latest_job().id)))
            self.kill_the_worker()

        thread = threading.Thread(target=kill_when_a_waits)
        with mock.patch.object(Orchestrator, "_spawn_worker", spawn), \
                mock.patch.object(Orchestrator, "_worker_wait_timeout", return_value=40), \
                mock.patch.object(Orchestrator, "_worker_hard_cap", return_value=40):
            thread.start()
            tasks, job, error = self.run_job([self.counted("a"), self.spec("b", self.code())])
        thread.join()
        self.assertEqual((tasks, job), ({"a": TaskStatus.COMPLETE, "b": TaskStatus.FAILED}, JobStatus.FAILED))
        self.assertIn("worker 'b' failed with exit code -9", error)
        self.assertFalse(_alive(self.pids()[0]))

    def test_a_retry_covers_a_killed_worker(self) -> None:
        path = str(self.tmp / "command")
        code = (f"import os, time\nfirst = not os.path.exists({path!r})\n"
                f"open({path!r}, 'a').write(f'{{os.getpid()}} {{os.getppid()}}' if first else ' again')\n"
                "time.sleep(120 if first else 0)")
        thread = threading.Thread(target=self.kill_the_worker)
        thread.start()
        tasks, job, error = self.run_job([self.spec("b", code, on_fail="retry(1)")])
        thread.join()
        self.assertEqual((tasks["b"], job), (TaskStatus.COMPLETE, JobStatus.COMPLETE), error)

    def test_all_slow_work_of_a_record_is_done_before_the_start(self) -> None:
        with mock.patch.object(owned_command, "scoped_job_dir", return_value=self.tmp):
            record = owned_command.CommandRecord()
        with mock.patch.object(owned_command, "machine", side_effect=AssertionError), \
                mock.patch.object(owned_command, "own_identity", side_effect=AssertionError):
            record.write(mock.Mock(pid=os.getppid()))
        path = self.tmp / "running_commands" / f"{os.getppid()}.json"
        stored = json.loads(path.read_text())
        self.assertEqual((stored["pid"], stored["identity"], stored["worker_pid"], stored["worker_identity"]),
                         (os.getppid(), process_identity(os.getppid()), os.getpid(), own_identity()))
        record.remove()
        self.assertFalse(path.exists())

    def test_nothing_is_below_the_first_process(self) -> None:
        self.assertEqual((owned_command.descendants(0), owned_command.descendants(1)), ({}, {}))

    def test_no_kill_reaches_a_whole_machine_or_this_process(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        sent = []
        with mock.patch.object(owned_command.os, "kill", lambda *args: sent.append(args)), \
                mock.patch.object(owned_command.os, "killpg", lambda *args: sent.append(args)):
            for pid in (-5, -1, 0, 1, os.getpid()):
                self.assertFalse(owned_command.guarded_kill(owned_command.os.kill, pid))
                self.assertFalse(owned_command.guarded_kill(owned_command.os.killpg, pid))
                self.assertFalse(flow._kill_tree(pid))
            self.assertFalse(owned_command.guarded_kill(owned_command.os.killpg, os.getpgrp()))
            owned_command.kill_each({99999999: None})
            self.assertFalse(owned_command.stop_tree(os.getpid(), own_identity()))
            self.assertFalse(flow._kill_tree(os.getppid()))
            parent = os.getppid()  # This process is below it, so its tree stays.
            self.assertFalse(owned_command.stop_tree(parent, process_identity(parent)))
            with mock.patch.object(owned_command, "process_identity", return_value=None):
                self.assertIn(os.getpid(), owned_command.descendants(parent))
            for pid in (0, 1, parent, os.getpid()):  # Also when the process list cannot be read.
                self.assertTrue(owned_command.holds_this_process(pid, {}))
        self.assertEqual(sent, [])

    def test_a_command_in_its_own_tree_can_recover_the_job(self) -> None:
        """The command itself calls recover: it is not killed, and its record stays."""
        folder = self.tmp / "running_commands"
        folder.mkdir()
        code = (f"import sys; sys.path[:0] = {sys.path!r}\n"
                "import json, os, subprocess\nfrom pathlib import Path\n"
                "from puppetmaster import owned_command\nfrom puppetmaster.proc_identity import own_identity\n"
                f"folder = Path({str(folder)!r})\n"
                "record = {'pid': os.getpid(), 'identity': own_identity(), 'worker_pid': 99999999,\n"
                "          'worker_identity': 'old', 'machine': owned_command.machine()}\n"
                "(folder / 'own.json').write_text(json.dumps(record))\n"
                "print(owned_command.stop_orphans(folder.parent))")
        done = subprocess.run([sys.executable, "-c", code], start_new_session=True, capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "0"), done.stderr)
        self.assertTrue((folder / "own.json").exists())

    def test_a_worker_that_is_out_of_time_leaves_no_running_task(self) -> None:
        with mock.patch.object(Orchestrator, "_worker_wait_timeout", return_value=4), \
                mock.patch.object(Orchestrator, "_worker_hard_cap", return_value=4):
            tasks, job, error = self.run_job([self.spec("b", self.code())])
        self.assertEqual((tasks["b"], job, error), (TaskStatus.FAILED, JobStatus.FAILED, "worker process timed out"))
        _wait(lambda: not _alive(self.pids()[0]))

    def test_a_worker_that_dies_after_its_result_keeps_the_result(self) -> None:
        store = SQLiteSwarmStore(self.tmp / "state")
        with mock.patch.object(store, "reconcile_completions") as reconcile, \
                mock.patch.object(store, "list_tasks", side_effect=lambda _job: reconcile.assert_called_once() or []):
            process = mock.Mock(pid=99999999, returncode=-9)
            self.assertFalse(Orchestrator(store)._fail_tasks_of_dead_worker(mock.Mock(id="job_1"), "b", process))

    def test_the_timeout_ends_the_tree_and_leaves_no_record(self) -> None:
        self.run_job([self.spec("b", self.code(), payload={"timeout_seconds": 2})])
        _wait(lambda: not _alive(self.pids()[0]))
        self.assertEqual(list(self.tmp.glob("state/jobs/*/running_commands/*")), [])

    def record(self, **fields):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        folder = self.tmp / "running_commands"
        folder.mkdir(exist_ok=True)
        (folder / f"{process.pid}.json").write_text(json.dumps({
            "pid": process.pid, "identity": process_identity(process.pid), "worker_pid": gone.pid,
            "worker_identity": "old", "machine": owned_command.machine(), **fields,
        }))
        return process

    def test_recovery_stops_only_a_recorded_command_of_a_worker_that_is_gone(self) -> None:
        keep = [self.record(worker_pid=os.getpid(), worker_identity=own_identity()),
                self.record(identity="another start"), self.record(identity=None), self.record(machine="elsewhere"),
                self.record(worker_identity=None)]
        stop = self.record()
        (self.tmp / "running_commands" / "half.json").write_text("{")
        self.assertEqual(owned_command.stop_orphans(self.tmp), 1)
        self.assertEqual(stop.wait(timeout=10), -signal.SIGKILL)
        self.assertEqual([process.poll() for process in keep], [None] * 5)
        self.assertEqual(owned_command.stop_orphans(self.tmp), 0)


if __name__ == "__main__":
    unittest.main()
