from __future__ import annotations

import os
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from puppetmaster.cli.helpers import artifact_feed_since
from puppetmaster.cli.commands_jobs import read_job_state
from puppetmaster.cli import main as cli_main
from puppetmaster.cost import price_job
from puppetmaster.models import Artifact, ArtifactType, JobStatus, Task
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.adapters._streaming import run_streamed_subprocess
from puppetmaster import mcp_server
from puppetmaster.model_registry import starter_registry
from puppetmaster.receipt import build_job_receipt
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.workers import WorkerSpec


class LaunchIdentityContractTests(unittest.TestCase):

    def test_concurrent_retries_converge_on_one_job_in_both_stores(self) -> None:
        for store_type in (SwarmStore, SQLiteSwarmStore):
            with self.subTest(store=store_type.__name__), tempfile.TemporaryDirectory() as tmp:
                store = store_type(Path(tmp))
                # Exercise the launch-key transaction, not the independent
                # first-open WAL initialization contract.
                store.init()
                with ThreadPoolExecutor(max_workers=4) as pool:
                    jobs = list(
                        pool.map(
                            lambda _: store.create_job("concurrent", launch_key="same-key"),
                            range(4),
                        )
                    )
                self.assertEqual({job.id for job in jobs}, {jobs[0].id})

    def test_orchestrator_retry_returns_existing_job_without_redispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp))
            store.init()
            orchestrator = Orchestrator(store)
            specs = [WorkerSpec(role="analysis", instruction="inspect", adapter="local")]
            with patch.object(orchestrator, "_run_workers") as run_workers:
                first = orchestrator.run("goal", specs=specs, launch_key="retry-key")
                second = orchestrator.run("goal", specs=specs, launch_key="retry-key")
            self.assertEqual(first.job.id, second.job.id)
            self.assertEqual(run_workers.call_count, 1)
            self.assertEqual(len(store.list_tasks(first.job.id)), 1)


class OperatorContractTests(unittest.TestCase):

    def test_cost_drift_uses_tokens_and_nominal_cost_for_plan_models(self) -> None:
        task_id = "task_cost"
        artifacts = [
            Artifact(
                job_id="job_cost",
                task_id=task_id,
                type=ArtifactType.ROUTING,
                created_by="router",
                confidence=1.0,
                evidence=["route"],
                payload={
                    "model_id": "codex/gpt-5-6-luna",
                    "adapter": "codex",
                    "policy": "balanced",
                    "estimated_tokens_in": 100,
                    "estimated_tokens_out": 100,
                    "estimated_cost_usd": 0.0,
                    "nominal_cost_usd": 0.01,
                },
            ),
            Artifact(
                job_id="job_cost",
                task_id=task_id,
                type=ArtifactType.VERIFICATION,
                created_by="worker",
                confidence=1.0,
                evidence=["usage"],
                payload={
                    "model": "gpt-5.6-luna",
                    "check": "usage",
                    "result": "passed",
                    "tokens_in": 1000,
                    "tokens_out": 1000,
                    "tokens_estimated": False,
                },
            ),
        ]
        priced = price_job(artifacts, starter_registry())
        self.assertEqual(priced.route_estimated_tokens, 200)
        self.assertEqual(priced.measured_usage_tokens, 2000)
        self.assertEqual(priced.token_estimate_drift_ratio, 10.0)
        self.assertGreater(priced.nominal_usage_cost_usd, 0.0)
        self.assertIsNotNone(priced.nominal_cost_drift_ratio)

        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp))
            store.init()
            job = store.create_job("cost")
            task = Task(job_id=job.id, id=task_id, role="cost", instruction="measure")
            store.save_task(task)
            for artifact in artifacts:
                store.save_artifact(
                    Artifact(
                        job_id=job.id,
                        task_id=artifact.task_id,
                        type=artifact.type,
                        created_by=artifact.created_by,
                        confidence=artifact.confidence,
                        evidence=artifact.evidence,
                        payload=artifact.payload,
                    )
                )
            receipt = build_job_receipt(store, job.id)
            self.assertEqual(receipt["estimate_drift"]["token_ratio"], 10.0)

    def test_streamed_output_budget_is_a_real_hard_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = Task(job_id="job_budget", role="test", instruction="emit")
            completed = run_streamed_subprocess(
                command=[
                    sys.executable,
                    "-c",
                    "import sys,time; print('x'*4096); sys.stdout.flush(); time.sleep(5)",
                ],
                env=os.environ.copy(),
                task=task,
                sidecar_name="budget",
                timeout_seconds=10,
                cwd=tmp,
                max_output_bytes=128,
            )
            self.assertTrue(completed.output_limit_hit)
            self.assertIn("max_output_bytes exceeded", completed.stderr)

    def test_cli_await_rejects_terminal_empty_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp))
            store.init()
            job = store.create_job("empty")
            store.update_job_status(job.id, JobStatus.COMPLETE)
            rc = cli_main(
                [
                    "--state-dir",
                    str(store.root),
                    "--backend",
                    "sqlite",
                    "await",
                    job.id,
                    "--timeout-seconds",
                    "0.1",
                ]
            )
            self.assertEqual(rc, 1)

    def test_read_job_state_reports_the_post_reaper_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp))
            store.init()
            job = store.create_job("liveness")
            store.update_job_status(job.id, JobStatus.RUNNING)
            with patch(
                "puppetmaster.cli.commands_jobs._reap_quietly",
                side_effect=lambda target: target.update_job_status(
                    job.id, JobStatus.STALLED
                ),
            ):
                state = read_job_state(store, job.id)
            self.assertTrue(state["terminal"])
            self.assertEqual(state["status"], "stalled")

    def test_analysis_worker_diff_fails_the_orchestration_postcondition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp))
            store.init()
            job = store.create_job("analysis")
            task = Task(job_id=job.id, role="analysis", instruction="inspect")
            store.save_task(task)
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task.id,
                    type=ArtifactType.VERIFICATION,
                    created_by="worker",
                    confidence=1.0,
                    evidence=["snapshot"],
                    payload={
                        "check": "snapshot",
                        "result": "passed",
                        "baseline_diff_present": True,
                        "worker_diff_present": True,
                    },
                )
            )
            orchestrator = Orchestrator(store)
            orchestrator._enforce_analysis_no_worker_diff(job, [task])
            blocked = [
                artifact
                for artifact in store.list_artifacts(job.id)
                if (artifact.payload or {}).get("failure") == "analysis_worker_diff"
            ]
            self.assertEqual(len(blocked), 1)
            self.assertEqual(orchestrator._final_job_status(job), JobStatus.FAILED)

    def test_duplicate_legacy_roles_warn_before_mcp_handoff(self) -> None:
        response = {
            "content": [{"type": "text", "text": '{"job_id":"job_x"}'}],
            "isError": False,
        }
        with patch.object(
            mcp_server, "_platform_lock_preflight", return_value=None
        ), patch.object(
            mcp_server, "write_generated_swarm_config", return_value=Path("config.json")
        ), patch.object(mcp_server, "start_cli", return_value=response):
            result = mcp_server.start_swarm(
                {
                    "goal": "same goal",
                    "roles": ["explore", "review"],
                    "adapter": "local",
                }
            )
        body = json.loads(result["content"][0]["text"])
        self.assertEqual(body["warnings"][0]["kind"], "duplicate_legacy_roles")
        self.assertEqual(body["warnings"][0]["fan_out_multiplier"], 2)

    def test_filtered_refs_advance_cursor_without_payload_bodies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp))
            store.init()
            job = store.create_job("feed")
            task = Task(job_id=job.id, role="analysis", instruction="inspect")
            store.save_task(task)
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task.id,
                    type=ArtifactType.FINDING,
                    created_by="test",
                    payload={"claim": "claim", "large": "x" * 500},
                    confidence=0.9,
                    evidence=["test:file.py:1"],
                )
            )
            items, cursor = artifact_feed_since(
                store,
                job.id,
                refs=True,
                include_types=["finding"],
                max_bytes=4096,
            )
            self.assertGreater(cursor, 0)
            self.assertEqual(len(items), 1)
            self.assertNotIn("large", items[0]["artifact"])

            bounded, bounded_cursor = artifact_feed_since(
                store,
                job.id,
                refs=False,
                max_bytes=256,
            )
            self.assertEqual(bounded_cursor, cursor)
            self.assertLessEqual(
                len(json.dumps(bounded, separators=(",", ":")).encode("utf-8")),
                256,
            )
            self.assertTrue(bounded[0]["artifact"]["payload_omitted"])

            for limit, count in ((1, 1), (0, 0), (-1, 0)):
                limited, limited_cursor = artifact_feed_since(store, job.id, limit=limit)
                self.assertEqual((len(limited), limited_cursor), (count, cursor))


if __name__ == "__main__":
    unittest.main()
