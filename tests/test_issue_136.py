"""Issue #136: selection-independent launch billing and honest valuation."""
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic_env  # noqa: F401
from puppetmaster.model_registry import ModelSpec, stamp_model_billing
from puppetmaster.platform_billing import detect_codex_billing
from puppetmaster.store import SwarmStore
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.models import Artifact, ArtifactType, JobStatus
from puppetmaster.usage import token_usage


class Issue136Tests(unittest.TestCase):

    def test_codex_auth_seams(self):
        import json
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            for mode, expected in (('chatgpt','plan'),('apikey','api')):
                (home/'auth.json').write_text(json.dumps({'auth_mode':mode}),encoding='utf-8')
                result = detect_codex_billing(env={'CODEX_HOME':tmp},home=home,run=lambda cmd: self.fail('unexpected CLI'))
                self.assertEqual(result.billing,expected)
            (home/'auth.json').unlink()
            for output, expected in (('Logged in using ChatGPT','plan'),('Logged in using API key','api'),('unavailable','unknown'),('Logged in','unknown')):
                self.assertEqual(detect_codex_billing(env={'CODEX_HOME':tmp},home=home,run=lambda cmd:(0,output,'')).billing,expected)

    def test_absent_registry_missing_billing_cost_reopen(self):
        from puppetmaster.cost import build_cost_report, price_job, price_job_from_artifacts
        for backend in (SwarmStore, SQLiteSwarmStore):
            with self.subTest(backend=backend.__name__), TemporaryDirectory() as tmp:
                store = backend(Path(tmp) / 'state')
                job = store.create_job('legacy absent registry')
                usage = Artifact(job_id=job.id, task_id='t', type=ArtifactType.VERIFICATION,
                    created_by='test', confidence=1, evidence=['fixture'],
                    payload={'check':'usage', 'result':'ok', 'model':'removed-model',
                             'real_cost_usd':5, **token_usage(sdk_usage={'input_tokens':10, 'output_tokens':2})})
                store.save_artifact(usage)
                with patch('puppetmaster.cost.load_registry', return_value=[]):
                    store.update_job_status(job.id, JobStatus.COMPLETE)
                reopened = backend(Path(tmp) / 'state')
                report = build_cost_report(reopened, job.id, [])
                self.assertIsNone(report['actual_cost']['total_marginal_cost_usd'])
                self.assertIsNone(report['actual_cost']['measured_cost_usd'])
                self.assertEqual(report['actual_cost']['tasks'][0]['billing'], 'unknown')
                selected = reopened.get_selected_economics(reopened.job_ref(job.id))
                for metric in (selected.totals.api_cost_usd, selected.totals.plan_marginal_cost_usd,
                               selected.totals.api_equivalent_cost_usd):
                    self.assertIsNone(metric.total)
                    self.assertEqual(metric.state, 'unknown')
                for priced in (price_job([usage], []), price_job_from_artifacts([usage])):
                    self.assertFalse(priced.tasks[0].priced)
                    self.assertEqual(priced.measured_cost_usd, 0)

    def test_custom_command_conflicting_auth_failure_and_redaction(self):
        cases = [(0, 'Logged in using API key SECRET', 'api'),
                 (0, 'Logged in using ChatGPT SECRET', 'plan'),
                 (1, 'Logged in using API key SECRET', 'unknown'),
                 (127, 'SECRET', 'unknown'), (124, 'SECRET', 'unknown'),
                 (0, 'SECRET', 'unknown'), (0, 'API key unavailable SECRET', 'unknown')]
        with TemporaryDirectory() as tmp:
            (Path(tmp) / 'auth.json').write_text('{"auth_mode":"chatgpt"}')
            for code, output, expected in cases:
                with self.subTest(code=code, expected=expected), patch.dict(os.environ, {'CODEX_HOME':tmp, 'PUPPETMASTER_BILLING_TTL_SECONDS':'0'}, clear=True):
                    status = detect_codex_billing(codex_command='custom-codex',
                        run=lambda cmd: (code, output, 'SECRET'))
                    self.assertEqual(status.billing, expected)
                    self.assertNotIn('SECRET', str(status))
                    model = ModelSpec(id='codex/test', adapter='codex', adapter_model_name='test',
                        billing='unknown', payload_defaults={'executable':['custom-codex']})
                    with patch('puppetmaster.platform_billing._default_runner', return_value=(code,output,'SECRET')):
                        result = stamp_model_billing({'model':model.id}, model)
                        self.assertEqual(result['billing'], expected)
                        self.assertNotIn('SECRET', str(result))
                        explicit = stamp_model_billing({'model':model.id, 'billing':'plan'}, model)
                        self.assertEqual(explicit['billing_source'], 'explicit')
                        self.assertEqual(explicit['billing'], 'plan')
