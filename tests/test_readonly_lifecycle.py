"""Descriptor ownership at ready, retry, and failed teardown boundaries."""
import threading
import time
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import readonly
from puppetmaster.sqlite_store import SQLiteSwarmStore


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = SQLiteSwarmStore(self.directory.name)
        self.store.ensure_schema()
        self.before = set(readonly._cleanup.owners)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for token in set(readonly._cleanup.owners) - self.before:
            readonly._cleanup.close(token)

    def test_reaped_helper_with_exited_reader_closes_on_a_spent_budget(self):
        # CI shape: terminate+wait spends the whole teardown budget, and the
        # reader has run its finally (no pipe access left) but has not yet
        # returned. That is a completed teardown, not "thread remains alive".
        transport = readonly._Transport(self.store.db_path)
        transport.ready(time.monotonic() + 5)
        lingering = threading.Event()
        class LingeringExit(threading.Event):
            def set(event):
                super().set()
                lingering.wait(5)
        transport.reader_exited = LingeringExit()
        self.addCleanup(lingering.set)
        transport.process.kill()
        transport.process.wait(5)
        self.assertTrue(transport.reader_exited.wait(5))
        self.assertTrue(transport.reader.is_alive())
        transport.close(deadline=time.monotonic())
        self.assertEqual(transport.state, readonly._TransportState.CLOSED)
        readonly._cleanup.retire(transport.token)

    def test_attach_backoff_releases_admission(self):
        receive = readonly.ReadConnection._receive
        calls = []
        def fail_once(connection):
            response = receive(connection)
            if not connection._opened and not calls:
                connection._opened = True
                connection._control('release', True)
                connection._opened = False
                calls.append(connection.transport)
                error = readonly.ReadUnavailable('unable to open database: source changed')
                error.same_store_write = True
                error.session_closed = True
                raise error
            return response
        sleep = time.sleep
        backoffs = []
        def check_backoff(delay):
            permit = readonly.ReaderAdmission(self.store.db_path, time.monotonic() + .1)
            permit.release()
            backoffs.append(delay)
            sleep(delay)
        with patch.object(readonly.ReadConnection, '_receive', fail_once), \
                patch.object(readonly, 'time', __import__('types').SimpleNamespace(
                    monotonic=time.monotonic, sleep=check_backoff)):
            with readonly.connect(self.store, attach_binding=True) as connection:
                self.assertIs(connection.transport, calls[0])
        self.assertEqual(len(backoffs), 1)

    def test_close_expiry_keeps_permit_and_truthful_state(self):
        from subprocess import TimeoutExpired
        from types import SimpleNamespace
        connection = readonly.connect(self.store)
        self.addCleanup(connection.close)
        transport = connection.transport
        now = [0.0]
        waits = []
        def wait(timeout):
            waits.append(timeout)
            now[0] += timeout
            raise TimeoutExpired('reader', timeout)
        with patch.object(readonly, 'time', SimpleNamespace(monotonic=lambda: now[0])), \
                patch.object(transport.process, 'terminate', return_value=None), \
                patch.object(transport.process, 'kill', return_value=None), \
                patch.object(transport.process, 'wait', wait):
            with self.assertRaises(readonly.ReadTimeout):
                readonly._cleanup.close(connection._token, deadline=.03)
        self.assertEqual(waits, [.03, 0])
        self.assertFalse(transport.closed)
        self.assertEqual(transport.state, readonly._TransportState.CLOSING)
        self.assertIsNotNone(readonly._cleanup.owners[connection._token].permit)
        self.assertTrue(transport.close_event.is_set())
        self.assertIsNone(transport.process.poll())
        readonly._cleanup.close(connection._token)
        self.assertTrue(transport.closed)
