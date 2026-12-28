"""Portable working-set cache v1 (index sidecar + instruction-aware reuse)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Optional
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import unittest

from puppetmaster.adapters._prompts import build_implement_prompt, with_prewalk_plan
from puppetmaster.job_brief import write_job_brief
from puppetmaster.models import (
    Artifact,
    ArtifactType,
    JobStatus,
    Task,
    TaskStatus,
)
from puppetmaster.prewalk import IMPLEMENT_ROLE, PREWALK_PLAN_SECTION_HEADER
from puppetmaster.store import SwarmStore
from puppetmaster.validation import validation_status_of
from puppetmaster.working_set import (
    ARTIFACT_INDEX_FILENAME,
    maybe_reuse_artifacts,
    reuse_fingerprint,
    stamp_fresh_validation,
)


INSTRUCTION = "Find the retry bug in src/a.py"



def _git_init_with_file(root: Path, rel: str, content: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", rel], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _analysis_payload(cwd: Path, *, extra: Optional[dict] = None) -> dict:
    payload: dict[str, Any] = {
        "cwd": str(cwd),
        "source_scope": ["src/a.py"],
        "read_only": True,
    }
    if extra:
        payload.update(extra)
    return payload


def _finding(
    job_id: str,
    task_id: str,
    claim: str,
    *,
    details: Optional[str] = None,
    validation: Optional[dict[str, Any]] = None,
) -> Artifact:
    payload: dict[str, Any] = {"claim": claim}
    if details is not None:
        payload["details"] = details
    if validation is not None:
        payload["validation"] = validation
    return Artifact(
        job_id=job_id,
        task_id=task_id,
        type=ArtifactType.FINDING,
        created_by="test",
        payload=payload,
        confidence=0.9,
        evidence=["src/a.py"],
    )


class ArtifactIndexTests(unittest.TestCase):

    def test_write_job_brief_does_not_wipe_existing_index(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("print(1)\n", encoding="utf-8")
            job_dir = root / "jobs" / "job-1"
            job_dir.mkdir(parents=True)
            index_path = job_dir / ARTIFACT_INDEX_FILENAME
            index_path.write_text(
                json.dumps({"artifacts": [{"id": "keep-me"}]}) + "\n",
                encoding="utf-8",
            )
            with mock.patch(
                "puppetmaster.codegraph.codegraph_context",
                return_value="",
            ):
                write_job_brief(job_dir, "goal", root)
            payload = json.loads(index_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["artifacts"][0]["id"], "keep-me")



class MaybeReuseTests(unittest.TestCase):
    def _seed_labeled_finding(self, store, root: Path, instruction: str):
        job = store.create_job(instruction)
        store.update_job_status(job.id, JobStatus.RUNNING)
        source_task = Task(
            job_id=job.id,
            role="explore",
            instruction=instruction,
            status=TaskStatus.COMPLETE,
            payload=_analysis_payload(root),
        )
        store.save_task(source_task)
        finding = _finding(job.id, source_task.id, "retry is missing")
        stamped = stamp_fresh_validation(source_task, [finding])
        self.assertTrue(stamped[0].payload.get("validation"))
        store.save_artifact(stamped[0])
        return job, source_task, stamped[0]

    def test_external_effects_reject_valid_hit_before_fingerprinting(self) -> None:
        signals = [
            {"side_effecting": True}, {"allow_browser": True},
            {"toolsets": "file, browser, web"},
            {"toolsets": ["browser"]}, {"toolsets": {"browser": True}},
        ]
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _git_init_with_file(root, "src/a.py", "alpha\n")
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job, _, _ = self._seed_labeled_finding(store, root, INSTRUCTION)
            for signal in signals:
                with self.subTest(signal=signal):
                    task = Task(job_id=job.id, role="explore", instruction=INSTRUCTION,
                                payload=_analysis_payload(root, extra=signal))
                    self.assertTrue(store.lookup_artifacts_by_validation_fingerprint(
                        reuse_fingerprint(task), job_ids=[job.id]))
                    with mock.patch("puppetmaster.working_set.reuse_fingerprint") as fp:
                        self.assertEqual(maybe_reuse_artifacts(store, task), [])
                        fp.assert_not_called()

    def test_different_instruction_does_not_skip(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _git_init_with_file(root, "src/a.py", "alpha\n")
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job, _source_task, _source = self._seed_labeled_finding(
                store, root, INSTRUCTION
            )
            incoming = Task(
                job_id=job.id,
                role="explore",
                instruction="What does this file export?",
                status=TaskStatus.QUEUED,
                payload=_analysis_payload(root),
            )
            self.assertEqual(maybe_reuse_artifacts(store, incoming), [])

    def test_prewalk_implement_never_skips(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _git_init_with_file(root, "src/a.py", "alpha\n")
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job, _source_task, _source = self._seed_labeled_finding(
                store, root, INSTRUCTION
            )
            incoming = Task(
                job_id=job.id,
                role=IMPLEMENT_ROLE,
                instruction=INSTRUCTION,
                payload=_analysis_payload(
                    root,
                    extra={"prewalk": True, "mode": "implement", "read_only": True},
                ),
            )
            self.assertEqual(maybe_reuse_artifacts(store, incoming), [])


class PrewalkInjectionUnchangedTests(unittest.TestCase):
    def test_prewalk_still_injects_plan_bodies(self) -> None:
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
        task = Task(
            job_id="job-prewalk-1",
            role=IMPLEMENT_ROLE,
            instruction="Apply the upstream plan",
            payload={
                "prewalk": True,
                "prewalk_artifacts": artifacts,
                "mode": "implement",
                "prompt": "Apply the plan",
            },
        )
        assembled = build_implement_prompt("Apply the plan")
        result = with_prewalk_plan(assembled, task)
        self.assertIn("Decision: Add retry helper in client.py", result)
        self.assertIn("Why: Centralize backoff", result)
        self.assertIn("Create retry_with_backoff", result)
        self.assertIn(PREWALK_PLAN_SECTION_HEADER, result)


class WorkerRuntimeReuseTests(unittest.TestCase):
    def _store_job(self, tmp: str):
        store = SwarmStore(Path(tmp) / ".puppetmaster")
        store.init()
        job = store.create_job(INSTRUCTION)
        store.update_job_status(job.id, JobStatus.RUNNING)
        return store, job

    def test_warm_skip_does_not_call_adapter(self) -> None:
        from dataclasses import replace
        from puppetmaster.worker_runtime import WorkerRuntime

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _git_init_with_file(root, "src/a.py", "alpha\n")
            store, job = self._store_job(tmp)
            source_task = Task(
                job_id=job.id,
                role="explore",
                instruction=INSTRUCTION,
                status=TaskStatus.COMPLETE,
                payload=_analysis_payload(root),
            )
            store.save_task(source_task)
            finding = _finding(job.id, source_task.id, "retry is missing")
            finding = replace(finding, payload={**finding.payload, "enqueue_subtasks": [
                {"role": "review", "instruction": "must not replay cached proposal"}
            ]})
            store.save_artifact(stamp_fresh_validation(source_task, [finding])[0])

            queued = Task(
                job_id=job.id,
                role="explore",
                instruction=INSTRUCTION,
                status=TaskStatus.QUEUED,
                adapter="local",
                payload=_analysis_payload(root),
            )
            store.save_task(queued)

            class _BoomWorker:
                def __init__(self, role, worker_id=None):
                    raise AssertionError("adapter should not run on warm skip")

            runtime = WorkerRuntime(
                store=store, job_id=job.id, role="explore", worker_id="w"
            )
            with mock.patch(
                "puppetmaster.worker_runtime.LocalWorker", _BoomWorker
            ):
                self.assertTrue(runtime.run_once())
            updated = store.get_task_by_id(queued.id)
            self.assertEqual(updated.status, TaskStatus.COMPLETE)
            reused = [
                art
                for art in store.list_artifacts(job.id)
                if validation_status_of(art) == "reused"
            ]
            self.assertTrue(reused)
            self.assertEqual(reused[0].task_id, queued.id)
            self.assertEqual(store.list_attempts(job.id), [])
            self.assertEqual(store.list_usage_observations(job.id), [])
            store.reconcile_completions(job.id)
            self.assertEqual(len(store.list_tasks(job.id)), 2)


if __name__ == "__main__":
    unittest.main()
