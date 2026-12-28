"""A paused worker keeps its task, and a dead worker loses it at once (issue 338)."""
from __future__ import annotations

import functools
import os
import signal
import subprocess
import sys
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster import orchestrator as orchestrator_module
from puppetmaster import worker_runtime
from puppetmaster.liveness import reap_stalled_jobs
from puppetmaster.models import JobStatus, Task, TaskStatus, seconds_from_now
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.worker_runtime import WorkerRuntime

_HAS_PAUSE = hasattr(signal, "SIGSTOP")
_ROOT = str(Path(__file__).resolve().parents[1])

# Holds the claim that is named on the command line, and never renews a lease.
_HOLDER = """
import sys, time
from pathlib import Path
from puppetmaster.session_lease import hold_claim
claim = hold_claim(Path(sys.argv[1]), sys.argv[2])
print("held" if claim else "refused", flush=True)
time.sleep(120)
"""



def _on_each_store(test):
    @functools.wraps(test)
    def run(self):
        for kind in (SwarmStore, SQLiteSwarmStore):
            with self.subTest(store=kind.__name__):
                store = kind(self.tmp / kind.__name__)
                store.init()
                test(self, store)
    return run


class _Stores(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)

    def shell_task(self, store, seconds=1.0):
        """A queued task whose command counts its starts."""
        self.steps = self.tmp / f"steps-{store.backend_name}"
        code = (f"import time; f = open({str(self.steps)!r}, 'a'); f.write('start\\n'); f.flush();"
                f"time.sleep({seconds})")
        job = store.create_job("pause")
        store.update_job_status(job.id, JobStatus.RUNNING)
        task = Task(
            job_id=job.id, role="step", instruction="run", adapter="shell",
            payload={"command": [sys.executable, "-c", code], "cwd": str(store.root)},
        )
        store.save_task(task)
        return task

    def starts(self) -> int:
        return self.steps.read_text().count("start") if self.steps.exists() else 0

    def lapse(self, store, task):
        """The task as a silent worker leaves it: running, with a lease that ended."""
        silent = replace(store.get_task_by_id(task.id), lease_expires_at=seconds_from_now(-1))
        store.save_task(silent)
        return silent


class HeldClaimTests(_Stores):
    def holder(self, store, task) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(store.job_dir(task.job_id)), task.lease_id],
            stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": _ROOT},
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.assertEqual(process.stdout.readline().strip(), "held")
        return process

    @_on_each_store
    def test_a_lapsed_lease_is_recovered_only_when_its_worker_is_dead(self, store) -> None:
        task = self.shell_task(store)
        claimed = store.claim_task(task.id, "worker-step-1", lease_seconds=60)
        holder = self.holder(store, claimed)
        self.lapse(store, claimed)

        self.assertEqual(store.recover_stale_tasks(task.job_id), [])
        self.assertIsNone(store.claim_task(task.id, "worker-step-2"))
        self.assertTrue(store.has_active_lease(store.get_task_by_id(task.id)))
        self.assertEqual(store.status_snapshot(task.job_id)["stale_task_ids"], [])
        # A command that only looks at the jobs does not end this one.
        self.assertEqual(reap_stalled_jobs(store, stall_after_seconds=-1), [])

        holder.kill()
        holder.wait()
        self.assertEqual([t.id for t in store.recover_stale_tasks(task.job_id)], [task.id])
        self.assertEqual(store.get_task_by_id(task.id).status, TaskStatus.QUEUED)
        self.assertEqual(list((store.job_dir(task.job_id) / "held_claims").iterdir()), [])

    @_on_each_store
    def test_a_claim_lost_before_the_worker_holds_it_runs_nothing(self, store) -> None:
        real = worker_runtime.hold_claim
        task = self.shell_task(store, seconds=0)

        def paused_first(job_dir, lease_id):
            self.lapse(store, task)
            self.assertEqual(len(store.recover_stale_tasks(task.job_id)), 1)
            return real(job_dir, lease_id)

        runtime = WorkerRuntime(store, task.job_id, "step", "worker-step-1")
        with mock.patch.object(worker_runtime, "hold_claim", paused_first), \
                mock.patch.object(store, "is_task_stale", return_value=True):
            self.assertTrue(runtime.run_once())
        self.assertEqual(self.starts(), 0)
        self.assertTrue(runtime.run_once())
        self.assertEqual(self.starts(), 1)


# A real job with a check for lapsed leases each 5 s in place of 22 s.
_DRIVER = """
import json, sys
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.workers import WorkerSpec
root, kind, command = sys.argv[1:]
Orchestrator._worker_wait_timeout = staticmethod(lambda tasks: 20)
store = {"file": SwarmStore, "sqlite": SQLiteSwarmStore}[kind](root)
store.init()
result = Orchestrator(store).run("pause", specs=[WorkerSpec(
    role="step", instruction="run", adapter="shell", payload={"command": json.loads(command)})], lease_seconds=1)
print(result.job.status)
"""



class PausedSupervisorLimitTests(unittest.TestCase):
    """The time limit of a worker counts the time that the supervisor ran."""

    def wait_with(self, waits):
        """Wait for a worker; each entry of ``waits`` is a pause, or None for its end."""
        clock = [1000.0]
        process = mock.Mock(pid=4321, returncode=0)
        waits = iter(waits)

        def wait(timeout=None):
            pause = next(waits, 0.0)
            if pause is None:
                return 0
            clock[0] += (timeout or 0) + pause
            raise subprocess.TimeoutExpired("worker", timeout)

        process.wait.side_effect = wait
        with TemporaryDirectory() as folder:
            store = SwarmStore(folder)
            store.init()
            job = store.create_job("limit")
            task = Task(job_id=job.id, role="step", instruction="run", adapter="shell")
            orch = Orchestrator(store)
            fake = mock.Mock(wraps=time, monotonic=lambda: clock[0])
            with mock.patch.object(orchestrator_module, "time", fake), \
                    mock.patch.object(orch, "_kill_and_report_timeout", return_value=RuntimeError("killed")):
                orch._wait_for_worker(process, job, [task], lambda: None)
        return clock[0] - 1000.0

    def test_a_pause_longer_than_the_limit_does_not_kill_the_worker(self) -> None:
        self.assertGreater(self.wait_with([0.0, 3600.0, 0.0, None]), 3600)


if __name__ == "__main__":
    unittest.main()
