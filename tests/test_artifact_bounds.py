"""Focused tests for Wave 2 bounded artifact persistence."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import json
import os
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List, Optional
from unittest.mock import patch

from puppetmaster.artifact_bounds import (
    BOUNDS_KEY,
    artifact_bounds_summary,
    prepare_artifact_for_persist,
    serialized_artifact_bytes,
)
from puppetmaster.models import Artifact, ArtifactType
from puppetmaster.store import SwarmStore

def _finding(*, claim: str, evidence: Optional[List[str]] = None) -> Artifact:
    return Artifact(
        job_id="job-bounds",
        task_id="task-bounds",
        type=ArtifactType.FINDING,
        created_by="worker-bounds",
        confidence=0.9,
        evidence=evidence or ["puppetmaster/artifact_bounds.py"],
        payload={"claim": claim},
    )

def _patch(*, diff: str, files: Optional[List[str]] = None) -> Artifact:
    return Artifact(
        job_id="job-bounds",
        task_id="task-bounds",
        type=ArtifactType.PATCH,
        created_by="worker-bounds",
        confidence=0.8,
        evidence=["adapter:test", "base:abc"],
        payload={
            "change": "oversized patch",
            "files": files if files is not None else ["a.py"],
            "unified_diff": diff,
        },
    )

class ArtifactBoundsUnitTests(unittest.TestCase):

    def test_patch_files_list_cap(self) -> None:
        files = [f"file_{i}.py" for i in range(1_000)]
        artifact = _patch(diff="diff --git a/a b/a\n", files=files)
        with patch.dict(os.environ, {"PUPPETMASTER_ARTIFACT_PATCH_FILES_MAX": "10"}):
            prepared = prepare_artifact_for_persist(artifact, state_dir=None)
        self.assertEqual(len(prepared.payload["files"]), 10)
        self.assertTrue(prepared.payload["files_truncated"])
        self.assertEqual(prepared.payload["files_total"], 1_000)

    def test_missing_state_dir_soft_truncates_without_raise(self) -> None:
        claim = "Y" * 50_000
        artifact = _finding(claim=claim)
        with patch.dict(
            os.environ,
            {
                "PUPPETMASTER_ARTIFACT_MAX_BYTES": "2048",
                "PUPPETMASTER_ARTIFACT_TEXT_FIELD_MAX_CHARS": "1000",
            },
        ):
            prepared = prepare_artifact_for_persist(artifact, state_dir=None)
        self.assertLess(len(prepared.payload["claim"]), len(claim))
        bounds = artifact_bounds_summary(prepared)
        self.assertTrue(bounds.get("truncated"))
        self.assertFalse(bounds["fields"]["claim"]["offloaded"])

    def test_untrusted_offload_path_is_never_opened(self) -> None:
        """Re-persist must not disclose arbitrary local files via bounds metadata."""
        secret = "SECRET-SHOULD-NOT-LEAK-" + ("x" * 200)
        with TemporaryDirectory() as tmp:
            bait = Path(tmp) / "bait-secret.txt"
            bait.write_text(secret, encoding="utf-8")
            original_read_text = Path.read_text
            bait_reads = []

            def guarded_read_text(path, *args, **kwargs):
                if Path(path).resolve() == bait.resolve():
                    bait_reads.append(Path(path))
                    raise AssertionError(
                        "artifact persistence must not open untrusted offload paths"
                    )
                return original_read_text(path, *args, **kwargs)

            # Oversized claim so shrink runs; plant an attacker-controlled path
            # that would be opened by the old offload_path re-read path.
            claim = "SAFE-HEAD-" + ("body" * 15_000) + "-SAFE-TAIL"
            artifact = _finding(claim=claim)
            artifact.payload[BOUNDS_KEY] = {
                "truncated": True,
                "original_bytes": 99999,
                "stored_bytes": 99999,
                "fields": {
                    "claim": {
                        "truncated": True,
                        "original_chars": len(claim),
                        "preview_chars": 100,
                        "offloaded": True,
                        "offload_path": str(bait),
                        "reason": "attacker",
                    }
                },
            }
            with patch.dict(
                os.environ,
                {
                    "PUPPETMASTER_ARTIFACT_MAX_BYTES": "2048",
                    "PUPPETMASTER_ARTIFACT_TEXT_FIELD_MAX_CHARS": "800",
                    "PUPPETMASTER_ARTIFACT_PREVIEW_HEAD_CHARS": "60",
                    "PUPPETMASTER_ARTIFACT_PREVIEW_TAIL_CHARS": "60",
                },
            ), patch.object(
                Path, "read_text", autospec=True, side_effect=guarded_read_text
            ):
                prepared = prepare_artifact_for_persist(artifact, state_dir=tmp)
            self.assertEqual(bait_reads, [])
            self.assertNotIn(secret, prepared.payload.get("claim", ""))
            self.assertNotIn(secret, json.dumps(prepared.payload))
            # Still produces reviewable bounded output from the claim itself.
            self.assertTrue(prepared.payload["claim"].startswith("SAFE-HEAD-"))
            self.assertTrue(prepared.payload["claim"].endswith("-SAFE-TAIL"))
            self.assertIn("omitted", prepared.payload["claim"])
            self.assertLessEqual(serialized_artifact_bytes(prepared), 2048)

class ArtifactBoundsStoreTests(unittest.TestCase):

    def test_file_store_save_bounds_patch_diff(self) -> None:
        diff = "diff --git a/x b/x\n" + ("+n\n" * 40_000)
        with TemporaryDirectory() as tmp:
            store = SwarmStore(tmp)
            store.init()
            job = store.create_job("bound patch")
            artifact = replace(_patch(diff=diff), job_id=job.id)
            with patch.dict(
                os.environ,
                {
                    "PUPPETMASTER_ARTIFACT_PATCH_DIFF_MAX_CHARS": "2000",
                    "PUPPETMASTER_ARTIFACT_PREVIEW_HEAD_CHARS": "150",
                    "PUPPETMASTER_ARTIFACT_PREVIEW_TAIL_CHARS": "150",
                },
            ):
                store.save_artifact(artifact)
            saved = store.list_artifacts(job.id)[0]
            self.assertTrue(saved.payload["diff_truncated"])
            sidecar = Path(saved.payload["unified_diff_sidecar_path"])
            self.assertTrue(sidecar.is_file())
            self.assertEqual(sidecar.read_text(encoding="utf-8"), diff)
            # Recoverable preview remains inline for review UIs.
            self.assertIn("omitted", saved.payload["unified_diff"])

if __name__ == "__main__":
    unittest.main()
