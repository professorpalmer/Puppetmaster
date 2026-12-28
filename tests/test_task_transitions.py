"""Mechanical task status transitions."""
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

from puppetmaster.models import (
    IllegalTaskStatusTransition,
    Task,
    TaskStatus,
)
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore


class TaskTransitionMapTests(unittest.TestCase):

    def test_update_task_status_rejects_illegal_edge(self) -> None:
        for store_type in (SwarmStore, SQLiteSwarmStore):
            with self.subTest(store=store_type.backend_name):
                with TemporaryDirectory() as tmp:
                    store = store_type(Path(tmp) / ".puppetmaster")
                    store.init()
                    job = store.create_job("transitions")
                    task = Task(
                        job_id=job.id,
                        role="explore",
                        instruction="done",
                        status=TaskStatus.COMPLETE,
                    )
                    store.save_task(task)
                    with self.assertRaises(IllegalTaskStatusTransition):
                        store.update_task_status(task, TaskStatus.RUNNING)
                    self.assertEqual(
                        store.get_task_by_id(task.id).status,
                        TaskStatus.COMPLETE,
                    )
