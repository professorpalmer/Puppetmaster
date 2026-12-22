from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import hermetic_env  # noqa: F401

from puppetmaster.model_registry import ModelSpec, save_registry
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.platform_billing import BillingStatus
from puppetmaster.store_factory import create_store
from puppetmaster.workers import WorkerSpec


class RejectedListTests(unittest.TestCase):
    def test_the_chosen_model_is_not_rejected_when_no_adapter_is_healthy(self) -> None:
        # reconcile_registry keeps every row when no adapter is healthy (fail
        # open), so the kept rows must not show up as rejected.
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "models.json"
            save_registry([ModelSpec(id="cursor/composer", adapter="cursor",
                                     adapter_model_name="composer", capability_score=82,
                                     billing="plan")], registry)
            store = create_store("file", Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("x")
            spec = WorkerSpec(role="implement", instruction="implement a feature", adapter="local",
                              payload={"auto_route": True, "registry_path": str(registry),
                                       "routing_policy": "balanced"})

            def unhealthy(adapter):
                return BillingStatus(adapter=adapter, billing="unknown", healthy=False,
                                     detail="no key", evidence=[])

            with patch("puppetmaster.platform_billing.detect_adapter_billing_cached",
                       side_effect=unhealthy), \
                    patch("puppetmaster.preflight.adapter_cli_present", return_value=True):
                _, decisions = Orchestrator(store)._apply_auto_routing(job, [spec])
        artifact = decisions[0][1]
        rejected = [item["id"] for item in artifact["rejected"]]
        self.assertNotIn(artifact["model_id"], rejected)
        self.assertEqual(len(rejected), len(set(rejected)))


if __name__ == "__main__":
    unittest.main()
