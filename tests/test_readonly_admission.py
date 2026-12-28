import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import readonly
from puppetmaster.sqlite_store import SQLiteSwarmStore

sys.path.insert(0, str(Path(__file__).parent))
from readonly_fixtures import close_new_cleanup_owners  # noqa: E402



class AdmissionTests(unittest.TestCase):
    def setUp(self):
        close_new_cleanup_owners(self)

    def test_cleanup_capacity_retains_and_rotates_failed_owners(self):
        from unittest.mock import Mock
        registry = readonly.CleanupRegistry()
        transports = [Mock(closed=True) for _ in range(10)]
        tokens = [registry.register(t, (i,)) for i, t in enumerate(transports)]
        for token, transport in zip(tokens, transports):
            transport.close.side_effect = OSError('persistent teardown')
            registry.retire(token)
        with self.assertLogs('puppetmaster.readonly_cleanup', level='WARNING'):
            registry.maintain()
        self.assertEqual([t.close.call_count for t in transports], [1] * 8 + [0] * 2)
        self.assertEqual(len(registry.owners), 10)
        for transport in transports:
            transport.close.side_effect = None
        registry.shutdown()
        self.assertEqual(registry.owners, {})

    def test_process_death_releases_kernel_permit(self):
        import subprocess
        import sys
        import time
        from puppetmaster.readonly_admission import ReaderAdmission
        with TemporaryDirectory() as root:
            # The child inherits this process's (test-isolated) coordination root.
            process = subprocess.Popen([sys.executable, '-c',
                'import sys,time; from puppetmaster.readonly_admission import ReaderAdmission; '
                'p=ReaderAdmission(sys.argv[1],time.monotonic()+5); print("ready",flush=True); '
                'sys.stdin.read()', root], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(process.stdout.readline().strip(), 'ready')
                with self.assertRaises(readonly.ReadTimeout):
                    ReaderAdmission(root, time.monotonic() + .02)
                process.kill()
                process.wait(timeout=5)
                permit = ReaderAdmission(root, time.monotonic() + 1)
                permit.release()
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                process.stdin.close()
                process.stdout.close()

    def test_unsafe_coordination_files_rejected(self):
        import os
        from pathlib import Path
        import time
        from puppetmaster.readonly_admission import ReaderAdmission, _coordination_path
        if os.name == 'nt':
            self.skipTest('POSIX coordination path')
        with TemporaryDirectory() as root:
            db = Path(root) / 'db'
            db.touch()
            target = _coordination_path(db)
            unsafe = Path(root) / 'unsafe'
            unsafe.write_text('')
            try:
                target.symlink_to(unsafe)
            except OSError:
                self.skipTest('symlink creation unavailable')
            try:
                with self.assertRaises(OSError):
                    ReaderAdmission(Path(root) / 'db', time.monotonic() + 1)
            finally:
                target.unlink()

    def test_failed_release_ack_teardown_retries_only_on_later_close(self):
        with TemporaryDirectory() as root:
            store = SQLiteSwarmStore(root)
            store.ensure_schema()
            connection = readonly.connect(store, reuse=True)
            try:
                with patch.object(connection, '_receive', side_effect=OSError('lost ack')), \
                        patch.object(connection.process, 'terminate',
                                     side_effect=OSError('injected terminate')) as terminate:
                    with self.assertRaisesRegex(OSError, 'injected terminate'):
                        connection.close()
                    self.assertEqual(terminate.call_count, 1)
                    self.assertIsNone(connection._slot)
                    with self.assertRaises(readonly.ReadTimeout):
                        readonly.connect(store, timeout=.02)
                with patch.object(connection, '_control', side_effect=AssertionError('must retry teardown')):
                    connection.close()
                self.assertIsNotNone(connection.process.poll())
                with readonly.connect(store, reuse=True) as later:
                    self.assertEqual(later.execute('SELECT 1').fetchone()[0], 1)
            finally:
                connection.close()

    def test_windows_file_lock_contract(self):
        import threading
        from types import SimpleNamespace
        from unittest.mock import Mock
        from pathlib import Path
        from puppetmaster import readonly_admission as admission
        for deadline in (0, .003, .025):
            for busy in (False, True):
                with self.subTest(deadline=deadline, busy=busy), TemporaryDirectory() as root:
                    now = [0.0]
                    timer = SimpleNamespace(monotonic=lambda: now[0],
                        sleep=lambda delay: now.__setitem__(0, now[0]+delay))
                    api = Mock()
                    api.open.return_value = 123
                    api.lock.return_value = not busy
                    with patch.object(admission, '_windows_api', return_value=api), \
                            patch.object(admission, '_windows_directory', return_value=Path(root)), \
                            patch.dict('os.environ', {'LOCALAPPDATA': '/wrong', 'HOME': '/wrong', 'TMP': '/wrong'}):
                        if busy:
                            with self.assertRaises(readonly.ReadTimeout):
                                admission._WindowsFileLock((4, 5), deadline, timer)
                            self.assertAlmostEqual(now[0], deadline)
                        else:
                            permit = admission._WindowsFileLock((4, 5), deadline, timer)
                            thread = threading.Thread(target=permit.release)
                            thread.start()
                            thread.join(1)
                            self.assertIsNone(permit.handle)
                            permit.release()
                        api.close.assert_called_once_with(123)
                        target = api.open.call_args[0][0]
                        self.assertEqual(target.parent, Path(root)/'PuppetmasterReaders')
                        api.validate.assert_called_once_with(123)

    def test_windows_kernel_flags_validation_and_native_failures(self):
        import ctypes
        from unittest.mock import Mock
        from puppetmaster import readonly_admission as admission
        kernel = Mock()
        kernel.CreateFileW.return_value = 123
        def info(handle, pointer):
            pointer._obj.attributes = 0x80
            pointer._obj.links = 1
            return True
        kernel.GetFileInformationByHandle.side_effect = info
        native = lambda code: OSError(code, 'native Windows error')
        with patch.object(ctypes, 'WinDLL', return_value=kernel, create=True), \
                patch.object(ctypes, 'get_last_error', return_value=5, create=True), \
                patch.object(ctypes, 'WinError', side_effect=native, create=True):
            api = admission._windows_api()
            self.assertEqual(api.open('stable.lock'), 123)
            args = kernel.CreateFileW.call_args[0]
            self.assertEqual(args[2:6], (3, None, 4, 0x00200080))
            api.validate(123)
            kernel.SetHandleInformation.assert_called_once_with(123, 1, 0)
            self.assertTrue(api.lock(123))
            self.assertEqual(kernel.LockFileEx.call_args[0][1:5], (3, 0, 1, 0))
            for attributes, links in ((0x400, 1), (0x10, 1), (0x80, 2)):
                def unsafe(handle, pointer):
                    pointer._obj.attributes = attributes
                    pointer._obj.links = links
                    return True
                kernel.GetFileInformationByHandle.side_effect = unsafe
                with self.assertRaisesRegex(OSError, 'unsafe'):
                    api.validate(123)
            kernel.LockFileEx.return_value = False
            with self.assertRaisesRegex(OSError, '5'):
                api.lock(123)
            with patch.object(ctypes, 'get_last_error', return_value=33):
                self.assertFalse(api.lock(123))
            kernel.CreateFileW.return_value = ctypes.c_void_p(-1).value
            with self.assertRaisesRegex(OSError, '5'):
                api.open('stable.lock')
            kernel.CloseHandle.return_value = False
            with self.assertRaisesRegex(OSError, '5'):
                api.close(123)

    def test_windows_known_folder_is_independent_of_environment(self):
        import ctypes
        from pathlib import Path
        from unittest.mock import Mock
        from puppetmaster import readonly_admission as admission
        shell, ole = Mock(), Mock()
        def known_folder(folder, flags, token, result):
            result._obj.value = '/os-user-data'
            return 0
        shell.SHGetKnownFolderPath.side_effect = known_folder
        with patch.object(ctypes, 'WinDLL', side_effect=[shell, ole, shell, ole], create=True):
            for value in ('/first', '/second'):
                with patch.dict('os.environ', dict(LOCALAPPDATA=value, HOME=value, TMP=value)):
                    self.assertEqual(admission._windows_directory(), Path('/os-user-data'))
        self.assertEqual(ole.CoTaskMemFree.call_count, 2)

    def test_windows_admission_prevents_recursive_bypass(self):
        from unittest.mock import Mock
        from puppetmaster import readonly_admission as admission
        import time
        lock = Mock()
        with patch.object(admission.os, 'name', 'nt'), \
                patch.object(admission, '_WindowsFileLock', return_value=lock) as create:
            first = admission.ReaderAdmission(None, time.monotonic()+1, selected=(9, 10))
            try:
                with self.assertRaises(readonly.ReadTimeout):
                    admission.ReaderAdmission(None, time.monotonic(), selected=(9, 10))
                create.assert_called_once()
            finally:
                first.release()
            admission.ReaderAdmission(None, time.monotonic()+1, selected=(9, 10)).release()
            self.assertEqual(lock.release.call_count, 2)
