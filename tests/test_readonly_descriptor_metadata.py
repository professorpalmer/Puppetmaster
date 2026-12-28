"""Path creation time and descriptor change time need independent fences."""
import io
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

from puppetmaster import readonly_worker as worker


class DescriptorMetadataTests(unittest.TestCase):
    def run_reader(self, *, change=None, change_at=2):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'source.sqlite3'
            with closing(sqlite3.connect(path)) as c:
                c.execute('CREATE TABLE sample(value)')
                c.execute('INSERT INTO sample VALUES (1)')
                c.commit()
            # A legitimate same-store write makes ChangeTime differ from
            # CreationTime on Windows, even with no concurrent processes.
            original = worker.source_stamp
            responses = []
            calls = [0]
            def source_stamp(path=None, *, fd=None):
                result = list(original(path, fd=fd))
                if fd is not None:
                    calls[0] += 1
                    if change and calls[0] >= change_at:
                        result[('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns').index(change)] += 1
                return tuple(result)

            requests = io.StringIO('{"sql":"SELECT value FROM sample","parameters":[]}\n')
            with patch.object(worker, 'source_stamp', side_effect=source_stamp), \
                    patch.object(worker.sys, 'stdin', requests), \
                    patch.object(worker, 'emit', side_effect=responses.append):
                worker.main(path)
            return responses

    @unittest.skipUnless(sys.platform == 'darwin', 'Darwin r+b lock-open updates ctime')
    def test_darwin_exclusive_open_ctime_only_still_reads(self):
        """APFS can bump ctime when the helper opens the db r+b for LOCK_EX.

        Observed on ~/Library/Application Support/.../state.sqlite3; tmp files
        often do not. Rebase that one ctime onto the bound stamp; later ABA
        still uses the full tuple. Path restat after open matches the fd.
        """
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'source.sqlite3'
            with closing(sqlite3.connect(path)) as c:
                c.execute('CREATE TABLE sample(value)')
                c.execute('INSERT INTO sample VALUES (1)')
                c.commit()
            original_stamp = worker.source_stamp
            original_stamps = worker.stamps
            stamp_calls = [0]
            responses = []

            def source_stamp(path_arg=None, *, fd=None):
                result = list(original_stamp(path_arg, fd=fd))
                if fd is not None:
                    result[4] += 1
                return tuple(result)

            def stamps(selected):
                result = original_stamps(selected)
                stamp_calls[0] += 1
                if stamp_calls[0] > 1 and result[0] is not None:
                    main = result[0]
                    result = [(main[0], main[1], main[2], main[3], main[4] + 1)] + result[1:]
                return result

            with patch.object(worker, 'source_stamp', side_effect=source_stamp), \
                    patch.object(worker, 'stamps', side_effect=stamps), \
                    patch.object(worker.sys, 'stdin', io.StringIO(
                        '{"sql":"SELECT value FROM sample","parameters":[]}\n')), \
                    patch.object(worker, 'emit', side_effect=responses.append):
                worker.main(path)
            self.assertEqual(responses[-1]['rows'], [(1,)])
            self.assertGreater(stamp_calls[0], 1)

    def test_ctime_mismatch_still_rejects_binding(self):
        if sys.platform == 'darwin':
            self.skipTest('Darwin rebases lock-open ctime; see test_darwin_exclusive_open_ctime_only_still_reads')
        responses = self.run_reader(change='st_ctime_ns', change_at=1)
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]['kind'], 'unavailable')


if __name__ == '__main__':
    unittest.main()
