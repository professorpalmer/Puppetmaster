"""Completion gates run under a live lease, so a slow review cannot be reclaimed mid-verdict."""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic_env  # noqa: F401,E402

from puppetmaster.gates import GateEvaluation  # noqa: E402
from puppetmaster.models import Task, TaskStatus  # noqa: E402
from puppetmaster.sqlite_store import SQLiteSwarmStore  # noqa: E402
from puppetmaster.worker_runtime import WorkerRuntime  # noqa: E402


class GateLeaseHeartbeatTests(unittest.TestCase):

    def test_refused_gate_renewal_does_not_abandon_a_finished_task(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.ensure_schema()
            job = store.create_job("starved gate")
            store.save_task(Task(job_id=job.id, role="implement", instruction="noop",
                                 adapter="local", payload={"skip_preflight": True}))
            runtime = WorkerRuntime(store, job.id, "implement", "w-1",
                                    lease_seconds=30, heartbeat_seconds=0.05)
            in_gates = threading.Event()
            real_renew = runtime._heartbeat_run_and_lease

            def renew(run, task_id, lease_id, opportunistic=False):
                # On a starved host the lease lapses before gates run, so the
                # gate-window renewal is refused although nobody took the task.
                if in_gates.is_set():
                    return run, None
                return real_renew(run, task_id, lease_id, opportunistic)

            def gates(task, artifacts):
                in_gates.set()
                time.sleep(0.4)
                return GateEvaluation(passed=True, results=[], artifacts=[])

            with patch.object(runtime, "_heartbeat_run_and_lease", side_effect=renew), \
                    patch.object(runtime, "_evaluate_gates", side_effect=gates):
                runtime.run_once()

            self.assertEqual(store.list_tasks(job.id)[0].status, TaskStatus.COMPLETE)


if __name__ == "__main__":
    unittest.main()
