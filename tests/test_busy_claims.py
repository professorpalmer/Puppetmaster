"""A claims database that is busy for a while does not cost a worker its work."""
from __future__ import annotations

import os
import sqlite3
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

from puppetmaster import edit_admission as admission_module
from puppetmaster import file_claims, flow
from puppetmaster.edit_admission import EditAdmissionTimeout, edit_admission
from puppetmaster.file_claims import FileClaimConflict, FileClaimRegistry
from puppetmaster.models import JobStatus, Task, TaskStatus
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.worker_runtime import WorkerRuntime


def _wait(condition, seconds=30.0):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("the condition did not come")
        time.sleep(0.02)


class _Claims(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.db = self.tmp / "claims.sqlite3"
        self.registry = FileClaimRegistry(self.db)
        for target, name, value in (
            (admission_module, "default_file_claim_db_path", lambda *_: self.db),
            # A short lock wait keeps the tests short. The lock is held for longer.
            (file_claims, "_BUSY_TIMEOUT_MS", 100),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def lock(self, kind="IMMEDIATE"):
        """Hold the claims database. ``EXCLUSIVE`` stops a read too, as a commit does."""
        connection = sqlite3.connect(str(self.db), isolation_level=None, check_same_thread=False)
        connection.execute("BEGIN " + kind)
        done = []

        def free():
            if not done:
                done.append(True)
                connection.rollback()
                connection.close()

        self.addCleanup(free)
        return free

    def rows(self) -> int:
        connection = sqlite3.connect(str(self.db))
        try:
            return connection.execute("SELECT count(*) FROM file_claims").fetchone()[0]
        finally:
            connection.close()


class BusyAdmissionTests(_Claims):
    def task(self, wait=30.0):
        return Task(job_id="job", role="step", instruction="run", adapter="shell",
                    payload={"cwd": str(self.tmp), "write_scope": ["src"], "edit_claim_ttl_seconds": 0.2,
                             "edit_admission_wait_seconds": wait})

    def test_no_answer_is_not_a_lost_claim_and_a_taken_claim_is(self) -> None:
        with edit_admission(None, self.task(), "worker") as owner:
            free = self.lock("EXCLUSIVE")
            self.assertTrue(owner.check())
            time.sleep(0.5)
            self.assertTrue(owner._heartbeat.is_alive())
            free()
            connection = sqlite3.connect(str(self.db))
            connection.execute("UPDATE file_claims SET claim_id='another'")
            connection.commit()
            connection.close()
            _wait(lambda: owner.lost)
            self.assertFalse(owner.check())

    def test_a_check_and_a_waiter_do_not_need_the_write_lock(self) -> None:
        with edit_admission(None, self.task(), "worker") as owner:
            free = self.lock()
            self.assertTrue(self.registry.holds(owner.claims))
            self.assertEqual([path for path, _ in self.registry.live_writers(self.tmp, ["src/a"])], ["src"])
            with self.assertRaises(FileClaimConflict):
                self.registry.acquire(self.tmp, "src/a", "other", 60)
            free()

    def test_a_claims_database_that_stays_busy_ends_the_wait_with_its_reason(self) -> None:
        self.lock()
        with self.assertRaisesRegex(EditAdmissionTimeout, "claims database"):
            edit_admission(None, self.task(wait=0.3), "worker")

    def test_a_late_release_goes_on_after_the_worker_ended(self) -> None:
        owner = edit_admission(None, self.task(), "worker")
        free = self.lock()
        with mock.patch.object(admission_module, "_RELEASE_WAIT_SECONDS", 0.2):
            owner.close()
        self.assertEqual(self.rows(), 1)
        free()
        _wait(lambda: self.rows() == 0)

    def test_a_judge_waits_when_the_claims_database_gives_no_answer(self) -> None:
        with mock.patch.object(file_claims, "default_file_claim_db_path", lambda *_: self.db):
            self.assertEqual(flow._live_writers(str(self.tmp), ["src"]), [])
            free = self.lock("EXCLUSIVE")
            self.assertTrue(flow._live_writers(str(self.tmp), ["src"]))
            free()

    def test_a_judge_waits_for_a_writer_also_when_one_file_cannot_be_claimed(self) -> None:
        with mock.patch.object(file_claims, "default_file_claim_db_path", lambda *_: self.db):
            with edit_admission(None, self.task(), "worker"):
                for scope in (["src/a"], ["../outside", "src/a", "src/b"], [".git/config", "src/a"]):
                    self.assertEqual([path for path, _ in flow._live_writers(str(self.tmp), scope)], ["src"])


class BusyWorkerTests(_Claims):
    def run_workers(self, code: str, during):
        """Three workers of one job, each in its own folder. Returns their final tasks."""
        store = SQLiteSwarmStore(self.tmp / "store")
        store.init()
        job = store.create_job("busy")
        store.update_job_status(job.id, JobStatus.RUNNING)
        folders = []
        for index in range(3):
            folder = self.tmp / f"w{index}"
            folder.mkdir()
            folders.append(folder)
            store.save_task(Task(
                job_id=job.id, role=f"step{index}", instruction="run", adapter="shell",
                payload={"command": [sys.executable, "-c", code], "cwd": str(folder),
                         "edit_claim_ttl_seconds": 0.2},
            ))
        errors = []
        workers = [threading.Thread(target=WorkerRuntime(store, job.id, f"step{i}", f"worker{i}").run_once)
                   for i in range(3)]
        with mock.patch.object(threading, "excepthook", errors.append):
            for worker in workers:
                worker.start()
            during(folders)
            for worker in workers:
                worker.join(60)
            self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual([task.status for task in store.list_tasks(job.id)], [TaskStatus.COMPLETE] * 3)
        self.assertEqual([str(error.exc_value) for error in errors], [])
        _wait(lambda: self.rows() == 0)

    def test_the_lock_is_held_while_the_workers_end(self) -> None:
        def during(folders):
            _wait(lambda: all((folder / "out").exists() for folder in folders))
            free = self.lock()
            for folder in folders:
                (folder / "go").touch()
            time.sleep(1.5)
            free()

        self.run_workers("import os, time\nopen('out', 'w').close()\n"
                         "while not os.path.exists('go'): time.sleep(0.02)", during)

    def test_the_lock_is_held_while_the_workers_start(self) -> None:
        free = self.lock()

        def during(folders):
            time.sleep(1.0)
            free()

        self.run_workers("open('out', 'w').close()", during)


if __name__ == "__main__":
    unittest.main()
