"""Unit tests for OMP-style plan-then-cheap prewalk (no subprocess)."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster.adapters._prompts import (
    build_implement_prompt,
    with_prewalk_plan,
)
from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
from puppetmaster.prewalk import (
    IMPLEMENT_ROLE,
    PLAN_ROLE,
    PREWALK_PLAN_SECTION_HEADER,
    build_prewalk_specs,
    format_plan_artifacts_for_injection,
    inject_plan_into_prompt,
)
from puppetmaster.savings import collect_routing_records, summarize_routing
from puppetmaster.store import SwarmStore


class FormatPlanInjectionTests(unittest.TestCase):
    def test_formats_decision_artifact_objects(self) -> None:
        artifact = Artifact(
            job_id="j",
            task_id="t",
            type=ArtifactType.DECISION,
            created_by="plan",
            payload={
                "decision": "Add retry helper in client.py",
                "why": "Centralize backoff",
                "plan": [
                    "Create retry_with_backoff in client.py",
                    {"step": "Wire callers", "files": ["api.py", "cli.py"]},
                ],
                "files": ["client.py"],
            },
            confidence=0.9,
            evidence=["goal:retries"],
        )
        text = format_plan_artifacts_for_injection([artifact])
        self.assertIn("Decision: Add retry helper in client.py", text)
        self.assertIn("Why: Centralize backoff", text)
        self.assertIn("Plan steps:", text)
        self.assertIn("1. Create retry_with_backoff in client.py", text)
        self.assertIn("2. Wire callers [api.py, cli.py]", text)
        self.assertIn("Files: client.py", text)

    def test_formats_plan_typed_dict_and_steps_key(self) -> None:
        artifacts = [
            {
                "type": "plan",
                "payload": {
                    "steps": ["Touch a.py", "Test it"],
                    "notes": "Keep the change small",
                },
            }
        ]
        text = format_plan_artifacts_for_injection(artifacts)
        self.assertIn("1. Touch a.py", text)
        self.assertIn("2. Test it", text)
        self.assertIn("Notes: Keep the change small", text)

    def test_inject_plan_into_prompt_prepends_section(self) -> None:
        artifacts = [
            {
                "type": "decision",
                "payload": {"decision": "Ship it", "why": "Ready"},
            }
        ]
        prompt = inject_plan_into_prompt("Implement the goal", artifacts)
        self.assertTrue(prompt.startswith(PREWALK_PLAN_SECTION_HEADER))
        self.assertIn("Decision: Ship it", prompt)
        self.assertTrue(prompt.rstrip().endswith("Implement the goal"))


class WithPrewalkPlanTests(unittest.TestCase):
    def test_with_prewalk_plan_injects_decision_from_payload_artifacts(self) -> None:
        artifacts = [
            {
                "type": "decision",
                "payload": {
                    "decision": "Add retry helper in client.py",
                    "why": "Centralize backoff",
                    "plan": ["Create retry_with_backoff", "Wire callers"],
                },
            }
        ]
        specs = build_prewalk_specs("Add retries", cwd="/repo")
        implement_prompt = specs[1].payload["prompt"]
        task = Task(
            job_id="job-prewalk-1",
            role=IMPLEMENT_ROLE,
            instruction=specs[1].instruction,
            payload={
                "prewalk": True,
                "prewalk_artifacts": artifacts,
                "mode": "implement",
                "prompt": implement_prompt,
            },
        )
        assembled = build_implement_prompt(implement_prompt)
        result = with_prewalk_plan(assembled, task)
        self.assertIn("Decision: Add retry helper in client.py", result)
        self.assertIn("Why: Centralize backoff", result)
        self.assertIn("Create retry_with_backoff", result)
        self.assertNotIn("(Read this job's upstream plan", result)


class PrewalkMcpCommandTests(unittest.TestCase):
    def test_prewalk_command_builds_cli_argv(self) -> None:
        from puppetmaster.mcp_server import prewalk_command

        command = prewalk_command(
            {
                "goal": "Add a flag",
                "cwd": "/repo",
                "adapter": "hermes",
                "plan_adapter": "cursor",
                "verify_adapter": "local",
                "verify_model": "composer-2",
                "timeout_seconds": 600,
                "verify_timeout_seconds": 300,
                "allow_dirty": True,
            }
        )
        self.assertEqual(command[0], "prewalk")
        self.assertIn("Add a flag", command)
        self.assertIn("--adapter", command)
        self.assertIn("hermes", command)
        self.assertIn("--plan-adapter", command)
        self.assertIn("cursor", command)
        self.assertIn("--verify-adapter", command)
        self.assertIn("local", command)
        self.assertIn("--verify-model", command)
        self.assertIn("composer-2", command)
        self.assertIn("--allow-dirty", command)
        self.assertIn("--timeout-seconds", command)
        self.assertIn("600", command)
        self.assertIn("--verify-timeout-seconds", command)
        self.assertIn("300", command)


class PrewalkSavingsLedgerTests(unittest.TestCase):
    """Prewalk jobs stamp one ROUTING artifact per leg; savings must attribute
    quality plan spend and cheap implement savings without double-counting."""

    def test_prewalk_routing_legs_attribute_without_double_count(self) -> None:
        specs = build_prewalk_specs("Harden the retry path", cwd="/repo")
        self.assertEqual(len(specs), 3)
        plan_spec, implement_spec, _verify_spec = specs
        self.assertEqual(plan_spec.payload.get("routing_policy"), "quality")
        self.assertEqual(implement_spec.payload.get("routing_policy"), "cheap")

        # Distinct per-leg costs: plan deliberate spend must not offset or
        # inflate implement savings (and vice versa).
        plan_chosen = 0.12
        implement_chosen = 0.02
        implement_baseline = 0.10

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("prewalk: Harden the retry path")
            plan_task = Task(
                job_id=job.id,
                role=PLAN_ROLE,
                instruction=plan_spec.instruction,
                adapter=plan_spec.adapter,
                status=TaskStatus.COMPLETE,
                payload=dict(plan_spec.payload),
            )
            implement_task = Task(
                job_id=job.id,
                role=IMPLEMENT_ROLE,
                instruction=implement_spec.instruction,
                adapter=implement_spec.adapter,
                status=TaskStatus.COMPLETE,
                payload=dict(implement_spec.payload),
            )
            store.save_task(plan_task)
            store.save_task(implement_task)
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=plan_task.id,
                    type=ArtifactType.ROUTING,
                    created_by="router",
                    payload={
                        "model_id": "frontier/95",
                        "adapter": "cursor",
                        "policy": plan_spec.payload["routing_policy"],
                        "estimated_cost_usd": plan_chosen,
                        "baseline_cost_usd": plan_chosen,
                        "baseline_model_id": "frontier/95",
                    },
                    confidence=0.9,
                    evidence=["prewalk-plan"],
                )
            )
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=implement_task.id,
                    type=ArtifactType.ROUTING,
                    created_by="router",
                    payload={
                        "model_id": "cheap/40",
                        "adapter": "cursor",
                        "policy": implement_spec.payload["routing_policy"],
                        "estimated_cost_usd": implement_chosen,
                        "baseline_cost_usd": implement_baseline,
                        "baseline_model_id": "frontier/95",
                    },
                    confidence=0.9,
                    evidence=["prewalk-implement"],
                )
            )
            # Re-dispatch noise on implement must not double-count savings.
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=implement_task.id,
                    type=ArtifactType.ROUTING,
                    created_by="router",
                    payload={
                        "model_id": "cheap/40",
                        "adapter": "cursor",
                        "policy": "cheap",
                        "estimated_cost_usd": implement_chosen,
                        "baseline_cost_usd": implement_baseline,
                        "baseline_model_id": "frontier/95",
                    },
                    confidence=0.9,
                    evidence=["prewalk-implement-redispatch"],
                )
            )

            records, jobs, _heal = collect_routing_records([store])
            self.assertEqual(jobs, 1)
            self.assertEqual(len(records), 2)
            policies = sorted(r.policy for r in records)
            self.assertEqual(policies, ["cheap", "quality"])

            summary = summarize_routing(records)
            self.assertEqual(summary.tasks_total, 2)
            self.assertEqual(summary.deliberate_tasks, 1)
            self.assertAlmostEqual(
                summary.deliberate_spend_usd, plan_chosen, places=6
            )
            self.assertEqual(summary.cost_optimizing_tasks, 1)
            self.assertAlmostEqual(
                summary.saved_usd, implement_baseline - implement_chosen, places=6
            )
            self.assertAlmostEqual(summary.baseline_usd, implement_baseline, places=6)
            self.assertAlmostEqual(summary.chosen_usd, implement_chosen, places=6)
            # Plan spend is reported separately — never subtracted from savings.
            self.assertNotAlmostEqual(
                summary.saved_usd,
                (implement_baseline - implement_chosen) - plan_chosen,
                places=6,
            )

if __name__ == "__main__":
    unittest.main()
