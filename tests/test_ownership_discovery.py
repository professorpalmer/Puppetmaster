"""Weak discovery tolerates unavailable global stores but protects its target."""
import sqlite3
import sys
import threading
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

from puppetmaster import state
from puppetmaster.identity import StoreIdentityError
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster import readonly, state


class OwnershipDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.owner = SQLiteSwarmStore(self.root / 'owner')
        self.job = self.owner.create_job('target')
        self.other = SQLiteSwarmStore(self.root / 'other')
        self.other.create_job('unrelated')
        registry = patch.object(state, 'list_project_state_dirs', return_value=[self.other.root, self.owner.root])
        registry.start()
        self.addCleanup(registry.stop)
        state._ownership_cache.clear()

    def resolve(self, **kwargs):
        return state.resolve_job_state(job_id=self.job.id, default_dir=self.owner.root, **kwargs)

    def test_live_global_duplicate_is_ambiguous_in_weak_mode(self):
        # The live duplicate is readable now, so weak mode sees two owners and
        # refuses to guess instead of ignoring the unreadable one.
        with closing(sqlite3.connect(self.other.db_path)) as writer:
            writer.execute('INSERT INTO jobs VALUES (?, ?)', (self.job.id, '{}'))
            writer.commit()
            with self.assertRaisesRegex(ValueError, "ambiguous job_id"):
                self.resolve()

    def test_strict_ref_filters_unrelated_and_checks_incarnation(self):
        ref = self.owner.job_ref(self.job.id).as_dict()
        with closing(sqlite3.connect(self.other.db_path)) as writer:
            writer.execute('INSERT INTO jobs VALUES (?, ?)', (self.job.id, '{}'))
            writer.commit()
            self.assertEqual(self.resolve(job_ref=ref), self.owner.root)
        ref['incarnation'] = '00000000-0000-0000-0000-000000000001'
        with self.assertRaises(StoreIdentityError):
            self.resolve(job_ref=ref)

    def test_unrelated_continuous_commits_allow_discovery(self):
        ready = threading.Event()
        stop = threading.Event()
        errors = []
        def write():
            try:
                with closing(sqlite3.connect(self.other.db_path)) as writer:
                    while not stop.is_set():
                        writer.execute("INSERT OR REPLACE INTO jobs VALUES ('changing', '{}')")
                        writer.commit()
                        ready.set()
                        stop.wait(.002)
            except Exception as exc:
                errors.append(exc)
                ready.set()
        thread = threading.Thread(target=write)
        thread.start()
        try:
            self.assertTrue(ready.wait(5))
            self.assertEqual(self.resolve(), self.owner.root)
        finally:
            stop.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_other_operational_errors_are_not_silently_skipped(self):
        with patch.object(readonly, 'connect', side_effect=sqlite3.OperationalError('no such table: jobs')):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'no such table'):
                self.resolve()
