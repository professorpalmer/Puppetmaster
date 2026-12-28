"""Many workers of one job at once: roles, one provider key, one database."""

import os
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import cancellation, invocation, provider_waits
from puppetmaster.adapters.agentic import AgenticAdapter
from puppetmaster.cancellation import JobCancelled
from puppetmaster.models import TaskStatus
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.provider_circuit import ProviderCircuitBreaker
from puppetmaster.provider_waits import ProviderWaits, rate_limit_wait_seconds
from puppetmaster.providers import AssistantTurn, ProviderError, retry_after_seconds
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.workers import WorkerSpec


def _refused(retry_after=None, body="Rate limit reached"):
    return ProviderError("slow down", reason="http_status:429", status=429, body=body, retry_after=retry_after)


def _down():
    return ProviderError("unavailable", reason="http_status:503", status=503)


class SameRoleTests(unittest.TestCase):
    def _run(self, backend, specs, mode="inline"):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = backend(Path(folder.name) / "state")
        with patch.dict(os.environ, {"PUPPETMASTER_STATE_DIR": str(store.root)}):
            result = Orchestrator(store).run("same role", specs=specs, worker_mode=mode)
        return store, result

    def test_each_worker_of_a_shared_role_runs(self):
        for backend in (SQLiteSwarmStore,):
            for mode in ("inline", "subprocess"):
                with self.subTest(backend=backend.backend_name, mode=mode):
                    specs = [WorkerSpec(role="research", instruction=f"part {n}", adapter="shell",
                                        payload={"command": [sys.executable, "-c", f"print('out {n}')"]}) for n in range(3)]
                    specs.append(WorkerSpec(role="join", instruction="join", adapter="shell", depends_on_roles=["research"],
                                            payload={"command": [sys.executable, "-c", "print('joined')"]}))
                    store, _result = self._run(backend, specs, mode)
                    job = store.list_jobs()[0]
                    tasks = store.list_tasks(job.id)
                    self.assertEqual(sorted(task.instruction for task in tasks), ["join", "part 0", "part 1", "part 2"])
                    self.assertEqual({task.status for task in tasks}, {TaskStatus.COMPLETE})
                    join = next(task for task in tasks if task.role == "join")
                    self.assertEqual(set(join.depends_on), {task.id for task in tasks if task.role == "research"})
                    self.assertEqual(job.status.value, "complete")


class RateLimitWaitTests(unittest.TestCase):

    def test_other_faults_keep_the_count(self):
        waits = ProviderWaits(max_retries=2, rate_limit_seconds=900)
        self.assertEqual([waits.next_wait(_down()) is None for _ in range(3)], [False, False, True])
        self.assertIsNone(ProviderWaits(5, 900).next_wait(ProviderError("no", reason="http_status:401", status=401)))

    def test_retry_after_is_kept_and_spread(self):
        waits = {round(ProviderWaits(2, 900).next_wait(_refused(retry_after=4)), 3) for _ in range(50)}
        self.assertGreaterEqual(min(waits), 4)
        self.assertLessEqual(max(waits), 6)
        self.assertGreater(len(waits), 40, "50 workers must not come back at the same moment")
        self.assertIsNone(ProviderWaits(2, 60).next_wait(_refused(retry_after=3600)))

    def test_a_spent_quota_is_not_waited_for(self):
        for body in ('{"error": {"code": "insufficient_quota", "message": "You exceeded your current quota"}}',
                     "Your credit balance is too low"):
            waits = ProviderWaits(0, 900)
            with self.subTest(body=body):
                self.assertIsNone(waits.next_wait(_refused(body=body)))
        self.assertIsNotNone(ProviderWaits(0, 900).next_wait(_refused(body="Quota exceeded: requests per minute")))

    def test_the_wait_limit(self):
        with patch.dict(os.environ, {provider_waits.RATE_LIMIT_WAIT_ENV: "33"}):
            self.assertEqual(rate_limit_wait_seconds({}), 33)
            self.assertEqual(rate_limit_wait_seconds({"rate_limit_wait_seconds": 5}), 5)
            self.assertEqual(rate_limit_wait_seconds({"rate_limit_wait_seconds": "x"}), 33)
        with patch.dict(os.environ, {provider_waits.RATE_LIMIT_WAIT_ENV: "nan"}):
            self.assertEqual(rate_limit_wait_seconds(), 900)

    def test_retry_after_header(self):
        self.assertEqual(retry_after_seconds({"Retry-After-Ms": "1500"}), 1.5)
        self.assertAlmostEqual(retry_after_seconds({"retry-after": "7"}), 7, delta=0.1)
        for headers in (None, {}, {"retry-after": "soon"}):
            self.assertIsNone(retry_after_seconds(headers))

    def test_a_burst_of_429_does_not_open_the_breaker(self):
        breaker = ProviderCircuitBreaker(threshold=3, cooldown=30, enabled=True)
        for _ in range(50):
            breaker.before_call("key")
            breaker.record_failure("key", _refused())
        self.assertEqual(breaker.state_for("key"), "closed")

    def _call(self, answers, **kwargs):
        slept, keys = [], []

        def chat(*_args, **options):
            keys.append(options.get("api_key"))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with patch("puppetmaster.adapters.agentic.provider_chat", chat), \
                patch("puppetmaster.adapters.agentic.get_provider_circuit_breaker",
                      return_value=ProviderCircuitBreaker(enabled=True)), \
                patch("puppetmaster.adapters.agentic.wait_for_provider", lambda seconds, _error: slept.append(seconds)):
            try:
                turn = AgenticAdapter()._provider_call(
                    provider="openai", model="m", messages=[], tools=None, extra={}, timeout=5, **kwargs)
            except ProviderError as error:
                turn = error
        return turn, slept, keys

    def test_a_worker_passes_twenty_refusals(self):
        done = AssistantTurn(text="done", tool_calls=[], raw={}, usage={}, finish_reason="stop")
        turn, slept, _keys = self._call([_refused() for _ in range(20)] + [done], max_retries=2,
                                         key_pool=["k1"], rate_limit_wait=900)
        self.assertIs(turn, done)
        self.assertEqual(len(slept), 20)

    def test_a_cancel_ends_the_wait(self):
        checks = iter([None, None, JobCancelled("job")])

        def check():
            answer = next(checks)
            if answer:
                raise answer

        with patch.object(cancellation, "check_cancellation", check), patch.object(cancellation.time, "sleep") as sleep:
            with self.assertRaises(JobCancelled):
                invocation.wait_for_provider(600, _refused())
        self.assertEqual(sleep.call_count, 2)


class SharedDatabaseTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = SQLiteSwarmStore(Path(folder.name) / "state")
        self.job = self.store.create_job("shared")

    def _opened(self):
        opened = []
        real = SQLiteSwarmStore.connect

        def connect(store):
            opened.append(real(store))
            return opened[-1]

        patcher = patch.object(SQLiteSwarmStore, "connect", connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        return opened

    def test_forty_threads_write_with_no_lock_error(self):
        errors, start = [], threading.Barrier(40)

        def write():
            try:
                start.wait(10)
                for _ in range(5):
                    self.store.emit(self.job.id, "many", {})
            except Exception as error:
                errors.append(error)

        with self.store.keep_connections():
            threads = [threading.Thread(target=write) for _ in range(40)]
            [thread.start() for thread in threads]
            [thread.join(60) for thread in threads]
        self.assertEqual(errors, [])
        self.assertEqual(sum(event["event"] == "many" for event in self.store.read_events(self.job.id)), 200)
        self.assertEqual(self.store.lock_error_count, 0)



if __name__ == "__main__":
    unittest.main()
