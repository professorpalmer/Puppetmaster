"""Focused adversarial contract for objective, epoch-aware routing audit.

These tests intentionally exercise only TASK-006.  They preserve the public
legacy ``TaskAuditRecord`` construction shape while requiring newly collected
evidence to remain attributable and qualified before it affects routing.
"""
from __future__ import annotations

import os
import sys
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation


def _legacy_record(model_id: str, *, role: str = "implement", **overrides):
    from puppetmaster.audit import TaskAuditRecord

    values = {
        "model_id": model_id,
        "adapter": "cursor",
        "capability_needed": 60,
        "est_cost_usd": 0.01,
        "confidence": 0.9,
        "escalated": False,
        "escalated_from": None,
        "fell_back": False,
        "role": role,
    }
    values.update(overrides)
    return TaskAuditRecord(**values)


def _save_routed_task_with_reroute(*, reroute_created_by: str, reroute_payload: dict):
    from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
    from puppetmaster.store import SwarmStore

    root = TemporaryDirectory()
    store = SwarmStore(Path(root.name) / ".puppetmaster")
    store.init()
    job = store.create_job("attribute the rejected model")
    task = Task(
        job_id=job.id,
        role="review",
        instruction="review the patch",
        adapter="cursor",
        status=TaskStatus.COMPLETE,
        payload={
            "router_model_id": "cursor/strong",
            "router_capability_needed": 70,
            "router_estimated_cost_usd": 0.02,
        },
    )
    store.save_task(task)
    store.save_artifact(
        Artifact(
            job_id=job.id,
            task_id=task.id,
            type=ArtifactType.ROUTING,
            created_by="router",
            payload={
                "model_id": "cursor/weak",
                "adapter": "cursor",
                "policy": "balanced",
                "capability_needed": 60,
            },
            confidence=0.9,
            evidence=["role:review"],
            created_at="2026-08-22T12:00:00Z",
        )
    )
    store.save_artifact(
        Artifact(
            job_id=job.id,
            task_id=task.id,
            type=ArtifactType.ROUTING,
            created_by=reroute_created_by,
            payload={
                "model_id": "cursor/strong",
                "adapter": "cursor",
                "policy": "balanced",
                **reroute_payload,
            },
            confidence=0.9,
            evidence=["rerouted"],
            created_at="2026-08-22T12:01:00Z",
        )
    )
    store.save_artifact(
        Artifact(
            job_id=job.id,
            task_id=task.id,
            type=ArtifactType.VERIFICATION,
            created_by="strong-worker",
            payload={"check": "review", "result": "passed"},
            confidence=0.95,
            evidence=["test"],
            created_at="2026-08-22T12:02:00Z",
        )
    )
    return root, store


def _objective_record(*, role: str, passed: bool, **epoch):
    return _legacy_record(
        "cursor/model",
        role=role,
        confidence=0.99,
        verification_result="passed",
        gate_passed=passed,
        predicted_quality=0.95,
        objective_quality=1.0 if passed else 0.0,
        objective_passed=passed,
        **epoch,
    )



class RoutingAuditQualityTests(unittest.TestCase):
    def test_ordinary_fallback_is_attributed_to_the_rejected_model(self) -> None:
        from puppetmaster.audit import build_audit_report, collect_records

        root, store = _save_routed_task_with_reroute(
            reroute_created_by="router-fallback",
            reroute_payload={
                "fallback_from_model": "cursor/weak",
                "fallback_reason": "model_unavailable",
            },
        )
        try:
            records, _ = collect_records(store)
            report = build_audit_report(
                records, {"cursor/weak": 55, "cursor/strong": 85}
            )
            self.assertEqual(records[0].fallback_from, "cursor/weak")
            weak = next(model for model in report.models if model.model_id == "cursor/weak")
            self.assertEqual(weak.fell_back_away, 1)
        finally:
            root.cleanup()

    def test_two_step_review_escalation_attributes_every_rejected_model(self) -> None:
        from puppetmaster.audit import build_audit_report, collect_records
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("retain every review escalation hop")
            task = Task(
                job_id=job.id,
                role="review",
                instruction="review through multiple producers",
                adapter="cursor",
                status=TaskStatus.COMPLETE,
                payload={"router_model_id": "cursor/strong"},
            )
            store.save_task(task)
            epoch = {
                "registry_digest": "registry-a",
                "classifier_version": "classifier-a",
                "taxonomy_version": "taxonomy-a",
                "adapter_version": "cursor-a",
            }
            events = (
                (
                    ArtifactType.ROUTING,
                    "router",
                    "2026-08-22T13:00:00Z",
                    {
                        "model_id": "cursor/weak",
                        "adapter": "cursor",
                        "policy": "balanced",
                        **epoch,
                    },
                ),
                (
                    ArtifactType.GATE,
                    "review-gate",
                    "2026-08-22T13:00:10Z",
                    {
                        "gate": "review",
                        "passed": False,
                        "review_status": "completed",
                        "objective_score": 0.0,
                        "evaluator_revision": "review-v2",
                    },
                ),
                (
                    ArtifactType.ROUTING,
                    "router-review-escalation",
                    "2026-08-22T13:00:20Z",
                    {
                        "model_id": "cursor/mid",
                        "adapter": "cursor",
                        "policy": "quality",
                        "review_escalated_from_model": "cursor/weak",
                        **epoch,
                    },
                ),
                (
                    ArtifactType.GATE,
                    "review-gate",
                    "2026-08-22T13:00:30Z",
                    {
                        "gate": "review",
                        "passed": False,
                        "review_status": "completed",
                        "objective_score": 0.0,
                        "evaluator_revision": "review-v2",
                    },
                ),
                (
                    ArtifactType.ROUTING,
                    "router-review-escalation",
                    "2026-08-22T13:00:40Z",
                    {
                        "model_id": "cursor/strong",
                        "adapter": "cursor",
                        "policy": "quality",
                        "review_escalated_from_model": "cursor/mid",
                        **epoch,
                    },
                ),
                (
                    ArtifactType.GATE,
                    "review-gate",
                    "2026-08-22T13:00:50Z",
                    {
                        "gate": "review",
                        "passed": True,
                        "review_status": "completed",
                        "objective_score": 1.0,
                        "evaluator_revision": "review-v2",
                    },
                ),
            )
            for artifact_type, created_by, created_at, payload in events:
                store.save_artifact(
                    Artifact(
                        job_id=job.id,
                        task_id=task.id,
                        type=artifact_type,
                        created_by=created_by,
                        payload=payload,
                        confidence=1.0,
                        evidence=[created_by],
                        created_at=created_at,
                    )
                )
            records, _ = collect_records(store)
            report = build_audit_report(
                records,
                {"cursor/weak": 50, "cursor/mid": 65, "cursor/strong": 85},
            )
        by_model = {model.model_id: model for model in report.models}
        self.assertEqual(by_model["cursor/weak"].review_escalated_away, 1)
        self.assertEqual(by_model["cursor/mid"].review_escalated_away, 1)
        self.assertEqual(by_model["cursor/strong"].review_escalated_away, 0)
        self.assertEqual(by_model["cursor/weak"].runs_with_objective_outcomes, 1)
        self.assertEqual(by_model["cursor/mid"].runs_with_objective_outcomes, 1)
        self.assertEqual(by_model["cursor/strong"].runs_with_objective_outcomes, 1)

    def test_objective_failures_drive_only_the_underperforming_role_recommendation(self) -> None:
        from puppetmaster.audit import build_audit_report

        epoch = {
            "registry_digest": "registry-a",
            "taxonomy_version": "taxonomy-a",
            "adapter_version": "cursor-a",
            "evaluator_revision": "eval-a",
            "evaluated_at": "2026-08-22T12:00:00Z",
        }
        records = [
            *[_objective_record(role="audit", passed=False, **epoch) for _ in range(5)],
            *[_objective_record(role="implement", passed=True, **epoch) for _ in range(5)],
        ]
        report = build_audit_report(records, {"cursor/model": 80}, min_sample=5)
        model = next(item for item in report.models if item.model_id == "cursor/model")
        self.assertEqual(model.runs_with_objective_outcomes, 10)
        self.assertAlmostEqual(model.objective_pass_rate, 0.5)
        self.assertAlmostEqual(model.mean_predicted_quality, 0.95)
        self.assertAlmostEqual(model.mean_objective_quality, 0.5)
        self.assertIsNone(model.suggested_score)
        self.assertEqual(report.suggestions, [])
        self.assertEqual([item["role"] for item in report.role_scorecard_suggestions], ["audit"])
        self.assertEqual(report.role_scorecard_suggestions[0]["model_id"], "cursor/model")

    def test_swebench_card_producer_emits_qualified_routing_authority(self) -> None:
        from puppetmaster.model_registry import ModelSpec
        from puppetmaster.scorecards import (
            effective_capability_score,
            import_community_baseline,
        )
        from puppetmaster.swebench_baseline import (
            RegistryModelMapping,
            build_swebench_bash_only_bundle,
        )

        rows = []
        for index, resolved in enumerate((20.0, 40.0, 60.0, 80.0, 90.0), start=1):
            rows.append(
                {
                    "agent": "mini-SWE-agent",
                    "name": f"Model {index}",
                    "model_display": f"Model {index}",
                    "mini-swe-agent_version": "2.0.0",
                    "resolved": resolved,
                    "date": date.today().isoformat(),
                    "per_instance_details": {
                        f"task-{index}-{sample}": {"resolved": sample % 2 == 0}
                        for sample in range(10)
                    },
                }
            )
        bundle = build_swebench_bash_only_bundle(
            {"leaderboards": [{"name": "bash-only", "results": rows}]},
            mappings=[
                RegistryModelMapping(
                    "codex/model-3", "codex", "model-3", "Model 3"
                )
            ],
            source_revision="abc123",
            published=date.today().isoformat(),
        )
        spec = ModelSpec(
            id="codex/model-3",
            adapter="codex",
            adapter_model_name="model-3",
            capability_score=97,
        )
        imported, _ = import_community_baseline([spec], bundle)
        card = imported[0].role_scorecards["implement"]
        effective = effective_capability_score(imported[0], "implement")
        self.assertEqual(card["scale"], "puppetmaster-capability-0-100")
        self.assertTrue(card["scale_version"])
        self.assertEqual(card["provenance"]["source"], "community_benchmark")
        self.assertTrue(card["provenance"]["version"])
        self.assertEqual(effective, card["capability"])


if __name__ == "__main__":
    unittest.main()
