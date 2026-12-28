from contextlib import closing
"""Marionette attach-proof shape and historical scope authority regressions."""
import hashlib
import json
import sqlite3
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
from readonly_fixtures import file_bytes

from puppetmaster.identity import StoreIdentityError
from puppetmaster.projections import connection
from puppetmaster.sqlite_store import SqliteSchemaError
from puppetmaster.store_factory import create_store


def fingerprint(root):
    paths = [root] + sorted(root.rglob('*')) if root.exists() else []
    return {str(p.relative_to(root)): (
        hashlib.sha256(file_bytes(p)).hexdigest() if p.is_file() else None,
        p.stat().st_mode, p.stat().st_ino, p.stat().st_size,
        p.stat().st_mtime_ns, p.stat().st_ctime_ns) for p in paths}


def locked_fingerprint(root):
    import ast
    import subprocess
    script = "import sys; sys.path.insert(0, 'tests'); from test_marionette_attach_blockers import fingerprint; from pathlib import Path; print(repr(fingerprint(Path(sys.argv[1]))))"
    return ast.literal_eval(subprocess.check_output([sys.executable, '-c', script, str(root)], text=True))


class MarionetteBlockerTests(unittest.TestCase):
    def stores(self):
        for backend in ('sqlite', 'file'):
            with TemporaryDirectory() as tmp:
                store = create_store(backend, Path(tmp) / 'state', mode='ensure')
                job = store.create_job('owned', origin='host', project_id='repo', session_id='session')
                yield store, job

    def delete_mode(self, store):
        path = store.root / ('state.sqlite3' if store.backend_name == 'sqlite' else 'metadata.sqlite3')
        with closing(sqlite3.connect(path)) as c, c:
            self.assertEqual(c.execute('PRAGMA journal_mode=DELETE').fetchone()[0], 'delete')
        return path

    def test_rejected_attach_old_delete_database_preserves_proof(self):
        for version in ('1', '999'):
            with TemporaryDirectory() as tmp:
                root = Path(tmp) / 'state'
                root.mkdir(mode=0o755)
                db = root / 'state.sqlite3'
                with closing(sqlite3.connect(db)) as c, c:
                    c.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)')
                    c.execute('INSERT INTO metadata VALUES(\'schema_version\',?)', (version,))
                before = fingerprint(root)
                with self.assertRaises(SqliteSchemaError):
                    create_store('sqlite', root, mode='attach')
                self.assertEqual(fingerprint(root), before)
                probe = create_store('sqlite', root)
                self.assertEqual(probe.schema_status()['journal_mode'], 'delete')
                self.assertEqual(fingerprint(root), before)

    def test_missing_and_recreated_roots_are_not_bootstrapped(self):
        for backend in ('sqlite', 'file'):
            with TemporaryDirectory() as tmp:
                root = Path(tmp) / 'missing'
                selected = create_store(backend, root)
                self.assertFalse(root.exists())
                self.assertEqual(selected.list_job_summaries().outcome, 'unavailable')
                with self.assertRaises((sqlite3.OperationalError, SqliteSchemaError)):
                    create_store(backend, root, mode='attach')
                self.assertFalse(root.exists())
                fresh = create_store(backend, root, mode='ensure')
                fresh.create_job('new')
                with self.assertRaises(StoreIdentityError):
                    selected.list_job_summaries()
                attached = create_store(backend, root, mode='attach')
                root.rename(root.parent / 'old')
                self.assertEqual(attached.list_job_summaries().outcome, 'unavailable')
                self.assertFalse(root.exists())
                create_store(backend, root, mode='ensure')
                with self.assertRaises(StoreIdentityError):
                    attached.list_job_summaries()

    def test_v5_read_attachment_usable_without_identity_bootstrap(self):
        for store, job in self.stores():
            if store.backend_name != 'sqlite':
                continue
            path = self.delete_mode(store)
            with closing(sqlite3.connect(path)) as c, c:
                c.execute("UPDATE metadata SET value='5' WHERE key='schema_version'")
                c.execute("DELETE FROM metadata WHERE key='incarnation'")
            before = fingerprint(store.root)
            attached = create_store('sqlite', store.root, mode='attach')
            self.assertEqual(attached.get_job(job.id), job)
            self.assertEqual(fingerprint(store.root), before)

    def test_previous_authority_survives_unseen_loss_and_later_writes(self):
        for store, job in self.stores():
            checkpoint = store.list_job_summaries().revision
            store.save_job(replace(job, origin='foreign', project_id='other', session_id=None))
            store.create_job('unrelated')
            for filters in ({}, {'project_id': 'repo'}, {'origin': 'host'}):
                page = store.read_job_summary_changes(after_revision=checkpoint, **filters)
                item = next(i for i in page.items if i.id == job.id)
                self.assertEqual(item.previous_membership, 'present')
                self.assertEqual((item.previous_origin, item.previous_project_id, item.previous_session_id),
                                 ('host', 'repo', 'session'))
                if filters:
                    self.assertTrue(item.deleted)
                self.assertEqual(item.origin, 'foreign')

    def test_unprovable_loss_preserves_cursor_and_revision(self):
        for store, job in self.stores():
            checkpoint = store.list_job_summaries().revision
            store.save_job(replace(job, project_id='foreign'))
            for damage in ("previous_membership=NULL", "previous_scope=NULL", "previous_scope='[]'",
                           "previous_scope='" + 'x' * 10000 + "'"):
                with connection(store) as c:
                    c.execute("UPDATE projection_changes SET previous_membership='present',previous_scope=? WHERE revision>?",
                              (json.dumps(dict(origin='host',project_id='repo',session_id='session')), checkpoint))
                    c.execute('UPDATE projection_changes SET ' + damage + ' WHERE revision>?', (checkpoint,))
                page = store.read_job_summary_changes(after_revision=checkpoint, project_id='repo')
                self.assertEqual(page.outcome, 'unavailable')
                self.assertEqual(page.revision, checkpoint)
                self.assertIsNone(page.next_cursor)
                self.assertFalse(page.items)

    def test_retention_without_cursor_requires_refresh(self):
        for store, job in self.stores():
            checkpoint = store.list_job_summaries().revision
            store.save_job(replace(job, project_id='foreign'))
            with connection(store) as c:
                c.execute('DELETE FROM projection_changes WHERE revision>?', (checkpoint,))
            store.create_job('later')
            page = store.read_job_summary_changes(after_revision=checkpoint, project_id='repo')
            self.assertEqual(page.outcome, 'unavailable')
            self.assertEqual(page.reason, 'change_history_unavailable')
            self.assertEqual(page.revision, checkpoint)
            self.assertIsNone(page.next_cursor)
