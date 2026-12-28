"""Canonical launch billing reaches the durable invocation budget."""
import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic_env  # noqa: F401

from puppetmaster.model_registry import ModelSpec, save_registry
from puppetmaster.orchestrator import Orchestrator, merge_routing_payload
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.workers import WorkerSpec
from puppetmaster.budget import BudgetPolicy


class BillingProvenanceTests(unittest.TestCase):
    def setUp(self):
        from puppetmaster.platform_billing import BillingStatus
        detector = patch('puppetmaster.platform_billing.detect_adapter_billing',
                         return_value=BillingStatus('codex', 'unknown', True, 'fixture'))
        detector.start()
        self.addCleanup(detector.stop)

    def test_cost_uses_effective_route_billing(self):
        from puppetmaster.cost import price_job
        from puppetmaster.models import Artifact, ArtifactType
        from puppetmaster.router import RoutingDecision
        spec = ModelSpec(id='codex/gpt-6-astra', adapter='codex',
                         adapter_model_name='gpt-6-astra', billing='plan',
                         input_per_mtok_usd=1, output_per_mtok_usd=2)
        decision = RoutingDecision(model=spec, policy='balanced', capability_needed=1,
            estimated_tokens_in=10, estimated_tokens_out=2, estimated_cost_usd=0,
            reason='test')
        usage = Artifact(job_id='j', task_id='t', type=ArtifactType.VERIFICATION,
                         created_by='test', confidence=1.0, evidence=[], payload={'tokens_in': 1000000,
                         'tokens_out': 0, 'model': spec.adapter_model_name})
        for effective, expected in (('api', 1.0), ('plan', 0.0)):
            with self.subTest(billing=effective):
                payload = decision.to_artifact_payload(effective_billing=effective)
                self.assertEqual(payload['registry_billing'], 'plan')
                route = Artifact(job_id='j', task_id='t', type=ArtifactType.ROUTING,
                                 created_by='router', confidence=1.0, evidence=[], payload=payload)
                result = price_job([route, usage], [spec])
                self.assertEqual(result.tasks[0].billing, effective)
                self.assertEqual(result.total_marginal_cost_usd, expected)

    def test_a_stamped_allowance_follows_the_routed_billing(self):
        # A launch stamps the allowance before routing, as billing "unknown".
        # Routing then set billing "plan", and every routed worker under a job
        # cap failed: "budget allowance billing conflicts with invocation".
        from puppetmaster.budget import BudgetLiability, stamp_payload_budget_allowance
        plan = ModelSpec(id='codex/one', adapter='codex', adapter_model_name='one', billing='plan')
        api = ModelSpec(id='agentic/two', adapter='agentic', adapter_model_name='two', billing='api')
        def route(payload, spec):
            return merge_routing_payload(payload, SimpleNamespace(model=spec, policy='balanced',
                capability_needed=50, estimated_cost_usd=0, allowed_model_ids=None))
        stamped = stamp_payload_budget_allowance(BudgetPolicy(max_elapsed_seconds=300),
                                                 {'auto_route': True, 'timeout_seconds': 120},
                                                 adapter='codex')
        self.assertEqual(stamped['budget_allowance']['billing'], 'unknown')
        first = route(stamped, plan)
        self.assertEqual(first['budget_allowance'], {'billing': 'plan', 'plan_marginal_usd': 0,
                                                     'cost_state': 'known', 'elapsed_seconds': 120.0})
        fallback = route(first, api)
        self.assertEqual(fallback['budget_allowance'], {'billing': 'api', 'elapsed_seconds': 120.0})
        for payload in (first, fallback):
            BudgetLiability(**payload['budget_allowance'])
            self.assertEqual(payload['budget_allowance']['billing'], payload['billing'])
        self.assertNotIn('budget_allowance', route({'auto_route': True}, plan))

    def test_reroute_takes_the_new_models_provider_binding(self):
        # A rate-limited opencode-go route fell back to an OpenRouter model, but
        # the first route's injected provider stayed in the payload, so the
        # fallback went back to the exhausted opencode-go account.
        go = ModelSpec(id='agentic/deepseek-v4-pro', adapter='agentic', adapter_model_name='deepseek-v4-pro',
                       billing='plan', payload_defaults={'provider': 'opencode-go'})
        router = ModelSpec(id='agentic/z-ai/glm-5.3', adapter='agentic', adapter_model_name='z-ai/glm-5.3',
                           billing='api', payload_defaults={'provider': 'openrouter'})
        def route(payload, spec):
            return merge_routing_payload(payload, SimpleNamespace(model=spec, policy='balanced',
                capability_needed=85, estimated_cost_usd=0, allowed_model_ids=None),
                registry=[go, router], previous_adapter='agentic')
        first = route({'auto_route': True}, go)
        self.assertEqual(first['provider'], 'opencode-go')
        fallback = route(first, router)
        self.assertEqual((fallback['provider'], fallback['model']), ('openrouter', 'z-ai/glm-5.3'))
        # A provider the caller chose (not injected by the previous route) still wins.
        self.assertEqual(route(dict(first, provider='custom'), router)['provider'], 'custom')

    def test_actual_router_replaces_stale_plan_billing_before_persistence(self):
        from puppetmaster.platform_billing import RegistryReconciliation
        from puppetmaster.invocation import execution_scope, invocation
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = root / 'models.json'
            spec = ModelSpec(id='codex/metered', adapter='codex',
                             adapter_model_name='metered', capability_score=100, billing='api')
            save_registry([spec], registry)
            store = SQLiteSwarmStore(root / 'state')
            store.init()
            job = store.create_job('inspect', budget_policy=BudgetPolicy(max_attempts=1))
            with patch('puppetmaster.platform_billing.reconcile_registry',
                       return_value=RegistryReconciliation([spec], [], [])), \
                    patch('puppetmaster.preflight.adapter_cli_present', return_value=True):
                task = Orchestrator(store)._create_tasks(job, [WorkerSpec(
                    role='explore', instruction='inspect', adapter='codex', payload={
                        'auto_route': True, 'registry_path': str(registry),
                        'router_model_id': 'codex/old-plan', 'billing': 'plan',
                        'min_capability': 1, 'max_cost_usd': 9})])[0]
            self.assertEqual(task.payload['billing'], 'api')
            self.assertEqual(task.payload['router_model_id'], spec.id)
            self.assertEqual(task.payload['max_cost_usd'], 9)
            with execution_scope(store, SimpleNamespace(id='run'), task):
                with invocation() as capture:
                    capture.observe({'tokens_in': 12, 'tokens_out': 3, 'cost_usd': 0.25},
                                    cost_basis='api', final=True)
            snapshot = store.budget_snapshot(job.id)
            self.assertEqual(snapshot['reservations'][0]['state'], 'settled')
            self.assertEqual(snapshot['totals']['api_usd']['total'], 0.25)
            self.assertEqual(snapshot['totals']['tokens_in']['total'], 12)

    def test_explicit_pin_qualified_alias_preserves_billing(self):
        from puppetmaster.routing_authority import (
            RegistryAuthorityError, resolve_and_bind_explicit_pin, validate_pinned_dispatch,
        )
        plan = ModelSpec(id='codex/shared', adapter='codex',
                         adapter_model_name='shared', billing='plan')
        api = replace(plan, id='openai/shared', adapter='openai', billing='api')
        with TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'models.json'
            save_registry([plan, api], registry)
            for spec, override in ((plan, 'api'), (api, 'plan')):
                for identity in ('shared', spec.id):
                    with self.subTest(adapter=spec.adapter, identity=identity):
                        result = resolve_and_bind_explicit_pin(
                            {'model': identity, 'billing': override},
                            adapter=spec.adapter, registry_path=registry)
                        self.assertEqual(result['billing'], override)
                        self.assertEqual(result['router_model_id'], spec.id)
                        self.assertEqual(validate_pinned_dispatch(
                            result, adapter=spec.adapter)['billing'], override)
            result = resolve_and_bind_explicit_pin(
                {'model': 'shared', 'router_model_id': api.id, 'billing': 'api'},
                adapter='codex', registry_path=registry)
            self.assertEqual(result['billing'], 'plan')
            save_registry([plan], registry)
            unique = resolve_and_bind_explicit_pin(
                {'model': 'shared', 'billing': 'api'},
                adapter='codex', registry_path=registry)
            self.assertEqual(unique['billing'], 'api')
            with self.assertRaises(RegistryAuthorityError):
                resolve_and_bind_explicit_pin(
                    {'model': 'unresolved', 'billing': 'api'},
                    adapter='codex', registry_path=registry)
