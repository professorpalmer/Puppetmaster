"""Two artifacts of one task in the same second keep the order in which they were saved."""
from __future__ import annotations

import itertools
import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hermetic_env  # noqa: F401

from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.hermes_spawn_tree import _latest_artifact
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.quality_loop import _failed_review_ids

SECOND = "2026-12-24T00:00:00+00:00"


class SaveOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.number = itertools.count()

    def stores(self):
        """Each store with ids that rise and with ids that fall: real ids are random, so both occur."""
        for kind, self.step in itertools.product((SwarmStore, SQLiteSwarmStore), (-1, 1)):
            store = kind(self.tmp / str(next(self.number)))
            store.init()
            job = store.create_job("goal")
            task = Task(job_id=job.id, role="b", instruction="b", status=TaskStatus.FAILED)
            store.save_task(task)
            yield store, job, task

    def artifact(self, task, payload, type=ArtifactType.VERIFICATION, by="w") -> Artifact:
        return Artifact(id=f"artifact_{5000 + self.step * next(self.number)}", job_id=task.job_id, task_id=task.id,
                        type=type, created_by=by, confidence=1.0, evidence=["e"], created_at=SECOND, payload=payload)

    def failure(self, task, name) -> Artifact:
        return self.artifact(task, {"check": "run", "result": "failed", **({"failure": name} if name else {})})

    def test_each_list_has_the_order_of_the_first_save(self) -> None:
        for store, job, task in self.stores():
            saved = [self.failure(task, name) for name in ("one", "two", "three", "four")]
            store.save_artifact(saved[0])
            store.save_artifacts(saved[1:])
            store.save_artifact(replace(saved[0], confidence=0.5))  # An update keeps its place.
            ids = [artifact.id for artifact in saved]
            if isinstance(store, SQLiteSwarmStore):
                import sqlite3

                with sqlite3.connect(str(store.db_path)) as connection:
                    connection.execute("VACUUM")
                connection.close()
            for listed in (store.list_artifacts(job.id), store.list_artifacts_for_jobs([job.id]),
                           store.list_artifacts_by_type("verification"),
                           store.list_artifacts_by_type("verification", job_ids=[job.id])):
                self.assertEqual([artifact.id for artifact in listed], ids)

    def test_the_later_failure_of_one_second_decides(self) -> None:
        for names, expected in ((("auth", "spawn_error"), {}), (("spawn_error", "auth"), "auth")):
            for store, job, task in self.stores():
                for name in names:
                    store.save_artifact(self.failure(task, name))
                found = {task.id: expected} if expected else {}
                self.assertEqual(store.recoverable_failures(job.id), found)
                self.assertEqual(store._latest_failure_reason(task), names[1])

    def test_the_later_review_of_one_second_decides(self) -> None:
        for passed in (True, False):
            for store, job, task in self.stores():
                for value in (not passed, passed):
                    store.save_artifact(self.artifact(task, {"kind": "review", "gate": "review", "passed": value},
                                                      ArtifactType.GATE))
                artifacts = store.list_artifacts(job.id)
                expected = set() if passed else {task.id}
                self.assertEqual(Orchestrator._failed_review_task_ids(artifacts), expected)
                self.assertEqual(_failed_review_ids(artifacts), expected)
                self.assertEqual(_latest_artifact(artifacts).payload["passed"], passed)


if __name__ == "__main__":
    unittest.main()
