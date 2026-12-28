"""Eval budgets reach independent durable jobs without launching a provider."""
import unittest
from pathlib import Path
from unittest import mock

from puppetmaster.budget import (
    BudgetPolicy,
)
from puppetmaster.eval_harness import adapter_apply_fn, builtin_cases
from puppetmaster.orchestrator import Orchestrator


POLICY = BudgetPolicy(max_usd=2.5, max_tokens_in=100, max_tokens_out=50,
                      max_attempts=1, max_elapsed_seconds=30)


class EvalBudgetTests(unittest.TestCase):

    def test_harness_preserves_adapter_options_and_policy(self):
        for policy in [POLICY, None]:
            with mock.patch.object(Orchestrator, 'run') as run:
                adapter_apply_fn(adapter='agentic', model='test-model', provider='test-provider',
                                 budget_policy=policy)(Path('/unused'), builtin_cases()[0])
                self.assertEqual(run.call_args.kwargs['budget_policy'], policy)
                payload = run.call_args.kwargs['specs'][0].payload
                self.assertEqual(payload['model'], 'test-model')
                self.assertEqual(payload['provider'], 'test-provider')
                self.assertIn('verify_command', payload)
                self.assertNotIn('max_cost_usd', payload)
                self.assertFalse(any(key.startswith('budget_') for key in payload))


if __name__ == '__main__':
    unittest.main()
