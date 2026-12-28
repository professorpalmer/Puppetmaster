"""A claims database that is busy for a while does not cost a worker its work."""
from __future__ import annotations

import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster import edit_admission as admission_module
from puppetmaster import file_claims
from puppetmaster.edit_admission import edit_admission
from puppetmaster.file_claims import FileClaimRegistry
from puppetmaster.models import Task


def _wait(condition, seconds=30.0):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("the condition did not come")
        time.sleep(0.02)


class _Claims(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.db = self.tmp / "claims.sqlite3"
        self.registry = FileClaimRegistry(self.db)
        for target, name, value in (
            (admission_module, "default_file_claim_db_path", lambda *_: self.db),
            # A short lock wait keeps the tests short. The lock is held for longer.
            (file_claims, "_BUSY_TIMEOUT_MS", 100),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def lock(self, kind="IMMEDIATE"):
        """Hold the claims database. ``EXCLUSIVE`` stops a read too, as a commit does."""
        connection = sqlite3.connect(str(self.db), isolation_level=None, check_same_thread=False)
        connection.execute("BEGIN " + kind)
        done = []

        def free():
            if not done:
                done.append(True)
                connection.rollback()
                connection.close()

        self.addCleanup(free)
        return free

    def rows(self) -> int:
        connection = sqlite3.connect(str(self.db))
        try:
            return connection.execute("SELECT count(*) FROM file_claims").fetchone()[0]
        finally:
            connection.close()


class BusyAdmissionTests(_Claims):
    def task(self, wait=30.0):
        return Task(job_id="job", role="step", instruction="run", adapter="shell",
                    payload={"cwd": str(self.tmp), "write_scope": ["src"], "edit_claim_ttl_seconds": 0.2,
                             "edit_admission_wait_seconds": wait})

    def test_no_answer_is_not_a_lost_claim_and_a_taken_claim_is(self) -> None:
        with edit_admission(None, self.task(), "worker") as owner:
            free = self.lock("EXCLUSIVE")
            self.assertTrue(owner.check())
            time.sleep(0.5)
            self.assertTrue(owner._heartbeat.is_alive())
            free()
            connection = sqlite3.connect(str(self.db))
            connection.execute("UPDATE file_claims SET claim_id='another'")
            connection.commit()
            connection.close()
            _wait(lambda: owner.lost)
            self.assertFalse(owner.check())


if __name__ == "__main__":
    unittest.main()
