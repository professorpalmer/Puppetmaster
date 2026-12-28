"""Issue #88: status split, compat mapping, self-rating cannot admit."""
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
    GROUNDING_CITED,
    durable_admission_allowed,
)
from puppetmaster.gist_admission import maybe_admit_finding_as_gist
from puppetmaster.models import Artifact, ArtifactType
from puppetmaster.store import SwarmStore


def _finding(**kwargs) -> Artifact:
    payload = kwargs.pop("payload", {"claim": "self-rated claim"})
    return Artifact(
        job_id=kwargs.pop("job_id", "job-88"),
        task_id=kwargs.pop("task_id", "task-88"),
        type=ArtifactType.FINDING,
        created_by=kwargs.pop("created_by", "worker"),
        payload=payload,
        confidence=kwargs.pop("confidence", 0.95),
        evidence=kwargs.pop("evidence", ["file.py:1"]),
        **kwargs,
    )


class ArtifactStatusCompatTests(unittest.TestCase):

    def test_worker_payload_cannot_self_certify_grounding(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("worker grounding")
            artifact = _finding(
                job_id=job.id,
                payload={
                    "claim": "I am grounded",
                    "grounding_status": "grounded",
                },
                evidence=["adapter:agentic"],
            )
            store.save_artifact(artifact)
            self.assertEqual(artifact.grounding_status, GROUNDING_CITED)
            self.assertFalse(durable_admission_allowed(artifact, store=store))
            self.assertIsNone(maybe_admit_finding_as_gist(store, artifact))


class SelfRatingCannotAdmitTests(unittest.TestCase):

    def test_same_task_verification_admits_gist(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("verified")
            finding = _finding(
                job_id=job.id,
                task_id="task-v",
                confidence=0.11,
                payload={"claim": "checked claim"},
            )
            store.save_artifact(finding)
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id="task-v",
                    type=ArtifactType.VERIFICATION,
                    created_by="worker",
                    confidence=0.9,
                    evidence=[finding.id],
                    payload={"check": "checked claim", "result": "passed"},
                )
            )
            self.assertTrue(durable_admission_allowed(finding, store=store))
            gist = maybe_admit_finding_as_gist(store, finding)
            self.assertIsNotNone(gist)
            assert gist is not None
            self.assertEqual(gist.payload["admission"], "admitted")


if __name__ == "__main__":
    unittest.main()
