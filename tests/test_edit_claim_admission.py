from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
from contextlib import closing
import tempfile
import time
import unittest
from unittest.mock import patch

from puppetmaster.edit_admission import EditAdmissionTimeout, edit_admission
from puppetmaster.file_claims import FileClaimRegistry
from puppetmaster.adapters.registry import ADAPTERS


@dataclass
class Task:
    job_id: str = "job-1"
    id: str = "task-1"
    adapter: str = "shell"
    payload: dict = None
    generation: int = 3
    lease_id: str = "lease-1"

    def __post_init__(self):
        if self.payload is None:
            self.payload = {}


class Store:
    def __init__(self):
        self.events = []

    def emit(self, job_id, event, payload):
        self.events.append((job_id, event, payload))


def _claim_paths(db: Path, root: Path) -> list[str]:
    """Live claim paths for ``root``, read straight from the claims table."""
    registry = FileClaimRegistry(db)
    identity = registry.repository_identity(root)[0]
    with closing(sqlite3.connect(str(db))) as connection:
        rows = connection.execute(
            "SELECT path FROM file_claims WHERE repo_identity=? ORDER BY path",
            (identity,),
        ).fetchall()
    return [str(row[0]) for row in rows]


class EditAdmissionTests(unittest.TestCase):
    def test_declared_scope_and_release(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "claims.sqlite3"
            store = Store()
            task = Task(payload={"cwd": str(root), "write_scope": ["src/a", "src", "src/b"]})
            with patch("puppetmaster.edit_admission.default_file_claim_db_path", return_value=db):
                with edit_admission(store, task, "worker") as owner:
                    self.assertEqual(("src",), tuple(c.path for c in owner.claims))
                    self.assertTrue(owner.check())
                    self.assertEqual(task.generation, owner.generation)
                self.assertEqual([], _claim_paths(db, root))
            self.assertEqual("edit_admission.released", store.events[-1][1])

    def test_read_only_matrix_does_not_claim_and_unknown_is_conservative(self):
        with tempfile.TemporaryDirectory() as directory:
            root, db = Path(directory), Path(directory) / "claims.sqlite3"
            with patch("puppetmaster.edit_admission.default_file_claim_db_path", return_value=db):
                for adapter, payload, expected in [
                    ("local", {}, 0),
                    ("openai", {}, 0),
                    ("shell", {"read_only": True}, 1),
                    ("codex", {"sandbox": "read-only", "dangerously_bypass_approvals_and_sandbox": True}, 1),
                    ("claude-code", {"permission_mode": "plan"}, 0),
                    ("claude-code", {"permission_mode": "acceptEdits"}, 1),
                    ("agy", {"mode": "plan"}, 0),
                    ("agy", {"mode": "accept-edits"}, 1),
                    ("future-adapter", {}, 1),
                    # Regression: the adapter Marionette pins for run_swarm was
                    # the one row missing here, so "read-only does not claim"
                    # was never asserted for the adapter every real analysis
                    # swarm uses. Read-only agentic workers must take 0 claims.
                    ("agentic", {"read_only": True, "no_edit": True, "dry_run": True}, 0),
                    ("agentic", {"read_only": True}, 0),
                    ("agentic", {"sandbox": "read-only"}, 0),
                    ("cursor", {"read_only": True}, 0),
                    ("hermes", {"no_edit": True}, 0),
                    ("agentic", {}, 1),
                    ("agentic", {"mode": "implement"}, 1),
                ]:
                    task = Task(adapter=adapter, payload={"cwd": str(root), **payload})
                    with edit_admission(Store(), task, "worker") as owner:
                        self.assertEqual(expected, len(owner.claims), adapter)
                # Keep this test coupled to the real registry: adding an
                # adapter cannot silently escape the admission matrix.
                for adapter in ADAPTERS:
                    task = Task(adapter=adapter, payload={"cwd": str(root)})
                    with edit_admission(Store(), task, "worker") as owner:
                        self.assertIn(len(owner.claims), (0, 1), adapter)

    def test_managed_claim_renews_past_ttl_and_conflict_wait_is_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            root, db = Path(directory), Path(directory) / "claims.sqlite3"
            task = Task(payload={"cwd": str(root), "edit_claim_ttl_seconds": 0.1})
            with patch("puppetmaster.edit_admission.default_file_claim_db_path", return_value=db):
                first = edit_admission(Store(), task, "one")
                try:
                    time.sleep(0.25)
                    self.assertTrue(first.check())
                    other = Task(id="task-2", payload={"cwd": str(root), "edit_admission_wait_seconds": 0.1})
                    with self.assertRaises(EditAdmissionTimeout):
                        edit_admission(Store(), other, "two")
                finally:
                    first.close()


if __name__ == "__main__":
    unittest.main()
