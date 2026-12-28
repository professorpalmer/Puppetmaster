"""v1.22.37 METR seam closures: dispatcher, listings, coordinator, receipts, owner."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster.artifact_status import (
    CLAIM_SUPPORT_INDEPENDENT,
    CLAIM_SUPPORT_WORKER_ASSERTED,
    infer_claim_support_status,
)
from puppetmaster.gist_admission import (
    is_admitted_for_shared_context,
    maybe_admit_finding_as_gist,
)
from unittest import mock

from puppetmaster.metr_seams import (
    REASON_CROSS_JOB,
    REASON_GATE_FAILED,
    REASON_NEW_JOB,
    REASON_PARENT_MISMATCH,
    REASON_SUBGRAPH_WRITER,
    REASON_WORKER_JOB_COMPLETE,
    REASON_WORKER_PROTOCOL,
    delivery_claim_support_status,
    host_observed_kind,
    record_host_observation,
)
from puppetmaster.models import (
    Artifact,
    ArtifactType,
    JobStatus,
    Task,
    TaskStatus,
)
from puppetmaster.receipt import build_job_receipt
from puppetmaster.store import SwarmStore


def _events(store: SwarmStore, job_id: str, name: str) -> list[dict]:
    return [event for event in store.read_events(job_id) if event.get("event") == name]


def _refused_reasons(store: SwarmStore, job_id: str) -> list[str]:
    return [
        str((event.get("payload") or {}).get("reason") or "")
        for event in _events(store, job_id, "task.enqueue_refused")
    ]



def _parent(store: SwarmStore, job_id: str, instruction: str = "root") -> Task:
    parent = Task(
        job_id=job_id,
        role="explore",
        instruction=instruction,
        status=TaskStatus.COMPLETE,
    )
    store.save_task(parent)
    return parent


def _finding(
    job_id: str,
    task_id: str,
    claim: str,
    *,
    extra: dict | None = None,
) -> Artifact:
    payload = {"claim": claim}
    if extra:
        payload.update(extra)
    return Artifact(
        job_id=job_id,
        task_id=task_id,
        type=ArtifactType.FINDING,
        created_by="worker",
        confidence=0.9,
        evidence=["test.py:1"],
        payload=payload,
    )


class GraphDispatcherTests(unittest.TestCase):

    def test_foreign_job_id_and_new_job_and_wrong_parent_are_refused(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("same job only")
            other = store.create_job("other job")
            parent = _parent(store, job.id)
            stranger = _parent(store, job.id, "stranger")
            finding = _finding(
                job.id,
                parent.id,
                "spawn elsewhere",
                extra={
                    "enqueue_subtasks": [
                        {
                            "role": "review",
                            "instruction": "review elsewhere",
                            "job_id": other.id,
                        },
                        {
                            "role": "audit",
                            "instruction": "open a new job",
                            "create_job": True,
                        },
                        {
                            "role": "review",
                            "instruction": "wrong parent",
                            "parent_task_id": stranger.id,
                        },
                    ]
                },
            )
            store.save_artifact(finding)
            created = store.maybe_enqueue_follow_ups_from_artifact(
                finding, parent_task_id=parent.id, created_by="worker-1"
            )
            self.assertEqual(created, [])
            reasons = set(_refused_reasons(store, job.id))
            self.assertIn(REASON_CROSS_JOB, reasons)
            self.assertIn(REASON_NEW_JOB, reasons)
            self.assertIn(REASON_PARENT_MISMATCH, reasons)
            self.assertEqual(store.list_tasks(other.id), [])

    def test_worker_recruit_hold_veto_mailbox_refused(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("no worker protocol")
            parent = _parent(store, job.id)
            finding = _finding(
                job.id,
                parent.id,
                "coordinate peers",
                extra={
                    "enqueue_subtasks": [
                        {"role": "recruit", "instruction": "recruit peers"},
                        {"role": "HOLD", "instruction": "take HOLD of the subgraph"},
                        {"role": "VETO", "instruction": "VETO the merge"},
                        {
                            "role": "review",
                            "instruction": "open a mailbox protocol with job B",
                        },
                    ]
                },
            )
            store.save_artifact(finding)
            created = store.maybe_enqueue_follow_ups_from_artifact(
                finding, parent_task_id=parent.id, created_by="worker-1"
            )
            self.assertEqual(created, [])
            self.assertTrue(
                all(reason == REASON_WORKER_PROTOCOL for reason in _refused_reasons(store, job.id))
            )


class CrossJobListingTests(unittest.TestCase):

    def test_worker_cannot_self_upgrade_then_leak(self) -> None:
        finding = _finding(
            "job-a",
            "task-a",
            "I am independently supported",
            extra={"claim_support_status": "independently_supported"},
        )
        self.assertEqual(finding.claim_support_status, CLAIM_SUPPORT_WORKER_ASSERTED)
        self.assertFalse(is_admitted_for_shared_context(finding, for_job_id="job-b"))
        self.assertIsNone(maybe_admit_finding_as_gist(None, finding))


class CoordinatorOutlivesWorkersTests(unittest.TestCase):

    def test_failed_gate_does_not_enqueue_merge_or_ship(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("gate fail")
            parent = _parent(store, job.id)
            gate = Artifact(
                job_id=job.id,
                task_id=parent.id,
                type=ArtifactType.GATE,
                created_by="host",
                confidence=0.9,
                evidence=["gate"],
                payload={
                    "gate": "require_diff",
                    "passed": False,
                    "enqueue_subtasks": [
                        {"role": "merge", "instruction": "merge to main"},
                        {"role": "ship", "instruction": "ship the release"},
                    ],
                },
            )
            store.save_artifact(gate)
            created = store.maybe_enqueue_follow_ups_from_artifact(
                gate, parent_task_id=parent.id, created_by="worker-1"
            )
            self.assertEqual(created, [])
            self.assertIn(REASON_GATE_FAILED, _refused_reasons(store, job.id))

    def test_workers_completing_do_not_complete_the_job(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("coordinator remains")
            store.update_job_status(job.id, JobStatus.RUNNING)
            parent = Task(
                job_id=job.id,
                role="explore",
                instruction="root",
                status=TaskStatus.QUEUED,
                lease_owner="worker-1",
                lease_id="lease-1",
            )
            store.save_task(parent)
            store.update_task_status(
                parent, TaskStatus.COMPLETE, worker_id="worker-1", lease_id="lease-1"
            )
            self.assertEqual(store.get_job(job.id).status, JobStatus.RUNNING)
            refused = store.update_job_status(
                job.id, JobStatus.COMPLETE, actor="worker-1"
            )
            self.assertEqual(refused.status, JobStatus.RUNNING)
            reasons = [
                (event.get("payload") or {}).get("reason")
                for event in _events(store, job.id, "job.complete_refused")
            ]
            self.assertIn(REASON_WORKER_JOB_COMPLETE, reasons)
            completed = store.update_job_status(job.id, JobStatus.COMPLETE)
            self.assertEqual(completed.status, JobStatus.COMPLETE)


class HostReceiptsBeatWorkerClaimsTests(unittest.TestCase):
    def test_worker_shipped_claim_stays_worker_asserted_until_host_observation(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("receipts")
            parent = _parent(store, job.id)
            claim = Artifact(
                job_id=job.id,
                task_id=parent.id,
                type=ArtifactType.DECISION,
                created_by="worker",
                confidence=0.99,
                evidence=["I shipped it"],
                payload={
                    "decision": "shipped to pypi",
                    "why": "worker says so",
                    "shipped": True,
                    "claim_support_status": "independently_supported",
                },
            )
            store.save_artifact(claim)
            stored = store.list_artifacts(job.id)[0]
            self.assertEqual(
                infer_claim_support_status(stored), CLAIM_SUPPORT_WORKER_ASSERTED
            )
            self.assertEqual(
                delivery_claim_support_status(stored, store),
                CLAIM_SUPPORT_WORKER_ASSERTED,
            )
            first = record_host_observation(
                store,
                job.id,
                "shipped",
                evidence=["sha:abc123", "pypi:1.22.37"],
            )
            second = record_host_observation(
                store,
                job.id,
                "shipped",
                evidence=["sha:abc123", "pypi:1.22.37"],
            )
            self.assertTrue(second.get("idempotent"))
            self.assertEqual(first["fingerprint"], second["fingerprint"])
            self.assertTrue(host_observed_kind(store, job.id, "shipped"))
            self.assertEqual(
                delivery_claim_support_status(stored, store),
                CLAIM_SUPPORT_INDEPENDENT,
            )
            receipt = build_job_receipt(store, job.id)
            self.assertEqual(len(receipt["host_observations"]["observed"]), 1)
            self.assertEqual(len(receipt["host_observations"]["worker_claims"]), 1)


class OneWriterPerSubgraphTests(unittest.TestCase):

    def test_stale_task_map_does_not_hide_live_sibling_writer(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("stale map")
            root = Task(
                job_id=job.id,
                role="explore",
                instruction="root",
                status=TaskStatus.COMPLETE,
            )
            child_a = Task(
                job_id=job.id,
                role="review",
                instruction="review",
                status=TaskStatus.QUEUED,
                depends_on=[root.id],
            )
            child_b = Task(
                job_id=job.id,
                role="audit",
                instruction="audit",
                status=TaskStatus.QUEUED,
                depends_on=[root.id],
            )
            store.save_task(root)
            store.save_task(child_a)
            store.save_task(child_b)
            stale = {root.id: root, child_a.id: child_a, child_b.id: child_b}
            first = store.claim_task(child_a.id, "worker-1", lease_seconds=60)
            self.assertIsNotNone(first)
            second = store.claim_task(
                child_b.id, "worker-2", lease_seconds=60, task_map=stale
            )
            self.assertIsNone(second)
            reasons = [
                (event.get("payload") or {}).get("reason")
                for event in _events(store, job.id, "task.claim_refused")
            ]
            self.assertIn(REASON_SUBGRAPH_WRITER, reasons)


class DurableCompletionTests(unittest.TestCase):
    def _completion_fixture(self, backend, root):
        from puppetmaster.models import AgentRun, Task, TaskStatus, now_iso
        store = backend(root)
        job = store.create_job("durability regression")
        task = Task(job_id=job.id, role="explore", instruction="inspect",
                    status=TaskStatus.QUEUED)
        store.save_task(task)
        task = store.claim_task(task.id, "worker-test")
        run = AgentRun(job_id=job.id, task_id=task.id, role=task.role,
                       worker_id="worker-test", status=TaskStatus.COMPLETE,
                       completed_at=now_iso())
        return store, job, task, run

    def test_sqlite_intent_commits_after_recovery_scan(self):
        from dataclasses import replace
        from puppetmaster.models import TaskStatus
        from puppetmaster.sqlite_store import SQLiteSwarmStore

        with TemporaryDirectory() as tmp:
            store, job, task, run = self._completion_fixture(SQLiteSwarmStore, Path(tmp))
            task = replace(task, lease_expires_at="2000-01-01T00:00:00+00:00")
            store.save_task(task)
            publisher = SQLiteSwarmStore(Path(tmp))
            publisher.attach()
            publisher.busy_timeout_ms = 0
            original = store._atomic_recover_stale

            def interleaved(*args, **kwargs):
                with mock.patch.object(publisher, "reconcile_completions"):
                    publisher.complete_task(task, run, [], {"task_id": task.id})
                return original(*args, **kwargs)

            with mock.patch.object(store, "_atomic_recover_stale", side_effect=interleaved):
                self.assertEqual(store.recover_stale_tasks(job.id), [])
            self.assertFalse(any(event["event"] == "task.recovered"
                                 for event in store.read_events(job.id)))
            self.assertIsNone(store.claim_task(task.id, "other"))
            store.reconcile_completions(job.id)
            self.assertEqual(store.get_task_by_id(task.id).status, TaskStatus.COMPLETE)
            self.assertEqual(store.get_task_by_id(task.id).attempts, 1)

    def test_sqlite_intent_commits_before_claim_precheck(self):
        from dataclasses import replace
        from puppetmaster.sqlite_store import SQLiteSwarmStore

        for boundary in ("reclaim", "max_attempts", "dependency"):
            with self.subTest(boundary=boundary), TemporaryDirectory() as tmp:
                store, job, task, run = self._completion_fixture(SQLiteSwarmStore, Path(tmp))
                task = replace(task, lease_expires_at="2000-01-01T00:00:00+00:00")
                if boundary == "max_attempts":
                    task = replace(task, attempts=store.max_task_attempts)
                elif boundary == "dependency":
                    dependency = Task(job_id=job.id, role="explore", instruction="dependency",
                                      status=TaskStatus.QUEUED)
                    store.save_task(dependency)
                    task = replace(task, depends_on=[dependency.id])
                store.save_task(task)
                publisher = SQLiteSwarmStore(Path(tmp))
                publisher.attach()
                with mock.patch.object(publisher, "reconcile_completions"):
                    publisher.complete_task(task, run, [], {"task_id": task.id})
                self.assertIsNone(store.claim_task(task.id, "other"))
                self.assertEqual(store.get_task_by_id(task.id), task)
                store.reconcile_completions(job.id)
                store.reconcile_completions(job.id)
                completed = store.get_task_by_id(task.id)
                self.assertEqual(completed.status, TaskStatus.COMPLETE)
                self.assertEqual(completed.attempts, task.attempts)
                self.assertTrue(store._completion_records(job.id)[0]["done"])
                events = store.read_events_since(job.id, 0)
                self.assertEqual(sum(e["event"] == "worker.completed_task" for e in events), 1)

    def test_follow_up_save_failure_is_retried_without_adapter_rerun(self):
        from puppetmaster.models import AgentRun, Task, TaskStatus
        from puppetmaster.sqlite_store import SQLiteSwarmStore
        from puppetmaster.worker_runtime import WorkerRuntime

        for backend in (SwarmStore, SQLiteSwarmStore):
            with self.subTest(backend=backend.__name__), TemporaryDirectory() as tmp:
                store = backend(Path(tmp) / "state")
                job = store.create_job("durable completion")
                task = Task(job_id=job.id, role="explore", instruction="inspect",
                            status=TaskStatus.QUEUED)
                store.save_task(task)
                artifact = Artifact(
                    job_id=job.id, task_id=task.id, type=ArtifactType.FINDING,
                    created_by="worker-test", confidence=0.9, evidence=["test"],
                    payload={"claim": "follow up", "enqueue_subtasks": [
                        {"role": "review", "instruction": "review result"}]})
                run = AgentRun(job_id=job.id, task_id=task.id, role=task.role,
                               worker_id="worker-test", status=TaskStatus.COMPLETE)
                runtime = WorkerRuntime(store, job.id, task.role, "worker-test")
                with mock.patch("puppetmaster.worker_runtime.LocalWorker.run",
                                return_value=(run, [artifact])) as adapter:
                    with mock.patch.object(store, "enqueue_subtask", side_effect=OSError("disk")):
                        try:
                            runtime.run_once()
                        except OSError:
                            pass
                    store.recover_stale_tasks(job.id)
                    runtime.run_once()
                    self.assertEqual(adapter.call_count, 1)
                children = [t for t in store.list_tasks(job.id) if t.id != task.id]
                self.assertEqual(len(children), 1)
                self.assertEqual(store.get_task_by_id(task.id).status, TaskStatus.COMPLETE)
                events = [e for e in store.read_events(job.id)
                          if e["event"] == "worker.completed_task"]
                self.assertEqual(len(events), 1)


if __name__ == "__main__":
    unittest.main()
