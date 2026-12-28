"""Billing admission and durable final execution provenance regressions."""
import itertools
import os
import sys
from types import SimpleNamespace
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic_env  # noqa: F401

from puppetmaster.cost import final_routing_artifacts, price_job, build_current_registry_cost_report
from puppetmaster.model_registry import ModelSpec, save_registry
from puppetmaster.models import Artifact, ArtifactType, JobStatus
from puppetmaster.budget import BudgetPolicy
from puppetmaster.invocation import execution_scope, invocation
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.router import NoEligibleModelError
from puppetmaster.store import SwarmStore
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.workers import WorkerSpec


class EconomicsProvenanceTests(unittest.TestCase):
    def setUp(self):
        from puppetmaster.platform_billing import BillingStatus
        detector = patch('puppetmaster.platform_billing.detect_adapter_billing',
                         return_value=BillingStatus('codex', 'unknown', True, 'fixture'))
        detector.start()
        self.addCleanup(detector.stop)

    def model(self):
        return ModelSpec(id='codex/gpt-6-astra', adapter='codex',
                         adapter_model_name='gpt-6-astra', billing='plan',
                         capability_score=100, input_per_mtok_usd=1,
                         output_per_mtok_usd=2)

    def test_auto_route_admission_and_persisted_estimate(self):
        from puppetmaster.platform_billing import RegistryReconciliation
        model = self.model()
        for billing, cap in (("api", 0), ("api", 2), ("plan", 0)):
            with self.subTest(billing=billing, cap=cap), TemporaryDirectory() as tmp:
                root = Path(tmp)
                registry = root / 'models.json'
                save_registry([model], registry)
                store = SwarmStore(root / 'state')
                store.init()
                job = store.create_job('inspect')
                worker = WorkerSpec(role='explore', instruction='inspect', adapter='codex',
                    payload={'auto_route': True, 'registry_path': str(registry),
                             'model': model.id, 'billing': billing, 'min_capability': 1,
                             'estimated_tokens_in': 1000000, 'estimated_tokens_out': 0,
                             'max_cost_usd': cap})
                with patch('puppetmaster.platform_billing.reconcile_registry',
                           return_value=RegistryReconciliation([model], [], [])), \
                        patch('puppetmaster.preflight.adapter_cli_present', return_value=True):
                    if billing == 'api' and cap == 0:
                        with self.assertRaises(NoEligibleModelError):
                            Orchestrator(store)._create_tasks(job, [worker])
                        continue
                    task = Orchestrator(store)._create_tasks(job, [worker])[0]
                route = final_routing_artifacts(store.list_artifacts(job.id))[task.id]
                self.assertEqual(task.payload['billing'], billing)
                self.assertEqual(route.payload['billing'], billing)
                self.assertEqual(route.payload['registry_billing'], 'plan')
                self.assertEqual(route.payload['route_revision'], task.payload['route_revision'])
                self.assertEqual(route.payload['estimated_cost_usd'], 1 if billing == 'api' else 0)
                self.assertEqual(task.payload['router_estimated_cost_usd'], route.payload['estimated_cost_usd'])

    def test_pinned_billing_reaches_report(self):
        model = self.model()
        for billing, store_type in itertools.product(('api', 'plan'), (SwarmStore, SQLiteSwarmStore)):
            with self.subTest(billing=billing, store=store_type.__name__), TemporaryDirectory() as tmp:
                root = Path(tmp)
                registry = root / 'models.json'
                save_registry([model], registry)
                store = store_type(root / 'state')
                store.init()
                job = store.create_job('inspect', budget_policy=BudgetPolicy(max_attempts=1))
                task = Orchestrator(store)._create_tasks(job, [WorkerSpec(
                    role='explore', instruction='inspect', adapter='codex',
                    payload={'model': model.id, 'billing': billing,
                             'registry_path': str(registry)})])[0]
                store.save_artifact(Artifact(job_id=job.id, task_id=task.id,
                    type=ArtifactType.VERIFICATION, created_by='worker', confidence=1,
                    evidence=['measured usage'], payload={'model': model.adapter_model_name,
                    'check': 'usage', 'result': 'passed', 'tokens_in': 1000000, 'tokens_out': 0, 'real_cost_usd': 1}))
                artifacts = store.list_artifacts(job.id)
                self.assertFalse(any(a.type == ArtifactType.ROUTING for a in artifacts))
                report = build_current_registry_cost_report(job.id, artifacts, [model])
                result = price_job(artifacts, [model])
                self.assertEqual(result.tasks[0].billing, task.payload['billing'])
                self.assertEqual(result.total_marginal_cost_usd, 1 if billing == 'api' else 0)
                self.assertEqual(report['actual_cost']['tasks'][0]['billing'], billing)
                with execution_scope(store, SimpleNamespace(id='run'), task):
                    with invocation() as capture:
                        capture.observe({'tokens_in': 1000000, 'tokens_out': 0,
                                         'cost_usd': 1 if billing == 'api' else 0},
                                        cost_basis=billing, final=True)
                totals = store.budget_snapshot(job.id)['totals']
                self.assertEqual(totals['api_usd' if billing == 'api' else 'plan_marginal_usd']['total'],
                                 result.total_marginal_cost_usd)
                with patch('puppetmaster.cost.load_registry', return_value=[model]):
                    store.update_job_status(job.id, JobStatus.COMPLETE)
                receipt = store.get_job(job.id).cost_receipt
                self.assertEqual(receipt['actual_cost']['tasks'][0]['billing'], billing)


    def test_final_revision_survives_replay_and_timestamp_ties(self):
        for creators in (('router', 'router-fallback', 'router-fallback'),
                         ('router', 'router-escalation', 'router-fallback'),
                         ('router', 'router-review-escalation', 'router-fallback')):
            routes = [Artifact(job_id='j', task_id='t', type=ArtifactType.ROUTING,
                created_by=creator, confidence=1, evidence=[], created_at='same',
                payload={'route_revision': i, 'model_id': self.model().id,
                         'billing': 'api' if i == 3 else 'plan'})
                for i, creator in enumerate(creators, 1)]
            for replay in itertools.permutations(routes):
                self.assertEqual(final_routing_artifacts([*replay, replay[0]])['t'], routes[-1])
                usage = Artifact(job_id='j', task_id='t', type=ArtifactType.VERIFICATION,
                    created_by='worker', confidence=1, evidence=['usage'], payload={
                        'model': self.model().adapter_model_name,
                        'tokens_in': 1000000, 'tokens_out': 0})
                priced = price_job([*replay, usage], [self.model()])
                self.assertEqual(priced.tasks[0].billing, 'api')
                self.assertEqual(priced.total_marginal_cost_usd, 1)
