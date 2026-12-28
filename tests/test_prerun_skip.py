"""Prerun skip: cheap skip before adapter spawn."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.models import Task, TaskStatus
from puppetmaster.prerun import prerun_skip_reason
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore


class PrerunSkipReasonTests(unittest.TestCase):
    def test_explicit_skip_uses_reason(self) -> None:
        task = Task(
            job_id="job",
            role="explore",
            instruction="already done",
            payload={"prerun": {"skip": True, "reason": "fingerprint match"}},
        )
        self.assertEqual(prerun_skip_reason(task), "fingerprint match")


class PrerunSkipRuntimeTests(unittest.TestCase):

    def test_skipped_dependency_unblocks_child(self) -> None:
        for store_type in (SwarmStore, SQLiteSwarmStore):
            with self.subTest(store=store_type.backend_name):
                with TemporaryDirectory() as tmp:
                    store = store_type(Path(tmp) / ".puppetmaster")
                    store.init()
                    job = store.create_job("skip dependents")
                    parent = Task(
                        job_id=job.id,
                        role="explore",
                        instruction="parent",
                        status=TaskStatus.SKIPPED,
                    )
                    child = Task(
                        job_id=job.id,
                        role="review",
                        instruction="child",
                        depends_on=[parent.id],
                    )
                    store.save_task(parent)
                    store.save_task(child)
                    claimed = store.claim_next_task(job.id, "w", role="review")
                    self.assertIsNotNone(claimed)
                    self.assertEqual(claimed.id, child.id)
                    self.assertTrue(store.has_incomplete_tasks(job.id))
