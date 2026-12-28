"""Focused governance tests for routing recovery, pins, and escalation.

The suite is intentionally black-box at the orchestration seams: it proves the
authority and provenance a persisted task carries without depending on a live
model, provider credential, or CLI installation.
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional
from unittest import TestCase
from unittest.mock import patch

from puppetmaster.model_registry import ModelSpec, registry_digest, save_registry
from puppetmaster.models import AgentRun, Artifact, ArtifactType, Task, TaskStatus
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.platform_billing import BillingStatus
from puppetmaster.store import SwarmStore
from puppetmaster.workers import WorkerSpec


class RecoveryPinGovernanceTests(TestCase):
    def _assert_same_path(self, actual, expected) -> None:
        """Compare registry paths after resolving 8.3 / /private aliases."""
        actual_path = Path(actual)
        expected_path = Path(expected)
        if actual_path.exists() and expected_path.exists():
            self.assertTrue(
                os.path.samefile(actual_path, expected_path),
                f"{actual_path} is not the same file as {expected_path}",
            )
            return
        self.assertEqual(actual_path.resolve(), expected_path.resolve())

    @staticmethod
    def _store_job(root: str, goal: str = "govern routed work"):
        store = SwarmStore(Path(root) / ".puppetmaster")
        job = store.create_job(goal)
        return store, job

    @staticmethod
    def _model(
        model_id: str,
        capability: int,
        *,
        adapter: Optional[str] = None,
        enabled: bool = True,
        retired: bool = False,
        role_scores: Optional[dict[str, int]] = None,
    ) -> ModelSpec:
        resolved_adapter, wire_name = model_id.split("/", 1)
        resolved_adapter = adapter or resolved_adapter
        cards = {}
        for role, score in (role_scores or {}).items():
            cards[role] = {
                "capability": score,
                "sample_count": 8,
                "scale": "puppetmaster-capability-0-100",
                "scale_version": "v1",
                "last_calibrated": date.today().isoformat(),
                "provenance": {"source": "focused-test", "version": "v1"},
            }
        return ModelSpec(
            id=model_id,
            adapter=resolved_adapter,
            adapter_model_name=wire_name,
            capability_score=capability,
            input_per_mtok_usd=1.0,
            output_per_mtok_usd=1.0,
            billing="plan",
            enabled=enabled,
            retired=retired,
            retirement_reason="superseded" if retired else "",
            retirement_authority="user:test" if retired else "",
            role_scorecards=cards,
        )

    @staticmethod
    def _healthy(adapter: str, **_kwargs) -> BillingStatus:
        return BillingStatus(
            adapter=adapter,
            billing="plan",
            healthy=True,
            detail="focused test",
            evidence=[],
        )

    @staticmethod
    def _failure(job_id: str, task_id: str, failure: str, created_at: str) -> Artifact:
        return Artifact(
            job_id=job_id,
            task_id=task_id,
            type=ArtifactType.VERIFICATION,
            created_by="worker",
            payload={"check": "worker", "result": "blocked", "failure": failure},
            confidence=0.2,
            evidence=[failure],
            created_at=created_at,
        )

    def test_newest_failure_controls_recoverability_even_when_older_failure_was_soft(self) -> None:
        # Arrange
        with TemporaryDirectory() as root:
            store, job = self._store_job(root)
            old_soft_new_hard = Task(
                job_id=job.id,
                role="implement",
                instruction="first task",
                status=TaskStatus.FAILED,
            )
            old_hard_new_soft = Task(
                job_id=job.id,
                role="implement",
                instruction="second task",
                status=TaskStatus.FAILED,
            )
            artifacts = [
                self._failure(
                    job.id,
                    old_soft_new_hard.id,
                    "billing_or_quota",
                    "2026-08-22T00:00:00Z",
                ),
                self._failure(
                    job.id,
                    old_soft_new_hard.id,
                    "adapter_exception",
                    "2026-08-22T00:00:01Z",
                ),
                self._failure(
                    job.id,
                    old_hard_new_soft.id,
                    "adapter_exception",
                    "2026-08-22T00:00:00Z",
                ),
                self._failure(
                    job.id,
                    old_hard_new_soft.id,
                    "model_unavailable",
                    "2026-08-22T00:00:01Z",
                ),
            ]

            # Act
            recoverable = Orchestrator(store)._recoverable_failure_by_task(
                job, artifacts=artifacts
            )

            # Assert
            self.assertNotIn(old_soft_new_hard.id, recoverable)
            self.assertEqual(recoverable[old_hard_new_soft.id], "model_unavailable")

    def test_pin_retired_after_creation_is_blocked_before_adapter_invocation(self) -> None:
        # Arrange
        from puppetmaster.worker_runtime import WorkerRuntime

        with TemporaryDirectory() as root:
            registry_path = Path(root) / "models.json"
            enabled = self._model("cursor/current", 80)
            save_registry([enabled], registry_path)
            store, job = self._store_job(root)
            spec = WorkerSpec(
                role="implement",
                instruction="run only while authority remains live",
                adapter="cursor",
                payload={"model": "current", "registry_path": str(registry_path)},
            )
            with patch(
                "puppetmaster.platform_lock.is_adapter_enabled", return_value=True
            ):
                task = Orchestrator(store)._create_tasks(job, [spec])[0]
            save_registry(
                [replace(
                    enabled,
                    enabled=False,
                    retired=True,
                    retirement_reason="superseded",
                    retirement_authority="user:test",
                )],
                registry_path,
            )
            runtime = WorkerRuntime(
                store=store,
                job_id=job.id,
                role=task.role,
                worker_id="dispatch-guard",
            )
            completed_run = AgentRun(
                job_id=job.id,
                task_id=task.id,
                role=task.role,
                worker_id="dispatch-guard",
                status=TaskStatus.COMPLETE,
            )

            # Act
            with patch("puppetmaster.worker_runtime.LocalWorker") as worker:
                worker.return_value.run.return_value = (completed_run, [])
                self.assertTrue(runtime.run_once())

            # Assert
            worker.assert_not_called()
            self.assertEqual(store.get_task_by_id(task.id).status, TaskStatus.FAILED)
            failures = [
                event
                for event in store.read_events(job.id)
                if event["event"] == "worker.failed_task"
            ]
            self.assertTrue(failures)
            detail = str(failures[-1]["payload"]).lower()
            self.assertTrue("retir" in detail or "registry" in detail)

    def test_enabled_legacy_model_only_pin_is_canonicalized_before_dispatch(self) -> None:
        # Arrange
        from puppetmaster.worker_runtime import WorkerRuntime

        with TemporaryDirectory() as root:
            registry_path = Path(root) / "models.json"
            models = [self._model("cursor/current", 80)]
            save_registry(models, registry_path)
            from puppetmaster.model_registry import load_registry
            models = load_registry(registry_path)
            store, job = self._store_job(root)
            task = Task(
                job_id=job.id,
                role="implement",
                instruction="dispatch a legacy persisted pin",
                adapter="cursor",
                status=TaskStatus.QUEUED,
                payload={
                    "model": "current",
                    "auto_route": False,
                    "registry_path": str(registry_path),
                    "registry_digest": registry_digest(models),
                },
            )
            store.save_task(task)
            runtime = WorkerRuntime(
                store=store,
                job_id=job.id,
                role=task.role,
                worker_id="legacy-dispatch-guard",
            )
            completed_run = AgentRun(
                job_id=job.id,
                task_id=task.id,
                role=task.role,
                worker_id="legacy-dispatch-guard",
                status=TaskStatus.COMPLETE,
            )

            # Act
            with patch.dict(
                "os.environ", {"PUPPETMASTER_MODELS_PATH": str(registry_path)}
            ), patch("puppetmaster.worker_runtime.LocalWorker") as worker:
                worker.return_value.run.return_value = (completed_run, [])
                self.assertTrue(runtime.run_once())

            # Assert
            worker.assert_called_once()
            dispatched = worker.return_value.run.call_args.args[0]
            self.assertEqual(dispatched.payload["pinned_model"], "cursor/current")
            self.assertEqual(dispatched.payload["router_model_id"], "cursor/current")
            self._assert_same_path(dispatched.payload["registry_path"], registry_path)
            self.assertEqual(
                dispatched.payload["registry_digest"], registry_digest(models)
            )
            persisted = store.get_task_by_id(task.id)
            self.assertEqual(persisted.status, TaskStatus.COMPLETE)
            self.assertEqual(persisted.payload["pinned_model"], "cursor/current")
            self.assertEqual(
                persisted.payload["registry_digest"], registry_digest(models)
            )

    def test_fallback_uses_task_registry_authority_and_records_source_model(self) -> None:
        # Arrange
        with TemporaryDirectory() as root:
            registry_path = Path(root) / "override-models.json"
            models = [
                self._model("cursor/failed", 70),
                self._model("claude-code/recovery", 90),
            ]
            save_registry(models, registry_path)
            store, job = self._store_job(root)
            task = Task(
                job_id=job.id,
                role="implement",
                instruction="recover the task",
                adapter="cursor",
                status=TaskStatus.FAILED,
                payload={
                    "auto_route": True,
                    "model": "failed",
                    "router_model_id": "cursor/failed",
                    "registry_path": str(registry_path),
                    "registry_digest": registry_digest(models),
                },
            )
            store.save_task(task)
            store.save_artifact(
                self._failure(
                    job.id,
                    task.id,
                    "billing_or_quota",
                    "2026-08-22T00:00:00Z",
                )
            )

            # Act
            with patch(
                "puppetmaster.model_registry.default_registry_path",
                side_effect=AssertionError("fallback consulted ambient registry"),
            ), patch(
                "puppetmaster.platform_billing.detect_adapter_billing_cached",
                side_effect=self._healthy,
            ), patch(
                "puppetmaster.platform_lock.is_adapter_enabled", return_value=True
            ), patch(
                "puppetmaster.preflight.adapter_cli_present", return_value=True
            ):
                rerouted = Orchestrator(store)._reroute_recoverable_failures(job)

            # Assert
            self.assertEqual(rerouted, 1)
            updated = store.get_task_by_id(task.id)
            self.assertEqual(updated.payload["router_model_id"], "claude-code/recovery")
            self.assertEqual(updated.payload["fallback_from_model"], "cursor/failed")
            self._assert_same_path(updated.payload["registry_path"], registry_path)
            self.assertEqual(updated.payload["registry_digest"], registry_digest(models))
            artifacts = [
                artifact
                for artifact in store.list_artifacts(job.id)
                if artifact.created_by == "router-fallback"
            ]
            self.assertEqual(artifacts[-1].payload["fallback_from_model"], "cursor/failed")


if __name__ == "__main__":  # pragma: no cover
    import unittest

    unittest.main()
