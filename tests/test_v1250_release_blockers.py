"""Release-gate regressions from job_2d881f4b456c and Marionette's byte probes."""
import hashlib
import json
import sqlite3
import sys
import unittest
from contextlib import contextmanager, ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

from puppetmaster.attempts import ExecutionAttempt, UsageObservation
from puppetmaster.contracts import EffectReceipt, ContractConflict
from puppetmaster.identity import StoreIdentityError
from puppetmaster.models import AgentRun, JobRef, Task, TaskStatus, to_jsonable
from puppetmaster.projections import connection
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.store_contracts import task_binding


@contextmanager
def measured_reads(*, deny_bodies=False):
    """Measure text crossing SQLite's Python boundary, not serialized output."""
    metrics = dict(bytes=0, rows=0, connections=0, writes=[], reads=[])
    connect = sqlite3.connect

    class Cursor(sqlite3.Cursor):
        def account(self, row):
            if row is not None:
                metrics['rows'] += 1
                metrics['bytes'] += sum(len(v.encode()) if isinstance(v, str) else len(v)
                                        if isinstance(v, bytes) else 0 for v in row)
            return row

        def fetchone(self):
            return self.account(super().fetchone())

        def fetchall(self):
            return [self.account(row) for row in super().fetchall()]

    class Connection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            return self.cursor(factory=Cursor).execute(sql, parameters)

    def authorize(action, table, column, *rest):
        if action == sqlite3.SQLITE_READ:
            metrics['reads'].append((table, column))
            if deny_bodies and (table == 'completions' or (column == 'data' and table in {
                    'jobs', 'tasks', 'artifacts', 'runs', 'execution_attempts', 'usage_observations'})):
                return sqlite3.SQLITE_DENY
        if action in {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}:
            metrics['writes'].append((table, column))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def traced(*args, **kwargs):
        kwargs['factory'] = Connection
        c = connect(*args, **kwargs)
        c.set_authorizer(authorize)
        c.set_trace_callback(lambda sql: metrics['writes'].append(sql)
                             if sql.upper().startswith(('BEGIN IMMEDIATE', 'BEGIN EXCLUSIVE')) else None)
        metrics['connections'] += 1
        return c

    from puppetmaster.readonly import ReadConnection

    class TracedReader(ReadConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.set_authorizer(authorize)
            self.set_trace_callback(lambda sql: metrics['writes'].append(sql)
                if sql.upper().startswith(('BEGIN IMMEDIATE', 'BEGIN EXCLUSIVE')) else None)
            metrics['connections'] += 1

        def execute(self, sql, parameters=()):
            result = super().execute(sql, parameters)
            # Account actual helper-to-Python values, with the same body-denying
            # SQLite authorizer now running in the isolated reader process.
            rows = result.fetchall()
            for row in rows:
                metrics['rows'] += 1
                metrics['bytes'] += sum(len(v.encode()) if isinstance(v, str) else len(v)
                    if isinstance(v, bytes) else 0 for v in row)
            result.rows = iter(rows)
            return result

    with ExitStack() as stack:
        stack.enter_context(patch('sqlite3.connect', side_effect=traced))
        stack.enter_context(patch('puppetmaster.readonly.ReadConnection', TracedReader))
        if deny_bodies:
            stack.enter_context(patch.object(SwarmStore, 'read_json', side_effect=AssertionError('file body read')))
        yield metrics


class ReleaseBlockerTests(unittest.TestCase):
    def stores(self):
        for backend in (SwarmStore, SQLiteSwarmStore):
            with TemporaryDirectory() as tmp:
                store = backend(Path(tmp) / 'state')
                job = store.create_job('target')
                yield store, job, store.job_ref(job.id)

    def task_run(self, store, job):
        task = Task(job_id=job.id, role='explore', instruction='private')
        store.save_task(task)
        task = store.claim_task(task.id, 'worker')
        run = AgentRun(job.id, task.id, task.role, 'worker', status=TaskStatus.COMPLETE, completed_at='now')
        return task, run

    def test_unscoped_reads_and_accessor_reject_replacement(self):
        for store, job, ref in self.stores():
            store.root.rename(store.root.parent / 'old')
            successor = type(store)(store.root)
            successor.create_job('replacement')
            for read in (store.list_job_summaries, store.read_job_summary_changes,
                         lambda: store.incarnation, lambda: store.get_completion_receipt(ref, 'r')):
                with self.assertRaises(StoreIdentityError):
                    read()

    def test_legacy_effect_cancel_and_completion_replay_preserve_persisted_identity(self):
        for store, job, ref in self.stores():
            task, run = self.task_run(store, job)
            legacy = JobRef(job.id, ref.state_id)
            binding = task_binding(task)
            intent = EffectReceipt(legacy, 'effect', 'd' * 64, binding, run.id, 'attempt', 1,
                                   'not_dispatched', 'reconcile_first')
            prior = replace(intent, outcome='succeeded', revision=3, evidence_refs=('provider:ok',))
            # Exact v1.24 wire bytes: no version/incarnation/null injected.
            raw = to_jsonable(prior)
            self.assertEqual(raw['job_ref'], {'job_id': job.id, 'state_id': ref.state_id})
            from puppetmaster.contracts import CancellationReceipt
            cancellation = CancellationReceipt(legacy, 'cancel', (binding,), 'requested', 1)
            with connection(store) as c:
                c.execute('INSERT INTO contract_receipts VALUES(?,?,?,?)', ('effect',job.id,'effect',json.dumps(raw)))
                c.execute('INSERT INTO contract_receipts VALUES(?,?,?,?)', ('cancel',job.id,'cancel',json.dumps(to_jsonable(cancellation))))
            with patch.object(store, 'list_attempts', side_effect=AssertionError('replay enumerated attempts')):
                self.assertEqual(store.execute_effect(replace(intent, job_ref=ref), lambda: self.fail('redispatched')), prior)
            self.assertEqual(store.request_cancellation(ref, 'cancel', [binding]), cancellation)
            with self.assertRaises(ContractConflict):
                store.record_effect(replace(intent, job_ref=ref, request_digest='other'))
            submission = dict(task_id=task.id, job_id=job.id, lease_id=task.lease_id, worker_id=run.worker_id,
                run_id=run.id, started_at=run.started_at, completed_at=run.completed_at, artifacts=[],
                event_payload={'receipt': to_jsonable(cancellation)})
            digest = hashlib.sha256(json.dumps(submission, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            record = dict(task=to_jsonable(task), run=to_jsonable(run), artifacts=[], event_payload=submission['event_payload'],
                          event_cursor=0, done=True, intent_digest=digest, publication='published')
            store._save_completion(job.id, record)
            receipt = store.submit_completion(task, run, [], {'receipt': cancellation}, job_ref=ref)
            self.assertEqual(receipt.intent_digest, digest)
            self.assertEqual(receipt.outcome, 'published')
            with connection(store) as c:
                persisted = json.loads(c.execute("SELECT data FROM contract_receipts WHERE kind='effect'").fetchone()[0])
            self.assertEqual(persisted, raw)

    def test_completion_projection_migrates_legacy_and_file_pending_is_unavailable(self):
        for store, job, ref in self.stores():
            task, run = self.task_run(store, job)
            record = dict(task=to_jsonable(task), run=to_jsonable(run), artifacts=[], done=True,
                          intent_digest='f' * 64, publication='published', payload='x' * 1048576)
            store._save_completion(job.id, record)
            with connection(store) as c:
                c.execute('DELETE FROM completion_receipts')
                c.execute("DELETE FROM projection_meta WHERE key='completion_version'")
            with measured_reads(deny_bodies=True):
                self.assertEqual(store.get_completion_receipt(ref, run.id).outcome, 'unavailable')
            reopened = type(store)(store.root)
            reopened.init()
            with measured_reads(deny_bodies=True) as metrics:
                receipt = reopened.get_completion_receipt(ref, run.id)
            self.assertEqual(receipt.intent_digest, 'f' * 64)
            self.assertLess(metrics['bytes'], 1024)
            with connection(store) as c:
                c.execute("INSERT INTO projection_pending VALUES('interrupted')")
            with measured_reads(deny_bodies=True):
                self.assertEqual(store.get_completion_receipt(ref, run.id).outcome, 'unavailable')

    def test_oversized_attempt_identity_is_explicitly_unavailable(self):
        for store, job, ref in self.stores():
            store.record_attempt(ExecutionAttempt(job.id,'task','r' * 300000,'a','now','codex'))
            store.record_usage_observation(UsageObservation(job.id,'a','exit','process','now',returncode=0))
            with measured_reads(deny_bodies=True) as metrics:
                attempts = store.list_attempt_refs(ref)
                observed = store.list_usage_observation_refs(ref)
            self.assertEqual(attempts.outcome, 'unavailable')
            self.assertEqual(observed.items[0].facts['identity_state'], 'unavailable')
            self.assertIsNone(observed.items[0].facts['run_id'])
            self.assertIsNone(observed.items[0].facts['task_id'])
            self.assertLess(metrics['bytes'], 2000)


if __name__ == '__main__':
    unittest.main()
