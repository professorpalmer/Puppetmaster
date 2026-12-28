"""Stop of a busy swarm: the bindings that a person saw are a little old."""
from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from puppetmaster.models import AgentRun, JobStatus, Task, TaskStatus
from puppetmaster.store_contracts import _moved_forward, task_binding
from puppetmaster.store_factory import create_store


class FollowStopTests(unittest.TestCase):
    def each_store(self, count, backends=("sqlite", "file")):
        for backend in backends:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                store = create_store(backend, Path(folder))
                job = store.create_job("swarm")
                tasks = [Task(job.id, f"r{n}", "do it", adapter="shell") for n in range(count)]
                store.save_tasks(tasks)
                yield store, job, store.job_ref(job.id), [store.get_task_by_id(t.id) for t in tasks]

    def test_a_swarm_that_moved_on_is_stopped(self) -> None:
        for store, job, ref, tasks in self.each_store(60):
            seen = [task_binding(task) for task in tasks]
            started = [store.claim_task(task.id, "w", 60) for task in tasks[:12]]
            for task in started[:5]:
                run = AgentRun(job.id, task.id, task.role, "w", status=TaskStatus.COMPLETE)
                store.complete_task(task, run, [], {})
            self.assertEqual(store.request_cancellation(ref, "old", seen).outcome, "stale_binding")
            receipt = store.request_cancellation(ref, "stop", seen, follow=True)
            self.assertEqual(receipt.outcome, "requested")
            now = {t.id: task_binding(t) for t in store.list_tasks(job.id)}
            self.assertEqual({b.task_id: b for b in receipt.bindings}, now)
            for task in tasks[12:]:
                self.assertIsNone(store.claim_task(task.id, "late", 60))
            self.assertTrue(all(store.cancellation_pending(ref, now[t.id]) for t in started[5:]))
            # A second press of Stop with the same old bindings gives the saved receipt.
            again = store.request_cancellation(ref, "stop", seen, follow=True)
            self.assertEqual((again.outcome, again.bindings), ("requested", receipt.bindings))
            self.assertEqual(store.request_cancellation(ref, "stop", seen).outcome, "conflict")
            self.assertEqual(store.request_cancellation(ref, "stop", seen[1:], follow=True).outcome, "conflict")

    def test_a_successor_is_never_stopped(self) -> None:
        for store, job, ref, tasks in self.each_store(1):
            seen = task_binding(tasks[0])
            first = store.claim_task(tasks[0].id, "w", 60)
            running = task_binding(first)
            self.assertTrue(_moved_forward(seen, running))
            for given in (seen, running):
                self.assertFalse(_moved_forward(given, replace(running, generation=seen.generation + 2)))
            self.assertFalse(_moved_forward(running, replace(running, lease_id="other")))
            self.assertTrue(_moved_forward(running, replace(running, owner=None)), "the lease ran out")
            store.save_task(replace(first, status=TaskStatus.QUEUED,
                                    generation=seen.generation + 2, lease_id=None, lease_owner=None))
            self.assertEqual(store.request_cancellation(ref, "stop", [seen], follow=True).outcome, "stale_binding")

    def test_a_cut_does_not_need_the_read_only_look(self) -> None:
        """On Windows that look can fail while a worker writes, and the cut failed with it."""
        from puppetmaster.readonly import ReadUnavailable

        for store, job, ref, tasks in self.each_store(1):
            store.claim_task(tasks[0].id, "w", 60)
            with patch("puppetmaster.readonly.connect", side_effect=ReadUnavailable("source changed")):
                self.assertEqual(store.cut_task(job.id, tasks[0].id)["cancellation_outcome"], "requested")
                store.observe_cancellation(ref, task_binding(store.get_task_by_id(tasks[0].id)))
            self.assertEqual(store.session_job_ref(job.id), ref)

    def test_a_mark_of_an_earlier_try_does_not_stop_a_cut(self) -> None:
        for store, job, _ref, tasks in self.each_store(1):
            store.claim_task(tasks[0].id, "w", 60)
            store.cut_task(job.id, tasks[0].id)
            old = store.get_task_by_id(tasks[0].id)
            store.save_task(replace(old, status=TaskStatus.QUEUED, generation=old.generation + 2,
                                    lease_id=None, lease_owner=None))
            store.claim_task(tasks[0].id, "w2", 60)
            now = task_binding(store.get_task_by_id(tasks[0].id))
            self.assertEqual(store.cut_task(job.id, tasks[0].id)["binding"]["generation"], now.generation)
            self.assertTrue(store.cancellation_pending(store.session_job_ref(job.id), now))

    def test_a_request_id_of_another_cut_leaves_no_mark(self) -> None:
        for store, job, _ref, tasks in self.each_store(2):
            store.cut_task(job.id, tasks[0].id, request_id="same")
            self.assertEqual(store.cut_task(job.id, tasks[1].id, request_id="same")["outcome"], "conflict")
            self.assertEqual(store.cut_task(job.id, tasks[1].id)["outcome"], "observed")
            self.assertEqual(store.get_task_by_id(tasks[1].id).status, TaskStatus.SKIPPED)

    def test_a_cut_in_a_job_that_ended_leaves_no_mark(self) -> None:
        for store, job, _ref, tasks in self.each_store(1):
            store.update_job_status(job.id, JobStatus.COMPLETE)
            self.assertEqual(store.cut_task(job.id, tasks[0].id)["outcome"], "already_terminal")
            self.assertNotIn("failure_cut", store.get_task_by_id(tasks[0].id).payload)

    def test_a_task_that_ended_and_was_reset_is_a_successor(self) -> None:
        for store, job, ref, tasks in self.each_store(1):
            first = store.claim_task(tasks[0].id, "w", 60)
            store.complete_task(first, AgentRun(job.id, first.id, first.role, "w", status=TaskStatus.COMPLETE), [], {})
            ended = store.get_task_by_id(first.id)
            store.save_task(replace(ended, status=TaskStatus.QUEUED, generation=ended.generation + 1))
            receipt = store.request_cancellation(ref, "stop", [task_binding(ended)], follow=True)
            self.assertEqual(receipt.outcome, "stale_binding")

    def test_a_claim_loses_to_a_change_after_its_precheck(self) -> None:
        for store, job, _, tasks in self.each_store(1):
            store.save_task(replace(tasks[0], instruction="new", updated_at="2099-01-01T00:00:00+00:00"))
            stale = store._build_claimed_task(tasks[0], "w", 60)
            self.assertFalse(store._atomic_claim(tasks[0].id, tasks[0], stale, worker_id="w"))
            self.assertEqual(store.claim_task(tasks[0].id, "w", 60).instruction, "new")

    def test_a_stop_between_the_two_steps_of_a_claim_is_not_lost(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            store = create_store("sqlite", Path(folder))
            job = store.create_job("swarm")
            task = Task(job.id, "r", "do it", adapter="shell")
            store.save_task(task)
            precheck = store._claim_precheck

            def stopped_after(checked, **kwargs):
                refused = precheck(checked, **kwargs)
                receipt = store.request_cancellation(store.job_ref(job.id), "stop", [task_binding(checked)])
                self.assertEqual((refused, receipt.outcome), (False, "requested"))
                return refused

            with patch.object(store, "_claim_precheck", side_effect=stopped_after):
                self.assertIsNone(store.claim_task(task.id, "w", 60))
            self.assertEqual(store.get_task_by_id(task.id).status, TaskStatus.QUEUED)

    def test_a_receipt_has_a_thousand_bindings(self) -> None:
        for store, _, ref, tasks in self.each_store(1000, ("sqlite",)):
            bindings = [task_binding(task) for task in tasks]
            receipt = store.request_cancellation(ref, "all", bindings)
            self.assertEqual((receipt.outcome, len(receipt.bindings)), ("requested", 1000))
            self.assertEqual(store.get_cancellation_receipt(ref, "all"), receipt)
            with self.assertRaisesRegex(ValueError, "once"):
                store.request_cancellation(ref, "twice", bindings[:1] * 2)
            with self.assertRaisesRegex(ValueError, "at least one"):
                store.request_cancellation(ref, "none", [])


if __name__ == "__main__":
    unittest.main()
