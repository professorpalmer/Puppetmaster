"""Bound helper startup and retry work independently of machine speed."""
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
from readonly_fixtures import damaged_sidecars

from puppetmaster import readonly
from puppetmaster.identity import StoreIdentityError
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore


class ReadonlyPerformanceTests(unittest.TestCase):

    def test_ownership_cache_cannot_hide_wal_commits_with_missing_sidecars(self):
        from puppetmaster import state
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.create_job('cached')
            with patch.object(state, 'list_project_state_dirs', return_value=[store.root]):
                self.assertIsNone(state.find_state_dir_for_job('new_job'))
                with closing(sqlite3.connect(store.db_path)) as writer:
                    writer.execute("INSERT INTO jobs(id,data) VALUES('new_job','{}')")
                    writer.commit()
                    sidecars = [Path(str(store.db_path) + suffix) for suffix in ('-wal', '-shm')]
                    with damaged_sidecars(writer, store.db_path):
                        with self.assertRaises(readonly.ReadUnavailable):
                            state.resolve_job_state(job_id='new_job', default_dir=store.root)
                        self.assertIsNone(state.find_state_dir_for_job('new_job'))
                        self.assertTrue(all(not path.exists() for path in sidecars))
                self.assertEqual(state.find_state_dir_for_job('new_job'), store.root)

    def test_incarnation_retries_transient_reader_unavailability(self):
        from puppetmaster import projections

        with TemporaryDirectory() as root:
            store = SwarmStore(root)
            store.create_job('retry worker attach')
            expected = store.incarnation
            original = projections.connection
            calls = [0]

            def open_connection(*args, **kwargs):
                calls[0] += 1
                if calls[0] == 1:
                    raise readonly.ReadUnavailable(
                        'unable to open database: active reader; sidecars may be missing'
                    )
                return original(*args, **kwargs)

            with patch.object(projections, 'connection', side_effect=open_connection):
                self.assertEqual(store.incarnation, expected)
            self.assertEqual(calls[0], 2)

    def test_cached_helper_refreshes_commits_and_fences_replacement(self):
        for cls in (SwarmStore, SQLiteSwarmStore):
            with self.subTest(backend=cls.backend_name), TemporaryDirectory() as tmp:
                root = Path(tmp) / 'state'
                store = cls(root)
                first = store.create_job('first')
                ref = store.job_ref(first.id)
                process = store._readonly_transport.process
                store.create_job('second')
                self.assertEqual(len(store.list_job_summaries().items), 2)
                self.assertIs(store._readonly_transport.process, process)
                root.rename(Path(tmp) / 'old')
                replacement = cls(root)
                replacement.create_job('replacement')
                with self.assertRaises(StoreIdentityError):
                    store.validate_job_ref(ref)
                self.assertNotEqual(replacement.incarnation, ref.incarnation)


if __name__ == '__main__':
    unittest.main()
