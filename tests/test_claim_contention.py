"""Local claims retry transient metadata reads without replaying mutations."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import sqlite3
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

from puppetmaster.models import Task, TaskStatus
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.worker_runtime import WorkerRuntime


class ClaimContentionTests(unittest.TestCase):
    def stores(self):
        for backend in (SwarmStore, SQLiteSwarmStore):
            with TemporaryDirectory() as tmp:
                store = backend(Path(tmp))
                job = store.create_job('claim contention')
                task = Task(job_id=job.id, role='explore', instruction='test', adapter='local')
                store.save_task(task)
                yield store, job, task

    def test_file_claim_retries_after_projection_writer_admission_timeout(self):
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp))
            job = store.create_job('projection admission')
            task = Task(job_id=job.id, role='explore', instruction='test', adapter='local')
            store.save_task(task)
            from puppetmaster import projections
            original = projections._reserve_writer
            calls = 0

            def reserve(connection, *args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise sqlite3.OperationalError('database is locked')
                return original(connection, *args, **kwargs)

            with patch.object(projections, '_reserve_writer', side_effect=reserve):
                completed = WorkerRuntime(
                    store, job.id, 'explore', 'worker', poll_seconds=.01
                ).run_until_idle()
            self.assertEqual(completed, 1)
            claimed = store.get_task_by_id(task.id)
            self.assertEqual(claimed.status, TaskStatus.COMPLETE)
            self.assertEqual(claimed.attempts, 1)

    def test_short_lease_lock_survives_read_retry(self):
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp))
            job = store.create_job('short lease')
            task = Task(job_id=job.id, role='explore', instruction='test', adapter='local')
            store.save_task(task)
            wall = time.time()
            def busy_sleep(seconds):
                with patch('puppetmaster.store.time.time', return_value=wall + 4):
                    self.assertIsNone(store.claim_task(task.id, 'competitor', lease_seconds=1))
            ref = store.job_ref(job.id)
            with patch.object(store, '_claim_job_ref', side_effect=[sqlite3.OperationalError('database is locked'), ref]), patch('puppetmaster.store.time.sleep', side_effect=busy_sleep):
                claimed = store.claim_task(task.id, 'worker', lease_seconds=1)
            self.assertEqual(claimed.attempts, 1)

    def test_simultaneous_inline_claims_and_completions(self):
        for iteration in range(int(os.environ.get('CLAIM_STRESS_ITERATIONS', '1'))):
            for store, job, task in self.stores():
                for _ in range(3):
                    store.save_task(Task(job_id=job.id, role='explore', instruction='test', adapter='local'))
                barrier = threading.Barrier(4)
                def run(index):
                    barrier.wait(timeout=10)
                    return WorkerRuntime(store, job.id, None, 'worker-%s' % index,
                                         poll_seconds=.01).run_until_idle()
                with ThreadPoolExecutor(4) as pool:
                    results = list(pool.map(run, range(4)))
                self.assertEqual(sum(results), 4, (iteration, store.backend_name))
                tasks = store.list_tasks(job.id)
                events = [e for e in store.read_events(job.id) if e['event'] == 'task.claimed']
                # Name every task's state on failure: a Windows runner once
                # left one task off COMPLETE/attempts=1 with no other trace.
                self.assertTrue(all(t.status == TaskStatus.COMPLETE and t.attempts == 1 for t in tasks),
                                (store.backend_name, [(t.id, str(t.status), t.attempts) for t in tasks],
                                 [(e.get('task_id'), (e.get('payload') or {}).get('worker_id')) for e in events]))
                self.assertEqual(len(events), 4)


class FileLockReclaimTests(unittest.TestCase):

    def test_released_then_reacquired_lock_is_not_broken(self):
        # A lock that vanished between our O_EXCL failure and our staleness read
        # was released, not stale. Unlinking whatever is at the path then
        # deleted the next owner's live lock (POSIX double-hold) or hit its
        # open handle (Windows WinError 32 crashed the worker).
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp))
            name = 'completion:job'
            self.assertTrue(store.acquire_lock(name, 'first', ttl_seconds=300))
            path = store.locks_dir / ('%s.lock' % store._safe_key(name))
            # Old enough that the waiter must read the lock, not trust its stat.
            os.utime(path, (0, 0))
            read_text = Path.read_text

            def handoff(self_path, *args, **kwargs):
                if self_path == path and not handoff.done:
                    handoff.done = True
                    store.release_lock(name, owner='first')
                    assert store.acquire_lock(name, 'second', ttl_seconds=300)
                    raise FileNotFoundError(str(path))
                return read_text(self_path, *args, **kwargs)
            handoff.done = False
            with patch.object(Path, 'read_text', handoff):
                self.assertFalse(store.acquire_lock(name, 'third', ttl_seconds=300))
            self.assertEqual(store._lock_owner(path), 'second')



if __name__ == '__main__':
    unittest.main()
