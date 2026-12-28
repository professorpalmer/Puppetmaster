"""Adversarial regressions from the independent v1.25 release review."""
import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
from test_marionette_attach_blockers import fingerprint
from puppetmaster.attempts import ExecutionAttempt
from puppetmaster.contracts import CursorCodec
from puppetmaster.identity import StoreIdentityError
from puppetmaster.models import JobRef
from puppetmaster.projections import connection
from puppetmaster.readonly import ReadUnavailable
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.store_factory import create_store


class Review2Repairs(unittest.TestCase):
    def stores(self):
        for cls in (SwarmStore, SQLiteSwarmStore):
            with TemporaryDirectory() as tmp:
                store = cls(Path(tmp) / 'state')
                job = store.create_job('review proof')
                ref = store.job_ref(job.id)
                store.record_attempt(ExecutionAttempt(job.id, 't', 'r1', 'a1', 'now', 'codex'))
                store.record_attempt(ExecutionAttempt(job.id, 't', 'r2', 'a2', 'now', 'codex'))
                yield store, job, ref

    def test_emitted_cursor_roundtrips_or_page_is_unavailable_without_advance(self):
        for store, job, ref in self.stores():
            for prefix, size in (('a', 800), ('漢', 600)):
                with connection(store) as c:
                    c.execute("DELETE FROM projection_current WHERE kind='task'")
                    for suffix in ('1', '2'):
                        c.execute("""INSERT INTO projection_current(kind,job_id,id,status,revision,stamp)
                            VALUES('task',?,?,'queued',0,'known')""", (job.id, prefix * size + suffix))
                page = store.list_task_refs(ref, limit=1)
                if prefix == 'a':
                    self.assertEqual(page.outcome, 'partial')
                    self.assertLessEqual(len(page.next_cursor), 4096)
                    self.assertTrue(store.list_task_refs(ref, cursor=page.next_cursor).items)
                else:
                    self.assertEqual(page.outcome, 'unavailable')
                    self.assertIsNone(page.next_cursor)
        with self.assertRaises(ReadUnavailable):
            CursorCodec(b'secret').encode(dict(v=1, scope='s', last='x' * 5000))

    def test_unmigrated_v5_legacy_binding_reads_without_identity_bootstrap(self):
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp) / 'state')
            job = store.create_job('legacy')
            ref = JobRef(job.id, store.job_ref(job.id).state_id)
            with closing(sqlite3.connect(store.db_path)) as c, c:
                c.execute("UPDATE metadata SET value='5' WHERE key='schema_version'")
                c.execute("DELETE FROM metadata WHERE key='incarnation'")
            before = fingerprint(store.root)
            attached = create_store('sqlite', store.root, mode='attach')
            attached.bind_job_ref(ref, legacy_read=True)
            self.assertEqual(attached.get_job(job.id), job)
            self.assertEqual(attached.list_job_summaries(job_ref=ref).items[0].job_ref, ref)
            for operation in (lambda: attached.bind_job_ref(ref),
                              lambda: attached.request_cancellation(ref, 'stop', [])):
                with self.assertRaises(StoreIdentityError):
                    operation()
            result = subprocess.run([sys.executable, '-m', 'puppetmaster', '--state-dir', str(store.root),
                '--backend', 'sqlite', '--job-ref', json.dumps(ref.as_dict()),
                'await', job.id, '--json', '--timeout-seconds', '0.001'], capture_output=True, text=True)
            self.assertIn(result.returncode, (0, 1), result.stderr)
            self.assertEqual(json.loads(result.stdout)['job_ref'], ref.as_dict())
            self.assertEqual(fingerprint(store.root), before)

    def test_post_launch_reference_failure_reaps_owned_launcher(self):
        from puppetmaster import mcp_server, swarm_launch
        real_popen = subprocess.Popen
        for module in (mcp_server, swarm_launch):
            with TemporaryDirectory() as tmp:
                owned = []
                def spawn(*args, **kwargs):
                    process = real_popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                         start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    owned.append(process)
                    return process
                try:
                    with patch.object(module.subprocess, 'Popen', side_effect=spawn), \
                            patch.object(module, 'wait_for_job_id', return_value='job_started'), \
                            patch('puppetmaster.identity.' + ('make_ref' if module is mcp_server else 'reference_at'),
                                  side_effect=StoreIdentityError('post-launch proof')):
                        with self.assertRaisesRegex(StoreIdentityError, 'post-launch proof'):
                            if module is mcp_server:
                                module.start_cli(['cursor', 'review', 'goal'], dict(cwd=tmp, state_dir=str(Path(tmp) / 'state')))
                            else:
                                module.detach_analysis_swarm(goal='goal', roles=['explore'], adapter='codex',
                                    state_dir=Path(tmp) / 'state', cwd=tmp)
                    self.assertEqual(len(owned), 1)
                    self.assertIsNotNone(owned[0].poll())
                finally:
                    for process in owned:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
