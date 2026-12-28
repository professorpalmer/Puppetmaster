"""Hermetic public contract parity, replay, cursor and crash regression tests."""
import json
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

from puppetmaster.attempts import ExecutionAttempt
from puppetmaster.contracts import ContractConflict, EffectReceipt, immutable_digest
from puppetmaster.models import AgentRun, Task, TaskStatus, now_iso, to_jsonable
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.store_contracts import task_binding


class StoreContractTests(unittest.TestCase):

    def test_filtered_membership_transitions_and_ref_deletion(self):
        from puppetmaster.models import JobStatus
        for store, job, task, run, ref in self.stores():
            for scoped in (False, True):
                filters = {"job_ref": ref} if scoped else {}
                store.save_job(replace(job, status=JobStatus.RUNNING))
                snapshot = store.list_job_summaries(status="running", **filters)
                self.assertEqual([i.id for i in snapshot.items], [job.id])
                store.save_job(replace(job, status=JobStatus.COMPLETE))
                store.save_job(replace(job, status=JobStatus.RUNNING))
                store.save_job(replace(job, status=JobStatus.COMPLETE))
                with patch.object(store, "get_job", side_effect=AssertionError("body")), \
                     patch.object(store, "read_json", side_effect=AssertionError("body")):
                    page = store.read_job_summary_changes(after_revision=snapshot.revision,
                        status="running", limit=1, max_scan=2, max_bytes=1500, **filters)
                    items = list(page.items)
                    self.assertTrue(page.next_cursor)
                    with self.assertRaises(ValueError):
                        store.read_job_summary_changes(after_revision=snapshot.revision,
                            status="complete", cursor=page.next_cursor, **filters)
                    while page.next_cursor:
                        page = store.read_job_summary_changes(after_revision=snapshot.revision,
                            status="running", cursor=page.next_cursor, limit=1, max_scan=2,
                            max_bytes=1500, **filters)
                        self.assertLessEqual(page.scanned, 2)
                        self.assertLessEqual(len(json.dumps(to_jsonable(page)).encode()), 1500)
                        items.extend(page.items)
                self.assertEqual([i.deleted for i in items], [True, False, True])
                self.assertEqual([i.revision for i in items], sorted(set(i.revision for i in items)))
                self.assertFalse(store.read_job_summary_changes(after_revision=snapshot.revision,
                    status="failed", **filters).items)
            before = store.list_job_summaries(job_ref=ref).revision
            store.delete_job(job.id)
            for filters in ({}, {"status": "complete"}, {"job_ref": ref},
                            {"status": "complete", "job_ref": ref}):
                page = store.read_job_summary_changes(after_revision=before, **filters)
                self.assertEqual(page.outcome, "complete")
                self.assertTrue(any(i.id == job.id and i.deleted for i in page.items))

    def test_scope_serialization_launch_identity_and_reopen(self):
        from puppetmaster.models import Job, job_from_dict
        from puppetmaster.store import LaunchConflictError
        old = to_jsonable(Job(goal="legacy"))
        for name in ("origin", "project_id", "session_id"):
            old.pop(name)
        self.assertEqual(job_from_dict(old).origin, None)
        for store, job, task, run, ref in self.stores():
            scoped, created = store.create_or_get_job("scope", launch_key="key",
                origin="host", project_id="p", session_id="s")
            self.assertTrue(created)
            self.assertEqual(job_from_dict(to_jsonable(scoped)), scoped)
            reopened = type(store)(store.root)
            reopened.init()
            self.assertEqual(reopened.get_job(scoped.id), scoped)
            self.assertEqual(reopened.list_job_summaries(origin="host").items[0].id, scoped.id)
            self.assertFalse(reopened.create_or_get_job("scope", launch_key="key",
                origin="host", project_id="p", session_id="s")[1])
            for name in ("origin", "project_id", "session_id"):
                fields = dict(origin="host", project_id="p", session_id="s")
                fields[name] = "changed"
                with self.assertRaises(LaunchConflictError):
                    reopened.create_or_get_job("scope", launch_key="key", **fields)
                with self.assertRaises(ValueError):
                    reopened.create_job("invalid", **{name: 123})

    def test_v5_init_repairs_old_cardinality_triggers(self):
        from puppetmaster.models import JobStatus
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp))
            store.init()
            job = store.create_job("existing", origin="host", project_id="p", session_id="s")
            store.save_job(replace(job, status=JobStatus.RUNNING))
            with closing(sqlite3.connect(store.db_path)) as c, c:
                history = c.execute("SELECT * FROM projection_changes ORDER BY revision").fetchall()
                current = c.execute("SELECT * FROM projection_current ORDER BY kind,id").fetchall()
                self.assertEqual(len(c.execute("PRAGMA table_info(projection_current)").fetchall()), 17)
                self.assertEqual(c.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], "7")
                for operation in ("INSERT", "UPDATE"):
                    c.execute(f"DROP TRIGGER projection_jobs_{operation}")
                    c.execute(f"""CREATE TRIGGER projection_jobs_{operation}
                        AFTER {operation} ON jobs BEGIN
                        INSERT INTO projection_current VALUES(
                            'job',NEW.id,NEW.id,json_extract(NEW.data,'$.status'),NULL,
                            0,'known',0,0,NULL,NULL,NULL);
                        END""")
            for _ in range(2):
                store = SQLiteSwarmStore(Path(tmp))
                store.init()
                with closing(sqlite3.connect(store.db_path)) as c, c:
                    self.assertEqual(c.execute("SELECT * FROM projection_changes ORDER BY revision").fetchall(), history)
                    self.assertEqual(c.execute("SELECT * FROM projection_current ORDER BY kind,id").fetchall(), current)
            fresh, created = store.create_or_get_job("new", launch_key="repair",
                origin="host", project_id="p", session_id="s")
            self.assertTrue(created)
            store.save_job(replace(fresh, status=JobStatus.RUNNING, origin="other"))
            store.save_job(replace(job, status=JobStatus.COMPLETE, origin="other"))
            with closing(sqlite3.connect(store.db_path)) as c, c:
                row = c.execute("SELECT status,previous_status,scope,previous_scope FROM projection_changes "
                                "WHERE id=? ORDER BY revision DESC LIMIT 1", (job.id,)).fetchone()
                self.assertEqual(row[:2], ("complete", "running"))
                self.assertEqual(json.loads(row[2])["origin"], "other")
                self.assertEqual(json.loads(row[3])["origin"], "host")

    def stores(self):
        for backend in (SwarmStore, SQLiteSwarmStore):
            with TemporaryDirectory() as tmp:
                store = backend(Path(tmp))
                job = store.create_job("contracts")
                task = Task(job_id=job.id, role="explore", instruction="private large instruction")
                store.save_task(task)
                task = store.claim_task(task.id, "worker")
                run = AgentRun(job_id=job.id, task_id=task.id, role=task.role,
                               worker_id="worker", status=TaskStatus.COMPLETE, completed_at=now_iso())
                yield store, job, task, run, store.job_ref(job.id)

    def test_completion_retry_conflict_reopen(self):
        for store, job, task, run, ref in self.stores():
            event = {"task_id": task.id}
            with patch.object(store, "reconcile_completions"):
                store.complete_task(task, run, [], event)
                self.assertEqual(store.get_completion_receipt(ref, run.id).outcome, "pending_publication")
                with self.assertRaises(ContractConflict):
                    store.complete_task(task, run, [], {"task_id": "changed"})
            reopened = type(store)(store.root)
            receipt = reopened.submit_completion(task, run, [], event, job_ref=ref)
            self.assertEqual(receipt.outcome, "published")
            self.assertEqual(reopened.submit_completion(task, run, [], event, job_ref=ref), receipt)
            self.assertEqual(sum(e['event'] == 'worker.completed_task' for e in reopened.read_events(job.id)), 1)
            with self.assertRaises(ContractConflict):
                reopened.complete_task(task, run, [], {"extra": True})

    def test_completion_invalidation_and_legacy(self):
        for store, job, task, run, ref in self.stores():
            with patch.object(store, "reconcile_completions"):
                store.complete_task(task, run, [], {})
            store.save_task(replace(task, lease_id="successor"))
            store.reconcile_completions(job.id)
            self.assertEqual(store.get_completion_receipt(ref, run.id).outcome, "invalidated")
            stale = store.submit_completion(task, replace(run, id="run_stale"), [], {}, job_ref=ref)
            self.assertEqual(stale.outcome, "stale_lease")
            self.assertEqual(store.get_completion_receipt(ref, "missing").outcome, "legacy_unknown")

    def test_effect_stale_lease_blocks_dispatch(self):
        for store, job, task, run, ref in self.stores():
            attempt = ExecutionAttempt.from_run(run, adapter="local")
            store.record_attempt(attempt)
            intent = EffectReceipt(ref, "effect", immutable_digest({}), task_binding(task), run.id,
                                   attempt.attempt_id, 1, "not_dispatched", "safe")
            store.record_effect(intent)
            store.save_task(replace(task, lease_id="successor"))
            with self.assertRaises(ContractConflict):
                store.advance_effect(ref, "effect", expected_revision=1, outcome="in_flight", evidence_refs=("dispatch",))

    def test_file_crash_index_is_unavailable_until_repaired(self):
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp))
            job = store.create_job("before")
            original = store._write_json_file
            def crash(path, value):
                original(path, value)
                raise RuntimeError("crash after rename")
            with patch.object(store, "_write_json_file", side_effect=crash), self.assertRaises(RuntimeError):
                store.save_job(replace(job, label="after"))
            reopened = SwarmStore(Path(tmp))
            self.assertEqual(reopened.list_job_summaries().outcome, "unavailable")
            reopened.repair_metadata_index()
            self.assertEqual(reopened.list_job_summaries().outcome, "complete")

    def test_sqlite_v4_migration_marks_legacy_unknown(self):
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp))
            job = store.create_job("legacy")
            with closing(sqlite3.connect(store.db_path)) as c, c:
                for row in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                    c.execute(f'DROP TRIGGER "{row[0]}"')
                for table in ("projection_current", "projection_changes", "projection_meta", "projection_pending", "contract_receipts", "cancellation_targets"):
                    c.execute(f"DROP TABLE {table}")
                c.execute("UPDATE metadata SET value='4' WHERE key='schema_version'")
            reopened = SQLiteSwarmStore(Path(tmp))
            reopened.init()
            page = reopened.list_job_summaries()
            self.assertEqual(page.items[0].stamp, "legacy_unknown")
            self.assertGreater(page.items[0].revision, 0)
            self.assertEqual(reopened.schema_status()['schema_version'], '7')

    def test_repair_expires_tokens_and_keeps_filtered_tombstones(self):
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp))
            first = store.create_job("first")
            store.create_job("second")
            page = store.list_job_summaries(limit=1)
            store.repair_metadata_index()
            self.assertEqual(store.list_job_summaries(cursor=page.next_cursor).outcome, "cursor_expired")
            revision = store.list_job_summaries().revision
            store.delete_job(first.id)
            changes = store.read_job_summary_changes(after_revision=revision, status=str(first.status))
            self.assertTrue(any(item.deleted and item.id == first.id for item in changes.items))

    def test_cancelled_queued_generation_does_not_poison_reset(self):
        for store, job, task, run, ref in self.stores():
            queued = replace(task, status=TaskStatus.QUEUED, lease_id=None, lease_owner=None)
            store.save_task(queued)
            store.request_cancellation(ref, "queued", [task_binding(queued)])
            self.assertIsNone(store.claim_task(task.id, "next"))
            store.reset_subgraph(job.id, [task.id])
            claimed = store.claim_task(task.id, "next")
            self.assertIsNotNone(claimed)
            self.assertGreater(claimed.generation, queued.generation)

    def test_execute_effect_is_at_most_one_dispatch_on_exact_replay(self):
        from puppetmaster.contracts import EffectObservation
        for store, job, task, run, ref in self.stores():
            attempt = ExecutionAttempt.from_run(run, adapter="local")
            store.record_attempt(attempt)
            intent = EffectReceipt(ref, "logical_effect", immutable_digest({"command": "fixture"}),
                task_binding(task), run.id, attempt.attempt_id, 1, "not_dispatched", "requires_authorization")
            called = []
            def operation():
                called.append(1)
                return EffectObservation("succeeded", ("fixture:confirmed",))
            receipt = store.execute_effect(intent, operation)
            self.assertEqual(receipt.outcome, "succeeded")
            self.assertEqual(type(store)(store.root).execute_effect(intent, operation), receipt)
            self.assertEqual(called, [1])
            unknown_intent = replace(intent, effect_id="unknown_effect")
            def failed():
                raise OSError("uncertain transport")
            with self.assertRaises(OSError):
                store.execute_effect(unknown_intent, failed)
            self.assertEqual(type(store)(store.root).execute_effect(unknown_intent, operation).outcome, "unknown")
            self.assertEqual(called, [1])


class OwnedCancellationCleanup(unittest.TestCase):

    def test_real_scoped_cancellation_interrupts_streamed_child(self):
        import sys
        import threading
        import time
        from puppetmaster.adapters._streaming import run_streamed_subprocess
        from puppetmaster.cancellation import cancellation_scope, JobCancelled
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp))
            job = store.create_job("cancel process")
            task = Task(job_id=job.id, role="explore", instruction="fixture")
            store.save_task(task)
            task = store.claim_task(task.id, "worker")
            ref = store.job_ref(job.id)
            errors = []
            def run():
                try:
                    with cancellation_scope(store, task):
                        run_streamed_subprocess(command=[sys.executable, "-c", "import time; time.sleep(30)"],
                            env=None, task=task, sidecar_name="test", timeout_seconds=30)
                except JobCancelled:
                    errors.append("cancelled")
            worker = threading.Thread(target=run)
            worker.start()
            time.sleep(.1)
            store.request_cancellation(ref, "stop", [task_binding(task)])
            worker.join(timeout=8)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, ["cancelled"])
            self.assertEqual(store.get_cancellation_receipt(ref, "stop").outcome, "observed_stop")
