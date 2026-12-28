from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from puppetmaster.attempts import ExecutionAttempt, UsageObservation
from puppetmaster.identity import StoreIdentityError
from puppetmaster.models import Task, AgentRun, to_jsonable
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.store_contracts import task_binding
from puppetmaster.state import resolve_job_state


class IncarnationHistoryTests(unittest.TestCase):
    def stores(self):
        for cls in (SwarmStore, SQLiteSwarmStore):
            with TemporaryDirectory() as tmp:
                store = cls(Path(tmp) / 'state')
                job = store.create_job('private body ' * 10000)
                yield store, job

    def test_replacement_before_selection_and_operation(self):
        for store, job in self.stores():
            ref = store.job_ref(job.id)
            task = Task(job_id=job.id, role='explore', instruction='secret')
            store.save_task(task)
            store.validate_job_ref(ref)
            root = store.root
            root.rename(root.parent / 'old')
            replacement = type(store)(root)
            replacement.init()
            replacement.save_job(job)
            if isinstance(replacement, SQLiteSwarmStore):
                with replacement._session() as c:
                    c.execute("INSERT INTO jobs(id,data) VALUES(?,?)", (job.id,json.dumps(to_jsonable(job))))
            replacement.save_task(task)
            self.assertNotEqual(replacement.incarnation, ref.incarnation)
            with self.assertRaises(StoreIdentityError):
                resolve_job_state(job_ref=ref, state_dir=root)
            with self.assertRaises(StoreIdentityError):
                store.request_cancellation(ref, 'stop', [task_binding(task)])
            with self.assertRaises(StoreIdentityError):
                replacement.request_cancellation(ref, 'stop', [task_binding(task)])
            self.assertIsNone(replacement.get_cancellation_receipt(replacement.job_ref(job.id), 'stop'))

    def test_missing_corrupt_and_v5_migration(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SQLiteSwarmStore(root)
            job = store.create_job('job')
            identity = store.incarnation
            from contextlib import closing
            with closing(sqlite3.connect(store.db_path)) as c, c:
                c.execute("UPDATE metadata SET value='5' WHERE key='schema_version'")
            migrated = SQLiteSwarmStore(root)
            migrated.init()
            self.assertEqual(migrated.incarnation, identity)
            from contextlib import closing
            with closing(sqlite3.connect(store.db_path)) as c, c:
                c.execute("DELETE FROM metadata WHERE key='incarnation'")
            with self.assertRaises(StoreIdentityError):
                SQLiteSwarmStore(root).init()
            with self.assertRaises(StoreIdentityError):
                SQLiteSwarmStore(root).job_ref(job.id)
            from contextlib import closing
            with closing(sqlite3.connect(store.db_path)) as c, c:
                c.execute("UPDATE metadata SET value='5' WHERE key='schema_version'")
            SQLiteSwarmStore(root).init()
            self.assertNotEqual(SQLiteSwarmStore(root).incarnation, identity)
            from contextlib import closing
            with closing(sqlite3.connect(store.db_path)) as c, c:
                c.execute("UPDATE metadata SET value='broken' WHERE key='incarnation'")
            with self.assertRaises(StoreIdentityError):
                SQLiteSwarmStore(root).init()

    def test_outcomes_preserve_zero_unknown_and_cost_bases(self):
        for store, job in self.stores():
            ref = store.job_ref(job.id)
            store.record_attempt(ExecutionAttempt(job.id,'t','run','a','now','codex'))
            store.record_attempt(ExecutionAttempt(job.id,'t','run2','b','now','codex'))
            for index, basis in enumerate(('api','plan_marginal','api_equivalent')):
                store.record_usage_observation(UsageObservation(job.id,'a',str(index),'test','now',
                    cost_state='estimated' if basis == 'api_equivalent' else 'measured',cost_usd=0,cost_basis=basis,returncode=index,timed_out=False))
            store.record_usage_observation(UsageObservation(job.id,'b','unknown','test','now'))
            page = store.list_process_outcome_refs(ref)
            self.assertEqual(page.captured_count, 3)
            self.assertEqual({x.facts['cost_basis'] for x in page.items}, {'api','plan_marginal','api_equivalent'})
            self.assertTrue(all(x.facts['cost_usd'] == 0 and x.facts['tokens_in'] is None for x in page.items))
            self.assertEqual(store.list_usage_observation_refs(ref).captured_count, 4)
            store.record_usage_observation(UsageObservation(job.id,'a','conflicting-cost','test','now',
                cost_state='measured',cost_usd=1,cost_basis='api'))
            observed = store.list_usage_observation_refs(ref)
            self.assertEqual(observed.captured_count, 5)
            self.assertEqual({x.facts['cost_usd'] for x in observed.items if x.facts['cost_basis'] == 'api'}, {0,1})
            from puppetmaster.consumption import build_attempt_consumption_report
            report = build_attempt_consumption_report(store, job.id)
            self.assertIsNone(report.totals.api_cost_usd.total)
            self.assertEqual(report.totals.api_cost_usd.conflicting_attempts, 1)
            self.assertFalse(report.complete_invocation_history)
            self.assertEqual(store.list_run_refs(ref).coverage, 'unknown')
            run = AgentRun(job.id,'t','explore','worker')
            store.save_run(run)
            self.assertEqual(store.list_run_refs(ref).captured_count, 1)
            store.save_run(replace(run, completed_at='later'))
            self.assertEqual(store.list_run_refs(ref).captured_count, 1)

    def test_historical_lock_is_unavailable_and_retry_preserves_cursor(self):
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            job = store.create_job('job')
            for index in range(2):
                store.record_attempt(ExecutionAttempt(job.id,'t','r',str(index),'now','codex'))
            ref = store.job_ref(job.id)
            token = store.list_attempt_refs(ref, limit=1).next_cursor
            from puppetmaster.projections import connection

            @contextmanager
            def no_wait(*args, **kwargs):
                with connection(*args, **kwargs) as c:
                    c.execute('PRAGMA busy_timeout=0')
                    yield c

            blocker = store.connect()
            try:
                blocker.execute('PRAGMA locking_mode=EXCLUSIVE')
                blocker.execute('BEGIN EXCLUSIVE')
                with patch('puppetmaster.projections.connection', no_wait):
                    page = store.list_attempt_refs(ref, cursor=token)
                    self.assertEqual(page.outcome, 'unavailable')
                    self.assertEqual(page.next_cursor, token)
                    self.assertEqual(store.historical_evidence_counts(ref).outcome, 'unavailable')
            finally:
                blocker.close()
            self.assertEqual(len(store.list_attempt_refs(ref, cursor=token).items), 1)


if __name__ == '__main__':
    unittest.main()
