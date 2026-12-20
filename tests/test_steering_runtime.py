"""Universal steering: ledger drain, receipts, successor spawn."""
from __future__ import annotations

import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.models import Task, TaskStatus
from puppetmaster.session_commands import SessionCommandKind, SessionCommandStatus
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.steering import (
    BOUNDARY_POST_OUTPUT,
    BOUNDARY_PRE_DISPATCH,
    STATUS_QUEUED_FOR_SUCCESSOR,
    apply_steering_to_task,
    broadcast_steer,
    drain_pending,
    enqueue_steer,
    native_steer_items,
    spawn_successors_for_job,
)


class SteeringRuntimeTests(unittest.TestCase):
    def _store(self, tmp: str) -> SQLiteSwarmStore:
        store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
        store.init()
        return store

    def test_pre_dispatch_applies_and_receipts(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("steer me")
            task = Task(
                job_id=job.id,
                role="implement",
                instruction="original",
                adapter="local",
                status=TaskStatus.RUNNING,
            )
            store.save_task(task)
            entry = enqueue_steer(store, job.id, "also run tests", task_id=task.id)
            texts = drain_pending(store, task, boundary=BOUNDARY_PRE_DISPATCH)
            self.assertEqual(texts, ["also run tests"])
            updated = apply_steering_to_task(task, texts)
            self.assertIn("also run tests", updated.instruction)
            names = [event.get("event") for event in store.read_events(job.id)]
            self.assertIn("steer.queued", names)
            self.assertIn("steer.applied", names)
            from puppetmaster.session_commands import ledger_for_store

            saved = ledger_for_store(store, job.id).list_entries()
            self.assertEqual(saved[0].status, SessionCommandStatus.APPLIED)
            self.assertEqual(saved[0].id, entry["id"])

    def test_post_output_queues_successor(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("late steer")
            task = Task(
                job_id=job.id,
                role="implement",
                instruction="done",
                adapter="codex",
                status=TaskStatus.COMPLETE,
            )
            store.save_task(task)
            enqueue_steer(store, job.id, "one more file", task_id=task.id)
            self.assertEqual(drain_pending(store, task, boundary=BOUNDARY_POST_OUTPUT), [])
            from puppetmaster.session_commands import ledger_for_store

            entry = ledger_for_store(store, job.id).list_entries()[0]
            self.assertEqual(entry.resolution, STATUS_QUEUED_FOR_SUCCESSOR)
            children = spawn_successors_for_job(store, job.id)
            self.assertEqual(len(children), 1)
            self.assertTrue(children[0].payload["steering_successor"])
            self.assertIn("one more file", children[0].instruction)
            self.assertIn(task.id, children[0].depends_on)

    def test_refused_or_unanswered_native_steer_reaches_a_successor(self) -> None:
        from puppetmaster.session_commands import ledger_for_store
        from puppetmaster.steering import native_steer_items

        for state in ("failed", "unanswered"):
            with TemporaryDirectory() as tmp:
                store = self._store(tmp)
                job = store.create_job("native steer")
                task = Task(
                    job_id=job.id,
                    role="implement",
                    instruction="build it",
                    adapter="codex",
                    status=TaskStatus.RUNNING,
                )
                store.save_task(task)
                enqueue_steer(store, job.id, "also add a test", task_id=task.id)
                items = native_steer_items(store, task)
                self.assertEqual([item["text"] for item in items], ["also add a test"])
                items[0]["acknowledge"](items[0]["id"], "queued", "queued for active turn")
                items[0]["acknowledge"](items[0]["id"], state, "expectedTurnId mismatch")
                # The worker ends; the post-output drain must not apply it twice.
                task = replace(task, status=TaskStatus.COMPLETE)
                store.save_task(task)
                self.assertEqual(drain_pending(store, task, boundary=BOUNDARY_POST_OUTPUT), [])
                entry = ledger_for_store(store, job.id).list_entries()[0]
                self.assertEqual(entry.status, SessionCommandStatus.PENDING)
                self.assertEqual(entry.resolution, STATUS_QUEUED_FOR_SUCCESSOR)
                spawned = spawn_successors_for_job(store, job.id)
                self.assertEqual(len(spawned), 1, state)
                self.assertIn("also add a test", spawned[0].instruction)
                self.assertEqual(spawn_successors_for_job(store, job.id), [])
                names = [event.get("event") for event in store.read_events(job.id)]
                self.assertIn("steer.queued_for_successor", names)

    def test_broadcast_fans_out_live_tasks_only(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("fanout")
            live = Task(
                job_id=job.id,
                role="a",
                instruction="a",
                status=TaskStatus.RUNNING,
            )
            done = Task(
                job_id=job.id,
                role="b",
                instruction="b",
                status=TaskStatus.COMPLETE,
            )
            store.save_task(live)
            store.save_task(done)
            entries = broadcast_steer(store, job.id, "stop and summarize")
            targets = [
                item.get("payload", {}).get("task_id")
                for item in entries
                if not item.get("payload", {}).get("record_only")
            ]
            self.assertEqual(targets, [live.id])

    def test_job_wide_steer_after_output_reaches_a_successor(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("job-wide late steer")
            task = Task(job_id=job.id, role="a", instruction="a", status=TaskStatus.COMPLETE)
            store.save_task(task)
            enqueue_steer(store, job.id, "also check the docs")
            self.assertEqual(drain_pending(store, task, boundary=BOUNDARY_POST_OUTPUT), [])
            spawned = spawn_successors_for_job(store, job.id)
            self.assertEqual(len(spawned), 1)
            self.assertIn("also check the docs", spawned[0].instruction)

    def test_in_flight_steer_writes_no_skip_receipt(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("in flight")
            task = Task(job_id=job.id, role="a", instruction="a", adapter="codex", status=TaskStatus.RUNNING)
            store.save_task(task)
            enqueue_steer(store, job.id, "x", task_id=task.id)
            self.assertEqual(len(native_steer_items(store, task)), 1)
            drain_pending(store, task, boundary=BOUNDARY_PRE_DISPATCH)
            names = [event.get("event") for event in store.read_events(job.id)]
            self.assertNotIn("steer.skip", names)

    def test_native_steer_settles_a_superseded_steer(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("native supersede")
            task = Task(job_id=job.id, role="a", instruction="a", adapter="codex", status=TaskStatus.RUNNING)
            store.save_task(task)
            enqueue_steer(store, job.id, "old", task_id=task.id)
            enqueue_steer(store, job.id, "new", task_id=task.id)
            first = native_steer_items(store, task)
            self.assertEqual([item["text"] for item in first], ["new"])
            first[0]["acknowledge"](first[0]["id"], "accepted", "")
            self.assertEqual(native_steer_items(store, task), [])
            from puppetmaster.session_commands import ledger_for_store

            statuses = [entry.status for entry in ledger_for_store(store, job.id).list_entries()]
            self.assertEqual(statuses, [SessionCommandStatus.SUPERSEDED, SessionCommandStatus.APPLIED])

    def test_broadcast_reaches_each_live_task(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("fanout")
            tasks = [
                Task(job_id=job.id, role=role, instruction=role, status=TaskStatus.RUNNING)
                for role in ("a", "b")
            ]
            for task in tasks:
                store.save_task(task)
            broadcast_steer(store, job.id, "stop and summarize")
            first = native_steer_items(store, tasks[0])
            self.assertEqual([item["text"] for item in first], ["stop and summarize"])
            texts = drain_pending(store, tasks[1], boundary=BOUNDARY_PRE_DISPATCH)
            self.assertEqual(texts, ["stop and summarize"])

    def test_interrupt_requests_cancel(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("interrupt")
            task = Task(
                job_id=job.id,
                role="implement",
                instruction="x",
                status=TaskStatus.RUNNING,
            )
            store.save_task(task)
            enqueue_steer(
                store,
                job.id,
                "stop",
                task_id=task.id,
                kind=SessionCommandKind.INTERRUPT,
            )
            with mock.patch("puppetmaster.cancellation.request_cancel") as cancel:
                drain_pending(store, task, boundary=BOUNDARY_PRE_DISPATCH)
                cancel.assert_called_once_with(job.id)
