"""Cited-artifact freshness at inject and effort-index (Sketch B)."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

from puppetmaster.gist_admission import (
    filter_shared_context_artifacts,
    is_admitted_for_shared_context,
)
from puppetmaster.models import Artifact, ArtifactType
from puppetmaster.store import SwarmStore
from puppetmaster.validation import (
    compute_validation_fingerprint,
    validation_status_of,
)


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


def _stamped_finding(
    root: Path,
    *,
    job_id: str = "job-fresh",
    task_id: str = "task-fresh",
    claim: str = "cited path is current",
    status: str = "fresh",
) -> Artifact:
    result = compute_validation_fingerprint(root, ["src/a.py"], strict=False)
    payload = {
        "claim": claim,
        "validation": result.to_payload(status=status),
    }
    return Artifact(
        job_id=job_id,
        task_id=task_id,
        type=ArtifactType.FINDING,
        created_by="tester",
        payload=payload,
        confidence=0.9,
        evidence=["src/a.py"],
    )



class ArtifactFreshnessTests(unittest.TestCase):

    def test_mutate_cited_bytes_marks_stale_and_drops_from_inject(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init_with_file(root, "src/a.py", "alpha\n")
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("mutate freshness")
            finding = _stamped_finding(root, job_id=job.id)
            store.save_artifact(finding)
            (root / "src/a.py").write_text("alpha-dirty\n", encoding="utf-8")

            admitted = filter_shared_context_artifacts(
                [finding], cwd=root, store=store
            )
            self.assertEqual(admitted, [])

            loaded = [
                item for item in store.list_artifacts(job.id) if item.id == finding.id
            ]
            self.assertEqual(len(loaded), 1)
            stale = loaded[0]
            self.assertEqual(validation_status_of(stale), "stale")
            self.assertEqual(
                stale.payload["validation"]["freshness_reason"], "digest_mismatch"
            )
            self.assertFalse(is_admitted_for_shared_context(stale))


if __name__ == "__main__":
    unittest.main()
