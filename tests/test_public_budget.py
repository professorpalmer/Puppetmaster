"""Public cumulative budgets survive CLI/MCP transport and durable replay."""
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster.budget import (
    BUDGET_FIELDS, BudgetPolicy, budget_cli_flags, budget_policy_from_inputs,
)
from puppetmaster.cli import build_parser
from puppetmaster.cli.commands_jobs import read_job_state
from puppetmaster import mcp_server as mcp
from puppetmaster.dashboard import build_job_snapshot
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.workers import WorkerSpec


POLICY = BudgetPolicy(0.25, 10000, 2000, 2, 60.5)
INPUTS = {'budget_' + key: value for key, value in asdict(POLICY).items()}
POLICY_PAYLOAD = {
    'timeout_seconds': 60,
    'max_output_tokens': 2000,
    'billing': 'plan',
    'budget_allowance': {
        'billing': 'plan',
        'cost_state': 'known',
        'plan_marginal_usd': 0,
        'tokens_in': 10000,
        'tokens_out': 2000,
        'elapsed_seconds': 60.5,
    },
}
POLICY_SPECS = [WorkerSpec(
    role='explore', instruction='test', adapter='local', payload=dict(POLICY_PAYLOAD),
)]





class PublicBudgetTests(unittest.TestCase):
    def test_validation_and_omission(self):
        self.assertIsNone(budget_policy_from_inputs({'max_cost_usd': 0.1}))
        self.assertEqual(budget_policy_from_inputs(INPUTS), POLICY)
        for field, kind in BUDGET_FIELDS.items():
            self.assertIsNotNone(budget_policy_from_inputs({'budget_' + field: 1}))
            for value in (0, -1, float('nan'), float('inf'), True, '2', [], 10**400):
                with self.subTest(field=field, value=str(value)[:20]):
                    with self.assertRaisesRegex(ValueError, 'budget_' + field):
                        budget_policy_from_inputs({'budget_' + field: value})
            if kind is int:
                with self.assertRaises(ValueError):
                    budget_policy_from_inputs({'budget_' + field: 1.5})
        self.assertEqual(BudgetPolicy(max_attempts=0).max_attempts, 0)

    def test_all_launch_parsers(self):
        parser = build_parser()
        for verb in ('run', 'cursor', 'claude', 'openai', 'codex', 'hermes',
                     'antigravity', 'agentic', 'edit', 'prewalk', 'swarm', 'review', 'browser', 'rerun'):
            with self.subTest(verb=verb):
                args = parser.parse_args([verb, 'test', *budget_cli_flags(POLICY)])
                self.assertEqual(budget_policy_from_inputs(vars(args)), POLICY)
                legacy = parser.parse_args([verb, 'test'])
                self.assertIsNone(budget_policy_from_inputs(vars(legacy)))
        args = parser.parse_args(['codex', 'test', '--max-cost-usd', '9',
                                  '--budget-max-usd', '1'])
        self.assertEqual(args.max_cost_usd, 9)
        self.assertEqual(budget_policy_from_inputs(vars(args)).max_usd, 1)

    def test_schemas_and_builders(self):
        for name in ('swarm_schema', 'review_schema', 'cursor_swarm_schema',
                     'codex_schema', 'claude_schema', 'cursor_implement_schema',
                     'implement_schema', 'edit_schema', 'browser_swarm_schema',
                     'prewalk_schema', 'agentic_schema', 'openai_schema'):
            props = getattr(mcp, name)()['properties']
            for key in INPUTS:
                self.assertEqual(props[key]['exclusiveMinimum'], 0)
        args = dict(INPUTS, goal='test', instruction='test', tasks=['test'], cwd='.')
        for name in ('cursor_command', 'codex_command', 'hermes_command',
                     'antigravity_command', 'edit_command', 'browser_swarm_command',
                     'prewalk_command', 'agentic_command', 'claude_command', 'openai_command'):
            with self.subTest(builder=name):
                command = getattr(mcp, name)(args)
                parsed = build_parser().parse_args(command)
                self.assertEqual(budget_policy_from_inputs(vars(parsed)), POLICY)
                self.assertNotIn('--max-cost-usd', command)
        command = mcp.codex_command(dict(args, max_cost_usd=7))
        self.assertEqual(command[command.index('--max-cost-usd') + 1], '7')
        self.assertEqual(command[command.index('--budget-max-usd') + 1], '0.25')

    def test_mcp_handlers_propagate_policy(self):
        args = dict(INPUTS, goal='test', cwd='.', adapter='local')
        with patch.object(mcp, '_platform_lock_preflight', return_value=None), patch.object(
            mcp, 'start_cli', return_value={}
        ) as start:
            mcp.start_codex(args)
            self.assertEqual(budget_policy_from_inputs(vars(build_parser().parse_args(
                start.call_args.args[0]))), POLICY)
            with patch.object(mcp, 'write_generated_swarm_config', return_value=Path('/tmp/config.json')):
                mcp.start_swarm(args)
            self.assertEqual(budget_policy_from_inputs(vars(build_parser().parse_args(
                start.call_args.args[0]))), POLICY)

    def test_orchestrator_persistence_and_replay(self):
        for store_type in (SwarmStore, SQLiteSwarmStore):
            with self.subTest(store=store_type.__name__), TemporaryDirectory() as root:
                store = store_type(Path(root))
                # Stop immediately after durable creation, before any worker dispatch.
                def stop(job):
                    raise InterruptedError(job.id)
                orchestrator = Orchestrator(store)
                with self.assertRaises(InterruptedError) as caught:
                    orchestrator.run('test', specs=POLICY_SPECS, launch_key='public-budget',
                                     budget_policy=POLICY, on_job_created=stop)
                job_id = str(caught.exception)
                reopened = store_type(Path(root))
                self.assertEqual(reopened.get_job(job_id).budget_policy, POLICY)
                self.assertEqual(reopened.status_snapshot(job_id, compact=True)['job']['budget_policy'], asdict(POLICY))
                self.assertEqual(read_job_state(reopened, job_id)['budget_policy'], asdict(POLICY))
                self.assertEqual(build_job_snapshot(reopened, job_id)['budget']['policy'], asdict(POLICY))
                replay = Orchestrator(reopened).run(
                    'test', specs=POLICY_SPECS, launch_key='public-budget', budget_policy=POLICY)
                self.assertEqual(replay.job.id, job_id)
                for other in (None, BudgetPolicy(max_attempts=3)):
                    with self.assertRaises(ValueError):
                        Orchestrator(reopened).run('test', launch_key='public-budget', budget_policy=other)
                with self.assertRaises(InterruptedError) as legacy:
                    orchestrator.run('legacy', on_job_created=stop)
                self.assertIsNone(reopened.get_job(str(legacy.exception)).budget_policy)


if __name__ == '__main__':
    unittest.main()
