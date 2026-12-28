"""Explicit launch binding reads retain bounded helper-start contention retries."""
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

from puppetmaster import identity, readonly
from puppetmaster.sqlite_store import SQLiteSwarmStore


class ReadonlyLaunchRetryTests(unittest.TestCase):
    def bind(self, errors, *, step=0.2, after_failure=None, query_error=None):
        clock = [0.0]
        failed = []
        opened = []
        receive = readonly.ReadConnection._receive
        self.addCleanup(lambda: [c.close() for c in opened if not c.closed])

        def assert_reaped():
            for c in failed:
                if not c.closed:
                    readonly._cleanup.close(c._token)
                    c.close()
                self.assertTrue(c.closed)
                self.assertIsNotNone(c.process.poll())
                self.assertTrue(c.process.stdin.closed)
                self.assertTrue(c.process.stdout.closed)
                self.assertFalse(c.transport.reader.is_alive())
                self.assertFalse(c.transport.busy.locked())

        def injected(c):
            if c._opened:
                if query_error is not None:
                    failed.append(c)
                    with patch.object(c.responses, 'get', return_value=json.dumps(query_error)):
                        return receive(c)
                return receive(c)
            assert_reaped()
            opened.append(c)
            if errors:
                error = errors.pop(0)
                failed.append(c)
                get = c.responses.get
                def response(timeout):
                    get(timeout=timeout)
                    clock[0] += min(step, timeout)
                    return json.dumps(error)
                with patch.object(c.responses, 'get', response):
                    return receive(c)
            return receive(c)

        def sleep(seconds):
            clock[0] += seconds
            if after_failure:
                after_failure(opened[-1].store)

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = directory.name
        store = SQLiteSwarmStore(Path(tmp) / 'state')
        job = store.create_job('launch contention')
        with \
                patch.object(readonly, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)), \
                patch.object(readonly.ReadConnection, '_receive', injected):
            try:
                ref = identity.reference_at(Path(tmp) / 'state', job.id,
                    expected_incarnation=store._incarnation, launch_binding=True)
                self.assertEqual(ref.job_id, job.id)
                self.assertEqual(ref.version, 2)
                return len(opened), clock[0]
            finally:
                if query_error is not None:
                    self.assertEqual(len(opened), 1)
                assert_reaped()
                for c in opened:
                    c.close()

    def test_proven_topology_change_then_success(self):
        count, _ = self.bind([dict(kind='unavailable',
            error='unable to open database: source changed', launch_topology_change=True)])
        self.assertEqual(count, 2)


if __name__ == '__main__':
    unittest.main()
