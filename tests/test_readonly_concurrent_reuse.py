"""Concurrent metadata readers serialize helper startup and session ownership."""
from concurrent.futures import ThreadPoolExecutor
import gc
import threading
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import ANY, patch

from puppetmaster import readonly
from puppetmaster.sqlite_store import SQLiteSwarmStore


class ConcurrentReuseTests(unittest.TestCase):

    def test_concurrent_start_shares_one_helper_across_store_instances(self):
        with TemporaryDirectory() as root, TemporaryDirectory() as other_root:
            SQLiteSwarmStore(root).ensure_schema()
            other = SQLiteSwarmStore(other_root)
            other.ensure_schema()
            stores = [SQLiteSwarmStore(root) for _ in range(8)]
            barrier = threading.Barrier(len(stores))
            starting = threading.Event()
            proceed = threading.Event()
            original_slot = readonly._reuse_slot
            original_transport = readonly._Transport
            transports = []

            def slot(store, path):
                result = original_slot(store, path)
                if store in stores:
                    barrier.wait(timeout=5)
                return result

            def transport(path, deadline=None):
                if path.parent == stores[0].root:
                    starting.set()
                    if not proceed.wait(timeout=5):
                        raise AssertionError('startup never released')
                    result = original_transport(path)
                    transports.append(result)
                    return result
                return original_transport(path)

            def read(store):
                with readonly.connect(store, reuse=True) as connection:
                    return connection.execute('SELECT 42').fetchone()[0]

            with patch.object(readonly, '_reuse_slot', slot), \
                    patch.object(readonly, '_Transport', transport), \
                    ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(read, store) for store in stores]
                try:
                    self.assertTrue(starting.wait(timeout=5))
                    # Another key progresses while this key is inside startup.
                    self.assertEqual(read(other), 42)
                finally:
                    proceed.set()
                self.assertEqual([future.result(timeout=10) for future in futures], [42] * 8)
            self.assertEqual(len(transports), 1)
            self.assertTrue(all(store._readonly_transport is transports[0] for store in stores))
            self.assertFalse(transports[0].busy.locked())
            stores.clear()
            gc.collect()
            self.assertFalse(transports[0].closed)
            readonly._cleanup.maintain(limit=len(readonly._cleanup.owners))
            self.assertTrue(transports[0].closed)

    def test_failed_start_releases_slot_and_failed_response_reaps_once(self):
        with TemporaryDirectory() as root:
            store = SQLiteSwarmStore(root)
            store.ensure_schema()
            with patch.object(readonly, '_Transport', side_effect=OSError('spawn failed')):
                with self.assertRaisesRegex(OSError, 'spawn failed'):
                    readonly.connect(store, reuse=True)
            self.assertIsNone(store._readonly_slot.transport)
            self.assertFalse(store._readonly_slot.busy.locked())
            original_close = readonly._Transport.close
            with patch.object(readonly._Transport, 'close', autospec=True,
                              side_effect=original_close) as close:
                with readonly.connect(store, reuse=True) as connection:
                    old = connection.transport
                with patch.object(readonly.ReadConnection, '_receive', side_effect=readonly.ReadTimeout('failed')):
                    with self.assertRaises(readonly.ReadTimeout):
                        readonly.connect(store, reuse=True)
                close.assert_called_once_with(old, deadline=ANY)
                self.assertIsNone(store._readonly_slot.transport)
                self.assertFalse(store._readonly_slot.busy.locked())
                with readonly.connect(store, reuse=True) as replacement:
                    self.assertIsNot(replacement.transport, old)
                close.assert_called_once_with(old, deadline=ANY)
            self.assertIsNotNone(old.process.poll())


if __name__ == '__main__':
    unittest.main()
