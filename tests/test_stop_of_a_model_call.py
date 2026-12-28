"""A Stop ends an agentic worker whose model says nothing, and the worker counts as stopped."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import json
import socket
import subprocess
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import cancellation, stoppable_net
from puppetmaster.models import JobStatus, Task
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
