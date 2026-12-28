"""Exercise SQLite's actual second open while the selected pathname is replaced."""
import ctypes
import io
import os
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
from puppetmaster import readonly
from puppetmaster import readonly_worker as worker
from puppetmaster.sqlite_store import SQLiteSwarmStore


class SQLiteOpenIdentityTests(unittest.TestCase):
    def race(self, windows_seam=False, directory_aba=False):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            if directory_aba:
                selected, replacement, saved = root / 'selected', root / 'other', root / 'saved'
                selected.mkdir()
                replacement.mkdir()
                path, other = selected / 'source.sqlite3', replacement / 'source.sqlite3'
            else:
                path = root / 'source.sqlite3'
                other, saved = path.with_suffix('.other'), path.with_suffix('.saved')
                selected, replacement = path, other
            for database, value in ((path, 'A'), (other, 'FOREIGN B')):
                with closing(sqlite3.connect(database)) as c, c:
                    c.execute('CREATE TABLE sample(value)')
                    c.execute('INSERT INTO sample VALUES(?)', (value,))
            before = worker.stamp(path.stat())
            connect, rename = sqlite3.connect, Path.rename
            responses, bound, blocked = [], [], []
            handles = {}

            def guarded_rename(source, destination):
                if any(not share & 4 for share in handles.values()):
                    blocked.append(True)
                    raise PermissionError('delete sharing denied')
                return rename(source, destination)

            def second_open(*args, **kwargs):
                try:
                    selected.rename(saved)
                except PermissionError:
                    return connect(*args, **kwargs)
                replacement.rename(selected)
                try:
                    c = connect(*args, **kwargs)
                    # Exercise the production URI with B at the original name.
                    # Force the actual SQLite read before restoring A.
                    bound.extend(c.execute('SELECT value FROM sample').fetchall())
                    return c
                finally:
                    selected.rename(replacement)
                    saved.rename(selected)

            def create(name, access, share, security, disposition, flags, template):
                self.assertEqual(access, 0x80000000)  # GENERIC_READ
                self.assertEqual(share, 3)  # Retain concurrent read/write sharing.
                self.assertEqual(disposition, 3)  # OPEN_EXISTING
                fd = os.open(name, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
                handles[fd] = share
                return fd

            def lock(*args):
                return True

            def stamp(path=None, *, fd=None):
                value = worker.stamp(os.stat(path) if fd is None else os.fstat(fd))
                # Model Windows equal ChangeTime, keeping real file identities.
                return value[:2] + before[2:] if windows_seam else value

            with patch.object(worker, 'emit', side_effect=responses.append), \
                    patch.object(worker.sys, 'stdin', io.StringIO(
                        '{"sql":"SELECT value FROM sample","parameters":[]}\n')), \
                    patch.object(worker.sqlite3, 'connect', side_effect=second_open):
                if windows_seam:
                    kernel = SimpleNamespace(CreateFileW=create, LockFileEx=lock)
                    with patch.object(worker, 'os', SimpleNamespace(
                            name='nt', O_RDONLY=os.O_RDONLY, O_BINARY=0,
                            fdopen=os.fdopen, close=os.close)), \
                            patch.object(worker, 'source_stamp', side_effect=stamp), \
                            patch.object(Path, 'rename', guarded_rename), \
                            patch.object(ctypes, 'WinDLL', return_value=kernel, create=True), \
                            patch.dict(sys.modules, msvcrt=SimpleNamespace(
                                open_osfhandle=lambda handle, flags: handle,
                                get_osfhandle=lambda fd: fd)):
                        worker.main(path)
                else:
                    try:
                        worker.main(path)
                    except OSError as exc:
                        if not sys.platform.startswith('linux') or 'attestation' not in str(exc):
                            raise
                        responses.append(dict(kind='unavailable', error=str(exc)))
            self.assertFalse(any(('FOREIGN B',) in r.get('rows', []) for r in responses), responses)
            return responses, bound, blocked, handles

    @unittest.skipIf(os.name == 'nt', 'POSIX ctime fence')
    def test_posix_second_open_aba_rejects_foreign_rows(self):
        responses, bound, _, _ = self.race()
        self.assert_safe_binding(responses, bound)

    def assert_safe_binding(self, responses, bound):
        # Unix VFS builds differ in whether they resolve the descriptor URI.
        self.assertIn(bound, ([('A',)], [('FOREIGN B',)]))
        self.assertTrue(responses)
        if bound == [('FOREIGN B',)]:
            self.assertEqual(responses[-1]['kind'], 'unavailable')
            self.assertFalse(any('rows' in response for response in responses), responses)
        elif responses[-1].get('kind') == 'unavailable':
            self.assertFalse(any('rows' in response for response in responses), responses)
        else:
            self.assertEqual(responses[-1]['rows'], [('A',)])

    def test_windows_second_open_aba_with_equal_times_is_blocked(self):
        responses, bound, blocked, handles = self.race(windows_seam=True)
        self.assertTrue(blocked)
        self.assertEqual(bound, [])
        self.assertEqual(responses[-1]['rows'], [('A',)])
        for fd in handles:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_windows_wal_attach_keeps_delete_guard_without_exclusive_lock(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'source.sqlite3'
            with closing(sqlite3.connect(path)) as c, c:
                c.execute('CREATE TABLE sample(value)')
                c.execute("INSERT INTO sample VALUES ('A')")
            before = worker.stamp(path.stat())
            responses, lock_calls = [], []
            real_connect = sqlite3.connect

            def create(name, access, share, security, disposition, flags, template):
                self.assertEqual(share, 3)
                return os.open(name, os.O_RDONLY | getattr(os, 'O_BINARY', 0))

            def lock(*args):
                lock_calls.append(args)
                return True

            def stamp(path=None, *, fd=None):
                value = worker.stamp(os.stat(path) if fd is None else os.fstat(fd))
                return value[:2] + before[2:]

            kernel = SimpleNamespace(CreateFileW=create, LockFileEx=lock)
            with patch.object(worker, 'emit', side_effect=responses.append), \
                    patch.object(worker.sys, 'stdin', io.StringIO(
                        '{"sql":"SELECT value FROM sample","parameters":[]}\n')), \
                    patch.object(worker.sqlite3, 'connect', wraps=real_connect) as connect, \
                    patch.object(worker, 'os', SimpleNamespace(
                        name='nt', O_RDONLY=os.O_RDONLY, O_BINARY=0,
                        fdopen=os.fdopen, close=os.close)), \
                    patch.object(worker, 'source_stamp', side_effect=stamp), \
                    patch.object(ctypes, 'WinDLL', return_value=kernel, create=True), \
                    patch.dict(sys.modules, msvcrt=SimpleNamespace(
                        open_osfhandle=lambda handle, flags: handle,
                        get_osfhandle=lambda fd: fd)):
                worker.main(path, wal_snapshot=True)

            self.assertEqual(lock_calls, [])
            self.assertEqual(connect.call_args.args[0],
                             path.resolve().as_uri() + '?mode=ro')
            self.assertEqual(responses[-1]['rows'], [('A',)])

    @unittest.skipUnless(os.name == 'nt', 'requires native Windows delete sharing')
    def test_native_windows_second_open_aba_is_blocked(self):
        responses, bound, _, _ = self.race()
        self.assertEqual(bound, [])
        self.assertEqual(responses[-1]['rows'], [('A',)])

    def test_source_stamp_createfile_access_denial_is_retryable_contention(self):
        from ctypes import wintypes

        denied = PermissionError('Access is denied')
        denied.winerror = 5
        kernel = SimpleNamespace(
            CreateFileW=lambda *args: wintypes.HANDLE(-1).value,
            GetFileInformationByHandleEx=SimpleNamespace(),
        )
        with patch.object(worker.os, 'name', 'nt'), \
                patch.object(ctypes, 'WinDLL', return_value=kernel, create=True), \
                patch.object(ctypes, 'get_last_error', return_value=5, create=True), \
                patch.object(ctypes, 'WinError', return_value=denied, create=True), \
                patch.dict(sys.modules, msvcrt=SimpleNamespace()):
            with self.assertRaises(PermissionError) as caught:
                worker.source_stamp('source.sqlite3')
        self.assertTrue(caught.exception.source_open_contention)

    def test_connect_retries_parent_source_stamp_access_denied(self):
        denied = PermissionError('Access is denied')
        denied.winerror = 5
        denied.source_open_contention = True
        calls = {'n': 0}
        real = readonly.source_stamp

        def flaky(path=None, *, fd=None):
            calls['n'] += 1
            if calls['n'] == 1:
                raise denied
            return real(path, fd=fd)

        with TemporaryDirectory() as directory:
            store = SQLiteSwarmStore(directory)
            store.ensure_schema()
            store.attach()
            with patch.object(readonly, 'source_stamp', flaky):
                with readonly.connect(store, attach_binding=True, timeout=2) as connection:
                    self.assertEqual(connection.execute('SELECT 42').fetchone()[0], 42)
        self.assertGreaterEqual(calls['n'], 2)

    def test_windows_snapshot_sharing_denial_is_session_closed_and_retried(self):
        before = [(1, 2, 3, 4, 5), None, None, None]
        responses = []

        class Source:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def fileno(self):
                return 11

            def read(self, size):
                return b'\x00' * size

        calls = {'count': 0}
        native_path = type(Path())
        run = worker.main

        def stamps(_path):
            calls['count'] += 1
            if calls['count'] == 1:
                return before
            denied = PermissionError('Access is denied')
            denied.winerror = 5
            raise denied

        def main(path, *, wal_snapshot=False):
            if calls['count']:
                return True
            return run(path, wal_snapshot=wal_snapshot)

        with patch.object(worker, 'stamps', side_effect=stamps), \
                patch.object(worker, 'main', side_effect=main) as main_mock, \
                patch.object(worker, 'open_windows_source', return_value=Source()), \
                patch.object(worker, 'source_stamp', return_value=before[0]), \
                patch.object(worker, 'emit', side_effect=responses.append), \
                patch.object(worker, 'Path', native_path), \
                patch.object(worker.os, 'name', 'nt'), \
                patch.object(ctypes, 'WinDLL', return_value=SimpleNamespace(
                    LockFileEx=lambda *args: True), create=True), \
                patch.dict(sys.modules, msvcrt=SimpleNamespace(
                    open_osfhandle=lambda handle, flags: handle,
                    get_osfhandle=lambda fd: fd)), \
                patch.object(worker.sys, 'stdin', io.StringIO(
                    '{"open":"source.sqlite3"}\n')):
            worker.serve('source.sqlite3')
        self.assertEqual(main_mock.call_count, 2)
        self.assertEqual(len(responses), 2)
        self.assertTrue(responses[0]['source_open_contention'])
        self.assertTrue(responses[0]['session_closed'])
        self.assertIn('Access is denied', responses[0]['error'])
        self.assertEqual(responses[1], {'rows': [], 'names': []})

    def test_windows_guard_closes_handle_if_crt_transfer_fails(self):
        closed = []
        def create(*args):
            return 123
        def close(handle):
            closed.append(handle)
            return True
        def transfer(*args):
            raise OSError('CRT transfer failed')
        with patch.object(ctypes, 'WinDLL', return_value=SimpleNamespace(
                CreateFileW=create, CloseHandle=close), create=True), \
                patch.object(worker.os, 'O_BINARY', 0, create=True), \
                patch.dict(sys.modules, msvcrt=SimpleNamespace(open_osfhandle=transfer)):
            with self.assertRaisesRegex(OSError, 'CRT transfer failed'):
                worker.open_windows_source('source.sqlite3')
        self.assertEqual(closed, [123])


@unittest.skipIf(os.name == 'nt', 'POSIX descriptor namespace')
class DescriptorOpenTests(unittest.TestCase):

    @unittest.skipIf(sys.platform.startswith('linux'), 'Linux attests the opened fd instead')
    def test_actual_sqlite_symlink_resolution_is_rejected(self):
        with TemporaryDirectory() as directory:
            path, alias = Path(directory) / 'source.sqlite3', Path(directory) / 'fd'
            with closing(sqlite3.connect(path)) as c:
                c.execute('CREATE TABLE sample(value)')
            alias.symlink_to(path)
            responses = []
            # Exercise the real Unix VFS symlink resolver, as used for Linux
            # procfs descriptors, rather than mocking PRAGMA database_list.
            with patch.object(worker, 'descriptor_uri', return_value=alias.as_uri() + '?mode=ro&immutable=1'), \
                    patch.object(worker, 'emit', side_effect=responses.append):
                with self.assertRaisesRegex(OSError, 'resolved the descriptor'):
                    worker.main(path)
            self.assertEqual(responses, [])


if __name__ == '__main__':
    unittest.main()
