"""A Stop ends an agentic worker whose model says nothing, and the worker counts as stopped."""
from __future__ import annotations

import os
import sqlite3
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import json
import shutil
import socket
import ssl
import subprocess
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import cancellation, http_pool, stoppable_net
from puppetmaster.models import JobStatus, Task, TaskStatus
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store_contracts import task_binding
from puppetmaster.worker_runtime import WorkerRuntime


class _Model(BaseHTTPRequestHandler):
    """Answers the first ``quick`` calls of each worker with a tool call, then says nothing."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server = self.server
        done = sum(message["role"] == "tool" for message in body["messages"])
        if done >= server.quick:
            with server.lock:
                server.silent += 1
            if server.head:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.flush()
            server.end.wait(40)
            self.close_connection = True
            return
        call = {"index": 0, "id": f"c{done}", "type": "function", "function": server.call}
        answer = {"choices": [{"delta": {"role": "assistant", "tool_calls": [call]}, "finish_reason": "tool_calls"}],
                  "usage": {"prompt_tokens": 100, "completion_tokens": 7, "total_tokens": 107}}
        data = f"data: {json.dumps(answer)}\n\ndata: [DONE]\n\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class StopTests(unittest.TestCase):
    def setUp(self):
        class Server(ThreadingHTTPServer):
            request_queue_size = 256
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), _Model)
        self.server.lock, self.server.silent, self.server.end = threading.Lock(), 0, threading.Event()
        self.server.quick, self.server.head = 0, False
        self.server.call = {"name": "list_dir", "arguments": '{"path": "."}'}
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        folder = TemporaryDirectory(ignore_cleanup_errors=True) if sys.version_info >= (3, 10) else TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.end.set)
        self.root = Path(folder.name)
        self.store = SQLiteSwarmStore(self.root / "state")
        models = self.root / "models.json"
        models.write_text(json.dumps({"models": [{
            "id": "agentic/stub", "adapter": "agentic", "adapter_model_name": "stub", "enabled": True,
            "billing": "api", "payload_defaults": {"provider": "openai"}}]}), encoding="utf-8")
        env = patch.dict(os.environ, {
            "PUPPETMASTER_MODELS_PATH": str(models),
            "OPENAI_BASE_URL": f"http://127.0.0.1:{self.server.server_port}/v1", "OPENAI_API_KEY": "sk-test",
            "PUPPETMASTER_STATE_DIR": str(self.store.root),
            "PUPPETMASTER_RATE_LIMIT_PATH": str(self.root / "limits.sqlite3")})
        env.start()
        self.addCleanup(env.stop)

    def run_and_stop(self, workers, *, cut=False, **payload):
        """Starts the workers, stops them in the silent call; gives the seconds that the Stop took."""
        job = self.store.create_job("stop")
        self.store.update_job_status(job.id, JobStatus.RUNNING)
        self.store.save_tasks([Task(job.id, f"r{n}", "look", adapter="agentic", payload={
            "provider": "openai", "model": "stub", "billing": "api", "disable_codegraph": True,
            "cwd": str(self.root), "read_only": True, **payload}) for n in range(workers)])
        threads = [threading.Thread(target=WorkerRuntime(self.store, job.id, f"r{n}", f"w{n}", lease_seconds=60).run_once,
                                    daemon=True) for n in range(workers)]
        ref = self.store.job_ref(job.id)  # A read-only look; with busy writers it has to be tried again.
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 60
        while self.server.silent < workers and all(t.is_alive() for t in threads) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.server.silent, workers, self.store.read_events(job.id)[-2:])
        started = time.monotonic()
        tasks = self.store.list_tasks(job.id)
        if cut:
            for task in tasks:
                self.store.cut_task(job.id, task.id)
        else:
            receipt = self.store.request_cancellation(
                ref, "stop", [task_binding(task) for task in tasks])
            self.assertEqual(receipt.outcome, "requested")
        for thread in threads:
            thread.join(30)
        took = time.monotonic() - started
        self.assertFalse(any(thread.is_alive() for thread in threads))
        return job, took

    def receipts(self, job):
        found = [a for a in self.store.list_artifacts(job.id) if a.payload.get("check") == "cancellation"]
        others = [a for a in self.store.list_artifacts(job.id) if a.payload.get("check") != "cancellation"]
        return found, others

    def test_twenty_silent_calls_end_with_one_watcher(self):
        self.server.quick = 2
        reads = []
        real = SQLiteSwarmStore.cancellations_pending

        def counted(store, ref, bindings):
            reads.append((threading.current_thread().name, len(bindings)))
            return real(store, ref, bindings)

        with patch.object(SQLiteSwarmStore, "cancellations_pending", counted):
            job, took = self.run_and_stop(20)
        self.assertLess(took, 25, "the calls stay silent for 40 s")
        self.assertEqual({name for name, _count in reads}, {"puppetmaster-stop-watch"})
        self.assertLess(len(reads), 40, "one read for the job at each look, not one for each worker")
        self.assertEqual({task.status for task in self.store.list_tasks(job.id)}, {TaskStatus.FAILED})
        found, others = self.receipts(job)
        self.assertEqual((len(found), others), (20, []), "no result, and no RISK about a missing result")
        receipt = found[0].payload
        self.assertEqual((receipt["result"], receipt["failure"], receipt["turn_completed"]), ("cancelled", "cancelled", False))
        self.assertEqual((receipt["tokens_in"], receipt["tokens_out"]), (200, 14), "the two calls that ended")
        self.assertEqual((receipt["usage_known"], receipt["usage_unknown_reason"]), (False, "last_call_stopped"))
        self.assertEqual(self.store.get_cancellation_receipt(self.store.job_ref(job.id), "stop").outcome, "observed_stop")

    def test_a_busy_store_does_not_lose_the_stop_receipt(self):
        real = SQLiteSwarmStore.observe_cancellation
        for busy, outcome in ((1, "observed_stop"), (99, "requested")):
            calls = []

            def observe(store, ref, binding, **more):
                calls.append(binding)
                if len(calls) <= busy:
                    raise sqlite3.OperationalError("database is locked")
                return real(store, ref, binding, **more)

            with self.subTest(busy=busy), patch.object(SQLiteSwarmStore, "observe_cancellation", observe):
                self.server.silent = 0
                job, _took = self.run_and_stop(1)
                found, others = self.receipts(job)
                self.assertEqual((len(found), others), (1, []))
                self.assertEqual(self.store.get_cancellation_receipt(self.store.job_ref(job.id), "stop").outcome, outcome)

    def test_a_reply_that_stops_after_its_head_and_a_cut(self):
        self.server.head = True
        job, took = self.run_and_stop(1, cut=True)
        self.assertLess(took, 25)
        self.assertEqual(self.store.list_tasks(job.id)[0].status, TaskStatus.SKIPPED)
        found, _decision = self.receipts(job)
        self.assertEqual(len(found), 1)
        self.assertIsNone(found[0].payload["tokens_in"], "no call ended")
        self.assertEqual(found[0].payload["usage_unknown_reason"], "stopped_before_final_usage")

    def test_a_stopped_editor_keeps_its_change(self):
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "a.txt").write_text("old\n", encoding="utf-8")
        for command in (["init", "-q"], ["add", "a.txt"],
                        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"]):
            subprocess.run(["git", *command], cwd=repo, check=True, capture_output=True)
        self.server.quick = 1
        self.server.call = {"name": "write_file", "arguments": '{"path": "a.txt", "content": "new\\n"}'}
        job, _took = self.run_and_stop(1, cwd=str(repo), read_only=False, mode="implement")
        found, others = self.receipts(job)
        self.assertEqual(len(found), 1)
        self.assertEqual([a.type.value for a in others], ["patch"])

    def test_a_proxy_and_a_reused_connection(self):
        """The two other ways to a server: urllib with a proxy, and a kept connection."""
        job = self.store.create_job("net")
        self.store.save_tasks([Task(job.id, "r", "x", adapter="shell"), Task(job.id, "s", "x", adapter="shell")])
        url = os.environ["OPENAI_BASE_URL"] + "/chat/completions"

        def request():
            return urllib.request.Request(url, data=b'{"messages": []}', method="POST")

        for task, environ in zip(self.store.list_tasks(job.id), ({"http_proxy": url, "no_proxy": ""}, {})):
            task = self.store.claim_task(task.id, "w", 60)
            with self.subTest(environ=environ), patch.dict(os.environ, environ), \
                    patch.object(urllib.request, "proxy_bypass", lambda _host: False), \
                    cancellation.cancellation_scope(self.store, task):
                if not environ:
                    self.server.quick = 1
                    http_pool.reset()
                    with http_pool.urlopen(request(), timeout=30) as response:
                        response.read()
                    self.assertEqual(http_pool.stats()["idle"], 1)
                    with stoppable_net._lock:
                        self.assertEqual(stoppable_net._open, {}, "the kept connection belongs to no worker")
                self.server.quick = 0
                ref = self.store.job_ref(job.id)
                threading.Timer(0.3, self.store.request_cancellation, (ref, task.id, [task_binding(task)])).start()
                started = time.monotonic()
                with self.assertRaises(cancellation.JobCancelled):
                    http_pool.urlopen(request(), timeout=30)
                self.assertLess(time.monotonic() - started, 20)

    @unittest.skipUnless(shutil.which("openssl"), "makes a certificate with openssl")
    def test_a_silent_server_with_tls(self):
        """In the handshake, before the first byte of the answer, and in the answer."""
        key, cert = self.root / "key.pem", self.root / "cert.pem"
        made = subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert),
             "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"], capture_output=True)
        if made.returncode:
            self.skipTest("this openssl makes no such certificate")
        served = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        served.load_cert_chain(cert, key)
        job = self.store.create_job("tls")
        self.store.save_tasks([Task(job.id, name, "x", adapter="shell") for name in "abc"])
        ref = self.store.job_ref(job.id)
        for step, task in enumerate(self.store.list_tasks(job.id)):
            task = self.store.claim_task(task.id, "w", 60)
            listener = socket.create_server(("127.0.0.1", 0))
            self.addCleanup(listener.close)

            def serve(step=step, listener=listener):
                raw, _address = listener.accept()
                self.addCleanup(raw.close)
                if step:
                    sock = served.wrap_socket(raw, server_side=True)
                    self.addCleanup(sock.close)
                    sock.recv(65536)
                    if step == 2:
                        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\nhalf")

            threading.Thread(target=serve, daemon=True).start()
            request = urllib.request.Request(f"https://localhost:{listener.getsockname()[1]}/", data=b"{}", method="POST")
            with self.subTest(step=step), patch.object(
                    http_pool, "_ssl_context", ssl.create_default_context(cafile=str(cert))), \
                    cancellation.cancellation_scope(self.store, task):
                threading.Timer(0.5, self.store.request_cancellation, (ref, task.id, [task_binding(task)])).start()
                started = time.monotonic()
                with self.assertRaises(Exception):
                    with http_pool.urlopen(request, timeout=30) as response:
                        response.read()
                self.assertLess(time.monotonic() - started, 20)
                with self.assertRaises(cancellation.JobCancelled):
                    cancellation.check_seen()

    def test_a_server_that_accepts_no_connection(self):
        job = self.store.create_job("net")
        self.store.save_task(Task(job.id, "r", "x", adapter="shell"))
        task = self.store.claim_task(self.store.list_tasks(job.id)[0].id, "w", 60)

        class Never(socket.socket):
            def connect_ex(self, _address):
                return min(stoppable_net._CONNECTING)

        silent, other = socket.socketpair()
        self.addCleanup(silent.close)
        self.addCleanup(other.close)
        with cancellation.cancellation_scope(self.store, task), patch.object(stoppable_net.socket, "socket", Never), \
                patch.object(stoppable_net.selectors, "DefaultSelector", _NoAnswer):
            threading.Timer(0.3, cancellation.request_cancel, (job.id,)).start()
            started = time.monotonic()
            with self.assertRaises(cancellation.JobCancelled):
                stoppable_net.open_connection(("127.0.0.1", 9), 30)
            self.assertLess(time.monotonic() - started, 20)


class _NoAnswer:
    def __enter__(self):
        return self

    def __exit__(self, *_error):
        return None

    def register(self, *_args):
        pass

    def select(self, seconds):
        time.sleep(seconds)
        return []


if __name__ == "__main__":
    unittest.main()
