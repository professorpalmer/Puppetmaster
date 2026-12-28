"""Scoped metadata wrappers preserve tombstones and snapshot failure envelopes."""
import hashlib
import io
import json
import subprocess
import sys
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import mcp_server, projections
from puppetmaster.cli import main
from puppetmaster.readonly import ReadUnavailable
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore


class FinalVetoRepairsTests(unittest.TestCase):
    def stores(self):
        for cls in (SwarmStore, SQLiteSwarmStore):
            with TemporaryDirectory() as tmp:
                yield cls(Path(tmp) / 'state')

    def cli(self, store, ref, command='job-summary-changes', **kwargs):
        args = [sys.executable, '-m', 'puppetmaster', '--state-dir', str(store.root),
                '--backend', store.backend_name, '--job-ref', json.dumps(ref), command, '--json']
        for key, value in kwargs.items():
            args.extend(['--' + key.replace('_', '-'), str(value)])
        return subprocess.run(args, capture_output=True, text=True, timeout=20)

    def mcp(self, store, ref, command='job-summary-changes', **kwargs):
        handler = {'job-summary-changes': mcp_server.run_job_summary_changes,
                   'job-summaries': mcp_server.run_job_summaries,
                   'selected-economics': mcp_server.run_selected_economics}[command]
        return json.loads(handler(dict(state_dir=str(store.root), backend=store.backend_name,
                                       job_ref=ref, **kwargs))['content'][0]['text'])

    def parity(self, store, ref, **kwargs):
        cli = self.cli(store, ref, **kwargs)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        body = json.loads(cli.stdout)
        self.assertEqual(body, self.mcp(store, ref, **kwargs))
        return body

    def test_no_ownership_preflight_body_reads_or_writes(self):
        for store in self.stores():
            job = store.create_job('metadata only')
            ref = store.job_ref(job.id).as_dict()
            checkpoint = store.read_job_summary_changes().revision
            store.delete_job(job.id)
            before = {str(p.relative_to(store.root)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
                      for p in store.root.rglob('*') if p.is_file()}
            original = projections.connection
            statements = []

            @contextmanager
            def guarded(reader, **kwargs):
                self.assertTrue(kwargs.get('metadata_only'))
                with original(reader, **kwargs) as c:
                    execute = c.execute

                    def checked(sql, args=()):
                        statements.append(sql)
                        self.assertNotRegex(sql.lower(), r'\b(insert|update|delete|replace|alter|create)\b')
                        self.assertNotRegex(sql.lower(), r'\b(jobs|tasks|artifacts)\b')
                        return execute(sql, args)
                    c.execute = checked
                    yield c

            with patch('puppetmaster.state.state_owns_job', side_effect=ReadUnavailable('locked')), \
                    patch.object(SwarmStore, 'bind_job_ref', side_effect=AssertionError('bind')), \
                    patch.object(SwarmStore, 'get_job', side_effect=AssertionError('body')), \
                    patch.object(projections, 'connection', guarded):
                self.assertTrue(self.mcp(store, ref, after_revision=checkpoint)['items'][0]['deleted'])
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = main(['--state-dir', str(store.root), '--backend', store.backend_name,
                               '--job-ref', json.dumps(ref), 'job-summary-changes',
                               '--after-revision', str(checkpoint), '--json'])
                self.assertEqual(rc, 0)
                self.assertTrue(json.loads(out.getvalue())['items'][0]['deleted'])
            self.assertTrue(self.parity(store, ref, after_revision=checkpoint)['items'][0]['deleted'])
            after = {str(p.relative_to(store.root)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
                     for p in store.root.rglob('*') if p.is_file()}
            self.assertEqual(before, after)
            self.assertTrue(any('projection_changes' in sql for sql in statements))
