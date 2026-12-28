"""Harden: openai-codex *-pro remap, refuse openai-api, 400 => FAILED, alerts body."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock


class CodexProRemapTests(unittest.TestCase):

    def test_agentic_pin_remaps_pro_keeps_reasoning_effort(self) -> None:
        from puppetmaster.model_registry import ModelSpec, apply_agentic_model_pin

        registry = [
            ModelSpec(
                id="agentic/openai-codex/gpt-5.6-luna",
                adapter="agentic",
                adapter_model_name="gpt-5.6-luna",
                enabled=True,
                payload_defaults={"provider": "openai-codex"},
            )
        ]
        stamped = apply_agentic_model_pin(
            {"mode": "implement", "reasoning_effort": "max"},
            "gpt-5.6-luna-pro",
            registry=registry,
        )
        self.assertEqual(stamped["model"], "gpt-5.6-luna")
        self.assertEqual(stamped["provider"], "openai-codex")
        self.assertEqual(stamped["reasoning_effort"], "max")
        self.assertEqual(stamped.get("codex_pro_remapped_from"), "gpt-5.6-luna-pro")

    def test_agentic_pin_refuses_openai_api_for_gpt56(self) -> None:
        from puppetmaster.model_registry import ModelSpec, apply_agentic_model_pin

        registry = [
            ModelSpec(
                id="agentic/gpt-5.6-luna",
                adapter="agentic",
                adapter_model_name="gpt-5.6-luna",
                enabled=True,
                payload_defaults={"provider": "openai-api"},
            )
        ]
        stamped = apply_agentic_model_pin(
            {"mode": "implement", "reasoning_effort": "max"},
            "gpt-5.6-luna",
            registry=registry,
        )
        self.assertEqual(stamped["provider"], "openai-codex")
        self.assertEqual(stamped["model"], "gpt-5.6-luna")
        self.assertEqual(stamped["reasoning_effort"], "max")


class FailedVerificationStatusTests(unittest.TestCase):
    def test_http_400_verification_marks_task_failed(self) -> None:
        from puppetmaster.models import (
            AgentRun,
            Artifact,
            ArtifactType,
            JobStatus,
            Task,
            TaskStatus,
        )
        from puppetmaster.store import SwarmStore
        from puppetmaster.worker_runtime import WorkerRuntime

        body = (
            '{"detail":"The \'gpt-5.6-luna-pro\' model is not supported when '
            'using Codex with a ChatGPT account."}'
        )
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("harden")
            store.update_job_status(job.id, JobStatus.RUNNING)
            task = Task(
                job_id=job.id,
                role="implement",
                instruction="do",
                adapter="agentic",
                status=TaskStatus.QUEUED,
            )
            store.save_task(task)

            class _FakeWorker:
                def __init__(self, role, worker_id=None):
                    self.role = role

                def run(self, t, goal):
                    run = AgentRun(
                        job_id=t.job_id,
                        task_id=t.id,
                        role=t.role,
                        worker_id="w",
                        status=TaskStatus.COMPLETE,
                    )
                    art = Artifact(
                        job_id=t.job_id,
                        task_id=t.id,
                        type=ArtifactType.VERIFICATION,
                        created_by="w",
                        confidence=0.55,
                        evidence=["adapter:agentic", "http_status:400"],
                        payload={
                            "check": "x",
                            "result": "failed",
                            "failure": "unknown",
                            "http_status": 400,
                            "provider_reason": "http_status:400",
                            "stderr": body,
                            "provider_body": body,
                            "execution_status": "failed",
                        },
                    )
                    return run, [art]

            runtime = WorkerRuntime(
                store=store, job_id=job.id, role="implement", worker_id="w"
            )
            with mock.patch("puppetmaster.worker_runtime.LocalWorker", _FakeWorker):
                runtime.run_once()
            self.assertEqual(store.get_task_by_id(task.id).status, TaskStatus.FAILED)


class AlertsBodyExcerptTests(unittest.TestCase):
    def test_alerts_include_provider_body_excerpt(self) -> None:
        from puppetmaster.models import Artifact, ArtifactType
        from puppetmaster.stitcher import Stitcher

        body = (
            '{"detail":"The \'gpt-5.6-luna-pro\' model is not supported when '
            'using Codex with a ChatGPT account."}'
        )
        art = Artifact(
            job_id="j",
            task_id="t",
            type=ArtifactType.VERIFICATION,
            created_by="w",
            confidence=0.55,
            evidence=["adapter:agentic"],
            payload={
                "check": "x",
                "result": "failed",
                "failure": "model_unavailable",
                "adapter": "agentic",
                "http_status": 400,
                "provider_body": body,
                "stderr": body,
            },
        )
        summary = Stitcher(None)._render_summary("T", "goal", [art], [])
        self.assertIn("## Alerts (action required)", summary)
        self.assertIn("provider_body:", summary)
        self.assertIn("gpt-5.6-luna-pro", summary)
        self.assertIn("not supported", summary)


class AgenticResolveProviderTests(unittest.TestCase):

    def test_resolve_provider_keeps_exact_openai_identity(self) -> None:
        from puppetmaster.adapters.agentic import AgenticAdapter
        from puppetmaster.models import Task

        adapter = AgenticAdapter()
        for provider, pinned in (
            ("openai", "agentic/openai/gpt-5-6-sol"),
            ("openai-api", "agentic/openai-api/gpt-5-6-sol"),
        ):
            task = Task(
                job_id="j",
                id="t",
                role="analyze",
                instruction="x",
                adapter="agentic",
                payload={
                    "provider": provider,
                    "model": "gpt-5.6-sol",
                    "pinned_model": pinned,
                    "router_model_id": pinned,
                },
            )
            self.assertEqual(adapter._resolve_provider(task), provider)



if __name__ == "__main__":
    unittest.main()
