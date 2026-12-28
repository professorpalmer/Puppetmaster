"""Wave 2 catalog residual: last-wins FINDING/GIST/RISK handles."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import unittest
from typing import Any, Optional

from puppetmaster.models import Artifact, ArtifactType
from puppetmaster.prewalk import (
    format_upstream_artifacts_for_injection,
)
from puppetmaster.working_set import (
    format_shared_context_residual,
    write_artifact_index,
)


OLDER_BODY = "OLDER_FINDING_BODY_MUST_NOT_APPEAR"
OLDER_EVIDENCE = "OLDER_EVIDENCE_MUST_NOT_APPEAR"
NEWER_HEADLINE = "tokens leak in the request log"


def _finding(
    *,
    artifact_id: str,
    claim: str,
    created_at: str = "2026-08-01T00:00:00+00:00",
    validation: Optional[dict] = None,
    details: Optional[str] = None,
    evidence: Optional[list] = None,
    extra_payload: Optional[dict] = None,
) -> Artifact:
    payload: dict[str, Any] = {"claim": claim}
    if details is not None:
        payload["details"] = details
    if extra_payload:
        payload.update(extra_payload)
    if validation is not None:
        payload["validation"] = validation
    return Artifact(
        job_id="job-residual",
        task_id="task-residual",
        type=ArtifactType.FINDING,
        created_by="tester",
        payload=payload,
        confidence=0.9,
        evidence=evidence or ["src/a.py"],
        id=artifact_id,
        created_at=created_at,
    )



class SharedContextResidualInjectTests(unittest.TestCase):
    def test_last_wins_injects_newer_handle_and_overlap_query(self) -> None:
        older = _finding(
            artifact_id="art-old",
            claim=NEWER_HEADLINE,
            created_at="2026-01-01T00:00:00+00:00",
            details=OLDER_BODY,
            evidence=[OLDER_EVIDENCE],
            extra_payload={
                "source_digests": {"src/a.py": "digest-must-not-appear"},
            },
        )
        newer = _finding(
            artifact_id="art-new",
            claim=NEWER_HEADLINE,
            created_at="2026-08-29T00:00:00+00:00",
        )
        text = format_upstream_artifacts_for_injection([older, newer])
        self.assertIn(newer.id, text)
        self.assertIn(NEWER_HEADLINE, text)
        self.assertNotIn(OLDER_BODY, text)
        self.assertNotIn(OLDER_EVIDENCE, text)
        self.assertNotIn("digest-must-not-appear", text)
        self.assertIn("Overlap:", text)
        self.assertIn("last-wins", text)
        self.assertIn("puppetmaster show", text)
        self.assertIn(older.id, text)
        self.assertIn("effort-index", text)

    def test_empty_after_filter_is_empty_string(self) -> None:
        stale = _finding(
            artifact_id="art-only-stale",
            claim="gone",
            validation={"status": "stale"},
        )
        self.assertEqual(format_shared_context_residual([stale]), "")
        self.assertEqual(format_upstream_artifacts_for_injection([stale]), "")

    def test_index_keeps_all_refs_and_records_residual_ids(self) -> None:
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import json

        older = _finding(
            artifact_id="art-old",
            claim=NEWER_HEADLINE,
            created_at="2026-01-01T00:00:00+00:00",
        )
        newer = _finding(
            artifact_id="art-new",
            claim=NEWER_HEADLINE,
            created_at="2026-08-29T00:00:00+00:00",
        )
        with TemporaryDirectory() as tmp:
            path = write_artifact_index(Path(tmp) / "job", [older, newer])
            self.assertIsNotNone(path)
            assert path is not None
            raw = json.loads(path.read_text(encoding="utf-8"))
            ids = {item["id"] for item in raw["artifacts"]}
            self.assertEqual(ids, {older.id, newer.id})
            self.assertEqual(raw["residual"]["selected_ids"], [newer.id])
            self.assertEqual(raw["residual"]["omitted_ids"], [older.id])


if __name__ == "__main__":
    unittest.main()
