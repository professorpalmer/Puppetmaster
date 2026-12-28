"""Launch-only stabilization against real SQLite writers and fenced sources."""
import json
import sqlite3
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

from readonly_fixtures import damaged_sidecars, replacement_blocked

from puppetmaster import identity, mcp_server
from puppetmaster.sqlite_store import SQLiteSwarmStore


class LaunchStabilizationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / 'state'
        self.store = SQLiteSwarmStore(self.root)
        self.job = self.store.create_job('launch')
        self.incarnation = self.store._incarnation

    def bind(self, job_id=None):
        return identity.reference_at(self.root, job_id or self.job.id,
                                     expected_incarnation=self.incarnation, launch_binding=True)

    def writer(self, *, hidden=False):
        c = sqlite3.connect(self.store.db_path, check_same_thread=False)
        c.execute("INSERT INTO jobs(id,data) VALUES('concurrent','{}')")
        c.commit()
        damage = damaged_sidecars(c, self.store.db_path) if hidden else None
        if damage:
            damage.__enter__()
        def close():
            try:
                if damage:
                    damage.__exit__(None, None, None)
            finally:
                c.close()
        return close

    def test_replacement_during_bind_cannot_return_old_snapshot(self):
        validate = self.store.validate_job_ref
        protected = []
        def replace_store():
            self.root.rename(self.root.with_name('old'))
            SQLiteSwarmStore(self.root).create_job('replacement')
        def replaced(*args, **kwargs):
            ref = validate(*args, **kwargs)
            protected.append(replacement_blocked(replace_store))
            return ref
        with patch.object(self.store, 'validate_job_ref', side_effect=replaced):
            if sys.platform == 'win32':
                self.assertEqual(self.store.job_ref(self.job.id, _launch_binding=True).incarnation,
                                 self.incarnation)
                self.assertEqual(protected, [True])
            else:
                with self.assertRaises(identity.StoreIdentityError):
                    self.store.job_ref(self.job.id, _launch_binding=True)
        if protected == [True]:
            replace_store()
        with self.assertRaises(identity.StoreIdentityError):
            self.store.job_ref(self.job.id, _launch_binding=True)

    def test_two_simultaneous_launches(self):
        second = self.store.create_job('second')
        barrier = threading.Barrier(2)
        jobs = iter((self.job.id, second.id))
        lock = threading.Lock()
        timers = []
        def reported(*args, **kwargs):
            with lock:
                job_id = next(jobs)
            index = barrier.wait(timeout=5)
            if index == 0:
                release = self.writer(hidden=True)
                timer = threading.Timer(.4, release)
                timers.append(timer)
                self.addCleanup(timer.join)
                timer.start()
            barrier.wait(timeout=5)
            return job_id
        with patch.object(mcp_server.subprocess, 'Popen', side_effect=lambda *a, **k: Mock(pid=987654)), \
                patch.object(mcp_server, '_track_async_process'), \
                patch.object(mcp_server, 'wait_for_job_id', side_effect=reported), \
                patch.object(mcp_server, '_terminate_launcher_tree') as terminate:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(mcp_server.start_cli, ['review', 'goal'],
                           dict(cwd=self.directory.name, state_dir=str(self.root))) for _ in range(2)]
                refs = [json.loads(f.result()['content'][0]['text'])['job_ref'] for f in futures]
            terminate.assert_not_called()
        for timer in timers:
            timer.join()
        self.assertEqual({r['job_id'] for r in refs}, {self.job.id, second.id})
        self.assertEqual({r['incarnation'] for r in refs}, {self.incarnation})


if __name__ == '__main__':
    unittest.main()
