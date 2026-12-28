from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from puppetmaster.models import Job
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.router import NoEligibleModelError
from puppetmaster.store import SwarmStore
from puppetmaster.workers import WorkerSpec


class AutoRouteModelGuardTests(unittest.TestCase):
    def _orchestrator(self, root: str) -> tuple[Orchestrator, Job]:
        store = SwarmStore(Path(root) / ".puppetmaster")
        job = store.create_job("auto-route guard")
        return Orchestrator(store), job

    def test_empty_registry_rejects_model_backed_auto_route_before_task_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            orchestrator, job = self._orchestrator(tmp)
            spec = WorkerSpec(
                role="explore",
                instruction="audit the routing path",
                adapter="agentic",
                payload={"auto_route": True, "model": ""},
            )
            registry_path = Path(tmp) / "models.json"
            with mock.patch(
                "puppetmaster.model_registry.default_registry_path",
                return_value=registry_path,
            ), mock.patch(
                "puppetmaster.model_registry.load_registry",
                return_value=[],
            ):
                with self.assertRaises(NoEligibleModelError) as ctx:
                    orchestrator._apply_auto_routing(job, [spec])

            message = str(ctx.exception)
            self.assertIn("role='explore'", message)
            self.assertIn("adapter='agentic'", message)
            self.assertIn("model registry is empty", message)
            self.assertEqual(orchestrator.store.list_tasks(job.id), [])
            self.assertEqual(
                orchestrator.store.read_events(job.id)[-1]["event"],
                "router.registry_empty",
            )


if __name__ == "__main__":
    unittest.main()
