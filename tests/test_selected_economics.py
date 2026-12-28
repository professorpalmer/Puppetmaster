from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


from puppetmaster.models import JobStatus
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore


class SelectedEconomicsTests(unittest.TestCase):
    def stores(self):
        for cls in (SwarmStore, SQLiteSwarmStore):
            with TemporaryDirectory() as tmp:
                yield cls(Path(tmp) / 'state')

    def usage(self, store, job, *, task_id='t', cost=3, result='passed', sdk=None, legacy=False):
        from puppetmaster.models import Artifact, ArtifactType
        from puppetmaster.usage import token_usage
        payload = dict(check='test', result=result, model='mid-v1', real_cost_usd=cost)
        payload.update(token_usage(sdk_usage={'inputTokens': 10, 'outputTokens': 2} if sdk is None else sdk))
        if legacy:
            payload.pop('selected_facts', None)
        artifact = Artifact(job_id=job.id, task_id=task_id, type=ArtifactType.VERIFICATION,
                            created_by='worker', confidence=1, evidence=['test'], payload=payload)
        store.save_artifact(artifact)
        return artifact

    def freeze_job(self, store, job):
        from unittest.mock import patch
        from tests.test_cost_report import _registry
        with patch('puppetmaster.cost.load_registry', return_value=_registry()):
            store.update_job_status(job.id, JobStatus.COMPLETE)
        return store.get_selected_economics(store.job_ref(job.id))

    def test_unicode_boundaries_and_huge_goals(self):
        from puppetmaster.job_display import preview
        values = ['', 'a'*511, 'a'*512, 'a'*513, '界'*171, '😀'*129,
                  'a'*509 + '界x', 'e\u0301'*200, '👩\u200d💻'*60,
                  '\0' + 'a'*510 + '😀', 'a'*511 + '\0x', 'x'*1_000_000]
        for store in self.stores():
            job = store.create_job('seed')
            for goal in values:
                with self.subTest(backend=store.backend_name, length=len(goal), prefix=goal[:8]):
                    store.save_job(replace(job, goal=goal))
                    row = store.list_job_summaries().items[0]
                    self.assertEqual((row.goal_preview, row.goal_preview_truncated), preview(goal))
                    self.assertLessEqual(len(row.goal_preview.encode()), 512)
                    self.assertTrue(goal.startswith(row.goal_preview))
            # JSON permits escaped lone surrogates; they are not Unicode scalars.
            for goal in ('\ud800', 'a'*512 + '\udfff', '\0\ud800', None, 123):
                store.save_job(replace(job, goal=goal))
                row = store.list_job_summaries().items[0]
                self.assertIsNone(row.goal_preview)
                self.assertIsNone(row.goal_preview_truncated)
        class BoundedString(str):
            def __getitem__(self, key):
                self.assertion(key)
                return super().__getitem__(key)
            def assertion(self, key):
                if not isinstance(key, slice) or key.stop > 513:
                    raise AssertionError('unbounded goal inspection')
            def encode(self, *args, **kwargs):
                raise AssertionError('encoded full goal')
        self.assertEqual(preview(BoundedString('x'*1_000_000)), ('x'*512, True))

    def test_selected_not_attempted_freeze_late_replay_and_conflict(self):
        from puppetmaster.attempts import ExecutionAttempt, UsageObservation
        from puppetmaster.consumption import build_attempt_consumption_report
        import copy
        import sqlite3
        from puppetmaster.contracts import ContractConflict
        for store in self.stores():
            job = store.create_job('selected economics')
            self.usage(store, job, cost=7, result='failed')
            self.usage(store, job, cost=3)
            for ident, amount in (('failed',7), ('success',3)):
                store.record_attempt(ExecutionAttempt(job.id,'t',ident,ident,'now','codex'))
                store.record_usage_observation(UsageObservation(job.id,ident,ident,'sdk','now',cost_state='measured',cost_basis='api',cost_usd=amount))
            frozen = self.freeze_job(store, job)
            self.assertEqual(frozen.outcome, 'available')
            self.assertEqual(frozen.selected_count, 1)
            self.assertEqual(frozen.totals.api_cost_usd.total, 3)
            self.assertEqual(build_attempt_consumption_report(store, job.id).totals.api_cost_usd.total, 10)
            self.assertEqual(frozen.totals.tokens_in.total, 10)
            self.assertIsNone(frozen.totals.cache_read_tokens.total)
            self.usage(store, job, cost=900, sdk={'inputTokens':20, 'outputTokens':2})
            store.record_usage_observation(UsageObservation(job.id,'success','late','sdk','later',cost_state='measured',cost_basis='api',cost_usd=4))
            late = store.get_selected_economics(store.job_ref(job.id))
            self.assertEqual(late.totals, frozen.totals)
            self.assertEqual(late.receipt_digest, frozen.receipt_digest)
            self.assertGreater(late.summary_revision, frozen.summary_revision)
            source = store.get_job(job.id)
            store.save_job(source)
            conflicting = copy.deepcopy(source.cost_receipt)
            conflicting['actual_cost']['total_marginal_cost_usd'] = 999
            with self.assertRaises((ContractConflict, sqlite3.IntegrityError)):
                store.save_job(replace(source, cost_receipt=conflicting))
            self.assertEqual(store.get_selected_economics(store.job_ref(job.id)).totals, frozen.totals)
            if store.backend_name == 'file':
                store.repair_metadata_index()
                self.assertEqual(store.get_selected_economics(store.job_ref(job.id)).totals, frozen.totals)
            store.update_job_status(job.id, JobStatus.RUNNING)
            self.assertEqual(store.get_selected_economics(store.job_ref(job.id)).reason,'no_terminal_receipt')
            renewed = self.freeze_job(store, job)
            self.assertEqual(renewed.totals.api_cost_usd.total, 900)
            store.delete_job(job.id)
            with self.assertRaises(KeyError):
                store.get_selected_economics(frozen.job_ref)

    def test_zero_estimates_unknown_and_mixed_bases(self):
        from tests.test_cost_report import _routing
        for store in self.stores():
            job = store.create_job('zero')
            self.usage(store, job, cost=0, sdk={'inputTokens': 0})
            zero = self.freeze_job(store, job)
            self.assertEqual((zero.totals.api_cost_usd.total, zero.totals.api_cost_usd.state), (0,'measured'))
            self.assertEqual((zero.totals.tokens_in.total,zero.totals.tokens_in.state),(0,'measured'))
            self.assertIsNone(zero.totals.tokens_out.total)
            job2 = store.create_job('legacy token ambiguity')
            self.usage(store, job2, legacy=True)
            legacy = self.freeze_job(store, job2)
            self.assertIsNone(legacy.totals.tokens_in.total)
            self.assertEqual(legacy.totals.api_cost_usd.total,3)
            job3 = store.create_job('mixed')
            self.usage(store, job3, task_id='api', cost=3)
            self.usage(store, job3, task_id='plan', cost=None)
            store.save_artifact(_routing(job3.id,'plan','mid-model',billing='plan'))
            mixed = self.freeze_job(store, job3)
            for field in ('api_cost_usd','plan_marginal_cost_usd'):
                metric = getattr(mixed.totals,field)
                self.assertIsNone(metric.total)
                self.assertEqual((metric.state,metric.known_selected,metric.unknown_selected),('partial',1,1))
            job4 = store.create_job('estimated')
            self.usage(store, job4, cost=None, sdk={})
            estimated = self.freeze_job(store,job4)
            self.assertEqual((estimated.totals.tokens_in.total,estimated.totals.tokens_in.state),(0,'estimated'))
            self.assertEqual(estimated.totals.api_equivalent_cost_usd.state,'estimated')
            self.assertIsNone(estimated.totals.api_cost_usd.total)

    def test_snapshot_fields_revision_tombstone(self):
        for store in self.stores():
            jobs = [store.create_job(str(n)) for n in range(3)]
            first = store.list_job_summaries(limit=1)
            seen = first.items[0].id
            target = next(j for j in jobs if j.id != seen)
            original = target.goal
            store.save_job(replace(target,goal='changed',status=JobStatus.COMPLETE))
            page = store.list_job_summaries(cursor=first.next_cursor,limit=2)
            row = next(r for r in page.items if r.id == target.id)
            self.assertEqual((row.goal_preview,row.delivery),(original,'pending'))
            self.assertEqual(store.get_selected_economics(row.job_ref,expected_summary_revision=row.revision).reason,'selection_changed')
            revision = store.list_job_summaries().revision
            store.delete_job(target.id)
            tombstone = next(r for r in store.read_job_summary_changes(after_revision=revision).items if r.id==target.id)
            self.assertTrue(tombstone.deleted)
            self.assertEqual((tombstone.goal_preview,tombstone.delivery),('changed','unverified'))

    def test_cli_mcp_and_python39_wire(self):
        import ast
        import contextlib
        import io
        import json
        from puppetmaster.cli import main
        from puppetmaster.mcp_server import run_job_summaries,run_job_summary_changes,run_selected_economics
        for store in self.stores():
            job=store.create_job('wire')
            ref=store.job_ref(job.id)
            args={'state_dir':str(store.root),'backend':store.backend_name,'job_ref':ref.as_dict()}
            for command,handler in (('job-summaries',run_job_summaries),('job-summary-changes',run_job_summary_changes),('selected-economics',run_selected_economics)):
                out=io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc=main(['--state-dir',str(store.root),'--backend',store.backend_name,'--job-ref',json.dumps(ref.as_dict()),command,'--json'])
                self.assertEqual(rc,0)
                cli=json.loads(out.getvalue())
                mcp=json.loads(handler(args)['content'][0]['text'])
                self.assertEqual(cli,mcp)
                self.assertLessEqual(len(out.getvalue().encode()),262145 if command!='selected-economics' else 8193)
        for path in ('puppetmaster/job_display.py','puppetmaster/selected_economics.py','puppetmaster/projections.py'):
            ast.parse(Path(path).read_text(),feature_version=(3,9))

    def test_pending_and_same_path_replacement(self):
        from puppetmaster.projections import connection
        from puppetmaster.identity import StoreIdentityError
        for store in self.stores():
            job=store.create_job('identity')
            self.usage(store,job)
            frozen=self.freeze_job(store,job)
            with connection(store) as c:
                c.execute("INSERT INTO projection_pending VALUES('interrupted')")
            self.assertEqual(store.get_selected_economics(frozen.job_ref).reason,'projection_pending')
            with connection(store) as c:
                c.execute('DELETE FROM projection_pending')
            root=store.root
            root.rename(root.parent/'old')
            replacement=type(store)(root)
            replacement.create_job('new store')
            with self.assertRaises(StoreIdentityError):
                replacement.get_selected_economics(frozen.job_ref)
            with self.assertRaises(StoreIdentityError):
                store.get_selected_economics(frozen.job_ref)

    def test_real_legacy_projection_layout_upgrade(self):
        from puppetmaster.projections import connection
        from puppetmaster.job_display import FIELDS
        for version in (5,6):
            for store in self.stores():
                job=store.create_job('migration goal')
                ref=store.job_ref(job.id)
                with connection(store) as c:
                    secret=c.execute("SELECT value FROM projection_meta WHERE key='secret'").fetchone()[0]
                    for row in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                        c.execute('DROP TRIGGER "'+row[0]+'"')
                    for table in ('projection_current','projection_changes','projection_versions'):
                        for field in FIELDS:
                            c.execute('ALTER TABLE '+table+' DROP COLUMN '+field)
                    c.execute('DROP TABLE selected_economics_current')
                    c.execute("DELETE FROM projection_meta WHERE key='display_economics_version'")
                    if store.backend_name=='sqlite':
                        c.execute("UPDATE metadata SET value=? WHERE key='schema_version'",(str(version),))
                reader=type(store)(store.root)
                old=reader.list_job_summaries()
                self.assertEqual(old.outcome,'complete')
                self.assertIsNone(old.items[0].goal_preview)
                self.assertEqual(reader.get_selected_economics(ref).reason,'projection_missing')
                reader.init()
                self.assertEqual(reader.incarnation,ref.incarnation)
                self.assertEqual(reader.list_job_summaries().items[0].goal_preview,'migration goal')
                with connection(reader) as c:
                    self.assertEqual(c.execute("SELECT value FROM projection_meta WHERE key='secret'").fetchone()[0],secret)
                    for table in ('projection_current','projection_changes','projection_versions'):
                        columns={r[1] for r in c.execute('PRAGMA table_info('+table+')')}
                        self.assertTrue(set(FIELDS)<=columns)
