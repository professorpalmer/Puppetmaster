"""``PUPPETMASTER_INLINE_WORKERS`` sets how many workers of a job run as threads at once."""

import os
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster.models import Job
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.store import SwarmStore

_ENV = "PUPPETMASTER_INLINE_WORKERS"


class InlineWorkersSettingTests(unittest.TestCase):
    def _most_at_once(self, value, *, roles: int, expected: int) -> int:
        """Run *roles* workers that each wait until *expected* of them run."""
        lock = threading.Lock()
        full = threading.Event()
        running = most = 0

        def run_until_idle(_runtime) -> int:
            nonlocal running, most
            with lock:
                running += 1
                most = max(most, running)
                if running >= expected:
                    full.set()
            full.wait(20)
            time.sleep(0.05)  # Time for a worker above the limit to show itself.
            with lock:
                running -= 1
            return 1

        env = {key: text for key, text in os.environ.items() if key != _ENV}
        if value is not None:
            env[_ENV] = value
        with TemporaryDirectory() as tmp, patch.dict(os.environ, env, clear=True), patch(
            "puppetmaster.orchestrator.WorkerRuntime.run_until_idle", run_until_idle
        ):
            done = Orchestrator(SwarmStore(Path(tmp) / "state"))._dispatch_inline_role_workers(
                Job(id="job_1", goal="limit"), [f"role-{i}" for i in range(roles)], lease_seconds=5
            )
        self.assertEqual(done, roles)
        return most

    def test_eight_workers_run_at_once_by_default(self) -> None:
        self.assertEqual(self._most_at_once(None, roles=12, expected=8), 8)

    def test_the_setting_raises_and_lowers_the_limit(self) -> None:
        self.assertEqual(self._most_at_once("20", roles=24, expected=20), 20)
        self.assertEqual(self._most_at_once("2", roles=6, expected=2), 2)

    def test_no_more_threads_than_workers(self) -> None:
        self.assertEqual(self._most_at_once("1000000000000", roles=10, expected=10), 10)

    def test_a_value_below_one_runs_one_worker_at_a_time(self) -> None:
        for value in ("0", "-3"):
            with self.subTest(value=value):
                self.assertEqual(self._most_at_once(value, roles=3, expected=1), 1)

    def test_a_value_that_is_no_number_keeps_the_default(self) -> None:
        for value in ("", "many", "2.5"):
            with self.subTest(value=value):
                self.assertEqual(self._most_at_once(value, roles=12, expected=8), 8)


if __name__ == "__main__":
    unittest.main()
