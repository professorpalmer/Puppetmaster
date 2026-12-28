"""Slice A+B: supervisor-only SQLite schema and worker attach (no init herd)."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from puppetmaster.models import AgentRun, Task, TaskStatus
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.worker_runtime import WorkerRuntime
from puppetmaster.workers import LocalWorker



class SqliteAttachEnsureTests(unittest.TestCase):

    def test_attach_retries_proven_windows_source_open_contention(self) -> None:
        from puppetmaster.readonly import ReadUnavailable

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / ".puppetmaster"
            SQLiteSwarmStore(root).ensure_schema()
            store = SQLiteSwarmStore(root)
            original_connect = store._connect_readonly
            denied = ReadUnavailable(
                "unable to open database: source changed or unavailable: "
                "[WinError 5] Access is denied."
            )
            denied.source_open_contention = True
            calls = 0

            def connect(*args: object, **kwargs: object):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise denied
                return original_connect(*args, **kwargs)

            with mock.patch.object(store, "_connect_readonly", side_effect=connect), \
                    mock.patch.object(store, "_sleep_lock_backoff"):
                store.attach()
            self.assertEqual(calls, 2)


class SqliteSessionRetryTests(unittest.TestCase):
    def test_artifact_write_contention_does_not_fail_task_and_exit_cleanly(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.ensure_schema()
            job = store.create_job("contended publication")
            task = Task(job_id=job.id, role="implement", instruction="noop",
                        adapter="local", payload={"skip_preflight": True})
            store.save_task(task)
            store.busy_timeout_ms = 0
            blocker = store.connect()
            execute = LocalWorker.run
            save_artifact = store.save_artifact
            executions = []

            def execute_then_contend(worker, *args):
                result = execute(worker, *args)
                executions.append(task.id)
                blocker.execute("BEGIN IMMEDIATE")
                return result

            def publish(artifact):
                try:
                    return save_artifact(artifact)
                finally:
                    # Let the runtime persist FAILED on the broken path so
                    # the regression observes its otherwise clean idle exit.
                    blocker.rollback()

            runtime = WorkerRuntime(store, job.id, "implement", "w-1",
                                    lease_seconds=30, heartbeat_seconds=10)
            try:
                with mock.patch.object(LocalWorker, "run", execute_then_contend), \
                     mock.patch.object(store, "save_artifact", publish), \
                     mock.patch.object(store, "_sleep_lock_backoff",
                                       side_effect=lambda attempt: blocker.rollback()) as retry:
                    self.assertEqual(runtime.run_until_idle(), 1)
                self.assertEqual(store.get_task_by_id(task.id).status, TaskStatus.COMPLETE)
                retry.assert_called_once_with(0)
                self.assertEqual(executions, [task.id])
                events = store.read_events(job.id)
                self.assertEqual(sum(e["event"] == "worker.completed_task" for e in events), 1)
                self.assertFalse(any(e["event"] == "worker.failed_task" for e in events))
                self.assertEqual(len(store.list_artifacts(job.id)), 1)
                with store._session() as connection:
                    rows = connection.execute("SELECT status, data FROM tasks").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], TaskStatus.COMPLETE.value)
                self.assertEqual(json.loads(rows[0]["data"])["status"], rows[0]["status"])
            finally:
                blocker.close()

    def test_coalesced_heartbeat_retries_real_writer_contention(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.ensure_schema()
            job = store.create_job("contended heartbeat")
            task = Task(job_id=job.id, role="implement", instruction="noop")
            store.save_task(task)
            claimed = store.claim_task(task.id, "w-1")
            run = AgentRun(job_id=job.id, task_id=task.id, role=task.role, worker_id="w-1")
            store.save_run(run)
            store.busy_timeout_ms = 0
            blocker = store.connect()
            try:
                blocker.execute("BEGIN IMMEDIATE")
                with mock.patch.object(store, "_sleep_lock_backoff",
                                       side_effect=lambda attempt: blocker.rollback()) as retry:
                    _, renewed = store.heartbeat_run_and_renew_lease(
                        run, task.id, "w-1", lease_id=claimed.lease_id)
                retry.assert_called_once_with(0)
                self.assertIsNotNone(renewed)
                self.assertEqual(renewed.lease_id, claimed.lease_id)
                events = store.read_events(job.id)
                for event in ("task.lease_renewed", "run.heartbeat"):
                    self.assertEqual(sum(e["event"] == event for e in events), 1)
            finally:
                blocker.close()

    def test_opportunistic_heartbeat_does_not_queue_behind_writer(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.ensure_schema()
            job = store.create_job("opportunistic heartbeat")
            task = Task(job_id=job.id, role="implement", instruction="noop")
            store.save_task(task)
            claimed = store.claim_task(task.id, "w-1")
            run = AgentRun(job_id=job.id, task_id=task.id, role=task.role, worker_id="w-1")
            store.save_run(run)
            blocker = store.connect()
            try:
                blocker.execute("BEGIN IMMEDIATE")
                with mock.patch.object(store, "_sleep_lock_backoff") as retry:
                    with self.assertRaises(sqlite3.OperationalError):
                        store.heartbeat_run_and_renew_lease_opportunistic(
                            run, task.id, "w-1", lease_id=claimed.lease_id)
                retry.assert_not_called()
            finally:
                blocker.rollback()
                blocker.close()

    def test_waiting_heartbeat_cannot_overwrite_completion_or_successor_lease(self) -> None:
        for terminal in (False, True):
            with self.subTest(terminal=terminal), TemporaryDirectory() as tmp:
                store = SQLiteSwarmStore(tmp)
                store.ensure_schema()
                job = store.create_job("heartbeat fencing")
                task = Task(job_id=job.id, role="implement", instruction="noop")
                store.save_task(task)
                claimed = store.claim_task(task.id, "same-worker")
                run = AgentRun(job_id=job.id, task_id=task.id,
                               role=task.role, worker_id="same-worker")
                changed = (store._build_status_update(claimed, TaskStatus.COMPLETE)
                           if terminal else replace(claimed, lease_id="successor",
                                                    attempts=claimed.attempts + 1))
                store.busy_timeout_ms = 0
                blocker = store.connect()
                try:
                    blocker.execute("BEGIN IMMEDIATE")
                    blocker.execute("UPDATE tasks SET status = ?, data = ? WHERE id = ?",
                                    (str(changed.status), store._dumps(changed), task.id))
                    with mock.patch.object(store, "_sleep_lock_backoff",
                                           side_effect=lambda attempt: blocker.commit()):
                        _, renewed = store.heartbeat_run_and_renew_lease(
                            run, task.id, "same-worker", lease_id=claimed.lease_id)
                    self.assertIsNone(renewed)
                    self.assertEqual(store.get_task_by_id(task.id), changed)
                    self.assertFalse(any(e["event"] == "task.lease_renewed"
                                         for e in store.read_events(job.id)))
                finally:
                    blocker.close()

    def test_recovery_cannot_overwrite_expired_successor(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.ensure_schema()
            job = store.create_job("successor recovery")
            task = Task(job_id=job.id, role="implement", instruction="noop")
            store.save_task(task)
            scanned = store.claim_task(task.id, "same-worker")
            expired = "2000-01-01T00:00:00+00:00"
            scanned = replace(scanned, lease_expires_at=expired)
            store.save_task(scanned)
            original = store._atomic_recover_stale
            successors = []

            def interleaved(old, queued):
                successor = store.claim_task(task.id, "same-worker")
                self.assertIsNotNone(successor)
                successor = replace(successor, lease_expires_at=expired)
                store.save_task(successor)
                successors.append(successor)
                return original(old, queued)

            with mock.patch.object(store, "_atomic_recover_stale", side_effect=interleaved):
                self.assertEqual(store.recover_stale_tasks(job.id), [])
            current = store.get_task_by_id(task.id)
            self.assertEqual(current, successors[0])
            self.assertGreater(current.attempts, scanned.attempts)
            self.assertFalse(any(e["event"] == "task.recovered" for e in store.read_events(job.id)))
            recovered = store.recover_stale_tasks(job.id)
            self.assertEqual(len(recovered), 1)
            self.assertEqual(recovered[0].attempts, current.attempts)

    def test_writer_does_not_retry_body_and_rolls_back_nested_writes(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.ensure_schema()
            job = store.create_job("rollback")
            with mock.patch.object(store, "_sleep_lock_backoff") as retry:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    with store._writer_scope():
                        with store._writer_scope():
                            store.emit(job.id, "test.rollback", {})
                        raise sqlite3.OperationalError("database is locked")
            retry.assert_not_called()
            self.assertIsNone(store._completion_connection.connection)
            self.assertFalse(any(e["event"] == "test.rollback" for e in store.read_events(job.id)))

    def test_session_retries_busy_then_succeeds(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
            store.ensure_schema()
            real_connect = store.connect
            attempts = {"n": 0}

            def flaky_connect() -> sqlite3.Connection:
                attempts["n"] += 1
                if attempts["n"] < 2:
                    raise sqlite3.OperationalError("database is busy")
                return real_connect()

            store.connect = flaky_connect  # type: ignore[method-assign]
            with store._session() as connection:
                connection.execute("SELECT 1")
            self.assertEqual(attempts["n"], 2)
            self.assertGreaterEqual(store.lock_error_count, 1)



class WorkerHeartbeatLifecycleTests(unittest.TestCase):

    def test_lease_loss_during_completion_drain_skips_publication(self) -> None:
        self._assert_heartbeat_drained_before_terminal(exception=False, lose_lease=True)

    def _assert_heartbeat_drained_before_terminal(
        self, *, exception: bool, lose_lease: bool = False
    ) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.ensure_schema()
            job = store.create_job("heartbeat shutdown")
            store.save_task(Task(job_id=job.id, role="implement", instruction="noop",
                                 adapter="local", payload={"skip_preflight": True}))
            runtime = WorkerRuntime(store, job.id, "implement", "w-1",
                                    lease_seconds=30, heartbeat_seconds=0.01)
            entered = threading.Event()
            release = threading.Event()
            request_lock = threading.Event()
            locked = threading.Event()
            heartbeat_finished = threading.Event()
            publishing = threading.Event()
            joining = threading.Event()
            join_timeouts = []
            errors = []
            original_heartbeat = runtime._heartbeat_run_and_lease
            original_complete = store.complete_task
            original_save = store.save_run
            original_join = threading.Thread.join

            def join(target, timeout=None):
                if target is not blocker and target is not thread:
                    join_timeouts.append(timeout)
                    joining.set()
                return original_join(target, timeout)

            def assert_drained():
                publishing.set()
                if not heartbeat_finished.is_set():
                    raise AssertionError("terminal publication preceded heartbeat drain")

            def save_run(run):
                if run.status == TaskStatus.FAILED:
                    assert_drained()
                return original_save(run)

            def block_writer():
                try:
                    if not request_lock.wait(5):
                        raise AssertionError("worker did not request contention")
                    with store._session() as connection:
                        connection.execute("BEGIN IMMEDIATE")
                        locked.set()
                        if not release.wait(5):
                            raise AssertionError("writer release was not signaled")
                except BaseException as exc:
                    errors.append(exc)

            def delayed_heartbeat(*args):
                try:
                    if not locked.wait(5):
                        raise AssertionError("writer did not acquire lock")
                    # The heartbeat now reserves the writer before reading the
                    # task, so it cannot reach renewal until this lock releases.
                    entered.set()
                    # Force the blocking path: this lifecycle test proves that
                    # an actually in-flight write drains before publication.
                    updated, renewed = original_heartbeat(*args[:3])
                    return updated, None if lose_lease else renewed
                finally:
                    heartbeat_finished.set()

            def local_work(*args, **kwargs):
                request_lock.set()
                if not entered.wait(5):
                    raise AssertionError("heartbeat did not start")
                if exception:
                    raise RuntimeError("injected worker failure")
                return AgentRun(job_id=job.id, task_id=args[0].id,
                                role="implement", worker_id="w-1", status=TaskStatus.COMPLETE), []

            def complete(*args, **kwargs):
                assert_drained()
                return original_complete(*args, **kwargs)

            def run():
                try:
                    runtime.run_once()
                except BaseException as exc:
                    errors.append(exc)

            with mock.patch.object(runtime, "_heartbeat_run_and_lease", delayed_heartbeat), \
                 mock.patch("puppetmaster.worker_runtime.LocalWorker.run", side_effect=local_work), \
                 mock.patch.object(store, "complete_task", side_effect=complete), \
                 mock.patch.object(store, "save_run", side_effect=save_run), \
                 mock.patch.object(threading.Thread, "join", join):
                blocker = threading.Thread(target=block_writer)
                thread = threading.Thread(target=run)
                blocker.start()
                thread.start()
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertTrue(joining.wait(5), "runtime did not reach heartbeat shutdown")
                    # The lock is held until shutdown reaches join. A timed join
                    # cannot establish drain ordering, regardless of scheduling.
                    self.assertEqual(join_timeouts, [None])
                    self.assertFalse(publishing.is_set(),
                                     "terminal publication raced an outstanding heartbeat")
                finally:
                    release.set()
                    blocker.join(10)
                    thread.join(10)
                    self.assertTrue(heartbeat_finished.wait(5))
                self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertFalse(blocker.is_alive())
            self.assertEqual(publishing.is_set(), not lose_lease)
            self.assertEqual(runtime._lease_lost.is_set(), lose_lease)
            expected = (TaskStatus.RUNNING if lose_lease else
                        TaskStatus.FAILED if exception else TaskStatus.COMPLETE)
            self.assertEqual(store.list_tasks(job.id)[0].status, expected)
            with store._session() as connection:
                rows = connection.execute("SELECT data FROM runs WHERE job_id = ?", (job.id,)).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0]["data"])["status"], expected.value)


if __name__ == "__main__":
    unittest.main()
