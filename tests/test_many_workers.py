"""Many workers of one job at once: roles, one provider key, one database."""

import collections
import json
import os
import random
import sqlite3
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import cancellation, invocation, provider_waits, sqlite_store
from puppetmaster.adapters.agentic import AgenticAdapter
from puppetmaster.cancellation import JobCancelled
from puppetmaster.models import TaskStatus
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.provider_circuit import ProviderCircuitBreaker, admission_blocked_error
from puppetmaster.provider_waits import ProviderWaits, rate_limit_wait_seconds
from puppetmaster.providers import AssistantTurn, ProviderError, retry_after_seconds
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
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
        for backend in (SwarmStore, SQLiteSwarmStore):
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
    def test_a_rate_limit_has_a_limit_in_seconds_and_not_in_tries(self):
        waits = ProviderWaits(max_retries=2, rate_limit_seconds=900)
        spent = []
        while waits.rate_limit_left:
            spent.append(waits.next_wait(_refused()))
            self.assertLessEqual(spent[-1], 30)
        self.assertGreater(len(spent), 30)
        self.assertAlmostEqual(sum(spent), 900, delta=0.01)
        self.assertIsNotNone(waits.next_wait(_down()), "the retries for real faults are untouched")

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

    def test_an_open_breaker_says_how_long(self):
        clock = [0.0]
        breaker = ProviderCircuitBreaker(clock=lambda: clock[0], threshold=1, cooldown=30, enabled=True)
        breaker.record_failure("key", _down())
        clock[0] = 10.0
        with self.assertRaises(ProviderError) as caught:
            breaker.before_call("key")
        self.assertEqual(caught.exception.retry_after, 20)
        self.assertGreaterEqual(ProviderWaits(1, 900).next_wait(caught.exception), 20)
        # A probe is under way: that wait uses no try.
        waits = ProviderWaits(0, 900)
        self.assertLessEqual(waits.next_wait(admission_blocked_error("key")), 1.5)
        self.assertIsNone(waits.next_wait(caught.exception))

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

    def test_each_key_is_tried_before_a_wait_and_a_rejected_key_never_again(self):
        done = AssistantTurn(text="done", tool_calls=[], raw={}, usage={}, finish_reason="stop")
        rejected = ProviderError("bad", reason="http_status:401", status=401)
        turn, slept, keys = self._call([rejected, _refused(), _refused(), done], max_retries=2, key_pool=["k1", "k2"])
        self.assertIs(turn, done)
        self.assertEqual(len(slept), 2)
        self.assertEqual(len(keys), 4)
        self.assertEqual(keys[1:], ["k2", "k2", "k2"])

    def test_another_model_takes_the_task_instead_of_a_wait(self):
        turn, slept, _keys = self._call([_refused()], max_retries=3, key_pool=["k1"], can_fail_over=True)
        self.assertIsInstance(turn, ProviderError)
        self.assertEqual(slept, [])

    def test_a_key_that_must_wait_is_used_after_the_last_key_was_rejected(self):
        done = AssistantTurn(text="done", tool_calls=[], raw={}, usage={}, finish_reason="stop")
        rejected = ProviderError("bad", reason="http_status:401", status=401)
        turn, slept, keys = self._call([_refused(), rejected, done], max_retries=2, key_pool=["k1", "k2"])
        self.assertIs(turn, done)
        self.assertEqual((len(slept), keys), (1, [None, "k2", None]))

    def test_the_waits_differ_and_never_overflow(self):
        self.assertGreater(len({ProviderWaits(0, 900).next_wait(_refused()) for _ in range(20)}), 1)
        waits = ProviderWaits(0, 1e9)
        waits.refusals = 5000
        self.assertLessEqual(waits.next_wait(_refused()), 30)

    def test_when_a_rate_limit_fails_at_once(self):
        self.assertIsNone(ProviderWaits(3, 0).next_wait(_refused()))
        self.assertIsNotNone(ProviderWaits(3, None).next_wait(_refused()))
        for body in ("insufficient_quota", "You exceeded your current quota. Generate a new key in billing.",
                     "429: credits exhausted, check your plan and billing"):
            for limit in (None, 900):
                spent = ProviderError("x", reason="http_status:429", status=429, body=body)
                self.assertIsNone(ProviderWaits(3, limit).next_wait(spent), body)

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

    def test_connections_are_kept_in_the_block_and_closed_after_it(self):
        opened = self._opened()
        with self.store.keep_connections(), self.store.keep_connections():
            for _ in range(20):
                self.store.get_job(self.job.id)
                self.store.emit(self.job.id, "x", {})
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")
        self.store.get_job(self.job.id)
        self.assertEqual(len(opened), 2)
        self.assertEqual(self.store._kept, [])

    def test_a_connection_with_an_error_is_not_kept(self):
        with self.store.keep_connections():
            with self.assertRaises(RuntimeError):
                with self.store._writer_scope() as connection:
                    connection.execute("DELETE FROM jobs")
                    raise RuntimeError
            self.assertEqual(self.store._kept, [])
            self.assertIsNotNone(self.store.get_job(self.job.id))

    @unittest.skipIf(os.name == "nt", "Windows cannot replace an open file")
    def test_a_replaced_file_gets_a_new_connection(self):
        opened = self._opened()
        with self.store.keep_connections():
            self.store.get_job(self.job.id)
            copy = self.store.db_path.with_suffix(".copy")
            with sqlite3.connect(copy) as target:
                opened[0].backup(target)
            target.close()
            os.replace(copy, self.store.db_path)
            self.store.get_job(self.job.id)
        self.assertEqual(len(opened), 2)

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

    def test_a_heartbeat_does_not_wait_long_for_a_writer(self):
        with patch.object(sqlite_store, "_HEARTBEAT_TURN_SECONDS", 0.05), self.store._writer_scope():
            caught = []

            def beat():
                try:
                    with self.store._opportunistic_writer_scope():
                        pass
                except sqlite3.OperationalError as error:
                    caught.append(error)

            thread = threading.Thread(target=beat)
            thread.start()
            thread.join(5)
        self.assertEqual([str(error) for error in caught], ["database is locked"])


class _Provider(BaseHTTPRequestHandler):
    """Serves 5 calls at a time and answers 429 to the rest."""

    protocol_version = "HTTP/1.1"
    slots = 5

    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        server = self.server
        with server.lock:
            server.counts["calls"] += 1
            served = server.busy < self.slots
            server.busy += served
            server.counts["refused"] += not served
        if not served:
            return self._send(429, {"error": {"message": "Rate limit reached"}})
        try:
            time.sleep(0.4)
            part = body.split("PART-", 1)[1].split("-", 1)[0]
            arguments = {"artifacts": [{"type": "finding", "claim": f"RESULT {part}", "evidence": ["x"]}]}
            call = {"id": "c", "type": "function", "function": {"name": "submit_findings", "arguments": json.dumps(arguments)}}
            message = {"role": "assistant", "content": "", "tool_calls": [call]}
            self._send(200, {"choices": [{"message": message, "finish_reason": "tool_calls"}],
                             "usage": {"prompt_tokens": 1, "completion_tokens": 1}}, stream='"stream": true' in body)
        finally:
            with server.lock:
                server.busy -= 1

    def _send(self, status, answer, stream=False):
        kind = "application/json"
        data = json.dumps(answer)
        if stream:
            kind = "text/event-stream"
            choice = answer["choices"][0]
            choice["delta"] = choice.pop("message")
            choice["delta"]["tool_calls"][0]["index"] = 0
            data = f"data: {json.dumps(answer)}\n\ndata: [DONE]\n\n"
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data.encode())


class FiftyWorkersTests(unittest.TestCase):
    def test_fifty_workers_on_one_key_each_get_their_result(self):
        class Server(ThreadingHTTPServer):
            request_queue_size = 256
            daemon_threads = True

        server = Server(("127.0.0.1", 0), _Provider)
        server.lock, server.busy, server.counts = threading.Lock(), 0, collections.Counter()
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with TemporaryDirectory() as tmp:
            models = Path(tmp) / "models.json"
            models.write_text(json.dumps({"models": [{
                "id": "agentic/stub", "adapter": "agentic", "adapter_model_name": "stub", "enabled": True,
                "billing": "api", "payload_defaults": {"provider": "openai"}}]}), encoding="utf-8")
            store = SQLiteSwarmStore(Path(tmp) / "state")
            env = {"OPENAI_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1", "OPENAI_API_KEY": "sk-test",
                   "PUPPETMASTER_MODELS_PATH": str(models), "PUPPETMASTER_STATE_DIR": str(store.root),
                   "PUPPETMASTER_RATE_LIMIT_PATH": str(Path(tmp) / "limits.sqlite3")}
            specs = [WorkerSpec(role="research", instruction=f"PART-{n}-", adapter="agentic", payload={
                "provider": "openai", "model": "stub", "billing": "api", "disable_codegraph": True, "cwd": tmp, "read_only": True})
                for n in range(50)]
            with patch.dict(os.environ, env), patch(
                    "puppetmaster.provider_waits.provider_retry_backoff_seconds",
                    lambda attempt: random.uniform(0.2, min(2.0, 0.4 * 2 ** min(attempt, 4)))):
                os.environ.pop("PUPPETMASTER_INLINE_WORKERS", None)
                Orchestrator(store).run("fifty", specs=specs, worker_mode="inline")
            job = store.list_jobs()[0]
            own = {task.id: task.instruction.split("-")[1] for task in store.list_tasks(job.id)}
            claims = {own[artifact.task_id]: artifact.payload["claim"] for artifact in store.list_artifacts(job.id)
                      if str(artifact.payload.get("claim", "")).startswith("RESULT")}
        self.assertEqual(claims, {str(n): f"RESULT {n}" for n in range(50)})
        self.assertEqual(job.status.value, "complete")
        self.assertGreater(server.counts["refused"], 0)


if __name__ == "__main__":
    unittest.main()
