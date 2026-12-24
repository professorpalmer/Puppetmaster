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

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster import owned_command
from puppetmaster.models import JobStatus, TaskStatus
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
        payload = {"command": [sys.executable, "-c", code], **fields.pop("payload", {})}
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

    def test_nothing_is_below_the_first_process(self) -> None:
        self.assertEqual((owned_command.descendants(0), owned_command.descendants(1)), ([], []))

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
            "pid": process.pid, "identity": process_identity(process.pid), "leads_group": True,
            "worker_pid": gone.pid, "worker_identity": "old", "host": owned_command.socket.gethostname(), **fields,
        }))
        return process

    def test_recovery_stops_only_a_recorded_command_of_a_worker_that_is_gone(self) -> None:
        keep = [self.record(worker_pid=os.getpid(), worker_identity=own_identity()),
                self.record(identity="another start"), self.record(identity=None), self.record(host="elsewhere")]
        stop = self.record()
        (self.tmp / "running_commands" / "half.json").write_text("{")
        self.assertEqual(owned_command.stop_orphans(self.tmp), 1)
        self.assertEqual(stop.wait(timeout=10), -signal.SIGKILL)
        self.assertEqual([process.poll() for process in keep], [None] * 4)
        self.assertEqual(owned_command.stop_orphans(self.tmp), 0)


if __name__ == "__main__":
    unittest.main()
