"""Native metadata interleavings, without requiring a Windows test host."""
from tests.readonly_fixtures import ProtocolTransport
import ctypes
import io
import json
import queue
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
from puppetmaster import readonly, readonly_worker as worker
from puppetmaster.sqlite_store import SQLiteSwarmStore, _is_sqlite_lock_error


class WindowsSequenceTests(unittest.TestCase):
    def native_stamp(self, times, sizes):
        epoch = 116444736000000000
        values = iter(times)
        def query(handle, kind, pointer, size):
            write, change = next(values)
            pointer._obj.write = epoch + write
            pointer._obj.change = epoch + change
            return True
        kernel = SimpleNamespace(GetFileInformationByHandleEx=query)
        stats = [SimpleNamespace(st_dev=1, st_ino=2, st_size=size,
                                 st_mtime_ns=write * 100) for size, write in sizes]
        with patch.object(worker.os, 'name', 'nt'), \
                patch.dict(sys.modules, msvcrt=SimpleNamespace(get_osfhandle=lambda fd: fd)), \
                patch.object(ctypes, 'WinDLL', return_value=kernel, create=True), \
                patch.object(worker.os, 'fstat', side_effect=stats) as stat:
            result = worker.source_stamp(fd=123)
        return result, stat.call_count

    def test_unchanged_native_metadata_takes_one_sample(self):
        result, calls = self.native_stamp([(10, 20)] * 2, [(100, 10)])
        self.assertEqual(result, (1, 2, 100, 1000, 2000))
        self.assertEqual(calls, 1)

    def test_attach_retries_metadata_that_did_not_stabilize(self):
        # Seen on a starved Windows runner: the parent's queued-source stamp
        # raised this OSError, and attach failed outside every retry path.
        with TemporaryDirectory() as tmp:
            SQLiteSwarmStore(tmp).ensure_schema()
            store = SQLiteSwarmStore(tmp)
            original = readonly._source_stamp
            calls = []

            def unstable_once(target):
                calls.append(target)
                if len(calls) == 1:
                    with patch.object(worker.os, 'name', 'nt'):
                        self.native_stamp([(10, 20), (10, 21)] * 8, [(100, 10)] * 8)
                return original(target)
            with patch.object(readonly, '_source_stamp', unstable_once):
                store.attach()
            self.assertTrue(store._attached)
            self.assertGreater(len(calls), 1)

    def test_contention_after_open_ends_the_helper_session(self):
        # Only an open can retry in one helper. A statement that meets moving
        # metadata reports it, and the helper exits before the next request.
        import contextlib
        with TemporaryDirectory() as tmp:
            SQLiteSwarmStore(tmp).ensure_schema()
            path = Path(tmp) / 'state.sqlite3'
            original = worker.source_stamp
            descriptor_calls = []

            def stamp(target=None, *, fd=None):
                if fd is not None:
                    descriptor_calls.append(fd)
                    if len(descriptor_calls) > 1:
                        error = OSError('source metadata did not stabilize')
                        error.source_open_contention = True
                        raise error
                return original(target, fd=fd)
            requests = io.StringIO(
                json.dumps(dict(open=str(path))) + '\n' +
                json.dumps(dict(sql='SELECT 1', parameters=[])) + '\n' +
                json.dumps(dict(control='release', value=True)) + '\n')
            out = io.StringIO()
            with patch.object(worker, 'source_stamp', stamp), patch.object(sys, 'stdin', requests), \
                    contextlib.redirect_stdout(out):
                worker.serve()
            replies = [json.loads(line) for line in out.getvalue().splitlines()]
            self.assertEqual(replies[0], dict(ready=True))
            self.assertIn('journal', replies[1])
            self.assertIn('metadata did not stabilize', replies[2]['error'])
            self.assertEqual(len(replies), 3)

    def test_numeric_lock_codes_are_authoritative(self):
        for code in (5, 6, 261, 262, 517):
            error = readonly.ReadUnavailable('unable to open database: active reader; sidecars may be missing')
            error.sqlite_errorcode = code
            self.assertTrue(_is_sqlite_lock_error(error))
        error = sqlite3.OperationalError('database is locked')
        error.sqlite_errorcode = 11
        self.assertFalse(_is_sqlite_lock_error(error))
        self.assertFalse(_is_sqlite_lock_error(readonly.ReadUnavailable('reader timed out')))

    def test_zero_busy_budget_observes_helper_lock_after_slow_start(self):
        with TemporaryDirectory() as tmp:
            supervisor = SQLiteSwarmStore(tmp)
            supervisor.ensure_schema()
            store = SQLiteSwarmStore(tmp)
            store.busy_timeout_ms = 0
            clock = [0.0]
            waits = []
            class Transport(ProtocolTransport):
                def __init__(self, path, deadline=None):
                    super().__init__(path)
                    import threading
                    self.busy = threading.Lock()
                    self.process = SimpleNamespace(stdin=__import__('io').StringIO())
                    self.responses = SimpleNamespace(get=self.get)
                    self.closed = False
                    clock[0] += .2  # Windows startup exceeds the former 100 ms.
                def get(self, timeout):
                    waits.append(timeout)
                    if timeout < .2:
                        raise queue.Empty()
                    return json.dumps(dict(session_closed=True, kind='unavailable', code=5,
                        error='unable to open database: active reader; sidecars may be missing'))
                def close(self, deadline=None):
                    self.closed = True
            with patch.object(readonly, '_Transport', Transport), \
                    patch.object(readonly, 'time', SimpleNamespace(monotonic=lambda: clock[0])), \
                    patch.object(store, '_sleep_lock_backoff') as backoff:
                with self.assertRaises(readonly.ReadUnavailable) as caught:
                    store.attach()
            self.assertTrue(_is_sqlite_lock_error(caught.exception))
            self.assertEqual(caught.exception.sqlite_errorcode, 5)
            self.assertEqual(len(waits), 5)
            for timeout in waits:
                self.assertAlmostEqual(timeout, 4.8)
            self.assertEqual(store.lock_error_count, 5)
            self.assertEqual([call.args for call in backoff.call_args_list],
                             [(0,), (1,), (2,), (3,)])
            self.assertFalse(store._attached)

    def assert_guard_open_denial_retried(self, attach_budget=None, **binding):
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.ensure_schema()
            # Start the clock after fixture setup: a slow ensure_schema on a
            # loaded Windows runner used to spend the whole budget before the
            # retry under test ran.
            if attach_budget is not None:
                binding['attach_deadline'] = time.monotonic() + attach_budget
            replies = iter([
                json.dumps(dict(
                    session_closed=True,
                    kind='unavailable',
                    error='unable to open database: source changed or unavailable: '
                          '[WinError 5] Access is denied.',
                    source_open_contention=True,
                )),
                json.dumps(dict(journal='delete')),
            ])

            class Permit:
                def release(self):
                    pass

            class Transport:
                def __init__(self, path, deadline=None):
                    self.closed = False
                    self.busy = threading.Lock()
                    self.process = SimpleNamespace(stdin=io.StringIO())
                    self.responses = SimpleNamespace(get=lambda timeout: next(replies))
                    self.token = readonly._cleanup.register(self, readonly.selection(store)[1])

                def ready(self, deadline):
                    pass

                def close(self, deadline=None):
                    self.closed = True

            with patch.object(readonly, '_Transport', Transport), \
                    patch.object(readonly, 'ReaderAdmission', return_value=Permit()), \
                    patch.object(readonly, 'source_stamp', return_value=(1, 2, 3, 4, 5)), \
                    patch.object(readonly, '_source_stamp', return_value=(
                        (1, 2, 3, 4, 5), None, None, None, None, None)):
                connection = readonly.ReadConnection(store, 1, **binding)
            requests = connection.process.stdin.getvalue().splitlines()
            self.assertEqual(len(requests), 2)
            connection.close()


if __name__ == '__main__':
    unittest.main()
