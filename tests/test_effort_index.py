from __future__ import annotations

import os
import sys
import unittest
from tempfile import TemporaryDirectory

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.lifecycle import (
    index_effort_artifacts,
    tag_job_effort,
)
from puppetmaster.models import Artifact, ArtifactType, Job, Task
from puppetmaster.store import SwarmStore


def _task(store: SwarmStore, job_id: str, role: str = "explore") -> Task:
    task = Task(job_id=job_id, role=role, instruction=f"{role} work")
    store.save_task(task)
    return task


def _finding(store: SwarmStore, job: Job, task: Task, claim: str, **payload) -> Artifact:
    body = {"claim": claim}
    body.update(payload)
    artifact = Artifact(
        job_id=job.id,
        task_id=task.id,
        type=ArtifactType.FINDING,
        created_by="tester",
        payload=body,
        confidence=0.9,
        evidence=["tests"],
    )
    store.save_artifact(artifact)
    return artifact



class EffortIndexTests(unittest.TestCase):

    def test_stale_finding_omitted_fresh_finding_remains(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(tmp)
            store.init()
            job = store.create_job("freshness index")
            task = _task(store, job.id)
            tag_job_effort(store, job.id, "freshness-effort")
            stale = _finding(
                store,
                job,
                task,
                "stale cited claim",
                validation={
                    "status": "stale",
                    "source_digests": {"src/a.py": "deadbeef"},
                },
            )
            fresh = _finding(
                store,
                job,
                task,
                "fresh cited claim",
                validation={
                    "status": "fresh",
                    "source_digests": {"src/a.py": "abcd"},
                },
            )
            unlabeled = _finding(store, job, task, "unlabeled cited claim")
            superseded = _finding(
                store,
                job,
                task,
                "superseded cited claim",
                validation={"status": "superseded"},
            )
            payload = index_effort_artifacts(
                [store], effort_id="freshness-effort"
            )
            ids = {row["id"] for row in payload["refs"]}
            self.assertIn(fresh.id, ids)
            self.assertIn(unlabeled.id, ids)
            self.assertNotIn(stale.id, ids)
            self.assertNotIn(superseded.id, ids)


if __name__ == "__main__":
    unittest.main()
