"""Each invocation links its own captures and verification to its ledger row."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic_env  # noqa: F401

from puppetmaster.adapters import CliInvocation, CliWorkerAdapter
from puppetmaster.adapters._base import _spool_patch_sidecar
from puppetmaster.adapters._streaming import capture_subprocess_stdout, run_streamed_subprocess
from puppetmaster.invocation import invoke_cli
from puppetmaster.models import Artifact, ArtifactType, Task
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.worker_runtime import WorkerRuntime


class EchoAdapter(CliWorkerAdapter):
    """Launches one real process per invocation; ``calls`` scripts their exits."""

    name = "codex"

    def __init__(self, calls, timeout_seconds=30):
        self.calls = list(calls)
        self.timeout_seconds = timeout_seconds

    def run(self, task, goal, worker_id):
        artifacts = []
        while self.calls:
            words, code = self.calls.pop(0)
            completed = invoke_cli(self._launch, task=task, words=words, code=code,
                                   accounting_adapter=self.name)
            # Final captures are written after the call returns, as adapters do.
            final = capture_subprocess_stdout(text=words * 20000, task=task,
                                              sidecar_name="echo_final", tail_chars=100)
            patch = _spool_patch_sidecar(task=task, sidecar_name="echo", diff=f"+{words}\n")
            artifacts.append(Artifact(
                job_id=task.job_id, task_id=task.id, type=ArtifactType.VERIFICATION,
                created_by="test", confidence=1.0, evidence=["test:echo"],
                payload={"adapter": self.name, "check": "echo",
                         "result": "passed" if code == 0 else "failed",
                         "live_log": completed.live_log_path,
                         "attempt_id": completed.attempt_id,
                         "final": final["stdout_sidecar_path"], "patch": patch,
                         "words": words, "timed_out": completed.timed_out,
                         "dispatch_receipt": completed.dispatch_receipt}))
        return artifacts

    def _launch(self, *, task, words, code):
        return run_streamed_subprocess(
            stdin_data=f"prompt for {words} sk-ant-api03-{'x' * 40}\n",
            command=[sys.executable, "-c",
                     f"import sys, time; print({words!r}, flush=True); time.sleep({code} == 9 and 30 or 0); sys.exit({code})"],
            env=None, task=task, sidecar_name="echo", timeout_seconds=self.timeout_seconds)

    def _resolve_cli_executable(self, task):
        return "test", "test"

    def _prepare_cli_invocation(self, *args):
        return CliInvocation(command=["test"], sidecar_name="echo")


class InvocationIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "state"
        self.store = SQLiteSwarmStore(self.root)
        self.store.init()
        self.job = self.store.create_job("invocation identity")
        self.task = Task(job_id=self.job.id, role="explore", instruction="echo",
                         adapter="local", payload={"reuse_artifacts": False})
        self.store.save_task(self.task)
        patcher = mock.patch.dict(os.environ, {"PUPPETMASTER_STATE_DIR": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_task(self, adapter):
        runtime = WorkerRuntime(self.store, self.job.id, self.task.role, "worker",
                                lease_seconds=30)
        with mock.patch("puppetmaster.workers.get_adapter", return_value=adapter), \
                mock.patch("puppetmaster.adapters.git_snapshot", return_value={}):
            runtime.run_once()

    def verifications(self):
        return [a.payload for a in self.store.list_artifacts(self.job.id)
                if a.type == ArtifactType.VERIFICATION and a.payload.get("check") == "echo"]

    def captured(self, payloads):
        """Each capture's first line, in the order the invocations ran."""
        return sorted((Path(p["live_log"]).read_text().splitlines()[0] for p in payloads),
                      key=lambda text: text not in ("first", "broken"))

    def assert_linked(self, payloads):
        attempts = {a.attempt_id: a for a in SQLiteSwarmStore(self.root).list_attempts(self.job.id)}
        logs = [p["live_log"] for p in payloads]
        self.assertEqual(len(set(logs)), len(logs), "a later invocation overwrote a capture")
        for payload in payloads:
            attempt = attempts[payload["attempt_id"]]
            self.assertEqual(attempt.task_id, self.task.id)
            self.assertIn(attempt.attempt_id.rsplit(":", 1)[-1], payload["live_log"])
        return attempts

    def assert_final_captures_kept(self, payloads):
        finals = [p["final"] for p in payloads]
        self.assertEqual(len(set(finals)), len(finals), "a later attempt overwrote a final capture")
        for payload in payloads:
            nonce = payload["attempt_id"].rsplit(":", 1)[-1]
            for key in ("final", "patch"):
                self.assertIn(nonce, payload[key])
            self.assertEqual(Path(payload["final"]).read_text(), payload["words"] * 20000)
            self.assertEqual(Path(payload["patch"]).read_text(), f"+{payload['words']}\n")

    def test_final_captures_after_the_call_stay_with_their_attempt(self):
        self.run_task(EchoAdapter([("first", 0), ("second", 0)]))
        self.assert_final_captures_kept(self.verifications())

    def test_each_attempt_writes_one_immutable_dispatch_receipt(self):
        import hashlib
        import json

        from puppetmaster.adapters._streaming import _write_dispatch_receipt

        self.run_task(EchoAdapter([("first", 0), ("second", 0)]))
        payloads = self.verifications()
        receipts = [p["dispatch_receipt"] for p in payloads]
        self.assertEqual(len(set(receipts)), 2)
        for payload in payloads:
            body = json.loads(Path(payload["dispatch_receipt"]).read_text())
            self.assertEqual(body["attempt_id"], payload["attempt_id"])
            self.assertIn(payload["attempt_id"].rsplit(":", 1)[-1], payload["dispatch_receipt"])
            stdin = f"prompt for {payload['words']} sk-ant-api03-{'x' * 40}\n"
            self.assertEqual(body["stdin"]["sha256"], hashlib.sha256(stdin.encode()).hexdigest())
            copy = Path(body["stdin"]["redacted_copy"]).read_text()
            self.assertIn(f"prompt for {payload['words']}", copy)
            self.assertNotIn("x" * 40, copy)
            self.assertNotIn("x" * 40, json.dumps(body))
            self.assertEqual(body["argv"][0], sys.executable)
            self.assertIsInstance(body["pid"], int)
            self.assertEqual(body["parent_pid"], os.getpid())
            self.assertTrue(set(body["env"]) <= {
                "CODEX_HOME", "CLAUDE_CONFIG_DIR", "HERMES_HOME", "XDG_CONFIG_HOME", "HOME",
                "PUPPETMASTER_HOME", "PUPPETMASTER_STATE_DIR", "PUPPETMASTER_PROCESS_OWNER",
                "PUPPETMASTER_WORKER", "PUPPETMASTER_JOB_ID", "PUPPETMASTER_TASK_ID"})
        first = Path(receipts[0])
        before = first.read_bytes()
        self.assertIsNone(_write_dispatch_receipt(
            first.parent, task=self.task, sidecar_name="echo", command=["other"], cwd=None,
            env={}, stdin_data=None, pid=1))
        self.assertEqual(first.read_bytes(), before)

    def receipt_args(self, directory, stdin):
        return dict(task=self.task, sidecar_name="echo", command=["agent"], cwd=None,
                    env={}, stdin_data=stdin, pid=os.getpid())


if __name__ == "__main__":
    unittest.main()
