"""Budget admission at real WorkerRuntime and provider invocation boundaries."""
import sys
import io
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from test_invocation_accounting import RuntimeAccountingContract, Adapter, CliAdapter, ProviderAdapter, verification
from puppetmaster.adapters import StreamedProcess
from puppetmaster.budget import BudgetPolicy, BudgetAdmissionError
from puppetmaster.invocation import execution_scope, invocation
from puppetmaster.models import new_id
from puppetmaster.providers import ProviderError
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore


# Ends a test that hangs. A busy Windows runner can need 8 s for a step of 0.6 s.
_HANG_GUARD_SECONDS = 60


class BudgetRuntimeContract:
    store_type = SwarmStore
    setUp = RuntimeAccountingContract.setUp
    run_adapter = RuntimeAccountingContract.run_adapter
    records = RuntimeAccountingContract.records

    def configure(self, policy, **payload):
        self.store.save_job(replace(self.job, budget_policy=policy))
        self.task = replace(self.task, payload={**self.task.payload, **payload})
        self.store.save_task(self.task)

    def snapshot(self):
        return self.store_type(self.root).budget_snapshot(self.job.id)

    def test_stream_terminal_controls_budget_settlement(self):
        from puppetmaster import providers
        protocols = [
            (providers._openai_chat_stream,
             [{'choices': [{'delta': {'content': 'partial'}, 'finish_reason': 'stop'}],
               'usage': {'prompt_tokens': 0, 'completion_tokens': 0, 'cost': 0}}], '[DONE]'),
            (providers._openai_chat_stream,
             [{'choices': [{'delta': {'content': 'partial'}, 'finish_reason': 'stop'}]}],
             '[DONE]'),
            (providers._openai_chat_stream,
             [{'choices': [{'delta': {'content': 'partial'}}],
               'usage': {'prompt_tokens': 0, 'completion_tokens': 0, 'cost': 0}}], '[DONE]'),
            (providers._anthropic_chat_stream,
             [{'type': 'message_start', 'message': {'usage': {
                 'input_tokens': 0, 'output_tokens': 0, 'cost': 0}}},
              {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'partial'}}],
             {'type': 'message_stop'}),
            (providers._openai_responses_chat_stream,
             [{'type': 'response.output_text.delta', 'delta': 'partial'}],
             {'type': 'response.completed', 'response': {'status': 'completed',
                 'usage': {'input_tokens': 0, 'output_tokens': 0, 'cost': 0}}}),
        ]
        for parser, chunks, terminal in protocols:
            for terminated in (False, True):
                with self.subTest(parser=parser.__name__, terminated=terminated):
                    # Each case has its own durable job and budget.
                    self.job = self.store.create_job('stream budget')
                    self.task = replace(self.task, job_id=self.job.id, id=new_id("task"))
                    self.configure(BudgetPolicy(max_tokens_in=10), billing='api',
                                   budget_allowance={'tokens_in': 10})
                    events = chunks + ([terminal] if terminated else [])
                    wire = ''.join('data: ' + (e if isinstance(e, str) else json.dumps(e)) + '\n\n'
                                   for e in events).encode()
                    with mock.patch.object(providers, '_open_stream', return_value=io.BytesIO(wire)):
                        turn = parser(base_url='https://test', api_key=None, model='test',
                                      messages=[], tools=None, extra={}, headers={}, timeout=1, on_delta=None)
                    self.assertEqual(turn.accounting_complete, terminated)
                    with execution_scope(self.store, SimpleNamespace(id='run'), self.task):
                        with mock.patch('puppetmaster.adapters.agentic.provider_chat', return_value=turn), \
                                mock.patch('puppetmaster.adapters.agentic.get_provider_circuit_breaker'), \
                                mock.patch('puppetmaster.rate_limit_state.admit_or_raise'):
                            ProviderAdapter()._provider_call(provider='openai', model='test',
                                messages=[], tools=None, extra={}, timeout=1, max_retries=0)
                        state = self.snapshot()['reservations'][0]['state']
                        if not terminated or not turn.accounting_usage:
                            self.assertEqual(state, 'pending_reconciliation')
                            # An unsettled attempt never settles here: the next one
                            # waits for it, then still fails closed.
                            with self.assertRaisesRegex(BudgetAdmissionError, "waited"), \
                                    mock.patch('puppetmaster.invocation.DEFAULT_BUDGET_WAIT_SECONDS', 0.2), \
                                    mock.patch('puppetmaster.invocation.BUDGET_WAIT_POLL_SECONDS', 0.05):
                                with invocation():
                                    self.fail('truncated stream reopened capped admission')
                        else:
                            self.assertEqual(state, 'settled')

    def test_lease_loss_in_http_request_construction_blocks_all_transports(self):
        from puppetmaster import providers, bedrock
        transports = [providers._post_json, providers._open_stream,
                      bedrock._post_bedrock, bedrock._open_bedrock_event_stream,
                      bedrock._get_bedrock]
        import urllib.request
        original = urllib.request.Request
        for transport in transports:
            with self.subTest(transport=transport.__name__):
                self.runtime._lease_lost.clear()
                self.job = self.store.create_job('transport lease')
                self.task = replace(self.task, job_id=self.job.id, id=new_id('task'))
                self.configure(BudgetPolicy(max_attempts=2))
                def prepare(*args, **kwargs):
                    request = original(*args, **kwargs)
                    self.runtime._lease_lost.set()
                    return request
                with execution_scope(self.store, SimpleNamespace(id='run'), self.task,
                                     lease_lost=self.runtime._lease_lost.is_set):
                    with self.assertRaises(BudgetAdmissionError), invocation():
                        with mock.patch('urllib.request.Request', side_effect=prepare), \
                                mock.patch('urllib.request.urlopen') as network:
                            kwargs = {} if transport is bedrock._get_bedrock else {'body': {}}
                            transport('https://test', headers={}, timeout=1, **kwargs)
                    network.assert_not_called()
                self.assertEqual(self.snapshot()['reservations'][0]['state'], 'pending_reconciliation')

    def test_lease_loss_in_cli_environment_preparation_blocks_spawn(self):
        from puppetmaster.adapters import _streaming
        self.configure(BudgetPolicy(max_attempts=2))
        def lose(*args, **kwargs):
            self.runtime._lease_lost.set()
        with execution_scope(self.store, SimpleNamespace(id='run'), self.task,
                             lease_lost=self.runtime._lease_lost.is_set):
            with self.assertRaises(BudgetAdmissionError), invocation():
                with mock.patch.object(_streaming, 'stamp_worker_env', side_effect=lose), \
                        mock.patch.object(_streaming.subprocess, 'Popen') as spawn:
                    _streaming.run_streamed_subprocess(command=['test'], env={}, task=self.task,
                        sidecar_name='lease', timeout_seconds=1)
            spawn.assert_not_called()
        self.assertEqual(self.snapshot()['reservations'][0]['state'], 'pending_reconciliation')

    def test_codex_terminal_usage_settles_but_missing_usage_stays_unknown(self):
        for billing, usage, settled in (
                ('api', {'input_tokens': 0, 'output_tokens': 0, 'cost': 0}, True),
                ('plan', {'input_tokens': 0, 'output_tokens': 0}, True),
                ('plan', {'input_tokens': 0}, False),
                ('plan', {}, False), ('api', None, False)):
            with self.subTest(billing=billing, usage=usage):
                self.job = self.store.create_job('codex terminal')
                self.task = replace(self.task, job_id=self.job.id, id=new_id("task"))
                self.runtime.job_id = self.job.id
                self.configure(BudgetPolicy(max_tokens_in=10), billing=billing,
                               budget_allowance={'tokens_in': 10})
                event = {'type': 'turn.completed'}
                if usage is not None:
                    event['usage'] = usage
                self.run_adapter(CliAdapter(lambda task: StreamedProcess(
                    returncode=0, stdout=json.dumps(event), stderr='')))
                self.assertEqual(self.snapshot()['reservations'][0]['state'],
                                 'settled' if settled else 'pending_reconciliation')

    def test_reset_reopen_cannot_erase_attempt_cap(self):
        self.configure(BudgetPolicy(max_attempts=1))
        self.run_adapter(Adapter(lambda task: [verification(task)]))
        self.store.reset_subgraph(self.job.id, [self.task.id])
        call = mock.Mock()
        self.run_adapter(Adapter(call))
        call.assert_not_called()
        self.assertEqual(self.snapshot()['totals']['attempts'], 1)
        self.assertEqual(self.snapshot()['reservations'][0]['state'], 'pending_reconciliation')

    def test_settled_consumption_blocks_next_allowance(self):
        self.configure(BudgetPolicy(max_usd=1), billing='api', budget_allowance={
            'billing': 'api', 'cost_state': 'known', 'api_usd': 0.75})
        with execution_scope(self.store, SimpleNamespace(id='run'), self.task):
            with invocation() as capture:
                capture.observe({'cost_usd': 0.5}, cost_basis='api', final=True)
            with self.assertRaises(BudgetAdmissionError):
                with invocation():
                    self.fail('remaining budget cannot cover allowance')
        self.assertEqual(self.snapshot()['totals']['marginal_usd']['total'], 0.5)
        self.assertEqual(self.snapshot()['totals']['attempts'], 1)

    def test_conflicting_callback_cannot_settle_stale_snapshot(self):
        self.configure(BudgetPolicy(max_attempts=1), billing='api')
        with execution_scope(self.store, SimpleNamespace(id='run'), self.task):
            with invocation() as capture:
                capture.observe({'cost_usd': 0}, cost_basis='api', final=True)
                capture.observe({'cost_usd': 1}, cost_basis='api', final=True)
        self.assertEqual(self.snapshot()['reservations'][0]['state'], 'pending_reconciliation')

    def test_provider_retry_is_separately_admitted(self):
        self.configure(BudgetPolicy(max_attempts=1))
        with mock.patch('puppetmaster.adapters.agentic.provider_chat',
                        side_effect=ProviderError('retry', status=500, reason='server_error')) as call, \
                mock.patch('time.sleep'), \
                mock.patch('puppetmaster.adapters.agentic.provider_key_pool', return_value=['test']):
            self.run_adapter(ProviderAdapter())
        self.assertEqual(call.call_count, 1)
        self.assertEqual(self.snapshot()['totals']['attempts'], 1)

    def test_crash_without_finally_keeps_pending_after_reopen(self):
        self.configure(BudgetPolicy(max_attempts=1))
        script = """
import os, sys
from types import SimpleNamespace
from puppetmaster.store import SwarmStore
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.invocation import execution_scope, invocation
store = (SQLiteSwarmStore if sys.argv[1] == 'sqlite' else SwarmStore)(sys.argv[2])
task = store.get_task_by_id(sys.argv[3])
with execution_scope(store, SimpleNamespace(id='crashed-run'), task):
    with invocation():
        os._exit(23)
"""
        result = subprocess.run([sys.executable, '-c', script,
            'sqlite' if self.store_type is SQLiteSwarmStore else 'file', str(self.root), self.task.id],
            capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(self.snapshot()['reservations'][0]['state'], 'pending_reconciliation')
        call = mock.Mock()
        self.run_adapter(Adapter(call))
        call.assert_not_called()

    def test_concurrent_invocations_cannot_both_take_last_attempt(self):
        self.configure(BudgetPolicy(max_attempts=1))
        barrier = Barrier(2)
        dispatched = []
        def call(index):
            store = self.store_type(self.root)
            barrier.wait(timeout=5)
            try:
                with execution_scope(store, SimpleNamespace(id=f'run-{index}'), self.task):
                    with invocation():
                        dispatched.append(index)
                        return True
            except (BudgetAdmissionError, RuntimeError):
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            admitted = list(pool.map(call, [1, 2]))
        self.assertEqual(sum(admitted), 1)
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(self.snapshot()['totals']['attempts'], 1)
