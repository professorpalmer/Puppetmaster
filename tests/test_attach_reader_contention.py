"""Attach contention must not turn lock retries into interpreter startup storms."""
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

from puppetmaster import readonly
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.identity import StoreIdentityError



class AttachReaderContentionTests(unittest.TestCase):
    def test_concurrent_attaches_do_not_wait_for_a_quiet_database(self):
        # Attach used the readonly helper, which needs zero live connections
        # and a checkpointed WAL. 32 attachers behind live writers starved
        # there. Attach now joins the WAL like the writer it is about to be.
        with TemporaryDirectory() as root:
            supervisor = SQLiteSwarmStore(root)
            supervisor.ensure_schema()
            count = 32
            barrier = threading.Barrier(count)
            def attach():
                store = SQLiteSwarmStore(root)
                barrier.wait(timeout=10)
                store.attach()
                return store._incarnation
            # A live writer with uncheckpointed WAL frames: the helper path
            # could not attach until it closed and checkpointed.
            writer = supervisor.connect()
            job = supervisor.create_job("live writer")
            writer.execute("SELECT 1 FROM metadata").fetchall()
            started = time.monotonic()
            try:
                with patch.object(readonly, '_Transport', wraps=readonly._Transport) as spawn, \
                        ThreadPoolExecutor(max_workers=count) as pool:
                    futures = [pool.submit(attach) for _ in range(count)]
                    self.assertEqual([f.result(timeout=15) for f in futures],
                                     [supervisor._incarnation] * count)
                    self.assertEqual(spawn.call_count, 0)
            finally:
                writer.close()
            self.assertLess(time.monotonic() - started, 10)
            # The last close may checkpoint WAL frames into the file; content
            # is what attach must not change.
            self.assertEqual([j.id for j in SQLiteSwarmStore(root).list_jobs()], [job.id])

    def test_replacement_while_queued_is_rejected(self):
        for aba in (False, True, 'directory'):
            with self.subTest(aba=aba), TemporaryDirectory() as root:
                store = SQLiteSwarmStore(Path(root) / 'state')
                store.ensure_schema()
                queued = threading.Event()
                proceed = threading.Event()
                admission = readonly.ReaderAdmission
                def observed(*args, **kwargs):
                    queued.set()
                    self.assertTrue(proceed.wait(5))
                    return admission(*args, **kwargs)
                with readonly.connect(store) as held, \
                        patch.object(readonly, 'ReaderAdmission', observed), \
                        patch.object(readonly, '_Transport', wraps=readonly._Transport) as spawn, \
                        ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(readonly.connect, store, attach_binding=True)
                    try:
                        self.assertTrue(queued.wait(5))
                        held.close()
                        if aba == 'directory':
                            moved = Path(root) / 'moved'
                            store.root.rename(moved)
                            moved.rename(store.root)
                        elif aba:
                            moved = store.root / 'moved'
                            store.db_path.rename(moved)
                            moved.rename(store.db_path)
                        else:
                            store.root.rename(Path(root) / 'old')
                            SQLiteSwarmStore(store.root).ensure_schema()
                    finally:
                        proceed.set()
                    with self.assertRaises(StoreIdentityError):
                        future.result(timeout=5)
                    self.assertEqual(spawn.call_count, 1)



if __name__ == '__main__':
    unittest.main()
