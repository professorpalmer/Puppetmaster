"""Only proven pre-snapshot writes retry, in the same bounded helper."""
from tests.readonly_fixtures import ProtocolTransport
import io
import json
import os
import queue
import sqlite3
import sys
import threading
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
from puppetmaster import readonly, readonly_worker as worker, sqlite_store
from puppetmaster.sqlite_store import SQLiteSwarmStore


class ReadonlyWriteRaceTests(unittest.TestCase):

    def test_writer_between_stat_and_descriptor_is_classified(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.sqlite3'
            with closing(sqlite3.connect(path)) as c, c:
                c.execute('CREATE TABLE sample(value)')
            os.utime(path, (1_000_000_000, 1_000_000_000))  # Two writes in one clock tick look like one.
            original = worker.source_stamp
            written = []
            responses = []
            def race(path_arg=None, *, fd=None):
                if fd is not None and not written:
                    written.append(True)
                    with closing(sqlite3.connect(path)) as c, c:
                        c.execute('INSERT INTO sample VALUES(1)')
                return original(path_arg, fd=fd)
            with patch.object(worker, 'source_stamp', side_effect=race), \
                    patch.object(worker, 'emit', side_effect=responses.append):
                worker.main(path)
            self.assertEqual(len(responses), 1)
            self.assertTrue(responses[0]['same_store_write'])
            self.assertEqual(responses[0]['kind'], 'unavailable')
            responses.clear()
            with patch.object(worker, 'emit', side_effect=responses.append), \
                    patch.object(worker.sys, 'stdin', io.StringIO(
                        '{"sql":"SELECT value FROM sample","parameters":[]}\n')):
                worker.main(path)
            self.assertEqual(responses[-1]['rows'], [(1,)])

    def test_attach_open_near_deadline_bounds_every_validation_response(self):
        # PRAGMA, batched schema validation, incarnation.
        for silent_query in range(3):
            for exhausted in (False, True):
                with self.subTest(query=silent_query, exhausted=exhausted), TemporaryDirectory() as tmp:
                    supervisor = SQLiteSwarmStore(tmp)
                    supervisor.ensure_schema()
                    store = SQLiteSwarmStore(tmp)
                    store.busy_timeout_ms = 5000
                    clock = [0.0]
                    transports = []
                    waits = []
                    with closing(sqlite3.connect(store.db_path)) as database:
                        class Transport(ProtocolTransport):
                            def __init__(self, path, deadline=None):
                                super().__init__(path)
                                self.busy = threading.Lock()
                                self.process = SimpleNamespace(stdin=io.StringIO())
                                self.responses = SimpleNamespace(get=self.get)
                                self.closed = False
                                self.opens = 0
                                self.queries = 0
                                transports.append(self)

                            def get(self, timeout):
                                waits.append((clock[0], timeout))
                                if self.opens < 4:
                                    self.opens += 1
                                    clock[0] += 4.99
                                    return json.dumps(dict(session_closed=True, kind='unavailable',
                                        error='unable to open database: source changed', same_store_write=True))
                                if self.opens == 4:
                                    self.opens += 1
                                    clock[0] = 25.0 if exhausted and silent_query == 0 else 24.0
                                    return json.dumps(dict(journal='delete'))
                                query = self.queries
                                self.queries += 1
                                if query == silent_query:
                                    clock[0] += timeout
                                    raise queue.Empty()
                                request = json.loads(self.process.stdin.getvalue().splitlines()[-1])
                                cursor = database.execute(request['sql'], request['parameters'])
                                result = dict(rows=cursor.fetchall(), names=[d[0] for d in cursor.description or ()])
                                if exhausted and query + 1 == silent_query:
                                    clock[0] = 25.0
                                return json.dumps(result)

                            def close(self, deadline=None):
                                self.closed = True

                        def sleep(delay):
                            clock[0] += delay

                        timer = SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
                        with patch.object(readonly, '_Transport', Transport), \
                                patch.object(readonly, 'time', timer), \
                                patch.object(sqlite_store, 'time', timer):
                            with self.assertRaises(readonly.ReadTimeout):
                                store.attach()
                    self.assertLessEqual(clock[0], 25.0)
                    self.assertEqual(len(transports), 1)
                    self.assertTrue(transports[0].closed)
                    self.assertFalse(transports[0].busy.locked())
                    self.assertFalse(store._attached)
                    self.assertEqual(store.lock_error_count, 0)
                    self.assertTrue(all(start < 25 and timeout <= 25 - start for start, timeout in waits))


if __name__ == '__main__':
    unittest.main()
