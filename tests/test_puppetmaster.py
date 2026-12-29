from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import argparse
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch


def _persist_test_registry(root, models):
    """Write a real registry authority and return its durable payload fields."""
    from puppetmaster.model_registry import registry_digest, save_registry

    path = Path(root) / "models.json"
    save_registry(models, path)
    return {
        "registry_path": str(path),
        "registry_digest": registry_digest(models),
    }

# Hermetic tests: the orchestrator's first-run plan-catalog auto-discovery
# shells out to the Cursor SDK (node) when CURSOR_API_KEY is set. The suite
# must never make that network/subprocess call implicitly — tests that
# exercise the discovery helper inject their own catalog fetcher instead.
os.environ.setdefault("PUPPETMASTER_AUTODISCOVER", "0")

from puppetmaster.adapters import (
    ClaudeCodeAdapter,
    CodexAdapter,
    CursorAdapter,
    HermesAdapter,
    OpenAIAdapter,
    StreamedProcess,
    UnconfiguredProviderAdapter,
    build_codex_exec_command,
    classify_claude_code_failure,
    classify_codex_failure,
    classify_cursor_failure,
    classify_hermes_failure,
    classify_openai_failure,
    last_codex_agent_message,
    parse_codex_events,
)
from puppetmaster.codegraph import (
    codegraph_affected,
    codegraph_files_listing,
    codegraph_query,
)
from puppetmaster.cli import (
    cursor_prompt,
    main as cli_main,
)
from puppetmaster.diagnostics import adapter_status
from puppetmaster.hermes_spawn_tree import emit_spawn_tree
from puppetmaster.mcp_server import ASYNC_PROCESSES, call_tool
from puppetmaster.models import Artifact, ArtifactType, JobStatus, Task, TaskStatus, seconds_from_now
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.worker_runtime import WorkerDaemon
from puppetmaster.workers import WorkerSpec
from typing import Optional

class _ContextManagerFakeProcess:
    """Drop-in fake for ``subprocess.Popen`` that supports ``with`` blocks.

    Patching ``subprocess.Popen`` affects ``subprocess.run`` too (the
    latter uses ``with Popen(...) as p:`` internally), so any fake we
    return has to behave like a context manager.
    """

    def __init__(self, pid: int = 1000, returncode: int = 0) -> None:
        self.pid = pid
        self.returncode = returncode
        self.args: list[str] = []
        self.stdout = None
        self.stderr = None
        self.stdin = None

    def __enter__(self) -> "_ContextManagerFakeProcess":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def poll(self) -> Optional[int]:
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        return self.returncode

    def communicate(
        self, input: Optional[str] = None, timeout: Optional[float] = None
    ) -> tuple[str, str]:
        return ("", "")

    def kill(self) -> None:
        return None

    def terminate(self) -> None:
        return None

def _find_indexer_launches(popen_mock) -> list[list[str]]:
    """Return the calls to ``subprocess.Popen`` that launched our background
    indexer runner. Other paths (notably ``git rev-parse`` from state
    resolution) also go through ``Popen`` when patched globally, so we
    can't just count total calls.
    """
    launches: list[list[str]] = []
    for call in popen_mock.call_args_list:
        argv = call.args[0] if call.args else []
        if not isinstance(argv, (list, tuple)):
            continue
        if any("codegraph_index_runner" in str(part) for part in argv):
            launches.append(list(argv))
    return launches

def _wait_for_spawned_or_kill(test, spawned, *, timeout: float) -> None:
    """Wait for spawned subprocesses to finish, killing on timeout.

    The pattern this replaces — ``process.wait(timeout=15)`` in a bare
    loop — has two problems on a developer machine: (a) the inline
    local-demo swarm has crept past 15 s of wall time as the codebase
    grew, making the test deterministically fail; (b) when wait raises
    ``TimeoutExpired``, the spawned process is never terminated, so
    every failed run leaks a long-lived ``python -m puppetmaster run``
    child that holds open SQLite handles and orphans CodeGraph
    indexers. Both manifest as "the whole suite hangs" because later
    tests block on the same resources the orphans hold.

    Using a per-process try/finally with ``kill()`` + a second wait
    forces deterministic cleanup. The 60 s default gives ~3.5×
    headroom over the observed 17 s steady state and a clear failure
    message if the swarm has genuinely regressed beyond that.
    """
    import subprocess

    for process in spawned:
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            test.fail(
                f"spawned puppetmaster swarm did not finish within {timeout}s "
                f"(pid={process.pid}, args={process.args!r}); killed to prevent "
                "leaking a long-lived child process"
            )


class PuppetmasterTests(unittest.TestCase):
    """Hermetic suite: pins ``PUPPETMASTER_MODELS_PATH`` to an empty
    location for every test so the developer's real
    ``~/.puppetmaster/models.json`` registry can't leak in and trip
    auto-routing (which would route default workers to claude-code,
    yielding BLOCKED artifacts and the wrong counts/roles).
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls._models_path_tmp = tempfile.mkdtemp(prefix="pm-models-isolation-")
        cls._prev_models_env = os.environ.get("PUPPETMASTER_MODELS_PATH")
        os.environ["PUPPETMASTER_MODELS_PATH"] = str(
            Path(cls._models_path_tmp) / "no-such-models.json"
        )

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._prev_models_env is None:
            os.environ.pop("PUPPETMASTER_MODELS_PATH", None)
        else:
            os.environ["PUPPETMASTER_MODELS_PATH"] = cls._prev_models_env
        shutil.rmtree(cls._models_path_tmp, ignore_errors=True)

    def setUp(self) -> None:
        # CodeGraph's Cursor-Node invocation is memoized process-wide for perf
        # (codegraph._CURSOR_INVOCATION_CACHE). On a dev host that actually has
        # Cursor + a global codegraph install, the first test to trigger real
        # resolution caches a concrete invocation, which then bypasses the
        # shutil.which / subprocess mocks the codegraph helper tests rely on.
        # Reset the memo before each test so resolution is recomputed under
        # whatever each test mocks. (CI hosts have neither Cursor nor a global
        # shim, so this is a no-op there, but it makes the suite deterministic
        # everywhere.)
        from puppetmaster import codegraph as _codegraph_mod

        _codegraph_mod.reset_cursor_codegraph_invocation_cache()
        self.addCleanup(_codegraph_mod.reset_cursor_codegraph_invocation_cache)

    def test_last_json_binds_latest_job_in_this_store(self) -> None:
        from io import StringIO
        from puppetmaster.cli import main as cli_main
        from puppetmaster.store_factory import create_store

        with TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            store = create_store("sqlite", state_dir)
            older = store.create_job("old 4-role audit Conversation.tsx:466")
            newer = store.create_job("smoke 2-role deepseek-v4-flash")
            store.save_job(replace(newer, created_at="2099-01-01T00:00:00+00:00"))
            self.assertNotEqual(older.id, newer.id)

            buf = StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(["--state-dir", str(state_dir), "--backend", "sqlite", "last"])
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), newer.id)

            buf = StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(
                    ["--state-dir", str(state_dir), "--backend", "sqlite", "last", "--json"]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["job_id"], newer.id)
            self.assertEqual(payload["state_dir"], str(state_dir.resolve()))
            self.assertIn("smoke 2-role", payload["goal_preview"])
            self.assertNotIn("Conversation.tsx", payload["goal_preview"])
            self.assertIn("THIS state_dir only", payload["store_scope"])
            self.assertIn("role_count", payload)
            self.assertIn("finding_count", payload)

    def test_mcp_start_tool_returns_job_id_without_waiting_for_completion(self) -> None:
        with TemporaryDirectory() as tmp:
            before_processes = set(ASYNC_PROCESSES)
            result = call_tool(
                "puppetmaster_start_swarm",
                {
                    "cwd": tmp,
                    "state_dir": ".pm-test",
                    "goal": "async mcp smoke",
                    "roles": ["explore"],
                    "allow_local_demo": True,
                    "worker_mode": "inline",
                },
            )
            payload = json.loads(result["content"][0]["text"])

            self.assertIn("job_", payload["job_id"])
            # The launcher pid is labeled honestly and monitoring is pointed
            # at job_id rather than the misleading supervisor pid (C2).
            self.assertNotIn("pid", payload)
            self.assertEqual(payload["orchestrator_pid"], payload["launcher_pid"])
            self.assertEqual(payload["monitor_with"]["job_id"], payload["job_id"])
            self.assertEqual(
                payload["monitor_with"]["arguments"]["job_ref"], payload["job_ref"]
            )
            self.assertEqual(
                payload["monitor_with"]["arguments"]["backend"], "sqlite"
            )
            self.assertFalse(result["isError"])

            # Registration also prunes exited launchers, so list offsets cannot
            # identify this launch when the test runs after another start.
            spawned = [p for p in ASYNC_PROCESSES if p not in before_processes]
            _wait_for_spawned_or_kill(self, spawned, timeout=60)

            status = call_tool(
                "puppetmaster_status",
                {
                    "cwd": tmp,
                    "state_dir": ".pm-test",
                    "job_id": payload["job_id"],
                },
            )
            status_body = json.loads(status["content"][0]["text"])
            self.assertFalse(status["isError"], status_body)
            status_payload = json.loads(status_body["stdout"])

            self.assertEqual(status_payload["job"]["status"], "complete")
            self.assertGreaterEqual(
                status_payload["artifact_count"],
                2,
                msg=(
                    "spawned swarm should produce at least the base artifact pair "
                    "(finding + verification); the exact count is intentionally not "
                    "asserted because routing and memory artifacts have been added "
                    "since this test was written"
                ),
            )

    def test_mcp_custom_roles_fail_without_real_adapter_or_config(self) -> None:
        with TemporaryDirectory() as tmp:
            result = call_tool(
                "puppetmaster_start_swarm",
                {
                    "cwd": tmp,
                    "state_dir": ".pm-test",
                    "goal": "must not silently use demo workers",
                    "roles": ["pipeline-mapper", "decision-explainer"],
                },
            )
            payload = json.loads(result["content"][0]["text"])

            self.assertTrue(result["isError"])
            self.assertIn("demo local adapter", payload["error"])
            # Guidance must be platform-neutral (NAG 3): tell the user to pass
            # adapter=<their platform>, never push the cursor-specific verb.
            self.assertIn("adapter=<your platform>", payload["fix"])
            self.assertNotIn("puppetmaster_start_cursor_swarm", payload["fix"])

    def test_mcp_doctor_compact_reports_counts_and_attention_only(self) -> None:
        from puppetmaster import mcp_server

        checks = [{"name": "python", "status": "ok", "detail": "3.14"},
                  {"name": "codex", "status": "warn", "detail": "stale catalog"},
                  {"name": "pi", "status": "optional", "detail": "not installed"}]
        body = {"stdout": json.dumps(checks), "returncode": 0}
        reply = {"content": [{"type": "text", "text": json.dumps(body)}], "isError": False}
        with patch.object(mcp_server, "run_cli", return_value=reply) as cli:
            result = mcp_server.run_doctor_tool({})
        self.assertEqual(cli.call_args.args[0], ["doctor", "--json"])
        envelope = json.loads(result["content"][0]["text"])
        self.assertEqual(envelope["returncode"], 0)
        data = json.loads(envelope["stdout"])
        self.assertEqual(data["counts"], {"ok": 1, "warn": 1, "optional": 1})
        self.assertEqual([c["name"] for c in data["attention"]], ["codex"])
        with patch.object(mcp_server, "run_cli", return_value=reply) as cli:
            mcp_server.run_doctor_tool({"compact": False})
        self.assertEqual(cli.call_args.args[0], ["doctor"])

    def test_compact_status_summarizes_cost_receipt_and_drops_bookkeeping(self) -> None:
        receipt = {
            "actual_cost": {
                "cost_basis": "measured_usage_x_registry_price",
                "total_marginal_cost_usd": 0.0,
                "tasks": [
                    {"tokens_in": 100, "tokens_out": 7, "api_equivalent_cost_usd": 0.25},
                    {"tokens_in": 50, "tokens_out": 3, "api_equivalent_cost_usd": 0.5},
                ],
            },
            "counterfactual": {"avoided_usd": 1.5},
            "bounded_economics": {"totals": {"x": 1}},
        }
        job = SwarmStore._compact_status_job({"id": "job_x", "goal": "g", "cost_receipt": receipt})
        self.assertNotIn("cost_receipt", job)
        self.assertEqual(job["cost_summary"]["tokens_in"], 150)
        self.assertEqual(job["cost_summary"]["api_equivalent_cost_usd"], 0.75)
        self.assertEqual(job["cost_summary"]["avoided_usd"], 1.5)
        self.assertEqual(job["cost_summary"]["full"], "puppetmaster cost job_x")
        payload = SwarmStore._compact_status_payload(
            {"model": "m", "registry_digest": "d", "extra_args": ["-c"], "prompt": "p"})
        self.assertEqual(set(payload), {"model", "prompt_ref"})

    def test_job_receipt_summarizes_run_efficiency_metrics(self) -> None:
        from puppetmaster.receipt import build_job_receipt

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("audit the repo")
            tasks = [
                Task(
                    id="task_good",
                    job_id=job.id,
                    role="review",
                    instruction="find issues",
                    adapter="codex",
                    status=TaskStatus.COMPLETE,
                ),
                Task(
                    id="task_degraded",
                    job_id=job.id,
                    role="audit",
                    instruction="find drift",
                    adapter="codex",
                    status=TaskStatus.COMPLETE,
                ),
            ]
            store.save_tasks(tasks)
            store.save_artifacts(
                [
                    Artifact(
                        job_id=job.id,
                        task_id="task_good",
                        type=ArtifactType.VERIFICATION,
                        created_by="worker-good",
                        payload={"check": "find issues", "result": "passed", "tokens_in": 100, "tokens_out": 20},
                        confidence=0.9,
                        evidence=["adapter:codex"],
                    ),
                    Artifact(
                        job_id=job.id,
                        task_id="task_good",
                        type=ArtifactType.FINDING,
                        created_by="worker-good",
                        payload={"claim": "real finding"},
                        confidence=0.9,
                        evidence=["file.py:1"],
                    ),
                    Artifact(
                        job_id=job.id,
                        task_id="task_good",
                        type=ArtifactType.PATCH,
                        created_by="worker-good",
                        payload={"change": "fix bug", "files": ["file.py"]},
                        confidence=0.9,
                        evidence=["file.py"],
                    ),
                    Artifact(
                        job_id=job.id,
                        task_id="task_degraded",
                        type=ArtifactType.VERIFICATION,
                        created_by="worker-bad",
                        payload={
                            "check": "find drift",
                            "result": "degraded",
                            "failure": "empty_or_unstructured_codex_result",
                            "tokens_in": 300,
                            "tokens_out": 40,
                        },
                        confidence=0.65,
                        evidence=["adapter:codex"],
                    ),
                    Artifact(
                        job_id=job.id,
                        task_id="task_degraded",
                        type=ArtifactType.RISK,
                        created_by="worker-bad",
                        payload={
                            "risk": "Codex call completed without structured Puppetmaster findings.",
                            "mitigation": "Inspect stdout.",
                            "stdout_excerpt": "{...}",
                        },
                        confidence=0.85,
                        evidence=["adapter:codex", "result:empty-or-unstructured"],
                    ),
                ]
            )
            store.update_job_status(job.id, JobStatus.COMPLETE)

            receipt = build_job_receipt(store, job.id)

        self.assertEqual(receipt["job_id"], job.id)
        self.assertEqual(receipt["tasks"]["total"], 2)
        self.assertEqual(receipt["tasks"]["degraded"], 1)
        self.assertEqual(receipt["artifacts"]["typed_total"], 3)
        self.assertEqual(receipt["artifacts"]["by_type"]["finding"], 1)
        self.assertEqual(receipt["artifacts"]["by_type"]["patch"], 1)
        self.assertEqual(receipt["artifacts"]["by_type"]["risk"], 1)
        self.assertEqual(receipt["signals"]["empty_or_unstructured"], 1)
        self.assertEqual(receipt["signals"]["stdout_salvage"], 1)
        self.assertEqual(receipt["tokens"]["total_tokens"], 460)
        self.assertEqual(receipt["efficiency"]["tokens_per_typed_artifact"], round(460 / 3, 3))
        self.assertEqual(receipt["efficiency"]["degraded_rate"], 0.5)

    def test_hermes_spawn_tree_emitter_writes_snapshot_and_index(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SwarmStore(root / ".puppetmaster")
            store.init()
            job = store.create_job("show completed swarm in Hermes history")
            tasks = [
                Task(
                    job_id=job.id,
                    role="implement",
                    instruction="write the patch",
                    adapter="cursor",
                    status=TaskStatus.COMPLETE,
                ),
                Task(
                    job_id=job.id,
                    role="review",
                    instruction="verify the patch",
                    adapter="cursor",
                    status=TaskStatus.COMPLETE,
                ),
            ]
            store.save_tasks(tasks)
            artifacts = [
                Artifact(
                    job_id=job.id,
                    task_id=tasks[0].id,
                    type=ArtifactType.FINDING,
                    created_by="worker-implement",
                    payload={"claim": "implemented Hermes replay snapshot support"},
                    confidence=0.95,
                    evidence=["puppetmaster/hermes_spawn_tree.py"],
                ),
                Artifact(
                    job_id=job.id,
                    task_id=tasks[0].id,
                    type=ArtifactType.VERIFICATION,
                    created_by="worker-implement",
                    payload={"check": "tests", "result": "completed", "tokens_in": 123, "tokens_out": 45},
                    confidence=0.9,
                    evidence=["pytest"],
                ),
                Artifact(
                    job_id=job.id,
                    task_id=tasks[0].id,
                    type=ArtifactType.ROUTING,
                    created_by="router",
                    payload={
                        "model_id": "cursor/gpt-5-5",
                        "model": "gpt-5.5",
                        "adapter": "cursor",
                        "policy": "balanced",
                        "estimated_cost_usd": 0.0,
                    },
                    confidence=0.9,
                    evidence=["policy:balanced"],
                ),
                Artifact(
                    job_id=job.id,
                    task_id=tasks[1].id,
                    type=ArtifactType.FINDING,
                    created_by="worker-review",
                    payload={"claim": "verified the snapshot schema"},
                    confidence=0.95,
                    evidence=["tests/test_puppetmaster.py"],
                ),
                Artifact(
                    job_id=job.id,
                    task_id=tasks[1].id,
                    type=ArtifactType.VERIFICATION,
                    created_by="worker-review",
                    payload={"check": "schema", "result": "completed"},
                    confidence=0.9,
                    evidence=["pytest"],
                ),
            ]
            store.save_artifacts(artifacts)
            completed = store.update_job_status(job.id, JobStatus.COMPLETE)

            snapshot_path = emit_spawn_tree(
                store,
                completed,
                store.list_artifacts(job.id),
                [],
                env={
                    "HERMES_HOME": str(root / "hermes-home"),
                    "HERMES_SESSION_ID": "session:one",
                },
            )

            self.assertIsNotNone(snapshot_path)
            assert snapshot_path is not None
            session_dir = root / "hermes-home" / "spawn-trees" / "session_one"
            self.assertEqual(snapshot_path.parent, session_dir)
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
            self.assertEqual(
                list(snapshot.keys()),
                ["session_id", "started_at", "finished_at", "label", "subagents"],
            )
            self.assertEqual(snapshot["session_id"], "session:one")
            self.assertEqual(snapshot["label"], "show completed swarm in Hermes history")
            self.assertEqual(len(snapshot["subagents"]), len(tasks))
            entries_by_id = {e["subagent_id"]: e for e in snapshot["subagents"]}
            self.assertEqual(set(entries_by_id), {t.id for t in tasks})
            self.assertEqual(entries_by_id[tasks[0].id]["model"], "gpt-5.5")
            self.assertEqual(entries_by_id[tasks[0].id]["status"], "completed")

            index_lines = (session_dir / "_index.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(index_lines), 1)
            index_entry = json.loads(index_lines[0])
            self.assertEqual(
                list(index_entry.keys()),
                ["path", "session_id", "started_at", "finished_at", "label", "count"],
            )
            self.assertEqual(index_entry["path"], str(snapshot_path.resolve()))
            self.assertEqual(index_entry["count"], len(tasks))

    def _store_for_backend(self, backend: str, root: Path):
        if backend == "file":
            return SwarmStore(root)
        store = SQLiteSwarmStore(root)
        store.ensure_schema()
        return store

    def test_retrieve_memory_survives_a_query_longer_than_sqlite_expression_depth(self) -> None:
        from puppetmaster.models import MemoryRecord

        memory = MemoryRecord(
            scope="swarm.findings",
            statement="independent workers coordinate via the store",
            evidence=["e"],
            source_artifacts=[],
            confidence=0.9,
        )
        # Over 1000 distinct terms: one OR clause per term exceeded SQLite's
        # expression depth limit and failed the whole job launch.
        filler = " ".join(f"filler{index:05d}" for index in range(3000))
        results: dict[str, list] = {}
        for backend in ("file", "sqlite"):
            with self.subTest(backend=backend), TemporaryDirectory() as tmp:
                store = self._store_for_backend(backend, Path(tmp) / ".puppetmaster")
                store.init()
                store.promote_memories([memory])
                found = store.retrieve_memory(f"{filler} workers", limit=10)
                self.assertEqual([item["id"] for item in found], [memory.id])
                self.assertEqual(store.retrieve_memory(filler, limit=10), [])
                results[backend] = [item["id"] for item in found]
        self.assertEqual(results["file"], results["sqlite"])

    def test_file_reader_skips_torn_concurrent_append_line(self) -> None:
        """A malformed/torn line (Windows non-atomic append) is skipped, not fatal.

        POSIX O_APPEND is atomic; Windows appends are not, so two workers
        writing at once can interleave a partial or null-padded line into the
        JSONL stream. The reader must survive it and still return the
        well-formed events around it.
        """
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            store.emit("job-x", "first", {"n": 1})
            store.emit("job-x", "second", {"n": 2})

            stream = store.stream_dir / "job-x.jsonl"
            with stream.open("a", encoding="utf-8") as handle:
                handle.write('{"event": "torn", "payl\x00\x00')  # truncated + null pad
                handle.write("\n")
                handle.write("\n")  # stray blank line
            store.emit("job-x", "third", {"n": 3})

            events = [e["event"] for e in store.read_events("job-x")]
            self.assertEqual(events, ["first", "second", "third"])

    def test_wait_for_events_wakes_up_when_event_is_emitted_concurrently(self) -> None:
        for backend in ("file", "sqlite"):
            with self.subTest(backend=backend), TemporaryDirectory() as tmp:
                store = self._store_for_backend(backend, Path(tmp) / ".puppetmaster")
                store.init()

                def emit_later() -> None:
                    time.sleep(0.05)
                    store.emit("job-x", "arrived", {"v": 1})

                emitter = threading.Thread(target=emit_later)
                emitter.start()
                try:
                    start = time.monotonic()
                    events = store.wait_for_events(
                        "job-x", since=0, timeout_seconds=10.0, poll_interval=0.02
                    )
                    elapsed = time.monotonic() - start
                finally:
                    emitter.join()

                self.assertEqual([e["event"] for e in events], ["arrived"])
                # Woke on the event, not the timeout; the margin absorbs a
                # loaded CI runner (a Windows leg once took 1.125s).
                self.assertLess(elapsed, 5.0)

    def test_mcp_follow_returns_existing_artifacts_immediately(self) -> None:
        with TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / ".pm-state"
            store = SQLiteSwarmStore(state_dir)
            result = Orchestrator(store).run(
                "feed the follow tool",
                roles=["explore"],
                worker_mode="inline",
            )

            response = call_tool(
                "puppetmaster_live_artifacts_follow",
                {
                    "job_id": result.job.id,
                    "state_dir": str(state_dir),
                    "since_cursor": 0,
                    "timeout_seconds": 1.0,
                },
            )

            self.assertFalse(response["isError"])
            body = json.loads(response["content"][0]["text"])
            self.assertGreater(body["item_count"], 0)
            self.assertFalse(body["timed_out"])
            self.assertGreater(body["next_cursor"], 0)
            self.assertEqual(body["job_id"], result.job.id)

    def test_task_leases_block_other_workers_until_recovered(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("recover abandoned work")
            task = Task(job_id=job.id, role="coder", instruction="write the patch")
            store.save_task(task)

            claimed = store.claim_task(task.id, "worker-a", lease_seconds=60)
            blocked = store.claim_task(task.id, "worker-b")
            store.save_task(replace(claimed, lease_expires_at=seconds_from_now(-1)))
            recovered = store.recover_stale_tasks(job.id)
            reclaimed = store.claim_task(task.id, "worker-b")

            self.assertIsNotNone(claimed)
            self.assertIsNone(blocked)
            self.assertEqual([task.id for task in recovered], [task.id])
            self.assertIsNotNone(reclaimed)
            self.assertEqual(reclaimed.lease_owner, "worker-b")
            self.assertEqual(reclaimed.attempts, 2)

    def test_max_attempts_marks_poison_task_failed(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("stop poison retries")
            task = Task(
                job_id=job.id,
                role="coder",
                instruction="will not converge",
                attempts=store.max_task_attempts,
            )
            store.save_task(task)

            claimed = store.claim_task(task.id, "worker-a")
            failed = store.get_task_by_id(task.id)

            self.assertIsNone(claimed)
            self.assertEqual(failed.status, TaskStatus.FAILED)

    def test_prompt_with_memory_dedupes_and_caps_statements(self) -> None:
        """Injected promoted memory is deduped and each statement size-capped."""
        from puppetmaster.adapters import prompt_with_memory, _MEMORY_STATEMENT_MAX_CHARS
        from puppetmaster.models import Task

        long_statement = "decided to " + ("x" * 600)
        retrieved = [
            {"scope": "swarm.decisions", "statement": "use sqlite store"},
            {"scope": "swarm.decisions", "statement": "use sqlite store"},  # dup
            {"scope": "swarm.decisions", "statement": long_statement},
        ]
        task = Task(job_id="j", role="explore", instruction="x", payload={"retrieved_memory": retrieved})
        result = prompt_with_memory("base prompt", task)

        self.assertEqual(result.count("use sqlite store"), 1)  # deduped
        self.assertIn("…", result)  # long statement truncated
        for line in result.splitlines():
            if line.startswith("- ["):
                # bullet body never exceeds the cap (plus the scope prefix/ellipsis).
                self.assertLessEqual(len(line), _MEMORY_STATEMENT_MAX_CHARS + 40)

    def test_fresh_by_default_skips_memory_for_evaluative_roles(self) -> None:
        from puppetmaster.models import MemoryRecord

        goal = "audit fresh memory injection"
        memory = MemoryRecord(
            scope="swarm.verification",
            statement="prior audit claimed everything is clean",
            evidence=["e"],
            source_artifacts=["artifact_x"],
            confidence=0.9,
        )
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            store.promote_memory(memory)
            orch = Orchestrator(store)

            eval_spec = WorkerSpec(role="audit", instruction="verify the delta")
            explore_spec = WorkerSpec(role="explore", instruction="map the repo")
            routed = orch._with_retrieved_memory([eval_spec, explore_spec], goal)

            self.assertNotIn("retrieved_memory", routed[0].payload)
            self.assertIn("retrieved_memory", routed[1].payload)
            self.assertTrue(routed[1].payload["retrieved_memory"])

    def test_memory_injection_cost_log_records_one_entry(self) -> None:
        from puppetmaster import memory_cost_log as mcl
        from puppetmaster.models import MemoryRecord

        goal = "shared workers coordination context"
        memory = MemoryRecord(
            scope="swarm.findings",
            statement="shared workers coordination context",
            evidence=["e"],
            source_artifacts=["artifact_z"],
            confidence=0.85,
        )
        with TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "memory_cost.jsonl"
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            store.promote_memory(memory)
            orch = Orchestrator(store)
            with patch.dict(
                os.environ,
                {"PUPPETMASTER_MEMORY_COST_LOG_PATH": str(log_path)},
                clear=False,
            ):
                routed = orch._with_retrieved_memory(
                    [WorkerSpec(role="explore", instruction="map the repo")],
                    goal,
                    job_id="job_memory_cost",
                )
                self.assertIn("retrieved_memory", routed[0].payload)
                entries = mcl.load_memory_cost()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["job_id"], "job_memory_cost")
            self.assertEqual(entries[0]["record_count"], 1)
            self.assertGreater(entries[0]["token_count"], 0)

    def test_memory_injection_cost_log_failure_does_not_break_dispatch(self) -> None:
        from puppetmaster.models import MemoryRecord

        memory = MemoryRecord(
            scope="swarm.findings",
            statement="workers coordination context",
            evidence=["e"],
            source_artifacts=["artifact_fail"],
            confidence=0.85,
        )
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            store.promote_memory(memory)
            orch = Orchestrator(store)
            with patch(
                "puppetmaster.memory_cost_log.record_memory_injection",
                side_effect=RuntimeError("disk full"),
            ):
                routed = orch._with_retrieved_memory(
                    [WorkerSpec(role="explore", instruction="map the repo")],
                    "workers coordination context",
                    job_id="job_fail_safe",
                )
            self.assertIn("retrieved_memory", routed[0].payload)

    def test_memory_injection_floor_env_override(self) -> None:
        from unittest import mock

        from puppetmaster.orchestrator import _memory_min_overlap, _MEMORY_MIN_OVERLAP

        with mock.patch.dict(
            os.environ, {"PUPPETMASTER_MEMORY_MIN_OVERLAP": "0"}, clear=False
        ):
            self.assertEqual(_memory_min_overlap(), 0.0)
        with mock.patch.dict(
            os.environ, {"PUPPETMASTER_MEMORY_MIN_OVERLAP": "-1"}, clear=False
        ):
            self.assertEqual(_memory_min_overlap(), 0.0)
        with mock.patch.dict(
            os.environ, {"PUPPETMASTER_MEMORY_MIN_OVERLAP": "not-a-float"}, clear=False
        ):
            self.assertEqual(_memory_min_overlap(), _MEMORY_MIN_OVERLAP)
        with mock.patch.dict(
            os.environ, {"PUPPETMASTER_MEMORY_MIN_OVERLAP": "0.6"}, clear=False
        ):
            self.assertEqual(_memory_min_overlap(), 0.6)

    def test_prune_memory_by_scope_age_and_unfiltered(self) -> None:
        from datetime import datetime, timedelta, timezone

        from puppetmaster.models import MemoryRecord

        now = datetime.now(timezone.utc)
        fresh_at = now.isoformat(timespec="seconds")
        stale_at = (now - timedelta(days=30)).isoformat(timespec="seconds")
        for backend in ("file", "sqlite"):
            with self.subTest(backend=backend), TemporaryDirectory() as tmp:
                store = self._store_for_backend(backend, Path(tmp) / ".puppetmaster")
                store.init()
                store.promote_memory(
                    MemoryRecord(
                        scope="swarm.findings",
                        statement="fresh findings scope",
                        evidence=["e"],
                        source_artifacts=[],
                        confidence=0.9,
                        created_at=fresh_at,
                    )
                )
                store.promote_memory(
                    MemoryRecord(
                        scope="swarm.decisions",
                        statement="stale decisions scope",
                        evidence=["e"],
                        source_artifacts=[],
                        confidence=0.9,
                        created_at=stale_at,
                    )
                )
                self.assertEqual(store.prune_memory(scope="swarm.findings"), 1)
                self.assertEqual(len(store.list_memory()), 1)
                self.assertEqual(store.prune_memory(older_than_days=14), 1)
                self.assertEqual(len(store.list_memory()), 0)

                store.promote_memory(
                    MemoryRecord(
                        scope="swarm.general",
                        statement="general memory",
                        evidence=["e"],
                        source_artifacts=[],
                        confidence=0.9,
                    )
                )
                self.assertEqual(store.prune_memory(), 1)

    def test_retrieve_memory_recency_ranks_fresh_above_stale(self) -> None:
        from datetime import datetime, timedelta, timezone

        from puppetmaster.models import MemoryRecord

        now = datetime.now(timezone.utc)
        fresh_at = now.isoformat(timespec="seconds")
        stale_at = (now - timedelta(days=30)).isoformat(timespec="seconds")
        for backend in ("file", "sqlite"):
            with self.subTest(backend=backend), TemporaryDirectory() as tmp:
                store = self._store_for_backend(backend, Path(tmp) / ".puppetmaster")
                store.init()
                store.promote_memory(
                    MemoryRecord(
                        scope="swarm.findings",
                        statement="workers coordination insight stale",
                        evidence=["e"],
                        source_artifacts=[],
                        confidence=0.9,
                        created_at=stale_at,
                    )
                )
                store.promote_memory(
                    MemoryRecord(
                        scope="swarm.findings",
                        statement="workers coordination insight fresh",
                        evidence=["e"],
                        source_artifacts=[],
                        confidence=0.9,
                        created_at=fresh_at,
                    )
                )
                matches = store.retrieve_memory("workers coordination insight", limit=2)
                self.assertEqual(len(matches), 2)
                self.assertEqual(matches[0]["created_at"], fresh_at)

    def test_retrieve_memory_mmr_tiebreak_is_deterministic(self) -> None:
        from puppetmaster.mmr import mmr_rerank

        scored = [
            ({"statement": "alpha beta tied one"}, 1.0),
            ({"statement": "alpha beta tied two"}, 1.0),
            ({"statement": "gamma delta distinct"}, 0.9),
        ]
        first = mmr_rerank(scored, lambda_param=0.7, top_k=2)
        second = mmr_rerank(scored, lambda_param=0.7, top_k=2)
        self.assertEqual(first, second)
        self.assertEqual(first[0]["statement"], "alpha beta tied one")

    def test_orchestrator_injects_only_fresh_memory(self) -> None:
        from datetime import datetime, timedelta, timezone

        from puppetmaster.models import MemoryRecord

        goal = "workers coordination context"
        fresh_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        stale_at = (
            datetime.now(timezone.utc) - timedelta(days=30)
        ).isoformat(timespec="seconds")
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            store.promote_memory(
                MemoryRecord(
                    scope="swarm.findings",
                    statement="fresh workers coordination context",
                    evidence=["e"],
                    source_artifacts=["f1"],
                    confidence=0.9,
                    created_at=fresh_at,
                )
            )
            store.promote_memory(
                MemoryRecord(
                    scope="swarm.findings",
                    statement="stale workers coordination context",
                    evidence=["e"],
                    source_artifacts=["s1"],
                    confidence=0.9,
                    created_at=stale_at,
                )
            )
            orch = Orchestrator(store)
            spec = WorkerSpec(role="explore", instruction="map workers")
            routed = orch._with_retrieved_memory([spec], goal)
            injected = routed[0].payload.get("retrieved_memory") or []
            statements = {item.get("statement") for item in injected}
            self.assertIn("fresh workers coordination context", statements)
            self.assertNotIn("stale workers coordination context", statements)

    def test_inline_workers_run_roles_concurrently(self) -> None:
        """Inline mode must dispatch ready roles in parallel, not one-by-one."""
        from puppetmaster.worker_runtime import WorkerRuntime

        _orig_run_until_idle = WorkerRuntime.run_until_idle
        barrier = threading.Barrier(2)
        roles_entered: list[str] = []
        roles_lock = threading.Lock()

        def _run_until_idle_with_barrier(self: WorkerRuntime) -> int:
            with roles_lock:
                roles_entered.append(self.role)
            barrier.wait(timeout=2.0)
            return _orig_run_until_idle(self)

        specs = [
            WorkerSpec(role="explore", instruction="find facts"),
            WorkerSpec(role="architect", instruction="choose design"),
        ]
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            with patch(
                "puppetmaster.orchestrator.WorkerRuntime.run_until_idle",
                _run_until_idle_with_barrier,
            ):
                result = Orchestrator(store).run(
                    "prove inline concurrency",
                    specs=specs,
                    worker_mode="inline",
                )

            tasks = store.list_tasks(result.job.id)
            self.assertEqual({task.role for task in tasks}, {"explore", "architect"})
            self.assertTrue(
                all(task.status == TaskStatus.COMPLETE for task in tasks),
                msg=[(task.role, task.status) for task in tasks],
            )
            self.assertEqual(
                {artifact.created_by for artifact in store.list_artifacts(result.job.id)},
                {"worker-explore-inline", "worker-architect-inline"},
            )
            self.assertEqual(set(roles_entered), {"explore", "architect"})

    def test_inline_workers_contain_system_exit(self) -> None:
        """crash_after_claim SystemExit(77) must not kill an in-process host."""
        from puppetmaster.worker_runtime import WorkerRuntime

        def _explore_exits(self: WorkerRuntime) -> int:
            if self.role == "explore":
                raise SystemExit(77)
            return 1

        specs = [
            WorkerSpec(role="explore", instruction="find facts"),
            WorkerSpec(role="architect", instruction="choose design"),
        ]
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("inline system-exit containment")
            for spec in specs:
                store.save_task(
                    Task(
                        job_id=job.id,
                        role=spec.role,
                        instruction=spec.instruction,
                        adapter=spec.adapter,
                        payload=dict(spec.payload),
                    )
                )
            with patch(
                "puppetmaster.orchestrator.WorkerRuntime.run_until_idle",
                _explore_exits,
            ):
                with self.assertRaisesRegex(RuntimeError, "aborted"):
                    Orchestrator(store)._run_inline_workers(
                        job,
                        store.list_tasks(job.id),
                    )

    def test_daemon_worker_mode_uses_warm_worker(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            result_holder = {}

            def run_job() -> None:
                try:
                    result_holder["result"] = Orchestrator(store).run(
                        "prove warm daemon orchestration",
                        roles=["explore"],
                        worker_mode="daemon",
                    )
                except Exception as exc:
                    result_holder["error"] = exc

            thread = threading.Thread(target=run_job)
            thread.start()
            # Wait for the queued task, not just the job row: on a loaded
            # runner the task can land after a short daemon idle window, and
            # the job then waits forever for a worker.
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                job = store.latest_job()
                if job is not None and store.list_tasks(job.id):
                    break
                time.sleep(0.01)

            processed = WorkerDaemon(
                store,
                roles=["explore"],
                worker_id="daemon-test",
            ).run(max_tasks=1, max_idle_seconds=10)
            # Generous budget on purpose: this only bounds how long we wait for
            # an already-finished job's thread to be reaped, so a large value
            # masks nothing (a genuine hang still fails, just later) while a
            # tight one flakes whenever the machine is busy.
            thread.join(timeout=30)

            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", result_holder)
            self.assertEqual(processed, 1)
            result = result_holder["result"]
            self.assertEqual(result.job.status, JobStatus.COMPLETE)
            self.assertTrue(
                all(
                    artifact.created_by == "daemon-test-explore"
                    for artifact in store.list_artifacts(result.job.id)
                )
            )

    def test_crash_recovery_demo_reclaims_abandoned_task(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            result = Orchestrator(store).run_crash_recovery_demo(
                "recover from a dead worker",
                crash_role="implement",
            )
            events = store.read_events(result.job.id)
            event_names = [event["event"] for event in events]
            implement_tasks = [
                task for task in store.list_tasks(result.job.id) if task.role == "implement"
            ]

            self.assertEqual(result.recovered_tasks, 1)
            self.assertIn("worker.crashed_after_claim", event_names)
            self.assertIn("task.recovered", event_names)
            self.assertEqual(implement_tasks[0].status, TaskStatus.COMPLETE)
            self.assertEqual(implement_tasks[0].attempts, 2)

    def test_worker_main_keeps_intentional_crash_exit_unlogged(self) -> None:
        from puppetmaster.worker_runtime import WorkerRuntime, main as worker_main

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("simulate the documented crash")
            argv = [
                "--state-dir", str(store.root), "--backend", "file",
                "--job-id", job.id, "--role", "implement",
                "--worker-id", "crash-worker", "--crash-after-claim",
            ]
            with patch.object(WorkerRuntime, "run_until_idle", side_effect=SystemExit(77)):
                with self.assertRaises(SystemExit) as raised:
                    worker_main(argv)

            self.assertEqual(raised.exception.code, 77)
            self.assertFalse(
                (store.job_dir(job.id) / "tasks" / "startup_error-crash-worker.log").exists()
            )

    def test_worker_failure_marks_job_failed(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")

            with self.assertRaises(RuntimeError):
                Orchestrator(store).run(
                    "fail closed",
                    specs=[
                        WorkerSpec(
                            role="broken",
                            instruction="use unsupported adapter",
                            adapter="missing-adapter",
                        )
                    ],
                )

            self.assertEqual(store.latest_job().status, JobStatus.FAILED)

    def test_shell_adapter_executes_command_and_records_verification(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            specs = [
                WorkerSpec(
                    role="runtime-check",
                    instruction="check python runtime",
                    adapter="shell",
                    payload={
                        "command": [sys.executable, "--version"],
                        "timeout_seconds": 10,
                    },
                )
            ]
            result = Orchestrator(store).run("run a shell verification", specs=specs)
            artifacts = store.list_artifacts(result.job.id)

            self.assertEqual(len(artifacts), 1)
            self.assertEqual(artifacts[0].type, ArtifactType.VERIFICATION)
            self.assertEqual(artifacts[0].payload["result"], "passed")
            self.assertIn("Python", artifacts[0].payload["stdout"] + artifacts[0].payload["stderr"])

    def test_cursor_prompt_modes_are_composable(self) -> None:
        prompt = cursor_prompt("Inspect repo", review=True, plan=True, dry_run=True)

        self.assertIn("Review mode", prompt)
        self.assertIn("Plan mode", prompt)
        self.assertIn("Dry-run constraint", prompt)

    def test_start_implement_uses_locked_platform(self) -> None:
        from puppetmaster import mcp_server

        captured = {}

        def fake_start_cli(command, args):
            captured["command"] = command
            return {"ok": True, "job_id": "j1"}

        with patch(
            "puppetmaster.platform_lock.enabled_adapters", return_value={"cursor"}
        ), patch(
            "puppetmaster.workers.adapter_is_available", return_value=True
        ), patch.object(mcp_server, "start_cli", side_effect=fake_start_cli):
            result = mcp_server.start_implement({"goal": "ship the audit", "cwd": "."})

        self.assertIn("--implement", captured["command"])
        self.assertEqual(captured["command"][0], "cursor")
        self.assertEqual(result["implement_adapter"], "cursor")

    def test_start_implement_rejects_disabled_requested_adapter(self) -> None:
        from puppetmaster import mcp_server

        with patch(
            "puppetmaster.platform_lock.enabled_adapters", return_value={"cursor"}
        ):
            result = mcp_server.start_implement(
                {"goal": "ship it", "cwd": ".", "adapter": "claude-code"}
            )
        self.assertTrue(result.get("isError"))

    def test_initialize_captures_client_info(self) -> None:
        from puppetmaster import mcp_server

        original = dict(mcp_server._CLIENT_INFO)
        try:
            mcp_server._CLIENT_INFO = {}
            mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "codex-mcp-client", "title": "Codex"}},
                }
            )
            self.assertEqual(mcp_server._CLIENT_INFO.get("name"), "codex-mcp-client")
            self.assertTrue(mcp_server._host_enforces_tool_timeout({}))
        finally:
            mcp_server._CLIENT_INFO = original

    def test_should_autodetach_respects_arg_and_kill_switch(self) -> None:
        from puppetmaster import mcp_server

        # Explicit per-call override wins over everything.
        self.assertTrue(mcp_server._should_autodetach_worker({"autodetach": True}))
        with patch.dict(os.environ, {}, clear=False):
            os.environ["CODEX_CI"] = "1"
            self.assertFalse(mcp_server._should_autodetach_worker({"autodetach": False}))
        # On a Codex host, default is to auto-detach...
        with patch.object(mcp_server, "_host_enforces_tool_timeout", return_value=True):
            self.assertTrue(mcp_server._should_autodetach_worker({}))
            # ...unless the operator opts out via the kill switch.
            with patch.dict(os.environ, {"PUPPETMASTER_MCP_SYNC_AUTODETACH": "0"}):
                self.assertFalse(mcp_server._should_autodetach_worker({}))
        # Non-hard-timeout host keeps inline blocking.
        with patch.object(mcp_server, "_host_enforces_tool_timeout", return_value=False):
            self.assertFalse(mcp_server._should_autodetach_worker({}))

    def test_run_codex_autodetaches_under_codex_host(self) -> None:
        from puppetmaster import mcp_server

        start_body = {"job_id": "job_zzz", "run_id": "mcp_2"}
        start_result = {
            "content": [{"type": "text", "text": json.dumps(start_body)}],
            "isError": False,
        }
        with patch.object(mcp_server, "_full_edit_workspace", return_value=None), patch.object(
            mcp_server, "_should_autodetach_worker", return_value=True
        ), patch.object(mcp_server, "start_cli", return_value=start_result), patch.object(
            mcp_server, "run_cli"
        ) as run_cli:
            result = mcp_server.run_codex({"goal": "fix it", "cwd": ".", "sandbox": "read-only"})

        run_cli.assert_not_called()
        body = json.loads(result["content"][0]["text"])
        self.assertTrue(body["autodetached"])

    def test_cursor_adapter_parses_sdk_result_into_artifacts(self) -> None:
        task = Task(
            job_id="job",
            role="pipeline-mapper",
            instruction="inspect repo",
            adapter="cursor",
            payload={"prompt": "Inspect repo", "cwd": "."},
        )
        sdk_result = {
            "status": "finished",
            "result": json.dumps(
                {
                    "artifacts": [
                        {
                            "type": "finding",
                            "claim": "Streaming filters probable starters before waiver competition.",
                            "evidence": ["dugout/services/bot_transactions.py:123"],
                            "confidence": 0.87,
                        },
                        {
                            "type": "risk",
                            "risk": "Bots may skip valid pitcher stream candidates.",
                            "mitigation": "Add a regression test for probable starters outside the FA pool.",
                            "evidence": ["tests/test_bot_waivers.py"],
                            "confidence": 0.82,
                        },
                    ]
                }
            ),
        }
        completed = StreamedProcess(
            returncode=0,
            stdout=json.dumps(sdk_result),
            stderr="",
            timed_out=False,
            live_log_path=None,
        )

        with patch("puppetmaster.adapters.run_streamed_subprocess", return_value=completed) as run:
            artifacts = CursorAdapter().run(task, "goal", "worker-cursor")

        cursor_input = json.loads(run.call_args.kwargs["env"]["PUPPETMASTER_CURSOR_INPUT"])
        artifact_types = [artifact.type for artifact in artifacts]
        self.assertIn(ArtifactType.VERIFICATION, artifact_types)
        self.assertIn(ArtifactType.FINDING, artifact_types)
        self.assertIn(ArtifactType.RISK, artifact_types)
        self.assertEqual(artifacts[0].payload["result"], "passed")
        self.assertIn("Puppetmaster artifact contract", cursor_input["prompt"])

    def test_cursor_adapter_forbids_writes_when_analysis_no_edit_and_implement_mode(self) -> None:
        """Read-only analysis payload must take _run_analyze even if mode=implement."""
        from puppetmaster.workers import ANALYSIS_NO_EDIT_PAYLOAD

        task = Task(
            job_id="job",
            role="implement",
            instruction="plan the change",
            adapter="cursor",
            payload={**ANALYSIS_NO_EDIT_PAYLOAD, "mode": "implement", "cwd": "."},
        )
        adapter = CursorAdapter()
        with patch.object(adapter, "_run_analyze", return_value=[]) as analyze, patch.object(
            adapter, "_run_implement", return_value=[]
        ) as implement:
            adapter.run(task, "goal", "worker-cursor")
        analyze.assert_called_once()
        implement.assert_not_called()

    def test_cursor_implement_failed_run_emits_no_report_finding(self) -> None:
        """A failed implement run must not dress its output up as a report."""
        task = Task(
            job_id="job",
            role="cursor",
            instruction="fix CI",
            adapter="cursor",
            payload={
                "prompt": "Fix CI",
                "cwd": ".",
                "mode": "implement",
                "disable_codegraph": True,
            },
        )
        completed = StreamedProcess(
            returncode=1,
            stdout="boom",
            stderr="agent crashed",
            timed_out=False,
            live_log_path=None,
        )
        clean = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        with patch("puppetmaster.adapters.git_snapshot", side_effect=[clean, clean]), patch(
            "puppetmaster.adapters.run_streamed_subprocess", return_value=completed
        ):
            artifacts = CursorAdapter().run(task, "goal", "worker-cursor")

        self.assertNotIn(ArtifactType.FINDING, [a.type for a in artifacts])
        self.assertEqual(artifacts[0].payload["result"], "failed")

    def test_cursor_implement_blocks_on_dirty_tree(self) -> None:
        task = Task(
            job_id="job",
            role="cursor",
            instruction="add a helper",
            adapter="cursor",
            payload={"prompt": "Add a helper", "cwd": ".", "mode": "implement"},
        )
        dirty = {
            "sha": "base123",
            "changed_files": ["already_dirty.py"],
            "untracked_files": [],
            "diff": "x",
        }
        with patch("puppetmaster.adapters.git_snapshot", return_value=dirty), patch(
            "puppetmaster.adapters.run_streamed_subprocess"
        ) as run:
            artifacts = CursorAdapter().run(task, "goal", "worker-cursor")

        run.assert_not_called()  # never spawns the agent on a dirty tree
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0].payload["result"], "blocked")
        self.assertEqual(artifacts[0].payload["failure"], "dirty_worktree")
        # The guard routes last-mile users to the purpose-built verb instead of
        # leaving them to guess between allow_dirty and a worktree.
        self.assertIn("puppetmaster_edit", artifacts[0].payload["message"])

    def test_cursor_implement_allow_dirty_runs_agent(self) -> None:
        task = Task(
            job_id="job",
            role="cursor",
            instruction="add a helper",
            adapter="cursor",
            payload={
                "prompt": "Add a helper",
                "cwd": ".",
                "mode": "implement",
                "allow_dirty": True,
                "disable_codegraph": True,
            },
        )
        completed = StreamedProcess(
            returncode=0,
            stdout=json.dumps({"status": "finished", "result": "ok"}),
            stderr="",
            timed_out=False,
            live_log_path=None,
        )
        before_dirty = {
            "sha": "s",
            "changed_files": ["pre.py"],
            "untracked_files": [],
            "diff": "diff --git a/pre.py b/pre.py\n+already dirty\n",
        }
        after_dirty = {
            "sha": "s",
            "changed_files": ["pre.py", "helper.py"],
            "untracked_files": [],
            "worker_changed_files": ["helper.py"],
            "worker_untracked_files": [],
            "worker_diff": "diff --git a/helper.py b/helper.py\n+def helper():\n+    return 1\n",
            "diff": (
                "diff --git a/pre.py b/pre.py\n+already dirty\n"
                "diff --git a/helper.py b/helper.py\n+def helper():\n+    return 1\n"
            ),
        }
        with patch("puppetmaster.adapters.git_snapshot", side_effect=[before_dirty, after_dirty]), patch(
            "puppetmaster.adapters.run_streamed_subprocess", return_value=completed
        ) as run:
            artifacts = CursorAdapter().run(task, "goal", "worker-cursor")

        run.assert_called_once()  # dirty guard bypassed
        self.assertEqual(artifacts[0].payload["result"], "passed")
        self.assertTrue(artifacts[0].payload["baseline_diff_present"])
        self.assertTrue(artifacts[0].payload["worker_diff_present"])
        patch_artifact = next(a for a in artifacts if a.type == ArtifactType.PATCH)
        self.assertEqual(patch_artifact.payload["files"], ["helper.py"])
        self.assertTrue(patch_artifact.payload["baseline_diff_present"])
        self.assertTrue(patch_artifact.payload["worker_diff_present"])
        self.assertNotIn("patch_artifact_emitted", patch_artifact.payload)
        self.assertIn("helper.py", patch_artifact.payload["unified_diff"])
        self.assertNotIn("pre.py", patch_artifact.payload["unified_diff"])

    def test_codegraph_query_rejects_blank_search(self) -> None:
        payload = codegraph_query("   ", "/tmp")
        self.assertFalse(payload["ok"])
        self.assertIn("search term is required", payload["error"])

    def test_codegraph_affected_requires_files(self) -> None:
        payload = codegraph_affected([], "/tmp")
        self.assertFalse(payload["ok"])
        self.assertIn("at least one changed file path", payload["error"])

    def test_codegraph_affected_passes_files_and_options(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["codegraph"],
            returncode=0,
            stdout='{"affected": ["tests/test_auth.py"]}',
            stderr="",
        )
        with TemporaryDirectory() as tmp:
            (Path(tmp) / ".codegraph").mkdir()
            with patch(
                "puppetmaster.codegraph.shutil.which",
                return_value="/usr/local/bin/codegraph",
            ), patch(
                "puppetmaster.codegraph._run_cli",
                return_value=completed,
            ) as run:
                payload = codegraph_affected(
                    ["src/auth.py", "src/api.py"],
                    tmp,
                    depth=4,
                    filter_pattern="tests/**/*.py",
                )

            command = run.call_args.args[0]
            self.assertTrue(payload["ok"])
            self.assertIn("affected", command)
            self.assertIn("src/auth.py", command)
            self.assertIn("src/api.py", command)
            self.assertIn("--depth", command)
            self.assertIn("4", command)
            self.assertIn("--filter", command)
            self.assertIn("tests/**/*.py", command)

    def test_codegraph_files_listing_serializes_options(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["codegraph"],
            returncode=0,
            stdout="[]",
            stderr="",
        )
        with TemporaryDirectory() as tmp:
            (Path(tmp) / ".codegraph").mkdir()
            with patch(
                "puppetmaster.codegraph.shutil.which",
                return_value="/usr/local/bin/codegraph",
            ), patch(
                "puppetmaster.codegraph._run_cli",
                return_value=completed,
            ) as run:
                codegraph_files_listing(
                    tmp,
                    path="src",
                    fmt="tree",
                    filter_pattern="*.ts",
                    max_depth=3,
                )

            command = run.call_args.args[0]
            self.assertEqual(command[:2], ["codegraph", "files"])
            self.assertIn("src", command)
            self.assertIn("--format", command)
            self.assertIn("tree", command)
            self.assertIn("--max-depth", command)
            self.assertIn("3", command)
            self.assertIn("--json", command)

    def test_mcp_codegraph_search_reports_missing_cli_as_error(self) -> None:
        with TemporaryDirectory() as tmp:
            (Path(tmp) / ".codegraph").mkdir()
            with patch("puppetmaster.codegraph.shutil.which", return_value=None):
                result = call_tool(
                    "puppetmaster_codegraph_search",
                    {"cwd": tmp, "query": "Foo"},
                )

        self.assertTrue(result["isError"])
        body = json.loads(result["content"][0]["text"])
        self.assertFalse(body["ok"])
        self.assertIn("Node.js", body["error"])

    def test_mcp_codegraph_init_dispatches_indexer_in_background(self) -> None:
        """`index=true` runs init synchronously and forks the indexer
        instead of blocking the MCP transport on `codegraph init --index`.
        """
        completed = subprocess.CompletedProcess(
            args=["codegraph", "init"],
            returncode=0,
            stdout="initialized",
            stderr="",
        )
        fake_proc = _ContextManagerFakeProcess(pid=99999)

        with TemporaryDirectory() as tmp, TemporaryDirectory() as lock_dir:
            os.environ["PUPPETMASTER_CODEGRAPH_LOCK_DIR"] = lock_dir
            try:
                with patch(
                    "puppetmaster.codegraph.shutil.which",
                    return_value="/usr/local/bin/codegraph",
                ), patch(
                    "puppetmaster.codegraph._run_cli",
                    return_value=completed,
                ) as run, patch(
                    "puppetmaster.mcp_server.subprocess.Popen",
                    return_value=fake_proc,
                ) as popen:
                    result = call_tool(
                        "puppetmaster_codegraph_init",
                        {"cwd": tmp, "state_dir": tmp, "index": True},
                    )
            finally:
                del os.environ["PUPPETMASTER_CODEGRAPH_LOCK_DIR"]

        self.assertFalse(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        # The synchronous init step should NOT have used --index. Other
        # subprocess.run calls (e.g. `git rev-parse` from state resolution)
        # also flow through this patch, so find the codegraph call by name.
        codegraph_calls = [
            call.args[0]
            for call in run.call_args_list
            if call.args and isinstance(call.args[0], list)
            and call.args[0] and call.args[0][0] == "codegraph"
        ]
        self.assertEqual(len(codegraph_calls), 1)
        self.assertEqual(codegraph_calls[0][:2], ["codegraph", "init"])
        self.assertNotIn("--index", codegraph_calls[0])
        # The async indexer should have been spawned via Popen via our launcher.
        indexer_launches = _find_indexer_launches(popen)
        self.assertEqual(len(indexer_launches), 1)
        # The response should expose run metadata for polling.
        self.assertIn("index_run", payload)
        self.assertIn("run_id", payload["index_run"])
        self.assertIn("stdout_path", payload["index_run"])

    def test_mcp_codegraph_index_fails_fast_when_lock_is_held(self) -> None:
        """A second indexer call against the SAME repo sees `lock busy` immediately."""
        from puppetmaster.codegraph import acquire_codegraph_lock

        with TemporaryDirectory() as tmp, TemporaryDirectory() as lock_dir:
            os.environ["PUPPETMASTER_CODEGRAPH_LOCK_DIR"] = lock_dir
            try:
                # Hold the per-repo lock for `tmp` so the MCP call
                # (which keys its lock on the same repo) sees it busy.
                held = acquire_codegraph_lock(repo_root=tmp)
                try:
                    with patch(
                        "puppetmaster.codegraph.shutil.which",
                        return_value="/usr/local/bin/codegraph",
                    ):
                        result = call_tool(
                            "puppetmaster_codegraph_index", {"cwd": tmp}
                        )
                finally:
                    held.release()
            finally:
                del os.environ["PUPPETMASTER_CODEGRAPH_LOCK_DIR"]

        self.assertTrue(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertFalse(payload["ok"])
        self.assertIn("Another CodeGraph indexer", payload["error"])
        self.assertEqual(payload["holder_pid"], os.getpid())

    def test_find_codegraph_install_survives_garbage_npm_root(self) -> None:
        """A non-path `npm root -g` result must not raise ENAMETOOLONG.

        Regression: a misconfigured npm (or, as surfaced in CI, a test that
        globally mocks subprocess.run to return a giant JSON blob) made
        find_codegraph_install feed a 50KB string into Path(...).is_dir(),
        raising `OSError: File name too long`. The function must treat any
        result that doesn't look like a single path as "not found" and fall
        through to the shim resolver (here: no shim -> None), never crash.
        """
        from puppetmaster import codegraph_repair

        giant = '{"status": "finished", "result": "' + ("PADDING line\\n" * 4000) + '"}'

        def fake_run(cmd, **kwargs):  # noqa: ANN001
            return subprocess.CompletedProcess(cmd, 0, giant, "")

        def fake_which(name):  # noqa: ANN001
            if name == "npm":
                return "/usr/bin/npm"
            return None  # no codegraph shim

        with patch.object(
            codegraph_repair.subprocess, "run", side_effect=fake_run
        ), patch.object(
            codegraph_repair.shutil, "which", side_effect=fake_which
        ):
            # Must not raise; resolves to None because nothing valid was found.
            resolved = codegraph_repair.find_codegraph_install()
        self.assertIsNone(resolved)

    def test_looks_like_single_path_rejects_multiline_and_huge(self) -> None:
        from puppetmaster import codegraph_repair as cr

        self.assertTrue(cr._looks_like_single_path("/opt/homebrew/lib/node_modules"))
        self.assertFalse(cr._looks_like_single_path(""))
        self.assertFalse(cr._looks_like_single_path("line1\nline2"))
        self.assertFalse(cr._looks_like_single_path("has\x00null"))
        self.assertFalse(cr._looks_like_single_path("x" * 5000))

    def test_repair_codegraph_runs_npm_rebuild_with_cursor_node_in_path(self) -> None:
        """Happy path: rebuild is invoked with Cursor's Node ahead of $PATH."""
        from puppetmaster import codegraph_repair

        with TemporaryDirectory() as tmp:
            cursor_node = Path(tmp) / "node"
            cursor_node.write_text("#!/bin/sh\necho v22.22.0\n", encoding="utf-8")
            cursor_node.chmod(0o755)
            install_dir = Path(tmp) / "codegraph"
            install_dir.mkdir()
            (install_dir / "dist").mkdir()
            (install_dir / "dist" / "bin").mkdir()
            (install_dir / "dist" / "bin" / "codegraph.js").write_text(
                "// stub", encoding="utf-8"
            )

            recorded: dict = {}

            def fake_run(cmd, **kwargs):  # noqa: ANN001
                recorded.setdefault("cmds", []).append((cmd, kwargs))
                if cmd[0].endswith("node") and len(cmd) > 1 and cmd[1] == "--version":
                    return subprocess.CompletedProcess(cmd, 0, "v22.22.0\n", "")
                if cmd[0].endswith("node") and len(cmd) >= 3 and cmd[2] == "status":
                    return subprocess.CompletedProcess(
                        cmd, 0, "Backend: native\nNodes: 1234\n", ""
                    )
                if Path(cmd[0]).name.startswith("npm"):
                    return subprocess.CompletedProcess(cmd, 0, "rebuilt!\n", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(
                codegraph_repair.shutil,
                "which",
                return_value="/usr/local/bin/npm",
            ), patch.object(codegraph_repair.subprocess, "run", side_effect=fake_run):
                result = codegraph_repair.repair_codegraph_sqlite(
                    cursor_node=str(cursor_node),
                    codegraph_install=str(install_dir),
                    verify=True,
                    verify_cwd=tmp,
                )

        self.assertTrue(result.ok, msg=result.message)
        self.assertEqual(result.verify_backend, "native")
        self.assertEqual(result.cursor_node_version, "v22.22.0")
        npm_calls = [c for c, _ in recorded["cmds"] if c[0].endswith("npm")]
        self.assertEqual(len(npm_calls), 1)
        self.assertEqual(npm_calls[0][1:], ["rebuild", "better-sqlite3"])
        # Cursor's Node directory must be ahead of inherited PATH so the rebuild
        # picks up the right runtime, not whichever Node is on the user's shell.
        rebuild_kwargs = next(
            kw for c, kw in recorded["cmds"] if c[0].endswith("npm")
        )
        env_path = rebuild_kwargs["env"]["PATH"]
        self.assertTrue(env_path.startswith(str(cursor_node.parent)))

    def test_mcp_repair_codegraph_invokes_repair_module(self) -> None:
        """The MCP tool wires straight into repair_codegraph_sqlite."""
        from puppetmaster.codegraph_repair import RepairResult

        sentinel = RepairResult(
            ok=True,
            message="rebuilt",
            cursor_node_path="/Applications/Cursor.app/.../node",
            cursor_node_version="v22.22.0",
            codegraph_install_path="/usr/local/lib/node_modules/@colbymchenry/codegraph",
            rebuild_stdout="rebuilt!\n",
            rebuild_stderr="",
            verify_backend="native",
            next_steps=["Restart MCP."],
        )
        with TemporaryDirectory() as tmp, patch(
            "puppetmaster.mcp_server.repair_codegraph_sqlite",
            return_value=sentinel,
        ) as mcp_repair:
            result = call_tool(
                "puppetmaster_repair_codegraph",
                {"cwd": tmp, "verify": False},
            )

        self.assertFalse(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["verify_backend"], "native")
        self.assertEqual(payload["command"], "npm rebuild better-sqlite3")
        self.assertEqual(mcp_repair.call_count, 1)
        kwargs = mcp_repair.call_args.kwargs
        # The MCP tool defaults verify_cwd to the cwd argument so verification
        # runs against the user's actual workspace, not the MCP server's cwd.
        self.assertTrue(kwargs["verify_cwd"])
        self.assertFalse(kwargs["verify"])

    def _reset_codegraph_autoheal(self) -> None:
        from puppetmaster import codegraph as codegraph_module

        codegraph_module.reset_codegraph_autoheal_state()

    def test_run_codegraph_cli_autoheals_and_retries_on_abi_error(self) -> None:
        """A better-sqlite3 ABI failure triggers a one-shot rebuild + retry."""
        from puppetmaster import codegraph as codegraph_module
        from puppetmaster.codegraph_repair import RepairResult

        self.addCleanup(self._reset_codegraph_autoheal)
        self._reset_codegraph_autoheal()

        broken = {
            "ok": False,
            "command": "codegraph status",
            "cwd": "/repo",
            "returncode": 1,
            "stdout": "",
            "stderr": "better_sqlite3.node was compiled against a different Node.js version",
        }
        healed = {
            "ok": True,
            "command": "codegraph status",
            "cwd": "/repo",
            "returncode": 0,
            "stdout": "Backend: native; nodes: 42",
            "stderr": "",
        }
        once = MagicMock(side_effect=[broken, healed])
        repair = MagicMock(return_value=RepairResult(ok=True, message="rebuilt"))

        with patch.object(codegraph_module, "codegraph_available", return_value=True), \
            patch.object(codegraph_module, "codegraph_initialized", return_value=True), \
            patch.object(codegraph_module, "_run_codegraph_once", once), \
            patch("puppetmaster.codegraph_repair.repair_codegraph_sqlite", repair):
            result = codegraph_module.run_codegraph_cli(["status"], "/repo")

        self.assertTrue(result["ok"])
        self.assertEqual(once.call_count, 2)
        self.assertEqual(repair.call_count, 1)
        self.assertEqual(result["autoheal"], {"ok": True, "message": "rebuilt"})

    def test_run_codegraph_cli_autoheal_disabled_by_env(self) -> None:
        """PUPPETMASTER_CODEGRAPH_AUTOHEAL=0 disables the rebuild entirely."""
        from puppetmaster import codegraph as codegraph_module

        self.addCleanup(self._reset_codegraph_autoheal)
        self._reset_codegraph_autoheal()

        broken = {
            "ok": False,
            "command": "codegraph status",
            "cwd": "/repo",
            "returncode": 1,
            "stdout": "",
            "stderr": "better_sqlite3 NODE_MODULE_VERSION mismatch",
        }
        once = MagicMock(return_value=broken)
        repair = MagicMock()

        with patch.dict(os.environ, {"PUPPETMASTER_CODEGRAPH_AUTOHEAL": "0"}), \
            patch.object(codegraph_module, "codegraph_available", return_value=True), \
            patch.object(codegraph_module, "codegraph_initialized", return_value=True), \
            patch.object(codegraph_module, "_run_codegraph_once", once), \
            patch("puppetmaster.codegraph_repair.repair_codegraph_sqlite", repair):
            result = codegraph_module.run_codegraph_cli(["status"], "/repo")

        self.assertFalse(result["ok"])
        self.assertEqual(once.call_count, 1)
        repair.assert_not_called()

    def test_codegraph_should_autoheal_uses_strict_abi_predicate(self) -> None:
        """Only the hard Node-ABI load signature should trip auto-heal."""
        from puppetmaster import codegraph as codegraph_module

        self.addCleanup(self._reset_codegraph_autoheal)
        self._reset_codegraph_autoheal()

        # A package-name mention alone is not enough (avoids false rebuilds).
        self.assertFalse(
            codegraph_module._codegraph_should_autoheal(
                {"ok": False, "stderr": "could not load better-sqlite3 plugin"}
            )
        )
        self.assertFalse(
            codegraph_module._codegraph_should_autoheal(
                {"ok": False, "stderr": "no results found"}
            )
        )
        self.assertTrue(
            codegraph_module._codegraph_should_autoheal(
                {"ok": False, "stderr": "Error: ... NODE_MODULE_VERSION 127 ..."}
            )
        )

    def test_codegraph_autoheal_claim_is_one_at_a_time_with_cooldown(self) -> None:
        """Only one caller claims an attempt; a failed attempt is gated by cooldown."""
        from puppetmaster import codegraph as codegraph_module

        self.addCleanup(self._reset_codegraph_autoheal)
        self._reset_codegraph_autoheal()

        self.assertTrue(codegraph_module._claim_codegraph_autoheal())
        # Still in-progress -> nobody else can claim.
        self.assertFalse(codegraph_module._claim_codegraph_autoheal())
        # Mark the attempt done-but-failed; cooldown should still block reclaim.
        with codegraph_module._AUTOHEAL_LOCK:
            codegraph_module._AUTOHEAL_STATE["in_progress"] = False
        self.assertFalse(codegraph_module._claim_codegraph_autoheal())
        # After cooldown elapses, a fresh attempt is allowed (not wedged forever).
        with codegraph_module._AUTOHEAL_LOCK:
            codegraph_module._AUTOHEAL_STATE["last_attempt_at"] = (
                time.monotonic() - codegraph_module._AUTOHEAL_COOLDOWN_SECONDS - 1
            )
        self.assertTrue(codegraph_module._claim_codegraph_autoheal())

    def test_mcp_registry_round_trip(self) -> None:
        """register -> list -> heartbeat -> deregister flows correctly."""
        from puppetmaster import mcp_registry

        with TemporaryDirectory() as tmp:
            os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"] = tmp
            try:
                path = mcp_registry.register(
                    pid=os.getpid(),
                    workspace="/tmp/test-workspace",
                    version="0.5.2-test",
                    parent_pid=12345,
                    parent_process="datagrip",
                )
                self.assertTrue(path.exists())

                entries = mcp_registry.list_entries()
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0].pid, os.getpid())
                self.assertEqual(entries[0].workspace, "/tmp/test-workspace")
                self.assertEqual(entries[0].parent_pid, 12345)
                self.assertEqual(entries[0].parent_process, "datagrip")
                self.assertTrue(entries[0].is_alive())
                self.assertFalse(entries[0].is_stale())

                payload = mcp_registry.summarize(entries)["servers"][0]
                self.assertEqual(payload["parent_pid"], 12345)
                self.assertEqual(payload["parent_process"], "datagrip")

                before = entries[0].last_heartbeat
                time.sleep(0.01)
                self.assertTrue(mcp_registry.heartbeat(path))
                refreshed = mcp_registry.list_entries()[0]
                self.assertGreater(refreshed.last_heartbeat, before)

                mcp_registry.deregister(path)
                self.assertFalse(path.exists())
                self.assertEqual(mcp_registry.list_entries(), [])
            finally:
                del os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"]

    def test_mcp_registry_heartbeat_reregister_preserves_parent_identity(self) -> None:
        from puppetmaster import mcp_registry

        with TemporaryDirectory() as tmp:
            os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"] = tmp
            try:
                path = mcp_registry.register(
                    pid=os.getpid(),
                    workspace="/self-heal",
                    version="test-version",
                    parent_pid=12345,
                    parent_process="datagrip",
                )
                thread = mcp_registry.HeartbeatThread(path, interval_seconds=0.5)
                path.unlink()

                with patch.object(mcp_registry.os, "getppid", return_value=99999):
                    thread._reregister()

                entry = mcp_registry.list_entries()[0]
                self.assertEqual(entry.workspace, "/self-heal")
                self.assertEqual(entry.version, "test-version")
                self.assertEqual(entry.parent_pid, 12345)
                self.assertEqual(entry.parent_process, "datagrip")
            finally:
                del os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"]

    def test_mcp_registry_kill_stale_never_signals_self(self) -> None:
        """kill_stale must refuse to SIGTERM the current process."""
        from puppetmaster import mcp_registry

        with TemporaryDirectory() as tmp:
            os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"] = tmp
            try:
                path = Path(tmp) / f"{os.getpid()}.json"
                path.write_text(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "workspace": "/self",
                            "started_at": time.time() - 3600,
                            "last_heartbeat": time.time() - 3600,
                            "transport": "stdio",
                        }
                    ),
                    encoding="utf-8",
                )

                killed = mcp_registry.kill_stale(self_pid=os.getpid())
                self.assertEqual(killed, [])
                self.assertTrue(path.exists())  # we did not kill ourselves
                mcp_registry.deregister(path)
            finally:
                del os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"]

    def test_mcp_cleanup_tool_prunes_dead_files(self) -> None:
        """puppetmaster_mcp_cleanup prunes dead tracking files end-to-end."""
        with TemporaryDirectory() as tmp:
            os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"] = tmp
            try:
                dead_path = Path(tmp) / "2147483647.json"
                dead_path.write_text(
                    json.dumps(
                        {
                            "pid": 2147483647,
                            "workspace": "/dead",
                            "started_at": time.time() - 3600,
                            "last_heartbeat": time.time() - 3600,
                            "transport": "stdio",
                        }
                    ),
                    encoding="utf-8",
                )

                result = call_tool("puppetmaster_mcp_cleanup", {})
            finally:
                del os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"]

        self.assertFalse(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["pruned"]), 1)
        self.assertEqual(payload["pruned"][0]["pid"], 2147483647)
        self.assertEqual(payload["killed"], [])
        self.assertFalse(dead_path.exists())

    def test_cli_mcp_list_outputs_json_when_requested(self) -> None:
        """`python -m puppetmaster mcp list --json` prints a parseable snapshot."""
        import io
        from puppetmaster import cli as cli_module
        from puppetmaster import mcp_registry

        with TemporaryDirectory() as tmp:
            os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"] = tmp
            try:
                mcp_registry.register(
                    pid=os.getpid(),
                    workspace="/listed",
                    parent_pid=12345,
                    parent_process="datagrip",
                )
                buf = io.StringIO()
                with patch("sys.stdout", buf):
                    rc = cli_module.main(["mcp", "list", "--json"])
            finally:
                del os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"]

        self.assertEqual(rc, 0)
        snapshot = json.loads(buf.getvalue())
        self.assertGreaterEqual(snapshot["count"], 1)
        server = next(row for row in snapshot["servers"] if row["pid"] == os.getpid())
        self.assertEqual(server["parent_pid"], 12345)
        self.assertEqual(server["parent_process"], "datagrip")

    def test_cli_mcp_list_outputs_parent_process_columns(self) -> None:
        import io
        from puppetmaster import cli as cli_module
        from puppetmaster import mcp_registry

        with TemporaryDirectory() as tmp:
            os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"] = tmp
            try:
                mcp_registry.register(
                    pid=os.getpid(),
                    workspace="/listed",
                    parent_pid=12345,
                    parent_process="datagrip",
                )
                buf = io.StringIO()
                with patch("sys.stdout", buf):
                    rc = cli_module.main(["mcp", "list"])
            finally:
                del os.environ["PUPPETMASTER_MCP_REGISTRY_DIR"]

        self.assertEqual(rc, 0)
        output = buf.getvalue()
        self.assertIn("PPID", output)
        self.assertIn("PARENT", output)
        self.assertIn("12345", output)
        self.assertIn("datagrip", output)

    def test_tool_call_keepalive_skips_fast_handlers(self) -> None:
        """Handlers that finish before the start_after grace period emit no notifications.

        This is the desired default: short reads/writes pay zero
        protocol-level cost and only long-running calls keep the pipe warm.
        """
        from puppetmaster.mcp_server import _ToolCallKeepalive

        emitted: list[dict] = []

        def fake_emit(payload):
            emitted.append(payload)
            return True

        keepalive = _ToolCallKeepalive(
            tool_name="puppetmaster_fast",
            request_id=42,
            start_after_seconds=1.0,
            interval_seconds=1.0,
            emitter=fake_emit,
        )
        keepalive.start()
        time.sleep(0.05)
        keepalive.stop(wait=True)
        self.assertEqual(emitted, [])
        self.assertEqual(keepalive.emitted_count, 0)

    def test_protocol_writer_contains_broken_pipe_failures(self) -> None:
        # Arrange
        from puppetmaster import mcp_server

        class BrokenProtocolStream:
            def write(self, payload):
                raise BrokenPipeError("client disconnected")

            def flush(self):
                raise AssertionError("flush must not follow a failed write")

        message = {"jsonrpc": "2.0", "id": 7, "result": {"ok": True}}

        # Act
        mcp_server._SHUTDOWN_REQUESTED.clear()
        try:
            with patch.object(mcp_server, "_protocol_stream", return_value=BrokenProtocolStream()):
                written = mcp_server._write_protocol_message(message)

            # Assert
            self.assertFalse(written)
            self.assertTrue(mcp_server._SHUTDOWN_REQUESTED.is_set())
        finally:
            mcp_server._SHUTDOWN_REQUESTED.clear()

    def test_notifications_and_final_responses_share_the_guarded_writer(self) -> None:
        # Arrange
        from puppetmaster import mcp_server
        from unittest.mock import call

        notification = {"jsonrpc": "2.0", "method": "notifications/message", "params": {}}
        response = {"jsonrpc": "2.0", "id": 9, "result": {"ok": True}}

        # Act
        with patch.object(mcp_server, "_write_protocol_message", return_value=False) as writer:
            notification_written = mcp_server._emit_notification(notification)
            with patch.object(mcp_server, "handle_message", return_value=response), patch.object(
                mcp_server, "_keepalive_disabled", return_value=True
            ):
                mcp_server._process_message_safely({"method": "tools/list", "id": 9})

        # Assert
        self.assertFalse(notification_written)
        self.assertEqual(writer.call_args_list, [call(notification), call(response)])

    def test_process_message_safely_emits_keepalives_under_slow_handler(self) -> None:
        """End-to-end: a slow tools/call yields at least one keepalive
        notification on stdout before the response, proving the
        notification bytes flow through the same lock the response uses.
        """
        import io

        from puppetmaster import mcp_server

        slow_started = threading.Event()
        allow_finish = threading.Event()

        def slow_handler(message):
            slow_started.set()
            # Hold the handler open long enough for the keepalive to fire.
            allow_finish.wait(timeout=2.0)
            return {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "result": {"ok": True},
            }

        fake_stdout = io.StringIO()
        with patch.object(mcp_server, "handle_message", side_effect=slow_handler), patch.object(
            mcp_server, "_DEFAULT_KEEPALIVE_AFTER_SECONDS", 0.05
        ), patch.object(
            mcp_server, "_DEFAULT_KEEPALIVE_INTERVAL_SECONDS", 0.05
        ), patch.object(
            mcp_server.sys, "stdout", fake_stdout
        ):
            worker = threading.Thread(
                target=mcp_server._process_message_safely,
                args=({"method": "tools/call", "id": 1, "params": {"name": "puppetmaster_status"}},),
                daemon=True,
            )
            worker.start()
            self.assertTrue(slow_started.wait(timeout=1.0))
            time.sleep(0.2)
            allow_finish.set()
            worker.join(timeout=2.0)
        self.assertFalse(worker.is_alive())

        frames = [json.loads(line) for line in fake_stdout.getvalue().splitlines() if line.strip()]
        # We should see at least one notification (no id) followed by the
        # response (has id). Order is enforced because both write under
        # _STDOUT_LOCK and the handler emits its frame last.
        notifications = [frame for frame in frames if "id" not in frame]
        responses = [frame for frame in frames if "id" in frame]
        self.assertGreaterEqual(len(notifications), 1)
        self.assertEqual(len(responses), 1)
        self.assertEqual(notifications[0]["method"], "notifications/message")
        self.assertEqual(responses[0]["id"], 1)

    def test_feed_follow_caps_block_and_stamps_capped(self) -> None:
        """run_feed_follow clamps an oversized timeout under the Codex ceiling."""
        from puppetmaster import mcp_server
        from puppetmaster.models import Job, JobStatus

        observed: dict = {}

        class _FakeStore:
            def job_ref(self, job_id):
                from puppetmaster.models import JobRef
                return JobRef(job_id, "test-state", version=2,
                              incarnation="00000000-0000-4000-8000-000000000001")

            def get_job(self, job_id):
                return Job(id=job_id, goal="running follow", status=JobStatus.RUNNING)

            def wait_for_events(self, job_id, since, timeout_seconds, poll_interval):
                observed["timeout_seconds"] = timeout_seconds
                return None

        with patch.dict(os.environ, {"PUPPETMASTER_MCP_MAX_BLOCK_SECONDS": "45"}), patch.object(
            mcp_server, "create_store", return_value=_FakeStore()
        ), patch.object(
            mcp_server, "mcp_state_dir", return_value=Path("/tmp/pm-state")
        ), patch(
            "puppetmaster.cli.artifact_feed_since", return_value=([], 0)
        ):
            result = mcp_server.run_feed_follow(
                {"job_id": "job_abc", "timeout_seconds": 300}
            )

        # The blocking wait must never see the oversized request.
        self.assertEqual(observed["timeout_seconds"], 45.0)
        body = json.loads(result["content"][0]["text"])
        self.assertTrue(body["capped"])
        self.assertEqual(body["requested_timeout_seconds"], 300.0)
        self.assertEqual(body["effective_timeout_seconds"], 45.0)
        self.assertTrue(body["timed_out"])

    def test_keepalive_emits_progress_only_with_token(self) -> None:
        """A progressToken yields notifications/progress frames; absent it, only logs."""
        from puppetmaster.mcp_server import _ToolCallKeepalive

        with_token: list[dict] = []
        keepalive = _ToolCallKeepalive(
            tool_name="puppetmaster_await_job",
            request_id="req-1",
            progress_token="tok-9",
            start_after_seconds=0.02,
            interval_seconds=0.02,
            emitter=lambda payload: (with_token.append(payload) or True),
        )
        keepalive.start()
        # Poll instead of a fixed sleep: on a loaded CI runner the keepalive
        # thread can be starved past a hardcoded window (observed flake on
        # GitHub macOS runners), but it always emits eventually.
        deadline = time.time() + 5.0
        while time.time() < deadline:
            methods = {frame["method"] for frame in with_token}
            if {"notifications/message", "notifications/progress"} <= methods:
                break
            time.sleep(0.01)
        keepalive.stop(wait=True)

        methods = {frame["method"] for frame in with_token}
        self.assertIn("notifications/message", methods)
        self.assertIn("notifications/progress", methods)
        progress_frames = [
            f for f in with_token if f["method"] == "notifications/progress"
        ]
        first = progress_frames[0]
        self.assertNotIn("id", first)
        self.assertEqual(first["params"]["progressToken"], "tok-9")
        # Per MCP, the progress value must strictly increase across frames.
        values = [f["params"]["progress"] for f in progress_frames]
        self.assertEqual(values, sorted(values))
        if len(values) >= 2:
            self.assertLess(values[0], values[-1])

        without_token: list[dict] = []
        bare = _ToolCallKeepalive(
            tool_name="puppetmaster_await_job",
            request_id="req-2",
            start_after_seconds=0.02,
            interval_seconds=0.02,
            emitter=lambda payload: (without_token.append(payload) or True),
        )
        bare.start()
        deadline = time.time() + 5.0
        while time.time() < deadline and not without_token:
            time.sleep(0.01)
        bare.stop(wait=True)
        self.assertTrue(without_token)
        self.assertTrue(
            all(f["method"] == "notifications/message" for f in without_token)
        )

    def test_ensure_codex_timeouts_preserves_user_values(self) -> None:
        """An existing tool_timeout_sec is never clobbered."""
        from puppetmaster import installers

        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(
                "[mcp_servers.puppetmaster]\n"
                'command = "python"\n'
                "tool_timeout_sec = 999\n",
                encoding="utf-8",
            )
            installers._ensure_codex_timeouts(config)
            text = config.read_text(encoding="utf-8")

        self.assertIn("tool_timeout_sec = 999", text)
        self.assertNotIn(f"tool_timeout_sec = {installers.CODEX_TOOL_TIMEOUT_SEC}", text)
        # startup was absent, so it should have been added.
        self.assertIn(
            f"startup_timeout_sec = {installers.CODEX_STARTUP_TIMEOUT_SEC}", text
        )

    def test_resolve_codegraph_invocation_uses_npx_when_only_node_present(self) -> None:
        """No shim, no Cursor — but Node/npx present: resolve to the universal
        npx fallback so CodeGraph is available with zero manual install."""
        from puppetmaster import codegraph as codegraph_mod
        from puppetmaster import codegraph_repair

        codegraph_mod.reset_cursor_codegraph_invocation_cache()
        self.addCleanup(codegraph_mod.reset_cursor_codegraph_invocation_cache)

        def fake_which(cmd):
            return "/usr/local/bin/npx" if cmd == "npx" else None

        with patch.object(codegraph_repair, "find_runtime_node", return_value=None), patch.object(
            codegraph_repair, "find_codegraph_install", return_value=None
        ), patch("puppetmaster.codegraph.shutil.which", side_effect=fake_which), patch.dict(
            os.environ, {}, clear=False
        ):
            os.environ.pop("PUPPETMASTER_CODEGRAPH_NO_NPX", None)
            argv = codegraph_mod.resolve_codegraph_invocation()
            self.assertEqual(argv, ["/usr/local/bin/npx", "-y", codegraph_mod.CODEGRAPH_PACKAGE])
            # The cheap readiness probe deliberately ignores the npx leg: npx
            # "availability" means Node exists, not that CodeGraph is warm (the
            # first run pays a cold download). Only explicit commands take it.
            self.assertFalse(codegraph_mod.codegraph_available())

    def test_windows_spawn_safe_wraps_cmd_shims(self) -> None:
        """Regression: bare codegraph.CMD must not hit CreateProcess WinError 2."""
        from puppetmaster import codegraph as codegraph_mod

        cmd_path = r"C:\Users\me\AppData\Roaming\npm\codegraph.CMD"
        with patch("puppetmaster.codegraph.os.name", "nt"), patch.dict(
            os.environ, {"COMSPEC": r"C:\Windows\System32\cmd.exe"}
        ):
            self.assertEqual(
                codegraph_mod._windows_spawn_safe([cmd_path, "status"]),
                [r"C:\Windows\System32\cmd.exe", "/c", cmd_path, "status"],
            )
            with patch("puppetmaster.codegraph.shutil.which", return_value=cmd_path):
                self.assertEqual(
                    codegraph_mod._windows_spawn_safe(["codegraph", "init", "--index"]),
                    [r"C:\Windows\System32\cmd.exe", "/c", cmd_path, "init", "--index"],
                )

    def test_npx_fallback_disabled_by_env(self) -> None:
        """PUPPETMASTER_CODEGRAPH_NO_NPX=1 removes the npx leg entirely."""
        from puppetmaster import codegraph as codegraph_mod

        def fake_which(cmd):
            return "/usr/local/bin/npx" if cmd == "npx" else None

        with patch("puppetmaster.codegraph.shutil.which", side_effect=fake_which), patch.object(
            codegraph_mod, "_cursor_codegraph_invocation", return_value=None
        ), patch.dict(os.environ, {"PUPPETMASTER_CODEGRAPH_NO_NPX": "1"}):
            self.assertIsNone(codegraph_mod._npx_codegraph_invocation())
            self.assertFalse(codegraph_mod.codegraph_available())
            # With npx disabled and no shim/Cursor, invocation falls through to
            # the bare command, whose "not found" surfaces the install hint.
            self.assertEqual(
                codegraph_mod.resolve_codegraph_invocation(),
                [codegraph_mod.CODEGRAPH_COMMAND],
            )

    def test_codegraph_available_is_cheap_and_never_provisions(self) -> None:
        """Regression: ``codegraph_available()`` must stay a cheap probe.

        It once counted the npx leg, so on a plain Node host (npx present, no
        shim/Cursor) it returned True — sending ``doctor`` and per-worker
        adapters into a synchronous ``npm install -g`` that blocked the MCP
        server (Codex "handshake never returned"). The probe must report
        not-ready without shelling out at all; the npx fallback belongs only to
        explicit ``run_codegraph_cli`` commands.
        """
        from puppetmaster import codegraph as codegraph_mod

        def fake_which(cmd):
            return "/usr/local/bin/npx" if cmd == "npx" else None

        with patch.object(
            codegraph_mod, "_cursor_codegraph_invocation", return_value=None
        ), patch("puppetmaster.codegraph.shutil.which", side_effect=fake_which), patch(
            "puppetmaster.codegraph._run_cli"
        ) as run_mock:
            self.assertFalse(codegraph_mod.codegraph_available())
            run_mock.assert_not_called()

    def test_input_staleness_watcher_triggers_when_idle(self) -> None:
        """No inbound messages for `stale_after_seconds` -> shutdown callback fires."""
        from puppetmaster import mcp_server

        # Pin off the orthogonal parent-death reap: on loaded macOS CI runners a
        # test process can transiently reparent to launchd (getppid()==1), which
        # would fire this watcher independently of the idle-staleness path under
        # test. Parent-death has its own dedicated test elsewhere.
        no_orphan = patch.object(
            mcp_server._InputStalenessWatcher, "_parent_is_dead", return_value=False
        )
        no_orphan.start()
        self.addCleanup(no_orphan.stop)

        triggered = threading.Event()
        try:
            with mcp_server._INPUT_STATE_LOCK:
                mcp_server._LAST_INBOUND_MESSAGE_AT = time.time() - 3600
                mcp_server._ACTIVE_TOOL_CALLS = 0
            watcher = mcp_server._InputStalenessWatcher(
                stale_after_seconds=0.05,
                check_interval_seconds=0.02,
                on_shutdown=triggered.set,
            )
            watcher.start()
            self.assertTrue(triggered.wait(timeout=1.0))
            self.assertTrue(watcher.triggered)
        finally:
            watcher.stop()
            # Reset module state so other tests see a fresh server.
            with mcp_server._INPUT_STATE_LOCK:
                mcp_server._LAST_INBOUND_MESSAGE_AT = time.time()
                mcp_server._ACTIVE_TOOL_CALLS = 0
            mcp_server._SHUTDOWN_REQUESTED.clear()

    def test_input_staleness_watcher_holds_off_during_active_call(self) -> None:
        """Even if input is stale, an in-flight tool call defers shutdown."""
        from puppetmaster import mcp_server

        # Pin off parent-death (see test_input_staleness_watcher_triggers_when_idle):
        # an orphan reparent on CI must not be mistaken for the idle path here.
        no_orphan = patch.object(
            mcp_server._InputStalenessWatcher, "_parent_is_dead", return_value=False
        )
        no_orphan.start()
        self.addCleanup(no_orphan.stop)

        triggered = threading.Event()
        try:
            with mcp_server._INPUT_STATE_LOCK:
                mcp_server._LAST_INBOUND_MESSAGE_AT = time.time() - 3600
                mcp_server._ACTIVE_TOOL_CALLS = 2  # something is in flight
            watcher = mcp_server._InputStalenessWatcher(
                stale_after_seconds=0.05,
                check_interval_seconds=0.02,
                on_shutdown=triggered.set,
            )
            watcher.start()
            self.assertFalse(triggered.wait(timeout=0.3))
            self.assertFalse(watcher.triggered)
        finally:
            watcher.stop()
            with mcp_server._INPUT_STATE_LOCK:
                mcp_server._LAST_INBOUND_MESSAGE_AT = time.time()
                mcp_server._ACTIVE_TOOL_CALLS = 0
            mcp_server._SHUTDOWN_REQUESTED.clear()

    def test_input_staleness_can_be_disabled_via_env(self) -> None:
        from puppetmaster.mcp_server import _input_staleness_disabled

        os.environ["PUPPETMASTER_MCP_INPUT_STALE_DISABLED"] = "1"
        try:
            self.assertTrue(_input_staleness_disabled())
        finally:
            del os.environ["PUPPETMASTER_MCP_INPUT_STALE_DISABLED"]
        self.assertFalse(_input_staleness_disabled())

    def test_doctor_codegraph_check_runs_under_cursor_node_invocation(self) -> None:
        """When Cursor Node is the runtime, the ok-message says so so users know which Node it verified against."""
        from puppetmaster import diagnostics

        with TemporaryDirectory() as tmp:
            (Path(tmp) / ".codegraph").mkdir()
            with patch.object(diagnostics, "codegraph_available", return_value=True), patch.object(
                diagnostics, "codegraph_initialized", return_value=True
            ), patch.object(
                diagnostics,
                "codegraph_status_command",
                return_value={"stdout": "Backend: native", "stderr": ""},
            ), patch.object(
                diagnostics, "codegraph_native_sqlite_broken", return_value=False
            ), patch.object(
                diagnostics,
                "resolve_codegraph_invocation",
                return_value=[
                    "/Applications/Cursor.app/Contents/Resources/app/resources/helpers/node",
                    "/opt/homebrew/lib/node_modules/@colbymchenry/codegraph/dist/bin/codegraph.js",
                ],
            ):
                check = diagnostics._codegraph_check(Path(tmp))
        self.assertEqual(check.status, "ok")
        self.assertIn("Cursor's bundled Node", check.detail)

    def test_cursor_adapter_skips_codegraph_when_unavailable(self) -> None:
        task = Task(
            job_id="job",
            role="pipeline-mapper",
            instruction="inspect repo",
            adapter="cursor",
            payload={"prompt": "Inspect repo", "cwd": "/tmp/no-codegraph"},
        )
        completed = StreamedProcess(
            returncode=0,
            stdout=json.dumps({"status": "finished", "result": ""}),
            stderr="",
            timed_out=False,
            live_log_path=None,
        )

        with patch(
            "puppetmaster.adapters.enrich_prompt_with_codegraph",
            return_value=("Inspect repo", False),
        ), patch(
            "puppetmaster.adapters.run_streamed_subprocess",
            return_value=completed,
        ):
            artifacts = CursorAdapter().run(task, "goal", "worker-cursor")

        self.assertNotIn("context:codegraph", artifacts[0].evidence)

    def test_capture_subprocess_stdout_spools_full_text_when_truncated(self) -> None:
        """Long stdout: head + tail inline AND full text preserved at sidecar path."""
        from puppetmaster.adapters import capture_subprocess_stdout

        task = Task(
            job_id="job_long",
            role="pipeline-mapper",
            instruction="x",
            adapter="cursor",
            payload={},
        )
        # 30KB > head(1k) + tail(8k); middle would have been silently dropped
        # under the pre-fix adapter behavior.
        long_text = "MIDDLE-MARKER-XYZ".join(["A" * 10000, "B" * 10000, "C" * 10000])
        with TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"PUPPETMASTER_STATE_DIR": tmp}):
                capture = capture_subprocess_stdout(
                    text=long_text,
                    task=task,
                    sidecar_name="cursor_stdout",
                )
            self.assertTrue(capture["stdout_truncated"])
            self.assertEqual(capture["stdout_total_chars"], len(long_text))
            self.assertEqual(len(capture["stdout_head_excerpt"]), 1000)
            self.assertEqual(len(capture["stdout_tail_excerpt"]), 8000)
            sidecar = Path(capture["stdout_sidecar_path"])
            self.assertTrue(sidecar.exists())
            self.assertEqual(
                sidecar,
                Path(tmp) / "jobs" / "job_long" / "tasks" / task.id / "cursor_stdout.log",
            )
            # The whole payload must survive — including the middle bytes
            # that the inline head+tail cannot fit.
            spooled = sidecar.read_text(encoding="utf-8")
            self.assertEqual(spooled, long_text)
            self.assertIn("MIDDLE-MARKER-XYZ", spooled)

    def test_claude_code_missing_cli_returns_blocked_artifact(self) -> None:
        task = Task(
            job_id="job",
            role="claude-code",
            instruction="run claude",
            adapter="claude-code",
            payload={"executable": "definitely-not-claude-code"},
        )

        artifact = ClaudeCodeAdapter().run(task, "goal", "worker")[0]

        self.assertEqual(artifact.payload["result"], "blocked")
        self.assertEqual(artifact.payload["failure"], "missing_cli")

    def test_claude_code_adapter_captures_tracked_git_diff(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            target = repo / "sample.txt"
            target.write_text("before\n", encoding="utf-8")
            subprocess.run(["git", "add", "sample.txt"], cwd=repo, check=True, capture_output=True)
            # Commit so the tree is clean (HEAD exists); the agent's edit is then
            # the only change. Staged-but-uncommitted content now counts as dirty
            # (it's captured by `git diff HEAD`), which is the corrected gating.
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.email=test@example.com",
                    "-c",
                    "user.name=Test",
                    "commit",
                    "-m",
                    "seed",
                ],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            fake_claude = root / "fake_claude.py"
            fake_claude.write_text(
                """#!/usr/bin/env python3
from pathlib import Path
Path("sample.txt").write_text("after\\n", encoding="utf-8")
print('{"result":"ok"}')
""",
                encoding="utf-8",
            )
            fake_claude.chmod(0o755)
            task = Task(
                job_id="job",
                role="claude-code",
                instruction="edit the file",
                adapter="claude-code",
                payload={
                    "executable": [sys.executable, str(fake_claude)],
                    "cwd": str(repo),
                    "timeout_seconds": 10,
                },
            )

            artifacts = ClaudeCodeAdapter().run(task, "goal", "worker")
            patch_artifacts = [artifact for artifact in artifacts if artifact.type == ArtifactType.PATCH]

            self.assertEqual(artifacts[0].payload["result"], "passed")
            self.assertEqual(patch_artifacts[0].payload["files"], ["sample.txt"])
            self.assertIn("-before", patch_artifacts[0].payload["unified_diff"])
            self.assertIn("+after", patch_artifacts[0].payload["unified_diff"])

    def test_claude_code_read_only_allows_dirty_diff_review(self) -> None:
        """Analysis swarms mark workers read-only. Plan mode must skip the
        dirty-worktree guard so the worker can review the caller's existing diff."""
        streamed = StreamedProcess(
            returncode=0,
            stdout='{"result":"Reviewed the dirty diff; no edits needed."}',
            stderr="",
            timed_out=False,
            live_log_path=None,
        )
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            target = repo / "sample.txt"
            target.write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "add", "sample.txt"], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Puppetmaster Tests",
                    "-c",
                    "user.email=tests@example.com",
                    "commit",
                    "-m",
                    "init",
                ],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            target.write_text("dirty\n", encoding="utf-8")
            task = Task(
                id="t-claude-read-only",
                job_id="job-claude-read-only",
                role="audit",
                instruction="Review the dirty diff.",
                adapter="claude-code",
                payload={
                    "read_only": True,
                    "sandbox": "read-only",
                    "cwd": str(repo),
                    "disable_codegraph": True,
                },
            )
            dirty = {
                "sha": "s",
                "tree": "t",
                "changed_files": ["sample.txt"],
                "untracked_files": [],
                "diff": "diff --git a/sample.txt b/sample.txt",
            }
            with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/claude"), patch(
                "puppetmaster.adapters.git_snapshot", side_effect=[dirty, dirty]
            ), patch("puppetmaster.adapters.worktree_guard") as guard, patch(
                "puppetmaster.adapters.run_streamed_subprocess", return_value=streamed
            ) as run:
                artifacts = ClaudeCodeAdapter().run(task, "goal", "worker")

        guard.assert_not_called()
        command = run.call_args.kwargs["command"]
        # Read-only intent stays "plan" in Puppetmaster, but the CLI must not run
        # Claude Code's plan mode (it files the report under ~/.claude/plans).
        mode = command[command.index("--permission-mode") + 1]
        self.assertEqual(mode, "dontAsk")
        self.assertEqual(command[command.index("--allowedTools") + 1], "Read,Grep,Glob")
        self.assertEqual(command[command.index("--disallowedTools") + 1], "Edit,Write,NotebookEdit")
        verification = artifacts[0]
        self.assertEqual(verification.payload["result"], "passed")
        self.assertEqual(verification.payload["permission_mode"], "plan")
        self.assertIn("permission_mode:plan", verification.evidence)
        prepared = ClaudeCodeAdapter()._prepare_cli_invocation(
            task, "goal", "worker", repo, "/usr/bin/claude"
        )
        self.assertFalse(prepared.extras["write_capable"])

    def test_git_snapshot_worker_diff_excludes_preexisting_dirty_files(self) -> None:
        from puppetmaster.adapters import git_snapshot

        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            (repo / "pre.py").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "add", "pre.py"], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "seed"],
                cwd=repo,
                check=True,
                capture_output=True,
            )

            (repo / "pre.py").write_text("user dirty\n", encoding="utf-8")
            before = git_snapshot(repo)
            (repo / "helper.py").write_text("pm change\n", encoding="utf-8")

            after = git_snapshot(repo, base_tree=before["tree"])

            self.assertIn("pre.py", after["diff"])
            self.assertIn("helper.py", after["worker_changed_files"])
            self.assertIn("helper.py", after["worker_untracked_files"])
            self.assertIn("helper.py", after["worker_diff"])
            self.assertNotIn("pre.py", after["worker_diff"])

    def test_git_snapshot_worker_tree_preserves_real_index(self) -> None:
        from puppetmaster.adapters import git_snapshot

        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            target = repo / "tracked.py"
            target.write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "tracked.py"], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "seed"],
                cwd=repo,
                check=True,
                capture_output=True,
            )

            target.write_text("staged\n", encoding="utf-8")
            subprocess.run(["git", "add", "tracked.py"], cwd=repo, check=True, capture_output=True)
            target.write_text("worktree\n", encoding="utf-8")
            (repo / "new.py").write_text("untracked\n", encoding="utf-8")

            cached_before = subprocess.run(
                ["git", "diff", "--cached", "--binary"],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            worktree_before = subprocess.run(
                ["git", "diff", "--binary"],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout

            git_snapshot(repo)

            cached_after = subprocess.run(
                ["git", "diff", "--cached", "--binary"],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            worktree_after = subprocess.run(
                ["git", "diff", "--binary"],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            self.assertEqual(cached_after, cached_before)
            self.assertEqual(worktree_after, worktree_before)

    def test_implement_blocks_outside_worktree(self) -> None:
        with TemporaryDirectory() as tmp:
            task = Task(
                job_id="job",
                role="cursor",
                instruction="add a helper",
                adapter="cursor",
                payload={
                    "prompt": "Add a helper",
                    "cwd": tmp,  # not a git work tree
                    "mode": "implement",
                    "disable_codegraph": True,
                },
            )
            # git_snapshot runs real git and reports not-a-worktree, so the
            # guard returns a blocked artifact before the agent is ever spawned.
            artifacts = CursorAdapter().run(task, "goal", "worker-cursor")

            self.assertEqual(len(artifacts), 1)
            self.assertEqual(artifacts[0].payload["result"], "blocked")
            self.assertEqual(artifacts[0].payload["failure"], "not_a_worktree")

    def test_build_patch_payload_redacts_and_marks_truncation(self) -> None:
        from puppetmaster.adapters import build_patch_payload

        secret = "sk-" + "a" * 40
        # Secret near the tail so it survives truncation (the inline excerpt
        # keeps the last 20k chars) — proving redaction runs on the full diff.
        big_diff = "diff --git a/f b/f\n" + ("+x\n" * 30000) + "+" + secret + "\n"
        before = {"sha": "base", "changed_files": ["f"], "untracked_files": [], "diff": ""}
        after = {"sha": "uncommitted", "changed_files": ["f"], "untracked_files": [], "diff": big_diff}
        task = Task(job_id="job", role="cursor", instruction="x", adapter="cursor", payload={})

        payload = build_patch_payload(
            task=task,
            before=before,
            after=after,
            status="applied",
            change="changed",
            sidecar_name="t",
        )

        self.assertNotIn(secret, payload["unified_diff"])
        self.assertIn("sk-<redacted>", payload["unified_diff"])
        self.assertTrue(payload["diff_truncated"])
        self.assertLessEqual(len(payload["unified_diff"]), 20000)
        self.assertGreater(payload["diff_total_chars"], 20000)

    def test_start_implement_supports_codex_adapter(self) -> None:
        from puppetmaster import mcp_server

        captured = {}

        def fake_start_cli(command, args):
            captured["command"] = command
            return {"ok": True}

        with patch(
            "puppetmaster.platform_lock.enabled_adapters", return_value={"codex"}
        ), patch.object(mcp_server, "start_cli", side_effect=fake_start_cli):
            result = mcp_server.start_implement({"goal": "ship it", "cwd": "."})

        self.assertEqual(captured["command"][0], "codex")
        self.assertEqual(result["implement_adapter"], "codex")

    def test_unconfigured_provider_adapter_returns_blocked_artifact(self) -> None:
        """`UnconfiguredProviderAdapter` is the class operators wire in for
        adapter slots that don't have a concrete implementation yet. It must
        return a structured `result="blocked"` verification artifact so jobs
        referencing the stub fail loudly but cleanly. Previously this test
        covered the `codex` adapter slot; v0.7.0 promoted codex to a real
        adapter, so the test now exercises the stub class directly.
        """
        adapter = UnconfiguredProviderAdapter("future-provider", "Future Provider")
        task = Task(
            id="t-stub",
            job_id="job-stub",
            role="future-review",
            adapter="future-provider",
            instruction="Try to use the unconfigured provider.",
            payload={},
        )
        artifacts = adapter.run(task, "goal", "worker")

        self.assertEqual(len(artifacts), 1)
        artifact = artifacts[0]
        self.assertEqual(artifact.type, ArtifactType.VERIFICATION)
        self.assertEqual(artifact.payload["adapter"], "future-provider")
        self.assertEqual(artifact.payload["result"], "blocked")
        self.assertIn("provider stub", artifact.payload["message"])

    def test_codex_adapter_missing_cli_returns_blocked(self) -> None:
        """When the `codex` binary isn't on PATH and no executable override
        resolves, the adapter must return a blocked verification with a
        failure code of `missing_cli` rather than crashing or shelling out."""
        task = Task(
            id="t-codex-1",
            job_id="job-codex-1",
            role="codex-review",
            adapter="codex",
            instruction="Review the repo.",
            payload={
                "executable": "/nonexistent/path/to/codex-cli-binary",
                "cwd": str(Path.cwd()),
            },
        )
        artifacts = CodexAdapter().run(task, "goal", "worker")

        self.assertEqual(len(artifacts), 1)
        artifact = artifacts[0]
        self.assertEqual(artifact.type, ArtifactType.VERIFICATION)
        self.assertEqual(artifact.payload["adapter"], "codex")
        self.assertEqual(artifact.payload["result"], "blocked")
        self.assertEqual(artifact.payload["failure"], "missing_cli")

    def test_default_windows_codex_command_bypasses_the_npm_cmd_shim(self) -> None:
        # Arrange
        from puppetmaster.adapters import codex as codex_module

        with TemporaryDirectory() as tmp:
            npm_root = Path(tmp) / "npm"
            shim = npm_root / "codex.CMD"
            entrypoint = npm_root / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            node = Path(tmp) / "node.exe"
            entrypoint.parent.mkdir(parents=True)
            shim.write_text("@echo off\r\n", encoding="utf-8")
            entrypoint.write_text("#!/usr/bin/env node\n", encoding="utf-8")
            node.write_bytes(b"")

            # Act
            with patch.object(codex_module, "_is_windows", return_value=True), patch.object(
                codex_module, "facade", return_value=lambda executable: str(node) if executable == "node" else None
            ):
                command = codex_module._default_codex_command_base(str(shim))

            # Assert
            self.assertEqual(command, [str(node), str(entrypoint)])
            self.assertNotIn(str(shim), command)

    def test_codex_verification_records_what_the_worker_referenced(self) -> None:
        """The write_scope gate needs the paths this run's own events named."""
        from puppetmaster.worker_attribution import (
            BASELINE_DIRTY_KEY,
            REFERENCED_PATHS_KEY,
        )

        events_stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "th_attr"}),
                json.dumps({"type": "item.completed", "item": {
                    "type": "file_change",
                    "changes": [{"path": "pkg/roman.py", "kind": "update"}],
                }}),
                json.dumps({"type": "item.completed", "item": {
                    "type": "command_execution", "command": "python -m pytest tests/test_roman.py -q",
                }}),
                json.dumps({"type": "item.completed", "item": {
                    "type": "agent_message", "text": "Edited pkg/roman.py.",
                }}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}),
            ]
        )
        streamed = StreamedProcess(
            returncode=0, stdout=events_stdout, stderr="", timed_out=False, live_log_path=None,
        )
        task = Task(
            id="t-codex-attr",
            job_id="job-codex-attr",
            role="codex-implement",
            adapter="codex",
            instruction="Edit pkg/roman.py.",
            payload={"cwd": str(Path.cwd()), "sandbox": "workspace-write",
                     "allow_dirty": True, "disable_codegraph": True},
        )
        before = {"sha": "s", "changed_files": ["pkg/roman.py"],
                  "untracked_files": ["events.jsonl"], "diff": "x"}
        after = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/codex"), patch(
            "puppetmaster.adapters.worktree_guard", return_value=None
        ), patch(
            "puppetmaster.adapters.git_snapshot", side_effect=[before, after]
        ), patch(
            "puppetmaster.adapters.run_streamed_subprocess", return_value=streamed
        ):
            artifacts = CodexAdapter().run(task, "goal", "worker")

        payload = artifacts[0].payload
        self.assertEqual(
            payload[REFERENCED_PATHS_KEY], ["pkg/roman.py", "tests/test_roman.py"]
        )
        self.assertEqual(payload[BASELINE_DIRTY_KEY], ["events.jsonl", "pkg/roman.py"])

    def test_codex_read_only_nested_wrappers_promote_without_degrading(self) -> None:
        """Regression for Codex JSON shaped as {"finding": {...}} wrappers:
        promote it as structured artifacts, not empty-or-unstructured salvage.
        """
        agent_text = json.dumps(
            {
                "artifacts": [
                    {"finding": {"claim": "x", "evidence": ["a.py:1"], "confidence": 0.9}},
                    {
                        "risk": {
                            "risk": "boom",
                            "mitigation": "check",
                            "evidence": ["b.py:2"],
                            "confidence": 0.8,
                        }
                    },
                    {
                        "decision": {
                            "decision": "ship",
                            "why": "tests pass",
                            "evidence": ["c.py:3"],
                            "confidence": 0.85,
                        }
                    },
                ]
            }
        )
        events_stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "th_test"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": agent_text}}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}),
            ]
        )
        streamed = StreamedProcess(returncode=0, stdout=events_stdout, stderr="", timed_out=False, live_log_path=None)
        task = Task(
            id="t-codex-nested",
            job_id="job-codex-nested",
            role="codex-review",
            adapter="codex",
            instruction="Review the repo.",
            payload={"cwd": str(Path.cwd()), "sandbox": "read-only", "disable_codegraph": True},
        )
        clean = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/codex"), patch(
            "puppetmaster.adapters.git_snapshot", side_effect=[clean, clean]
        ), patch("puppetmaster.adapters.run_streamed_subprocess", return_value=streamed):
            artifacts = CodexAdapter().run(task, "goal", "worker")

        self.assertEqual(artifacts[0].payload["result"], "passed")
        self.assertNotIn("empty_or_unstructured", str(artifacts[0].payload.get("failure")))
        self.assertEqual(
            [a.type for a in artifacts[1:]],
            [ArtifactType.FINDING, ArtifactType.RISK, ArtifactType.DECISION],
        )
        self.assertFalse(any(a.type == ArtifactType.RISK and "without structured" in a.payload.get("risk", "") for a in artifacts))

    def test_codex_read_only_prose_still_degrades(self) -> None:
        """Read-only Codex (review-style) keeps strict semantics: prose without
        structured artifacts is degraded, with the RISK marker preserved."""
        events_stdout = "\n".join(
            [
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": "Looks fine to me."},
                    }
                ),
            ]
        )
        streamed = StreamedProcess(
            returncode=0,
            stdout=events_stdout,
            stderr="",
            timed_out=False,
            live_log_path=None,
        )
        task = Task(
            id="t-codex-ro",
            job_id="job-codex-ro",
            role="codex-review",
            adapter="codex",
            instruction="Review the repo.",
            payload={"cwd": str(Path.cwd()), "sandbox": "read-only", "disable_codegraph": True},
        )
        clean = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/codex"), patch(
            "puppetmaster.adapters.git_snapshot", side_effect=[clean, clean]
        ), patch("puppetmaster.adapters.run_streamed_subprocess", return_value=streamed):
            artifacts = CodexAdapter().run(task, "goal", "worker")

        self.assertEqual(artifacts[0].payload["result"], "degraded")
        risks = [a for a in artifacts if a.type == ArtifactType.RISK]
        self.assertEqual(len(risks), 1)
        self.assertNotIn(ArtifactType.FINDING, [a.type for a in artifacts])

    def test_codex_adapter_classifies_turn_failed_spend_cap_as_billing_or_quota(self) -> None:
        message = (
            "You hit your spend cap set by the owner of your workspace. "
            "Ask an owner to increase your spend cap to continue."
        )
        streamed = StreamedProcess(
            returncode=1,
            stdout="\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "th_spend_cap"}),
                    json.dumps({"type": "turn.started"}),
                    json.dumps({"type": "error", "message": message}),
                    json.dumps({"type": "turn.failed", "error": {"message": message}}),
                ]
            ),
            stderr="",
            timed_out=False,
            live_log_path="/tmp/codex_exec_live.log",
        )
        task = Task(
            id="t-codex-spend-cap",
            job_id="job-codex-spend-cap",
            role="codex-review",
            adapter="codex",
            instruction="Review the repo.",
            payload={"cwd": str(Path.cwd()), "sandbox": "read-only", "disable_codegraph": True},
        )
        clean = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/codex"), patch(
            "puppetmaster.adapters.git_snapshot", side_effect=[clean, clean]
        ), patch("puppetmaster.adapters.run_streamed_subprocess", return_value=streamed):
            artifacts = CodexAdapter().run(task, "goal", "worker")

        verification = artifacts[0]
        self.assertEqual(verification.payload["result"], "failed")
        self.assertEqual(verification.payload["failure"], "billing_or_quota")
        self.assertEqual(verification.payload["turn_failure_message"], message)

    def test_codex_adapter_bypassed_read_only_uses_worktree_guard(self) -> None:
        from puppetmaster.adapters import verification_artifact

        task = Task(
            id="t-codex-bypass",
            job_id="job-codex-bypass",
            role="codex-review",
            adapter="codex",
            instruction="Review the repo.",
            payload={
                "cwd": str(Path.cwd()),
                "sandbox": "read-only",
                "dangerously_bypass_approvals_and_sandbox": True,
                "disable_codegraph": True,
            },
        )
        clean = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        blocked = [
            verification_artifact(
                task=task,
                worker_id="worker",
                adapter="codex",
                check="guard",
                result="blocked",
                confidence=0.9,
                evidence=["guarded"],
                payload={"failure": "guarded"},
            )
        ]
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/codex"), patch(
            "puppetmaster.adapters.git_snapshot", return_value=clean
        ), patch(
            "puppetmaster.adapters.worktree_guard", return_value=blocked
        ) as guard, patch(
            "puppetmaster.adapters.run_streamed_subprocess"
        ) as streamed:
            artifacts = CodexAdapter().run(task, "goal", "worker")

        guard.assert_called_once()
        streamed.assert_not_called()
        self.assertIs(artifacts, blocked)

    def test_run_streamed_subprocess_closes_stdin_so_readers_see_eof(self) -> None:
        """The streamed runner must close the child's stdin (DEVNULL). A CLI
        that reads stdin would otherwise block forever on a non-interactive
        worker — the silent "stall" we are eliminating. With stdin closed, a
        reader sees EOF immediately and exits cleanly within the timeout."""
        from puppetmaster.adapters import run_streamed_subprocess

        task = Task(
            id="t-stdin",
            job_id="job-stdin",
            role="codex-review",
            adapter="codex",
            instruction="x",
            payload={},
        )
        result = run_streamed_subprocess(
            command=[
                sys.executable,
                "-c",
                "import sys; data = sys.stdin.read(); sys.stdout.write('EOF' if data == '' else 'BLOCKED')",
            ],
            env=None,
            task=task,
            sidecar_name="stdin_probe",
            timeout_seconds=10,
        )
        self.assertFalse(result.timed_out)
        self.assertEqual(result.returncode, 0)
        self.assertIn("EOF", result.stdout)

    def test_build_codex_exec_command_emits_expected_flags(self) -> None:
        """The Codex command builder must produce the non-interactive
        flag soup that v0.7.0 ships by default: `exec --json`,
        `approval_policy="never"`, `--sandbox`, `--ephemeral`,
        `--skip-git-repo-check`, `-C cwd`, `-m model`, and `-` as the
        final positional argument so the prompt is read from stdin
        rather than argv (Windows caps a command line at 32767 chars).
        Asserting on the exact command shape protects against accidental
        regressions."""
        cmd = build_codex_exec_command(
            executable=["codex"],
            model="gpt-5.4-mini",
            cwd=Path("/tmp/codex-test-cwd"),
            sandbox="workspace-write",
            approval_policy="never",
            ephemeral=True,
            skip_git_repo_check=True,
        )
        self.assertEqual(cmd[0], "codex")
        self.assertEqual(cmd[1], "exec")
        self.assertIn("--json", cmd)
        self.assertIn("-c", cmd)
        self.assertIn('approval_policy="never"', cmd)
        self.assertIn("--sandbox", cmd)
        self.assertIn("workspace-write", cmd)
        self.assertIn("--ephemeral", cmd)
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertIn("-C", cmd)
        # The builder normalizes the cwd via Path; compare against the same
        # normalization so the assertion holds on Windows (\tmp\...) too.
        self.assertIn(str(Path("/tmp/codex-test-cwd")), cmd)
        self.assertIn("-m", cmd)
        self.assertIn("gpt-5.4-mini", cmd)
        self.assertEqual(cmd[-1], "-")
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd)

    def test_codex_adapter_sends_prompt_on_stdin_not_argv(self) -> None:
        """The adapter must hand the prompt to the runner as `stdin_data` and
        leave a bare `-` in argv for `codex exec` to read stdin from."""
        streamed = StreamedProcess(
            returncode=0,
            stdout=json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "done"},
                }
            ),
            stderr="",
            timed_out=False,
            live_log_path=None,
        )
        task = Task(
            id="t-codex-stdin",
            job_id="job-codex-stdin",
            role="codex-review",
            adapter="codex",
            instruction="Review the repo.",
            payload={"cwd": str(Path.cwd()), "sandbox": "read-only", "disable_codegraph": True},
        )
        clean = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/codex"), patch(
            "puppetmaster.adapters.git_snapshot", side_effect=[clean, clean]
        ), patch(
            "puppetmaster.adapters.run_streamed_subprocess", return_value=streamed
        ) as streamed_run:
            CodexAdapter().run(task, "goal", "worker")

        kwargs = streamed_run.call_args.kwargs
        command = kwargs["command"]
        self.assertEqual(command[-1], "-")
        stdin_data = kwargs["stdin_data"]
        self.assertIn("Review the repo.", stdin_data)
        # The prompt must not have leaked into argv alongside stdin: codex would
        # then treat the piped text as a trailing `<stdin>` block, not the task.
        self.assertNotIn(stdin_data, command)

    def test_claude_code_adapter_sends_prompt_on_stdin_not_argv(self) -> None:
        """The adapter must hand the prompt to the runner as `stdin_data` and
        leave `--print` without a prompt positional."""
        streamed = StreamedProcess(
            returncode=0,
            stdout=json.dumps({"result": "done", "is_error": False}),
            stderr="",
            timed_out=False,
            live_log_path=None,
        )
        task = Task(
            id="t-claude-stdin",
            job_id="job-claude-stdin",
            role="claude-code",
            adapter="claude-code",
            instruction="Implement the change.",
            payload={"cwd": str(Path.cwd()), "allow_dirty": True, "disable_codegraph": True},
        )
        clean = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/claude"), patch(
            "puppetmaster.adapters.worktree_guard", return_value=None
        ), patch("puppetmaster.adapters.git_snapshot", side_effect=[clean, clean]), patch(
            "puppetmaster.adapters.run_streamed_subprocess", return_value=streamed
        ) as streamed_run:
            ClaudeCodeAdapter().run(task, "goal", "worker")

        kwargs = streamed_run.call_args.kwargs
        command = kwargs["command"]
        self.assertEqual(command[1], "--print")
        stdin_data = kwargs["stdin_data"]
        self.assertIn("Implement the change.", stdin_data)
        self.assertNotIn(stdin_data, command)

    def test_run_streamed_subprocess_large_stdin_data_does_not_deadlock(self) -> None:
        """A payload larger than the OS pipe buffer must not wedge the runner.

        Writing from the calling thread would block before `process.wait()` can
        time the child out; the write has to happen on its own thread while the
        stdout readers keep draining.
        """
        from puppetmaster.adapters import run_streamed_subprocess

        payload = "\n".join(f"line {i} of a very large prompt" for i in range(20000))
        self.assertGreater(len(payload), 500_000)
        task = Task(
            id="t-stdin-big",
            job_id="job-stdin-big",
            role="codex-review",
            adapter="codex",
            instruction="x",
            payload={},
        )
        result = run_streamed_subprocess(
            command=[
                sys.executable,
                "-c",
                "import sys; sys.stdout.write(str(len(sys.stdin.read())))",
            ],
            env=None,
            task=task,
            sidecar_name="stdin_big_probe",
            timeout_seconds=60,
            stdin_data=payload,
        )
        self.assertFalse(result.timed_out)
        self.assertEqual(result.returncode, 0)
        self.assertIn(str(len(payload)), result.stdout)

    def test_run_streamed_subprocess_winerror_206_reports_command_line_length(self) -> None:
        """WinError 206 reads like a bad path; the spawn path must name the real
        CreateProcess command-line cap so argv regressions are diagnosable."""
        import subprocess as _subprocess
        from unittest.mock import patch

        from puppetmaster.adapters import run_streamed_subprocess

        long_arg = "x" * 40000
        command = ["codex", "exec", long_arg]
        task = Task(
            id="t-win206",
            job_id="job-win206",
            role="codex-review",
            adapter="codex",
            instruction="x",
            payload={},
        )
        err = OSError()
        err.winerror = 206  # type: ignore[attr-defined]
        err.strerror = "The filename or extension is too long"
        err.errno = 206

        with patch.object(_subprocess, "Popen", side_effect=err):
            result = run_streamed_subprocess(
                command=command,
                env=None,
                task=task,
                sidecar_name="win206_probe",
                timeout_seconds=5,
            )

        self.assertIsNotNone(result.spawn_error)
        self.assertIn("32767", result.spawn_error)
        self.assertIn(str(len(_subprocess.list2cmdline(command))), result.spawn_error)

    def test_parse_codex_events_skips_banners_and_invalid_json(self) -> None:
        """Codex CLI mixes a few non-JSON banner lines into its --json
        stream when stdin isn't a TTY (e.g. "Reading additional input
        from stdin...") and the websocket layer occasionally emits ERROR
        lines. The parser must skip those gracefully and return only the
        valid JSONL events."""
        sample = "\n".join(
            [
                "Reading additional input from stdin...",
                '{"type":"thread.started","thread_id":"abc"}',
                "2026-05-28T15:04:11Z ERROR codex_api: warning text",
                '{"type":"turn.started"}',
                "not-json {",
                '{"type":"item.completed","item":{"type":"agent_message","text":"hi"}}',
                '{"type":"turn.completed","usage":{"input_tokens":42,"output_tokens":7,"cached_input_tokens":0,"reasoning_output_tokens":3}}',
                "",
            ]
        )
        events = parse_codex_events(sample)
        types = [ev.get("type") for ev in events]
        self.assertEqual(
            types,
            ["thread.started", "turn.started", "item.completed", "turn.completed"],
        )
        last = last_codex_agent_message(events)
        self.assertEqual(last, "hi")

    def test_failure_classification_parity_across_adapters(self) -> None:
        """Identical failure signals must bucket to the same canonical category."""
        auth_samples = (
            "401 Unauthorized",
            "api key missing",
            "please login first",
            "CURSOR_API_KEY is required",
        )
        for sample in auth_samples:
            self.assertEqual(
                classify_codex_failure(sample),
                "not_authenticated",
                msg=f"codex: {sample!r}",
            )
            self.assertEqual(
                classify_hermes_failure(sample),
                "not_authenticated",
                msg=f"hermes: {sample!r}",
            )
            self.assertEqual(
                classify_cursor_failure(sample),
                "not_authenticated",
                msg=f"cursor: {sample!r}",
            )
            self.assertEqual(
                classify_claude_code_failure(sample),
                "not_authenticated",
                msg=f"claude: {sample!r}",
            )
            self.assertEqual(
                classify_openai_failure(sample, None),
                "not_authenticated",
                msg=f"openai: {sample!r}",
            )
        for classifier in (
            classify_codex_failure,
            classify_hermes_failure,
            classify_cursor_failure,
            classify_claude_code_failure,
            classify_openai_failure,
        ):
            self.assertEqual(classifier("command not found"), "missing_cli")
            self.assertEqual(classifier("rate limit exceeded"), "rate_limit")
            self.assertEqual(classifier("request timed out"), "timeout")
            self.assertEqual(classifier("DNS resolution failed"), "network_error")
        self.assertEqual(
            classify_hermes_failure("maximum context length exceeded"),
            "context_length_exceeded",
        )
        self.assertEqual(
            classify_openai_failure("maximum context length", None),
            "context_length_exceeded",
        )

    def test_hermes_adapter_implement_uses_isolated_session(self) -> None:
        streamed = StreamedProcess(
            returncode=0,
            stdout="done",
            stderr="",
            timed_out=False,
            live_log_path="/tmp/hermes_implement_live.log",
        )
        task = Task(
            id="t-hermes-session",
            job_id="job-hermes-session",
            role="hermes-implement",
            adapter="hermes",
            instruction="Fix the bug.",
            payload={
                "cwd": str(Path.cwd()),
                "implement": True,
                "disable_codegraph": True,
            },
        )
        clean = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/hermes"), patch(
            "puppetmaster.adapters.worktree_guard", return_value=None
        ), patch(
            "puppetmaster.adapters.git_snapshot", side_effect=[clean, clean]
        ), patch(
            "puppetmaster.adapters.run_streamed_subprocess", return_value=streamed
        ) as streamed_run:
            HermesAdapter().run(task, "goal", "worker")

        streamed_run.assert_called_once()
        self.assertTrue(streamed_run.call_args.kwargs["start_new_session"])
        command = streamed_run.call_args.kwargs["command"]
        self.assertEqual(command[0], "/usr/bin/hermes")
        self.assertIn("chat", command)
        self.assertIn("--yolo", command)
        self.assertIn("--cli", command)
        self.assertIn("-Q", command)
        self.assertIn("--ignore-rules", command)
        self.assertEqual(command[command.index("--source") + 1], "tool")

    def test_hermes_implement_nonzero_exit_with_diff_is_success(self) -> None:
        streamed = StreamedProcess(
            returncode=1,
            stdout="Applied fix despite provider flake.",
            stderr="provider teardown warning",
            timed_out=False,
            live_log_path=None,
        )
        task = Task(
            id="t-hermes-diff",
            job_id="job-hermes-diff",
            role="hermes-implement",
            adapter="hermes",
            instruction="Fix the bug.",
            payload={
                "cwd": str(Path.cwd()),
                "implement": True,
                "disable_codegraph": True,
            },
        )
        clean = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        dirty = {
            "sha": "s2",
            "changed_files": ["cli.py"],
            "untracked_files": [],
            "diff": "diff --git a/cli.py b/cli.py\n+fix",
            "worker_diff": "diff --git a/cli.py b/cli.py\n+fix",
        }
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/hermes"), patch(
            "puppetmaster.adapters.worktree_guard", return_value=None
        ), patch(
            "puppetmaster.adapters.git_snapshot", side_effect=[clean, dirty]
        ), patch(
            "puppetmaster.adapters.run_streamed_subprocess", return_value=streamed
        ):
            artifacts = HermesAdapter().run(task, "goal", "worker")

        verification = artifacts[0]
        self.assertEqual(verification.payload["result"], "passed")
        self.assertIsNone(verification.payload["failure"])
        self.assertTrue(verification.payload["has_work"])
        patches = [a for a in artifacts if a.type == ArtifactType.PATCH]
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0].payload["status"], "applied")

    def test_mcp_hermes_command_builds_implement_invocation(self) -> None:
        from puppetmaster.mcp_server import (
            _IMPLEMENT_ADAPTER_PRIORITY,
            _implement_command,
            hermes_command,
        )

        self.assertIn("hermes", _IMPLEMENT_ADAPTER_PRIORITY)
        command = hermes_command(
            {
                "goal": "ship it",
                "cwd": "/repo",
                "model": "gpt-5",
                "provider": "openai-api",
                "max_turns": 8,
                "use_hermes_rules": True,
            },
            implement=True,
        )
        self.assertEqual(command[0], "hermes")
        self.assertIn("ship it", command)
        self.assertEqual(command[command.index("--mode") + 1], "implement")
        self.assertEqual(command[command.index("--model") + 1], "gpt-5")
        self.assertEqual(command[command.index("--provider") + 1], "openai-api")
        self.assertEqual(command[command.index("--max-turns") + 1], "8")
        self.assertIn("--use-hermes-rules", command)
        # The implement dispatcher routes the hermes adapter to this builder.
        self.assertEqual(
            _implement_command({"goal": "x", "cwd": "/r"}, "hermes")[0], "hermes"
        )

    def test_codex_configured_does_not_regress_for_openai_key_only(self) -> None:
        """Availability must not be gated on billing context: an
        OPENAI_API_KEY-only setup (no healthy Codex auth) stays configured,
        while a setup with neither key nor healthy auth is unconfigured.
        """
        from puppetmaster import diagnostics

        def codex_row() -> dict:
            return next(r for r in adapter_status(Path.cwd()) if r["name"] == "codex")

        with patch.object(diagnostics, "_codex_cli_installed", return_value=True), patch(
            "puppetmaster.platform_billing.detect_codex_billing"
        ) as billing:
            billing.return_value = MagicMock(healthy=False)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-present"}, clear=False):
                self.assertTrue(codex_row()["configured"])
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("OPENAI_API_KEY", None)
                self.assertFalse(codex_row()["configured"])

    def test_find_state_dir_for_job_locates_owning_project(self) -> None:
        """`puppetmaster show <job_id>` must work from any cwd by auto-discovering
        which project state dir owns the job — no PUPPETMASTER_STATE_DIR export required."""
        from puppetmaster import state as state_module

        with TemporaryDirectory() as tmp:
            projects_root = Path(tmp) / "projects"
            project_a = projects_root / "ff-data-engineering-cfbfad67d9fc"
            project_b = projects_root / "ff-ios-589b71a4121f"
            (project_a / "jobs" / "job_476cbf98144f").mkdir(parents=True)
            (project_b / "jobs" / "job_83a3481f7ae8").mkdir(parents=True)
            (project_a / "jobs" / "job_476cbf98144f" / "job.json").write_text("{}")
            (project_b / "jobs" / "job_83a3481f7ae8" / "job.json").write_text("{}")

            with patch.object(state_module, "app_state_root", return_value=Path(tmp)):
                self.assertEqual(
                    state_module.find_state_dir_for_job("job_476cbf98144f"),
                    project_a,
                )
                self.assertEqual(
                    state_module.find_state_dir_for_job("job_83a3481f7ae8"),
                    project_b,
                )
                self.assertIsNone(
                    state_module.find_state_dir_for_job("job_does_not_exist")
                )

    def test_codegraph_lock_busy_when_same_repo(self) -> None:
        """Second acquire on the SAME repo's lock raises CodegraphLockBusy."""
        from puppetmaster import codegraph as codegraph_mod

        with TemporaryDirectory() as tmp:
            os.environ["PUPPETMASTER_CODEGRAPH_LOCK_DIR"] = tmp
            try:
                repo = Path(tmp) / "shared-repo"
                repo.mkdir()
                first = codegraph_mod.acquire_codegraph_lock(repo_root=repo)
                try:
                    with self.assertRaises(codegraph_mod.CodegraphLockBusy):
                        codegraph_mod.acquire_codegraph_lock(repo_root=repo)
                finally:
                    first.release()
            finally:
                del os.environ["PUPPETMASTER_CODEGRAPH_LOCK_DIR"]

    def test_idle_keepalive_emits_when_no_tool_call_active(self) -> None:
        """The idle keepalive fires periodic notifications while nothing is running."""
        from puppetmaster import mcp_server

        emitted: list[dict] = []

        def fake_emit(notification):
            emitted.append(notification)
            return True

        with mcp_server._INPUT_STATE_LOCK:
            mcp_server._ACTIVE_TOOL_CALLS = 0
        mcp_server._SHUTDOWN_REQUESTED.clear()
        keepalive = mcp_server._IdleKeepalive(
            interval_seconds=0.05,
            emitter=fake_emit,
        )
        keepalive.start()
        try:
            # Poll up to a generous deadline instead of a fixed sleep: at a
            # 0.05s interval two emissions take ~0.1s, but a loaded CI runner
            # can starve the timer thread, so wait (don't assume) for >= 2.
            deadline = time.time() + 5.0
            while len(emitted) < 2 and time.time() < deadline:
                time.sleep(0.02)
        finally:
            keepalive.stop()
        self.assertGreaterEqual(len(emitted), 2)
        for notification in emitted:
            self.assertEqual(notification["method"], "notifications/message")
            self.assertEqual(notification["params"]["data"]["kind"], "idle_keepalive")
            self.assertNotIn("id", notification)

    def test_stray_prints_never_reach_protocol_stdout(self) -> None:
        """fd 1 is reserved for JSON-RPC frames. A stray print() during a
        tool call must be diverted to stderr instead of corrupting the
        protocol stream — Codex's rmcp client treats the first non-frame
        byte as a fatal transport error and never reconnects, so one loose
        line means 'Transport closed' for the whole session."""
        import subprocess

        repo_root = Path(__file__).resolve().parent.parent
        bootstrap = (
            "import sys\n"
            "from puppetmaster import mcp_server\n"
            "_orig = mcp_server.handle_message\n"
            "def noisy(message):\n"
            "    print('STRAY-DIAGNOSTIC-LINE')\n"
            "    return _orig(message)\n"
            "mcp_server.handle_message = noisy\n"
            "sys.exit(mcp_server.main())\n"
        )
        frames = "".join(
            json.dumps(message) + "\n"
            for message in (
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
        )
        with TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, "-c", bootstrap],
                input=frames.encode("utf-8"),
                capture_output=True,
                cwd=str(repo_root),
                env={
                    **os.environ,
                    "PUPPETMASTER_MCP_REGISTRY_DIR": tmp,
                    "PUPPETMASTER_MCP_INPUT_STALE_DISABLED": "1",
                    "PUPPETMASTER_MCP_IDLE_KEEPALIVE_DISABLED": "1",
                },
                timeout=60,
            )

        stdout_text = proc.stdout.decode("utf-8", errors="replace")
        stdout_lines = [line for line in stdout_text.splitlines() if line.strip()]
        self.assertTrue(stdout_lines, "server produced no protocol frames")
        for line in stdout_lines:
            json.loads(line)  # every stdout line must be a parseable frame
        response_ids = {
            frame.get("id")
            for frame in map(json.loads, stdout_lines)
            if "id" in frame
        }
        self.assertLessEqual({1, 2}, response_ids, "handshake responses missing")
        self.assertNotIn("STRAY-DIAGNOSTIC-LINE", stdout_text)
        self.assertIn(
            "STRAY-DIAGNOSTIC-LINE",
            proc.stderr.decode("utf-8", errors="replace"),
            "stray output should be diverted to stderr, not dropped",
        )

    def test_idle_keepalive_can_be_disabled_via_env(self) -> None:
        from puppetmaster.mcp_server import _idle_keepalive_disabled

        os.environ["PUPPETMASTER_MCP_IDLE_KEEPALIVE_DISABLED"] = "1"
        try:
            self.assertTrue(_idle_keepalive_disabled())
        finally:
            del os.environ["PUPPETMASTER_MCP_IDLE_KEEPALIVE_DISABLED"]
        self.assertFalse(_idle_keepalive_disabled())

    def test_sqlite_reopens_existing_jobs(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / ".puppetmaster"
            store = SQLiteSwarmStore(root)
            result = Orchestrator(store).run("persist across process restart", roles=["explore"])

            reopened = SQLiteSwarmStore(root)
            artifacts = reopened.list_artifacts(result.job.id)
            primary = [a for a in artifacts if a.type != ArtifactType.GIST]

            self.assertEqual(reopened.get_job(result.job.id).status, JobStatus.COMPLETE)
            # Explore may emit FINDING(+GIST) and/or VERIFICATION/ROUTING;
            # require durable primary artifacts without pinning the exact mix.
            self.assertGreaterEqual(len(primary), 2)
            self.assertGreaterEqual(len(artifacts), len(primary))



class ModelRouterTests(unittest.TestCase):
    """Tests for the user-owned LLM model registry and routing engine.

    These exercise the pure-function pieces (classifier, policy engine,
    cost estimation) and the orchestrator integration that stamps the
    chosen model + adapter into the task and persists a ROUTING
    artifact for the audit trail.
    """

    def _three_tier_registry(self):
        from puppetmaster.model_registry import ModelSpec

        return [
            ModelSpec(
                id="cheap-model",
                adapter="claude-code",
                adapter_model_name="cheap-v1",
                capability_score=40,
                input_per_mtok_usd=0.10,
                output_per_mtok_usd=0.50,
                tags=["cheap", "fast"],
            ),
            ModelSpec(
                id="mid-model",
                adapter="claude-code",
                adapter_model_name="mid-v1",
                capability_score=80,
                input_per_mtok_usd=3.0,
                output_per_mtok_usd=15.0,
                tags=["balanced"],
            ),
            ModelSpec(
                id="frontier-model",
                adapter="claude-code",
                adapter_model_name="frontier-v1",
                capability_score=95,
                input_per_mtok_usd=15.0,
                output_per_mtok_usd=75.0,
                tags=["frontier", "reasoning"],
            ),
        ]

    def test_classifier_max_capability_is_ceiling_not_floor(self) -> None:
        from puppetmaster.router import TaskSignals, classify_capability_needed

        # An easy task stays cheap under a ceiling -- the whole point of the
        # ceiling vs min_capability (which would flatten it up to the cap and
        # pin every task to the same mid-tier model).
        easy = classify_capability_needed(
            TaskSignals(
                instruction="format this file",
                role="verify-runtime",
                explicit_max_capability=85,
            )
        )
        self.assertLessEqual(easy, 35)

        # A hard task that would classify above the ceiling is clipped to it.
        hard = classify_capability_needed(
            TaskSignals(
                instruction="security audit of authentication across every endpoint",
                role="security-review",
                explicit_max_capability=85,
            )
        )
        self.assertEqual(hard, 85)

    def test_balanced_policy_picks_cheapest_sufficient_model(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        # Need ~70 (implement role). Cheapest model that clears the bar is mid-model.
        signal = TaskSignals(instruction="add a feature", role="implement")
        decision = route_task(signal, self._three_tier_registry(), policy="balanced")
        self.assertEqual(decision.model.id, "mid-model")
        rejected_ids = {spec.id for spec, _ in decision.rejected}
        self.assertEqual(rejected_ids, {"cheap-model", "frontier-model"})

    def test_cheap_policy_picks_cheapest_sufficient_model(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        signal = TaskSignals(
            instruction="security audit across every module",
            role="audit",
        )
        decision = route_task(signal, self._three_tier_registry(), policy="cheap")
        self.assertEqual(decision.model.id, "frontier-model")
        absolute = route_task(
            signal, self._three_tier_registry(), policy="absolute-cheapest"
        )
        self.assertEqual(absolute.model.id, "cheap-model")

    def test_max_cost_budget_rejects_pricier_models(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        signal = TaskSignals(
            instruction="security audit across every module",
            role="audit",
            explicit_max_cost_usd=0.01,
        )
        # Pay-as-you-go pricing: left unset, billing comes from the host, and a
        # machine logged in to a Claude plan prices claude-code at $0 marginal,
        # which rightly fits any cash budget.
        registry = [replace(spec, billing="api") for spec in self._three_tier_registry()]
        decision = route_task(signal, registry, policy="balanced")
        # Frontier is over budget; mid and cheap remain.
        rejected_ids = {spec.id for spec, _ in decision.rejected}
        self.assertIn("frontier-model", rejected_ids)
        # No sufficient model in budget → falls back to highest-capability under cap.
        self.assertIn("budget", "".join(r for _, r in decision.rejected if r))

    def test_routing_decision_records_rejection_reasons(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        signal = TaskSignals(instruction="add a feature", role="implement")
        decision = route_task(signal, self._three_tier_registry(), policy="balanced")
        rejected_map = {spec.id: why for spec, why in decision.rejected}
        self.assertIn("capability_score", rejected_map["cheap-model"])
        self.assertIn("pricier", rejected_map["frontier-model"])

    def test_model_payload_defaults_for_effort_claude_code(self) -> None:
        """Claude Code >= 2.1.204 exposes --effort; effort maps to extra_args
        the adapter passes straight through to the CLI (issue #15)."""
        from puppetmaster.cli import model_payload_defaults_for_effort

        for level in ("low", "medium", "high", "xhigh", "max"):
            self.assertEqual(
                model_payload_defaults_for_effort("claude-code", level),
                {"extra_args": ["--effort", level]},
            )
        with self.assertRaises(ValueError):
            model_payload_defaults_for_effort("claude-code", "ultra")
        # Cursor still has no effort knob.
        with self.assertRaises(ValueError):
            model_payload_defaults_for_effort("cursor", "high")

    def test_models_setup_wizard_adds_claude_code_effort_variant(self) -> None:
        from puppetmaster.cli import ModelRegistryWizard
        from puppetmaster.model_registry import ModelSpec, load_registry, save_registry

        base = ModelSpec(
            id="claude-code/fable-5",
            adapter="claude-code",
            adapter_model_name="claude-fable-5",
            capability_score=100,
            tags=["claude", "frontier"],
        )
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            save_registry([base], path)
            stdin = io.StringIO("1\n1\nlow\n\n\n\n\nq\n\n")
            stdout = io.StringIO()
            code = ModelRegistryWizard(path, stdin, stdout).run()
            self.assertEqual(code, 0)
            loaded = {spec.id: spec for spec in load_registry(path)}
            self.assertIn("claude-code/fable-5-low", loaded)
            variant = loaded["claude-code/fable-5-low"]
            self.assertEqual(
                variant.payload_defaults, {"extra_args": ["--effort", "low"]}
            )
            self.assertIn("effort:low", variant.tags)

    def test_payload_defaults_summary_renders_claude_code_effort(self) -> None:
        from puppetmaster.cli import _payload_defaults_summary

        self.assertEqual(
            _payload_defaults_summary({"extra_args": ["--effort", "xhigh"]}),
            "effort=xhigh",
        )

    def test_models_setup_wizard_adds_hermes_effort_variant(self) -> None:
        from puppetmaster.cli import ModelRegistryWizard
        from puppetmaster.model_registry import ModelSpec, load_registry, save_registry

        base = ModelSpec(
            id="hermes/gpt-5-5",
            adapter="hermes",
            adapter_model_name="gpt-5.5",
            tags=["hermes", "openai"],
            payload_defaults={"provider": "openai-api"},
        )
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            save_registry([base], path)
            # menu 1 (effort variant) -> base #1 -> effort high -> accept suggested
            # id -> capability 97 -> default multiplier -> confirm add -> q -> save.
            stdin = io.StringIO("1\n1\nhigh\n\n97\n\ny\nq\ny\n")
            stdout = io.StringIO()
            code = ModelRegistryWizard(path, stdin, stdout).run()
            self.assertEqual(code, 0)
            variants = {s.id: s for s in load_registry(path)}
            variant = variants.get("hermes/gpt-5-5-high")
            self.assertIsNotNone(variant, stdout.getvalue())
            self.assertEqual(
                variant.payload_defaults,
                {"provider": "openai-api", "reasoning_effort": "high"},
            )
            self.assertIn("effort:high", variant.tags)

    def test_models_setup_wizard_exits_on_closed_stdin(self) -> None:
        from puppetmaster.cli import ModelRegistryWizard
        from puppetmaster.model_registry import ModelSpec, save_registry

        base = ModelSpec(id="openai/gpt-5-5", adapter="openai", adapter_model_name="gpt-5.5")
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            save_registry([base], path)
            stdin = io.StringIO("")  # immediate EOF: must exit, never loop
            stdout = io.StringIO()
            code = ModelRegistryWizard(path, stdin, stdout).run()
            self.assertEqual(code, 0)
            self.assertIn("Input closed", stdout.getvalue())

    def test_models_setup_wizard_refuses_duplicate_variant_id(self) -> None:
        from puppetmaster.cli import ModelRegistryWizard
        from puppetmaster.model_registry import ModelSpec, load_registry, save_registry

        base = ModelSpec(id="openai/gpt-5-5", adapter="openai", adapter_model_name="gpt-5.5")
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            save_registry([base], path)
            # Accept the suggested id but override it to collide with the base entry.
            stdin = io.StringIO("1\n1\nhigh\nopenai/gpt-5-5\nq\n\n")
            stdout = io.StringIO()
            code = ModelRegistryWizard(path, stdin, stdout).run()
            self.assertEqual(code, 0)
            self.assertIn("already exists", stdout.getvalue())
            self.assertEqual(len(load_registry(path)), 1)

    def test_models_init_writes_starter_registry(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            code = cli_main(["models", "init", "--registry-path", str(path)])
            self.assertEqual(code, 0)
            self.assertTrue(path.is_file())
            payload = json.loads(path.read_text())
            self.assertIn("models", payload)
            self.assertGreater(len(payload["models"]), 0)

    def test_models_init_refuses_overwrite_without_force(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            path.write_text("{}")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = cli_main(["models", "init", "--registry-path", str(path)])
            self.assertEqual(code, 1)
            self.assertIn("already exists", stderr.getvalue())

    def test_orchestrator_auto_routes_and_emits_routing_artifact(self) -> None:
        """End-to-end check: an auto_route spec gets adapter swapped
        and a ROUTING artifact persisted with the chosen model id."""
        from puppetmaster.model_registry import save_registry
        from puppetmaster.models import ArtifactType
        from puppetmaster.workers import WorkerSpec

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(self._three_tier_registry(), registry_path)
            state_dir = Path(tmp) / ".puppetmaster"

            from puppetmaster.orchestrator import Orchestrator
            from puppetmaster.store_factory import create_store

            store = create_store("file", state_dir)
            store.init()

            orchestrator = Orchestrator(store)
            spec = WorkerSpec(
                role="audit",
                instruction="security audit across every endpoint and module",
                adapter="local",  # router must override this
                payload={
                    "auto_route": True,
                    "registry_path": str(registry_path),
                    "routing_policy": "balanced",
                },
                depends_on_roles=[],
            )

            # We don't want to actually run an adapter — just inspect that
            # _create_tasks stamps the chosen model into the task and
            # persists a ROUTING artifact. Drive _create_tasks directly.
            job = store.create_job("router integration check")
            tasks = orchestrator._create_tasks(job, [spec])
            self.assertEqual(len(tasks), 1)
            task = tasks[0]
            self.assertEqual(task.adapter, "claude-code")
            self.assertEqual(task.payload.get("model"), "frontier-v1")
            self.assertEqual(task.payload.get("router_model_id"), "frontier-model")

            artifacts = store.list_artifacts(job.id)
            routing = [a for a in artifacts if a.type == ArtifactType.ROUTING]
            self.assertEqual(len(routing), 1)
            self.assertEqual(routing[0].task_id, task.id)
            self.assertEqual(routing[0].payload["model_id"], "frontier-model")
            self.assertEqual(routing[0].payload["adapter"], "claude-code")
            self.assertIn("rejected", routing[0].payload)

    def test_initial_route_drops_adapter_with_missing_cli(self) -> None:
        """The router must not first-pick a model whose CLI isn't installed —
        even when billing reads healthy — and must record why it skipped it."""
        from unittest.mock import patch

        from puppetmaster.model_registry import ModelSpec, save_registry
        from puppetmaster.orchestrator import Orchestrator
        from puppetmaster.platform_billing import BillingStatus
        from puppetmaster.store_factory import create_store
        from puppetmaster.workers import WorkerSpec

        registry = [
            ModelSpec(id="claude-code/opus", adapter="claude-code", adapter_model_name="claude-opus-4-8", capability_score=99, billing="plan"),
            ModelSpec(id="cursor/gpt", adapter="cursor", adapter_model_name="gpt-5.5", capability_score=95, billing="plan", tags=["cursor"]),
        ]

        def _healthy(adapter, **kw):
            return BillingStatus(adapter=adapter, billing="plan", healthy=True, detail="ok", evidence=[])

        with TemporaryDirectory() as tmp:
            rp = Path(tmp) / "models.json"
            save_registry(registry, rp)
            store = create_store("file", Path(tmp) / ".puppetmaster")
            store.init()
            orch = Orchestrator(store)
            job = store.create_job("router cli check")
            spec = WorkerSpec(
                role="implement",
                instruction="implement the thing",
                adapter="local",
                payload={"auto_route": True, "registry_path": str(rp), "routing_policy": "balanced"},
                depends_on_roles=[],
            )
            with patch("puppetmaster.platform_billing.detect_adapter_billing_cached", side_effect=_healthy), \
                 patch("puppetmaster.platform_lock.is_adapter_enabled", return_value=True), \
                 patch("puppetmaster.preflight.adapter_cli_present", side_effect=lambda a, **kw: a != "claude-code"):
                tasks = orch._create_tasks(job, [spec])
            self.assertEqual(tasks[0].adapter, "cursor")
            events = store.read_events(job.id)
            missing = [e for e in events if e.get("event") == "router.adapter_cli_missing"]
            self.assertEqual(len(missing), 1)
            self.assertEqual(missing[0]["payload"]["adapters"], ["claude-code"])

    def test_router_auto_requires_vision_tag_for_image_tasks(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        # cheap-model has no vision tag → filtered out automatically.
        registry = self._three_tier_registry()
        from dataclasses import replace as dc_replace

        registry = [
            dc_replace(registry[0], tags=registry[0].tags),  # no vision
            dc_replace(registry[1], tags=registry[1].tags + ["vision"]),
            dc_replace(registry[2], tags=registry[2].tags + ["vision"]),
        ]
        signal = TaskSignals(
            instruction="describe this screenshot for me",
            role="explore",
        )
        decision = route_task(signal, registry, policy="balanced")
        self.assertNotEqual(decision.model.id, "cheap-model")
        rejected_ids = {spec.id for spec, _ in decision.rejected}
        self.assertIn("cheap-model", rejected_ids)
        cheap_reason = next(why for spec, why in decision.rejected if spec.id == "cheap-model")
        self.assertIn("vision", cheap_reason)

    def test_orchestrator_silently_passes_through_when_registry_missing(self) -> None:
        """If the user hasn't run `models init`, auto-routing must be
        a no-op — no exception, no orphan ROUTING artifacts."""
        from puppetmaster.workers import WorkerSpec

        with TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / ".puppetmaster"
            missing_registry = Path(tmp) / "does-not-exist.json"
            from puppetmaster.orchestrator import Orchestrator
            from puppetmaster.store_factory import create_store

            store = create_store("file", state_dir)
            store.init()
            orchestrator = Orchestrator(store)

            spec = WorkerSpec(
                role="explore",
                instruction="map repo",
                adapter="local",
                payload={
                    "auto_route": True,
                    "registry_path": str(missing_registry),
                },
            )
            job = store.create_job("empty registry check")
            tasks = orchestrator._create_tasks(job, [spec])
            self.assertEqual(tasks[0].adapter, "local")

            from puppetmaster.models import ArtifactType

            artifacts = store.list_artifacts(job.id)
            self.assertFalse(
                any(a.type == ArtifactType.ROUTING for a in artifacts)
            )

    def _usage_verification(self, task_id, *, model, tokens_in, tokens_out, estimated, job_id="job_x", **extra):
        from puppetmaster.models import Artifact, ArtifactType

        payload = {
            "adapter": "test",
            "check": "do the thing",
            "result": "passed",
            "model": model,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "tokens_estimated": estimated,
        }
        payload.update(extra)
        return Artifact(
            job_id=job_id,
            task_id=task_id,
            type=ArtifactType.VERIFICATION,
            created_by="worker-1",
            confidence=0.9,
            evidence=["adapter:test"],
            payload=payload,
        )

    def _routing_artifact(self, task_id, *, model_id):
        from puppetmaster.models import Artifact, ArtifactType

        return Artifact(
            job_id="job_x",
            task_id=task_id,
            type=ArtifactType.ROUTING,
            created_by="router",
            confidence=0.9,
            evidence=["role:audit"],
            payload={"model_id": model_id, "adapter": "claude-code", "policy": "balanced"},
        )

    def test_price_job_prefers_fallback_routing_and_successful_usage(self) -> None:
        """Failed plan-billed first pick must not zero a successful fallback run."""
        from puppetmaster.cost import price_job
        from puppetmaster.models import Artifact, ArtifactType

        from dataclasses import replace
        registry = [replace(model, billing="api") for model in self._three_tier_registry()]
        artifacts = [
            Artifact(
                job_id="job_x",
                task_id="t1",
                type=ArtifactType.ROUTING,
                created_by="router",
                confidence=0.9,
                evidence=[],
                payload={"model_id": "frontier-model", "billing": "plan"},
            ),
            Artifact(
                job_id="job_x",
                task_id="t1",
                type=ArtifactType.ROUTING,
                created_by="router-fallback",
                confidence=0.9,
                evidence=[],
                payload={"model_id": "cheap-model"},
            ),
            self._usage_verification(
                "t1",
                model="frontier-v1",
                tokens_in=1000,
                tokens_out=0,
                estimated=True,
                result="failed",
            ),
            self._usage_verification(
                "t1",
                model="cheap-v1",
                tokens_in=1_000_000,
                tokens_out=0,
                estimated=False,
                real_cost_usd=0.11,
            ),
        ]
        cost = price_job(artifacts, registry)
        self.assertAlmostEqual(cost.total_marginal_cost_usd, 0.11, places=6)
        self.assertIn("cheap-model", cost.by_model)
        self.assertNotIn("frontier-model", cost.by_model)

    def test_price_job_plan_billed_is_zero_marginal_but_counterfactual_prices_it(self) -> None:
        from puppetmaster.cost import job_counterfactual, price_job
        from puppetmaster.model_registry import ModelSpec

        registry = [
            ModelSpec(
                id="plan/cursor",
                adapter="cursor",
                adapter_model_name="default",
                capability_score=80,
                input_per_mtok_usd=5.0,
                output_per_mtok_usd=25.0,
                billing="plan",
            ),
            ModelSpec(
                id="api/flagship",
                adapter="claude-code",
                adapter_model_name="flagship-v1",
                capability_score=99,
                input_per_mtok_usd=15.0,
                output_per_mtok_usd=75.0,
                billing="api",
            ),
        ]
        artifacts = [
            self._usage_verification(
                "t1", model="plan/cursor", tokens_in=1_000_000, tokens_out=1_000_000, estimated=False
            )
        ]
        cost = price_job(artifacts, registry)
        # Plan-billed -> zero marginal spend, but the run is still "priced".
        self.assertEqual(cost.total_marginal_cost_usd, 0.0)
        self.assertEqual(cost.priced_tasks, 1)
        cf = job_counterfactual(cost, registry)
        self.assertEqual(cf.reference_model_id, "api/flagship")
        self.assertTrue(cf.reference_priced)
        # 1M in @ $15 + 1M out @ $75 = $90 naive; actual $0 -> avoided $90.
        self.assertAlmostEqual(cf.naive_cost_usd, 90.0, places=6)
        self.assertAlmostEqual(cf.avoided_usd, 90.0, places=6)

    def test_openai_chat_parses_cached_tokens_and_cost_from_response(self) -> None:
        from puppetmaster import providers

        canned = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 500,
                "completion_tokens": 50,
                "total_tokens": 550,
                "prompt_tokens_details": {"cached_tokens": 400},
                "cost": 0.05,
            },
        }
        with patch.object(providers, "_post_json", return_value=canned):
            turn = providers.provider_chat(
                provider="openai", model="gpt-x", messages=[{"role": "user", "content": "go"}],
                api_key="k",
            )
        self.assertEqual(turn.usage["cached_tokens"], 400)
        self.assertAlmostEqual(turn.usage["cost_usd"], 0.05, places=6)

    def test_price_job_applies_cache_read_discount(self) -> None:
        from puppetmaster.cost import price_job
        from puppetmaster.model_registry import ModelSpec

        registry = [
            ModelSpec(
                id="cache-model",
                adapter="agentic",
                adapter_model_name="cache-v1",
                capability_score=80,
                input_per_mtok_usd=1.0,
                output_per_mtok_usd=2.0,
                billing="api",
            ),
        ]
        artifacts = [
            self._usage_verification(
                "t1", model="cache-v1", tokens_in=1_000_000, tokens_out=0,
                estimated=False, tokens_cached=800_000,
            )
        ]
        cost = price_job(artifacts, registry)
        # 0.2M uncached @ $1 + 0.8M cached @ $0.1 = $0.28
        self.assertAlmostEqual(cost.total_marginal_cost_usd, 0.28, places=6)
        self.assertEqual(cost.priced_tasks, 1)

    def test_agentic_loop_usage_includes_cached_tokens_and_real_cost(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.models import Task
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        adapter = agentic.AgenticAdapter()
        turns = [
            AssistantTurn(
                text="done", tool_calls=[],
                usage={
                    "prompt_tokens": 300, "completion_tokens": 150, "total_tokens": 450,
                    "cached_tokens": 200, "cost_usd": 0.05,
                },
            ),
        ]
        seen = [0]

        def fake_provider_call(**kwargs):
            turn = turns[seen[0]]
            seen[0] += 1
            return turn

        task = Task(
            job_id="j", role="explore", instruction="x",
            payload={"cwd": tmp.name, "provider": "openai", "model": "m", "max_turns": 1},
        )
        with patch.object(adapter, "_provider_call", side_effect=fake_provider_call):
            _, usage, _, _, _, _, _ = adapter._agent_loop(
                task, Path(tmp.name), "openai", "m", "system", [], implement=False,
            )
        self.assertEqual(usage["tokens_in"], 300)
        self.assertEqual(usage["tokens_cached"], 200)
        self.assertAlmostEqual(usage["real_cost_usd"], 0.05, places=6)

    def test_agentic_loop_stops_on_consecutive_prose_without_tools(self) -> None:
        """Three prose-only turns fail fast with no_tool_calls before token_budget."""
        from puppetmaster.adapters import agentic
        from puppetmaster.models import ArtifactType, Task
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        adapter = agentic.AgenticAdapter()
        turns = [
            AssistantTurn(
                text=f"reasoning turn {i}", tool_calls=[],
                usage={"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            )
            for i in range(3)
        ]
        seen = [0]

        def fake_provider_call(**kwargs):
            turn = turns[seen[0]]
            seen[0] += 1
            return turn

        def keep_nudging(final_text: str, mutated: bool):
            return "Please call submit_findings now."

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={
                "cwd": tmp.name, "provider": "openrouter",
                "model": "deepseek/deepseek-v4-flash",
                "max_turns": 10, "token_budget": 100_000, "disable_codegraph": True,
            },
        )
        with patch.object(adapter, "_provider_call", side_effect=fake_provider_call):
            _final, usage, turns_used, _mutated, stop_reason, submitted, _criteria = adapter._agent_loop(
                task, Path(tmp.name), "openrouter", "deepseek/deepseek-v4-flash",
                "system", [], implement=False, on_stop=keep_nudging,
            )
        self.assertEqual(stop_reason, "no_tool_calls")
        self.assertEqual(turns_used, 3)
        self.assertIsNone(submitted)
        self.assertLess(usage["tokens_total"], 100_000)
        self.assertEqual(seen[0], 3)

        # Analyze path with streak=2: default on_stop nudges once, then the
        # second prose turn trips no_tool_calls and stamps the failure payload.
        seen[0] = 0
        run_turns = turns[:2]
        run_seen = [0]

        def fake_run_call(**kwargs):
            turn = run_turns[run_seen[0]]
            run_seen[0] += 1
            return turn

        run_task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={
                "cwd": tmp.name, "provider": "openrouter",
                "model": "deepseek/deepseek-v4-flash",
                "max_turns": 10, "token_budget": 100_000,
                "no_tool_calls_streak": 2, "disable_codegraph": True,
            },
        )
        with patch.object(adapter, "_provider_call", side_effect=fake_run_call):
            arts = adapter.run(run_task, run_task.instruction, "w1")
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["stop_reason"], "no_tool_calls")
        self.assertEqual(verif.payload["failure"], "no_tool_calls")
        self.assertEqual(verif.payload["result"], "failed")
        self.assertIn("never called any tool", verif.payload.get("stderr") or "")
        self.assertLess(verif.payload.get("tokens_total", 0), 100_000)

    def test_agentic_budget_reserve_force_submit_passes(self) -> None:
        """Crossing the submit-reserve threshold forces submit_findings and passes."""
        from puppetmaster.adapters import agentic
        from puppetmaster.models import ArtifactType, Task
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        (cwd / "a.py").write_text("x = 1\n", encoding="utf-8")
        adapter = agentic.AgenticAdapter()
        forced_extras = []
        turns = [
            AssistantTurn(
                text="",
                tool_calls=[{
                    "id": "c1", "name": "read_file",
                    "arguments": {"path": "a.py"},
                }],
                usage={
                    "prompt_tokens": 400, "completion_tokens": 450, "total_tokens": 850,
                },
            ),
            AssistantTurn(
                text="",
                tool_calls=[{
                    "id": "s1", "name": "submit_findings",
                    "arguments": {
                        "artifacts": [{
                            "type": "finding", "claim": "partial",
                            "evidence": ["a.py"], "confidence": 0.5,
                        }],
                    },
                }],
                usage={
                    "prompt_tokens": 50, "completion_tokens": 50, "total_tokens": 100,
                },
            ),
        ]
        seen = [0]

        def fake_provider_call(**kwargs):
            forced_extras.append(dict(kwargs.get("extra") or {}))
            turn = turns[seen[0]]
            seen[0] += 1
            return turn

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={
                "cwd": str(cwd), "provider": "openrouter",
                "model": "deepseek/deepseek-v4-flash",
                "max_turns": 10, "token_budget": 1000,
                "disable_codegraph": True, "analyze_retry": False,
            },
        )
        with patch.object(adapter, "_provider_call", side_effect=fake_provider_call):
            arts = adapter.run(task, task.instruction, "w1")
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["stop_reason"], "submitted")
        self.assertEqual(verif.payload["result"], "passed")
        self.assertIn("submit:forced_budget", verif.evidence)
        self.assertTrue(verif.payload.get("submit_forced_budget"))
        self.assertEqual(seen[0], 2)
        self.assertNotIn("force_tool", forced_extras[0])
        self.assertEqual(forced_extras[1].get("force_tool"), "submit_findings")

    def test_agentic_budget_force_prose_falls_through(self) -> None:
        """A budget-forced turn that still returns prose hits existing failure path."""
        from puppetmaster.adapters import agentic
        from puppetmaster.models import Task
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        (cwd / "a.py").write_text("x = 1\n", encoding="utf-8")
        adapter = agentic.AgenticAdapter()
        turns = [
            AssistantTurn(
                text="",
                tool_calls=[{
                    "id": "c1", "name": "read_file",
                    "arguments": {"path": "a.py"},
                }],
                usage={
                    "prompt_tokens": 400, "completion_tokens": 450, "total_tokens": 850,
                },
            ),
            AssistantTurn(
                text="still reasoning without tools",
                tool_calls=[],
                usage={
                    "prompt_tokens": 100, "completion_tokens": 100, "total_tokens": 200,
                },
            ),
        ]
        seen = [0]
        forced = []

        def fake_provider_call(**kwargs):
            forced.append(dict(kwargs.get("extra") or {}))
            turn = turns[seen[0]]
            seen[0] += 1
            return turn

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={
                "cwd": str(cwd), "provider": "openrouter",
                "model": "deepseek/deepseek-v4-flash",
                "max_turns": 10, "token_budget": 1000,
                "disable_codegraph": True, "analyze_retry": False,
            },
        )
        with patch.object(adapter, "_provider_call", side_effect=fake_provider_call):
            _text, usage, turns_used, _mut, stop_reason, submitted, _criteria = adapter._agent_loop(
                task, cwd, "openrouter", "deepseek/deepseek-v4-flash", "system",
                adapter._tool_schema(implement=False, task=task, graph_on=False),
                implement=False,
            )
        self.assertEqual(forced[1].get("force_tool"), "submit_findings")
        self.assertEqual(stop_reason, "token_budget")
        self.assertEqual(turns_used, 2)
        self.assertIsNone(submitted)
        self.assertFalse(usage.get("submit_forced_budget"))
        self.assertGreaterEqual(usage["tokens_total"], 1000)

    def test_cost_command_prices_pinned_run_without_routing_artifacts(self) -> None:
        """End-to-end: a job with usage but no ROUTING artifacts no longer dead-ends
        at '$0, didn't auto-route' — unknown billing retains only valuation."""
        from puppetmaster.model_registry import save_registry
        from puppetmaster.store_factory import create_store

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(self._three_tier_registry(), registry_path)
            state_dir = Path(tmp) / ".puppetmaster"
            store = create_store("file", state_dir)
            store.init()
            job = store.create_job("pinned cost check")
            store.save_artifacts(
                [
                    self._usage_verification(
                        "task-pinned",
                        model="mid-v1",
                        tokens_in=1_000_000,
                        tokens_out=1_000_000,
                        estimated=False,
                        job_id=job.id,
                    )
                ]
            )

            prior_env = os.environ.get("PUPPETMASTER_MODELS_PATH")
            os.environ["PUPPETMASTER_MODELS_PATH"] = str(registry_path)
            try:
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    code = cli_main(
                        [
                            "--state-dir",
                            str(state_dir),
                            "--backend",
                            "file",
                            "cost",
                            job.id,
                            "--json",
                        ]
                    )
            finally:
                if prior_env is None:
                    os.environ.pop("PUPPETMASTER_MODELS_PATH", None)
                else:
                    os.environ["PUPPETMASTER_MODELS_PATH"] = prior_env

            self.assertEqual(code, 0)
            data = json.loads(stdout.getvalue())
            # No routing happened -> the pre-flight estimate is zero...
            self.assertEqual(data["total_estimated_cost_usd"], 0.0)
            self.assertIsNone(data["actual_cost"]["total_marginal_cost_usd"])
            self.assertEqual(data["actual_cost"]["tasks"][0]["api_equivalent_cost_usd"], 18)
            self.assertEqual(data["actual_cost"]["priced_tasks"], 0)
            # The task breakdown falls back to the priced-usage rows.
            self.assertEqual(len(data["tasks"]), 1)
            self.assertEqual(data["tasks"][0]["model_id"], "mid-model")

    def test_mcp_swarm_config_writer_targets_non_cursor_adapters(self) -> None:
        """BLOCKER 2 regression: a generic swarm with adapter=claude-code/hermes
        must write a config whose workers actually target that adapter (and pin
        routing to it), instead of rejecting every non-cursor adapter."""
        from puppetmaster.mcp_server import write_generated_swarm_config

        for adapter in ("claude-code", "hermes", "agentic"):
            with self.subTest(adapter=adapter), TemporaryDirectory() as tmp:
                args = {
                    "goal": "audit the module",
                    "cwd": tmp,
                    "state_dir": str(Path(tmp) / "state"),
                }
                config_path = write_generated_swarm_config(args, ["audit"], adapter)
                cfg = json.loads(Path(config_path).read_text())
                worker = cfg["workers"][0]
                self.assertEqual(worker["adapter"], adapter)
                # auto-route must stay constrained to the chosen adapter so the
                # router can't hop the worker onto a different platform.
                self.assertEqual(worker["payload"].get("allowed_adapters"), [adapter])
                # still a read-only analysis swarm.
                self.assertTrue(worker["payload"]["read_only"])

    def test_mcp_swarm_config_writer_rejects_unknown_adapter_structurally(self) -> None:
        """A genuinely unsupported adapter is reported via a structured tool error
        from start_swarm (naming the supported adapters), never a raw ValueError
        and never a 'use adapter=cursor' nudge."""
        from puppetmaster.mcp_server import SWARM_ANALYSIS_ADAPTERS, start_swarm

        with TemporaryDirectory() as tmp:
            result = start_swarm(
                {
                    "goal": "do something",
                    "cwd": tmp,
                    "state_dir": str(Path(tmp) / "state"),
                    "adapter": "gemini-cli",
                }
            )
            self.assertTrue(result.get("isError"))
            blob = json.dumps(result)
            self.assertIn("gemini-cli", blob)
            for supported in SWARM_ANALYSIS_ADAPTERS:
                self.assertIn(supported, blob)

    def test_mcp_swarm_config_writer_marks_generated_workers_read_only(self) -> None:
        """Generated MCP swarms are analysis runs. If routing later selects an
        edit-capable adapter, the payload must keep it on the adapter's
        read-only path so dirty diffs can be reviewed without tripping the
        full-edit clean-tree guard.
        """
        from puppetmaster.mcp_server import write_generated_swarm_config
        from puppetmaster.workers import WorkerSpec, swarm_mode

        with TemporaryDirectory() as tmp:
            args = {"goal": "review dirty diff", "cwd": tmp, "state_dir": str(Path(tmp) / "state")}
            config_path = write_generated_swarm_config(args, ["audit"], "cursor")
            cfg = json.loads(Path(config_path).read_text())

            payload = cfg["workers"][0]["payload"]
            self.assertTrue(payload["read_only"])
            self.assertEqual(payload["sandbox"], "read-only")
            self.assertFalse(payload["dangerously_bypass_approvals_and_sandbox"])
            self.assertEqual(
                swarm_mode(
                    [
                        WorkerSpec(
                            role="audit",
                            instruction="review",
                            adapter="codex",
                            payload=payload,
                        )
                    ]
                ),
                "analysis",
            )

    def test_mcp_swarm_config_writer_respects_pinned_model(self) -> None:
        """When the MCP caller pins a model, auto_route should default to off so the
        user's pin is honored.
        """
        from puppetmaster.mcp_server import write_generated_swarm_config
        from puppetmaster.model_registry import ModelSpec, save_registry

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(
                [
                    ModelSpec(
                        id="cursor/grok-4-5",
                        adapter="cursor",
                        adapter_model_name="grok-4.5",
                        capability_score=97,
                        billing="plan",
                        enabled=True,
                    )
                ],
                registry_path,
            )
            args = {
                "goal": "pin check",
                "cwd": tmp,
                "state_dir": str(Path(tmp) / "state"),
                "model": "opus-4-7",
            }
            with patch.dict(
                os.environ,
                {"PUPPETMASTER_MODELS_PATH": str(registry_path)},
                clear=False,
            ):
                config_path = write_generated_swarm_config(args, ["audit"], "cursor")
            cfg = json.loads(Path(config_path).read_text())

            payload = cfg["workers"][0]["payload"]
            self.assertEqual(payload["model"], "opus-4-7")
            self.assertNotIn("auto_route", payload)

            for raw in ("grok-4.5", "cursor/grok-4-5"):
                args["model"] = raw
                with patch.dict(
                    os.environ,
                    {"PUPPETMASTER_MODELS_PATH": str(registry_path)},
                    clear=False,
                ):
                    stamped_path = write_generated_swarm_config(args, ["audit"], "cursor")
                stamped = json.loads(Path(stamped_path).read_text())["workers"][0]["payload"]
                self.assertEqual(stamped["model"], "grok-4.5", msg=raw)
                self.assertEqual(stamped["pinned_model"], "cursor/grok-4-5", msg=raw)
                self.assertNotIn("auto_route", stamped)

    def test_mcp_swarm_config_writer_force_route_with_pinned_model(self) -> None:
        """Caller can force auto_route=True even with a pinned model; routing knobs
        (routing_policy, max_cost_usd, min_capability, required_tags) propagate.
        """
        from puppetmaster.mcp_server import write_generated_swarm_config

        with TemporaryDirectory() as tmp:
            args = {
                "goal": "force route",
                "cwd": tmp,
                "state_dir": str(Path(tmp) / "state"),
                "model": "opus-4-7",
                "auto_route": True,
                "routing_policy": "quality",
                "max_cost_usd": 1.5,
                "min_capability": 90,
                "required_tags": ["vision"],
            }
            config_path = write_generated_swarm_config(args, ["audit"], "cursor")
            cfg = json.loads(Path(config_path).read_text())

            payload = cfg["workers"][0]["payload"]
            self.assertTrue(payload.get("auto_route"))
            self.assertEqual(payload.get("routing_policy"), "quality")
            self.assertEqual(payload.get("max_cost_usd"), 1.5)
            self.assertEqual(payload.get("min_capability"), 90)
            self.assertEqual(payload.get("required_tags"), ["vision"])

    def test_run_verb_timeout_reaches_the_orchestrator_watchdog(self) -> None:
        """End to end through the real dispatch path: `--timeout-seconds` on
        `run` must land in every role's payload, because that payload is the
        *only* thing `Orchestrator._worker_wait_timeout` reads. Unstamped, the
        default workers give `max([60]) + 30` = 90s base and a 270s ceiling --
        shorter than one real agent turn, and the reason a 600s request was
        killed at the ceiling."""
        from puppetmaster import cli
        from puppetmaster.cli._dispatch import _main
        from puppetmaster.models import Task
        from puppetmaster.orchestrator import Orchestrator

        class _Stop(Exception):
            pass

        def watchdog_bounds(argv: list) -> tuple:
            captured = {}

            def fake_run(self, goal, *, specs, **kwargs):
                captured["specs"] = specs
                raise _Stop()

            with TemporaryDirectory() as tmp:
                with patch.object(cli.Orchestrator, "run", fake_run):
                    with self.assertRaises(_Stop):
                        _main(["--state-dir", tmp, *argv])

            specs = captured["specs"]
            self.assertEqual(
                [spec.role for spec in specs],
                ["explore", "architect", "implement", "redteam", "test"],
                msg="every role must be stamped, or the chain stalls later",
            )
            tasks = [
                Task(
                    job_id="j",
                    role=spec.role,
                    instruction=spec.instruction,
                    payload=dict(spec.payload),
                )
                for spec in specs
            ]
            base = Orchestrator._worker_wait_timeout(tasks[:1])
            return base, Orchestrator._worker_hard_cap(tasks[:1], base)

        # Unchanged when the flag is absent, so existing runs and configs move.
        self.assertEqual(watchdog_bounds(["run", "goal"]), (90, 270))
        self.assertEqual(
            watchdog_bounds(["run", "goal", "--timeout-seconds", "600"]),
            (630, 1890),
        )
        self.assertEqual(
            watchdog_bounds(
                [
                    "run",
                    "goal",
                    "--timeout-seconds",
                    "600",
                    "--max-timeout-seconds",
                    "1800",
                ]
            ),
            (630, 1800),
        )

    def test_start_swarm_forwards_the_timeout_it_advertises(self) -> None:
        """`timeout_seconds` is on this tool's schema (via goal_schema) and every
        sibling start verb forwards it, but `start_swarm` consumed it only on the
        `adapter` branch. A plain `start_swarm(goal, timeout_seconds=600)` fell
        through to `["run", goal]`, which had no such flag, so the value was
        dropped and the orchestrator used its 90s floor instead."""
        from puppetmaster import mcp_server

        captured = {}

        def fake_start_cli(command, args):
            captured["command"] = command
            return {"ok": True}

        with TemporaryDirectory() as state_dir, patch.object(mcp_server, "start_cli", side_effect=fake_start_cli):
            mcp_server.start_swarm(
                {
                    "goal": "long audit",
                    "cwd": ".",
                    "state_dir": state_dir,
                    "roles": ["explore"],
                    "allow_local_demo": True,
                    "timeout_seconds": 600,
                    "max_timeout_seconds": 1800,
                }
            )

        command = captured["command"]
        self.assertIn("--timeout-seconds", command)
        self.assertEqual(command[command.index("--timeout-seconds") + 1], "600")
        self.assertIn("--max-timeout-seconds", command)
        self.assertEqual(command[command.index("--max-timeout-seconds") + 1], "1800")

    def test_codex_schema_requires_goal(self) -> None:
        from puppetmaster.mcp_server import codex_schema

        schema = codex_schema()
        self.assertIn("goal", schema["required"])
        self.assertIn("sandbox", schema["properties"])
        self.assertIn("executable", schema["properties"])

    def test_run_codex_builds_codex_cli_command(self) -> None:
        from puppetmaster import mcp_server

        captured = {}

        def fake_run_worker_cli(command, args):
            captured["command"] = command
            return {"ok": True}

        with patch.object(mcp_server, "run_worker_cli", side_effect=fake_run_worker_cli):
            mcp_server.run_codex(
                {
                    "goal": "ship codex worker",
                    "cwd": "/tmp/repo",
                    "model": "gpt-5.4-mini",
                    "sandbox": "read-only",
                    "timeout_seconds": 120,
                    "allow_dirty": True,
                    "executable": "/opt/codex",
                    "disable_memory": True,
                }
            )

        command = captured["command"]
        self.assertEqual(command[0], "codex")
        self.assertIn("ship codex worker", command)
        self.assertIn("--cwd", command)
        self.assertIn("/tmp/repo", command)
        self.assertIn("--model", command)
        self.assertIn("gpt-5.4-mini", command)
        self.assertIn("--sandbox", command)
        self.assertIn("read-only", command)
        self.assertIn("--timeout-seconds", command)
        self.assertIn("120", command)
        self.assertIn("--allow-dirty", command)
        self.assertIn("--executable", command)
        self.assertIn("/opt/codex", command)
        self.assertIn("--disable-memory", command)

    def test_single_adapter_mcp_run_functions_forward_disable_memory(self) -> None:
        from puppetmaster import mcp_server

        captured = []

        def fake_run_worker_cli(command, args):
            captured.append(command)
            return {"ok": True}

        with patch.object(mcp_server, "run_worker_cli", side_effect=fake_run_worker_cli):
            mcp_server.run_claude({"goal": "fresh claude", "cwd": ".", "disable_memory": True})
            mcp_server.run_openai({"goal": "fresh openai", "cwd": ".", "disable_memory": True})
            mcp_server.run_codex({"goal": "fresh codex", "cwd": ".", "disable_memory": True})

        self.assertEqual([command[0] for command in captured], ["claude", "openai", "codex"])
        for command in captured:
            self.assertIn("--disable-memory", command)

    def test_run_agentic_builds_agentic_cli_command(self) -> None:
        from puppetmaster import mcp_server

        captured = {}

        def fake_run_worker_cli(command, args):
            captured["command"] = command
            return {"ok": True}

        with patch.object(mcp_server, "run_worker_cli", side_effect=fake_run_worker_cli):
            mcp_server.run_agentic(
                {
                    "goal": "audit auth",
                    "cwd": "/tmp/repo",
                    "mode": "analyze",
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-5",
                    "max_turns": 6,
                    "timeout_seconds": 120,
                    "temperature": 0.2,
                    "reasoning_effort": "high",
                    "allow_dirty": True,
                    "disable_memory": True,
                    "auto_route": True,
                    "routing_policy": "cheap",
                }
            )

        command = captured["command"]
        self.assertEqual(command[0], "agentic")
        self.assertIn("audit auth", command)
        self.assertEqual(command[command.index("--mode") + 1], "analyze")
        self.assertEqual(command[command.index("--provider") + 1], "anthropic")
        self.assertEqual(command[command.index("--model") + 1], "claude-sonnet-4-5")
        self.assertIn("--disable-memory", command)
        self.assertIn("--auto-route", command)
        self.assertIn("--routing-policy", command)

    def test_start_agentic_builds_agentic_cli_command(self) -> None:
        from puppetmaster import mcp_server

        captured = {}

        def fake_start_cli(command, args):
            captured["command"] = command
            return {"ok": True}

        with patch.object(mcp_server, "start_cli", side_effect=fake_start_cli):
            mcp_server.start_agentic({"goal": "async agentic", "cwd": ".", "mode": "implement"})

        self.assertEqual(captured["command"][0], "agentic")
        self.assertEqual(captured["command"][captured["command"].index("--mode") + 1], "implement")

    def test_adapter_is_available_agentic_requires_provider_key(self) -> None:
        from puppetmaster.workers import adapter_is_available

        with patch("puppetmaster.providers.available_providers", return_value=set()):
            self.assertFalse(adapter_is_available("agentic", env={}))
        with patch(
            "puppetmaster.providers.available_providers", return_value={"openai"}
        ):
            self.assertTrue(adapter_is_available("agentic", env={"OPENAI_API_KEY": "k"}))

    def test_preflight_blocks_agentic_without_provider_key(self) -> None:
        from puppetmaster.preflight import preflight_check

        with patch("puppetmaster.providers.available_providers", return_value=set()):
            result = preflight_check("agentic", env={})
        self.assertFalse(result.ok)
        self.assertIn("provider", result.reason.lower())

    def test_models_discover_all_injects_no_agentic_without_provider_keys(self) -> None:
        from puppetmaster.cli.commands_models import _discover_one_source

        with patch("puppetmaster.providers.available_providers", return_value=set()):
            merged, report, catalog = _discover_one_source("agentic", [])
        self.assertEqual(merged, [])
        self.assertEqual(catalog, [])


class _FakeUrlopenResponse:
    """Stand-in for a urlopen() context manager returning a fixed body + status."""

    def __init__(self, body: str, status: int = 200) -> None:
        self._body = body.encode("utf-8")
        self._status = status

    def __enter__(self) -> "_FakeUrlopenResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def getcode(self) -> int:
        return self._status

    def read(self) -> bytes:
        return self._body

class OpenAIAdapterTests(unittest.TestCase):
    """Covers the OpenAI adapter end-to-end: happy path, error paths, env handling.

    The adapter calls urllib.request.urlopen against the Chat Completions API.
    We mock that call surface so the tests are hermetic (no network, no API key
    required).
    """

    def _task(self, **payload_overrides: object) -> "Task":
        from puppetmaster.models import Task

        payload = {
            "prompt": "Inspect the auth module and surface findings.",
            "cwd": ".",
            "model": "gpt-5.4-mini",
            "timeout_seconds": 30,
            "disable_codegraph": True,
        }
        payload.update(payload_overrides)
        return Task(
            job_id="job-openai",
            role="openai-explore",
            instruction="Inspect the auth module and surface findings.",
            adapter="openai",
            payload=payload,
        )

    def test_openai_adapter_parses_chat_completion_into_artifacts(self) -> None:
        from puppetmaster.models import ArtifactType

        response_body = {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "model": "gpt-5.4-mini",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "artifacts": [
                                    {
                                        "type": "finding",
                                        "claim": "auth.login swallows DB exceptions.",
                                        "evidence": ["app/auth.py:42"],
                                        "confidence": 0.86,
                                    },
                                    {
                                        "type": "risk",
                                        "risk": "Silent failure on DB outage.",
                                        "mitigation": "Re-raise after logging.",
                                        "evidence": ["app/auth.py:42"],
                                        "confidence": 0.82,
                                    },
                                ]
                            }
                        ),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 420, "completion_tokens": 180, "total_tokens": 600},
        }
        fake_response = _FakeUrlopenResponse(json.dumps(response_body))

        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"}, clear=False), patch(
            "puppetmaster.adapters.urllib.request.urlopen", return_value=fake_response
        ) as urlopen:
            artifacts = OpenAIAdapter().run(self._task(), "goal", "worker-openai")

        # Request built correctly
        request = urlopen.call_args[0][0]
        self.assertEqual(request.method or "POST", "POST")
        self.assertEqual(request.full_url, "https://api.openai.com/v1/chat/completions")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["model"], "gpt-5.4-mini")
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertEqual(body["messages"][0]["role"], "user")
        self.assertIn("Puppetmaster artifact contract", body["messages"][0]["content"])
        self.assertEqual(request.headers["Authorization"], "Bearer sk-test")

        # Artifacts parsed
        types = [a.type for a in artifacts]
        self.assertIn(ArtifactType.VERIFICATION, types)
        self.assertIn(ArtifactType.FINDING, types)
        self.assertIn(ArtifactType.RISK, types)
        verification = next(a for a in artifacts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verification.payload["result"], "passed")
        self.assertEqual(verification.payload["tokens_in"], 420)
        self.assertEqual(verification.payload["tokens_out"], 180)
        self.assertEqual(verification.payload["tokens_total"], 600)
        self.assertEqual(verification.payload["finish_reason"], "stop")
        self.assertEqual(verification.payload["model"], "gpt-5.4-mini")

    def test_openai_adapter_missing_api_key_fails_fast_without_http(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch(
            "puppetmaster.adapters.urllib.request.urlopen"
        ) as urlopen:
            artifacts = OpenAIAdapter().run(self._task(), "goal", "worker-openai")

        urlopen.assert_not_called()
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0].payload["failure"], "not_authenticated")
        self.assertEqual(artifacts[0].payload["result"], "failed")

    def test_openai_adapter_http_429_maps_to_rate_limit(self) -> None:
        import urllib.error

        error = urllib.error.HTTPError(
            "https://api.openai.com/v1/chat/completions",
            429,
            "Too Many Requests",
            {},
            io.BytesIO(b"rate limit reached"),
        )
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk"}, clear=False), patch(
            "puppetmaster.adapters.urllib.request.urlopen", side_effect=error
        ):
            artifacts = OpenAIAdapter().run(self._task(), "goal", "worker-openai")

        self.assertEqual(artifacts[0].payload["failure"], "rate_limit")
        self.assertEqual(artifacts[0].payload["returncode"], 429)

    def test_openai_adapter_passes_base_url_organization_and_optional_knobs(self) -> None:
        fake_response = _FakeUrlopenResponse(
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {"content": '{"artifacts":[]}'},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {},
                }
            )
        )
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk"}, clear=False), patch(
            "puppetmaster.adapters.urllib.request.urlopen", return_value=fake_response
        ) as urlopen:
            OpenAIAdapter().run(
                self._task(
                    openai_base_url="https://api.example.invalid/v1",
                    openai_organization="org-puppetmaster",
                    max_output_tokens=2048,
                    temperature=0.4,
                    # Custom (untrusted) host requires the explicit opt-in so the
                    # adapter is willing to send the API key there.
                    openai_allow_untrusted_base_url=True,
                ),
                "goal",
                "worker-openai",
            )

        request = urlopen.call_args[0][0]
        self.assertEqual(
            request.full_url, "https://api.example.invalid/v1/chat/completions"
        )
        # urllib lowercases custom header keys
        header_keys = {k.lower(): v for k, v in request.headers.items()}
        self.assertEqual(header_keys.get("openai-organization"), "org-puppetmaster")
        body = json.loads(request.data.decode("utf-8"))
        # GPT-5+ family uses `max_completion_tokens`; we default to that name.
        self.assertEqual(body["max_completion_tokens"], 2048)
        self.assertNotIn("max_tokens", body)
        self.assertEqual(body["temperature"], 0.4)

    def test_openai_adapter_refuses_untrusted_base_url(self) -> None:
        """The adapter must not send OPENAI_API_KEY to an arbitrary host.

        Without the explicit opt-in, a caller-supplied non-allowlisted
        base_url is refused before any network call (no key exfiltration).
        """
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk"}, clear=False), patch(
            "puppetmaster.adapters.urllib.request.urlopen"
        ) as urlopen:
            artifacts = OpenAIAdapter().run(
                self._task(openai_base_url="https://evil.example.com/v1"),
                "goal",
                "worker-openai",
            )

        urlopen.assert_not_called()
        self.assertEqual(artifacts[0].payload["failure"], "untrusted_base_url")
        self.assertEqual(artifacts[0].payload["result"], "failed")

    def test_classify_openai_failure_covers_known_buckets(self) -> None:
        self.assertEqual(classify_openai_failure("", 401), "not_authenticated")
        self.assertEqual(classify_openai_failure("", 403), "forbidden")
        self.assertEqual(classify_openai_failure("", 404), "model_unavailable")
        self.assertEqual(classify_openai_failure("", 429), "rate_limit")
        self.assertEqual(classify_openai_failure("", 503), "openai_server_error")
        self.assertEqual(
            classify_openai_failure("Rate limit exceeded", None), "rate_limit"
        )
        self.assertEqual(
            classify_openai_failure("model not found", None), "model_unavailable"
        )
        from puppetmaster.failure import classify_provider_failure

        # The plan of the user has no right to the model. The task moves to the next model.
        for text in ("Model m isn't included in OpenCode Go.", "You do not have access to model m"):
            self.assertEqual(classify_provider_failure("http_status:400", 400, text), "model_unavailable")
        self.assertEqual(classify_provider_failure("http_status:400", 400, "tool f is not enabled"), "http_status:400")
        self.assertEqual(
            classify_openai_failure('{"error":{"code":"model_not_found"}}', None),
            "model_unavailable",
        )
        self.assertEqual(
            classify_openai_failure("maximum context length", None),
            "context_length_exceeded",
        )
        self.assertEqual(classify_openai_failure("model gave an odd reply in 14042 ms", None), "unknown")
        self.assertEqual(classify_openai_failure("weird error", None), "unknown")

    def test_starter_registry_includes_gpt_5_6_family(self) -> None:
        from puppetmaster.model_registry import starter_registry
        from puppetmaster.static_catalog import CURATED_CATALOGS

        registry = {spec.id: spec for spec in starter_registry()}
        openai_ids = (
            "openai/gpt-5-6-sol",
            "openai/gpt-5-6",
            "openai/gpt-5-6-terra",
            "openai/gpt-5-6-luna",
        )
        codex_ids = (
            "codex/gpt-5-6-sol",
            "codex/gpt-5-6-terra",
            "codex/gpt-5-6-luna",
        )
        for expected in (*openai_ids, *codex_ids, "openai/gpt-5-5"):
            self.assertIn(expected, registry, f"missing {expected}")

        sol = registry["openai/gpt-5-6-sol"]
        self.assertEqual(sol.adapter, "openai")
        self.assertEqual(sol.adapter_model_name, "gpt-5.6-sol")
        self.assertEqual(sol.input_per_mtok_usd, 2.0)
        self.assertEqual(sol.output_per_mtok_usd, 10.0)
        self.assertEqual(sol.context_window, 1_050_000)
        self.assertGreater(sol.capability_score, registry["openai/gpt-5-5"].capability_score)

        alias = registry["openai/gpt-5-6"]
        self.assertEqual(alias.adapter_model_name, "gpt-5.6")
        self.assertEqual(alias.capability_score, sol.capability_score)
        self.assertIn("Sol", alias.notes)

        terra = registry["openai/gpt-5-6-terra"]
        self.assertEqual(terra.adapter_model_name, "gpt-5.6-terra")
        self.assertEqual(terra.input_per_mtok_usd, 2.0)
        self.assertEqual(terra.output_per_mtok_usd, 12.0)
        self.assertEqual(terra.capability_score, 95)

        luna = registry["openai/gpt-5-6-luna"]
        self.assertEqual(luna.adapter_model_name, "gpt-5.6-luna")
        self.assertEqual(luna.input_per_mtok_usd, 0.2)
        self.assertEqual(luna.output_per_mtok_usd, 1.2)
        self.assertEqual(luna.capability_score, 90)

        # GPT-6 ranks above GPT-5.6, and only Astra shares the 100 tip.
        sol61 = registry["openai/gpt-6-1-sol"]
        self.assertEqual(sol61.adapter_model_name, "gpt-6.1-sol")
        self.assertGreater(sol61.capability_score, sol.capability_score)
        self.assertEqual(registry["codex/gpt-6-1-sol"].capability_score, 99)
        self.assertEqual(registry["openai/gpt-6-astra"].capability_score, 100)

        codex_sol = registry["codex/gpt-5-6-sol"]
        self.assertEqual(codex_sol.adapter_model_name, "gpt-5.6-sol")
        self.assertEqual(codex_sol.capability_score, sol.capability_score + 1)

        for catalog_name in ("codex", "agentic", "hermes"):
            models = {entry["model"] for entry in CURATED_CATALOGS[catalog_name]}
            for model in ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"):
                self.assertIn(model, models, f"{catalog_name} missing {model}")

class InstallerTests(unittest.TestCase):
    """Tests for :mod:`puppetmaster.installers`.

    These tests intentionally avoid touching the real ``~/.codex/config.toml``
    or ``~/.cursor/mcp.json`` by either (a) writing to a tempdir and
    pointing the Cursor installer at that file, or (b) stubbing the
    ``codex`` CLI with a small shell script that records its argv to
    a file. The handshake test is exercised directly against the real
    MCP server using the in-tree Python — that's the same code path
    real users hit, and it runs fast (sub-second).
    """

    def test_handshake_returns_tool_count_for_working_server(self):
        from puppetmaster.child_python import PACKAGE_ROOT
        from puppetmaster.installers import handshake_mcp_server

        # The launch command does not put the cwd on the module path. A test run
        # from a checkout with no installed package gives the path of the package.
        path = os.pathsep.join(p for p in (PACKAGE_ROOT, os.environ.get("PYTHONPATH")) if p)
        with patch.dict(os.environ, {"PYTHONPATH": path}):
            result = handshake_mcp_server(timeout_seconds=15.0)
        self.assertTrue(result.ok, msg=f"handshake failed: {result.error}")
        self.assertGreater(
            result.tool_count,
            10,
            msg=f"expected MCP server to advertise plenty of tools, got {result.tool_count}",
        )

    def test_install_cursor_preserves_other_servers_and_existing_env(self):
        from puppetmaster.installers import install_cursor_mcp

        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp.json"
            prior = {
                "mcpServers": {
                    "navdata": {"url": "https://example.com/sse"},
                    "puppetmaster": {
                        "command": "python",
                        "args": ["-m", "puppetmaster.mcp_server"],
                        "env": {
                            "CURSOR_API_KEY": "secret-do-not-touch",
                            "PYTHONPATH": "/some/where",
                        },
                    },
                }
            }
            target.write_text(json.dumps(prior, indent=2), encoding="utf-8")
            result = install_cursor_mcp(
                target_path=target,
                python_executable=sys.executable,
                skip_handshake=True,
            )
            self.assertEqual(result.status, "installed")
            data = json.loads(target.read_text("utf-8"))
            self.assertEqual(
                data["mcpServers"]["navdata"]["url"],
                "https://example.com/sse",
                msg="install must not touch unrelated MCP servers",
            )
            self.assertEqual(
                data["mcpServers"]["puppetmaster"]["env"]["CURSOR_API_KEY"],
                "secret-do-not-touch",
                msg="install must preserve existing env keys to avoid wiping API keys",
            )
            self.assertEqual(
                data["mcpServers"]["puppetmaster"]["command"], sys.executable
            )

    def test_install_cursor_dry_run_does_not_write(self):
        from puppetmaster.installers import install_cursor_mcp

        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp.json"
            result = install_cursor_mcp(
                target_path=target,
                python_executable=sys.executable,
                dry_run=True,
                skip_handshake=True,
            )
            self.assertEqual(result.status, "would_install")
            self.assertFalse(target.exists())

    def test_install_codex_reports_error_when_cli_missing(self):
        from puppetmaster.installers import install_codex_mcp

        result = install_codex_mcp(
            codex_executable="/nonexistent/codex-that-cannot-exist",
            skip_handshake=True,
        )
        self.assertEqual(result.status, "error")
        joined = " ".join(result.messages).lower()
        self.assertIn("not found", joined)

    @unittest.skipIf(
        sys.platform == "win32",
        "bash CLI stub is POSIX-only scaffolding; installer logic is OS-agnostic "
        "and covered on Linux + macOS",
    )
    def test_install_codex_invokes_mcp_add_via_stub(self):
        """Stub the `codex` CLI with a shell script and verify argv shape.

        The stub records every invocation to a log file and returns
        ``rc=1`` for ``mcp get`` (so the installer sees "no existing
        entry") and ``rc=0`` for ``mcp add``. After install we read the
        log and assert the installer called ``codex mcp add puppetmaster
        -- <sys.executable> -m puppetmaster.mcp_server``.
        """
        from puppetmaster.installers import install_codex_mcp, mcp_server_args

        with TemporaryDirectory() as tmp:
            stub_log = Path(tmp) / "codex_calls.log"
            stub = Path(tmp) / "codex-stub"
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f'echo "$@" >> {stub_log}\n'
                'if [ "$1" = "mcp" ] && [ "$2" = "get" ]; then\n'
                '  echo "No MCP server named \\"puppetmaster\\" found." >&2\n'
                "  exit 1\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            result = install_codex_mcp(
                codex_executable=str(stub),
                skip_handshake=True,
            )
            self.assertEqual(
                result.status,
                "installed",
                msg=f"expected install, got {result.status}: {result.messages}",
            )
            log = stub_log.read_text("utf-8")
            self.assertIn("mcp get puppetmaster", log)
            self.assertIn(
                f"mcp add puppetmaster -- {sys.executable} "
                + " ".join(mcp_server_args()),
                log,
                msg=f"unexpected codex args. full log:\n{log}",
            )

    def test_resolve_mcp_env_precedence_map_and_redaction(self):
        from puppetmaster.installers import McpEnvRequest, resolve_mcp_env
        from puppetmaster.redaction import clear_registered_secrets, redact_secrets

        with TemporaryDirectory() as tmp:
            clear_registered_secrets()
            env_file = Path(tmp) / "env.zsh"
            secret = "sk-" + "x" * 24
            env_file.write_text(
                f"export FOO=file\nSHARED=file\nOPENAI_API_KEY={secret}\n",
                encoding="utf-8",
            )
            env_file.chmod(0o600)
            try:
                resolved = resolve_mcp_env(
                    McpEnvRequest(
                        direct=("FOO=direct",),
                        inherit=("SHARED",),
                        env_files=(env_file,),
                        map_env=("CODEX_HOME=MY_CODEX_API_HOME",),
                    ),
                    existing_env={"FOO": "existing"},
                    source_env={
                        "SHARED": "inherited",
                        "MY_CODEX_API_HOME": "/tmp/api-codex",
                    },
                )
                self.assertTrue(resolved.ok, msg=resolved.errors)
                self.assertEqual(resolved.env["FOO"], "existing")
                self.assertEqual(resolved.env["SHARED"], "inherited")
                self.assertEqual(resolved.env["CODEX_HOME"], "/tmp/api-codex")
                self.assertNotIn(secret, redact_secrets(f"leaked {secret}") or "")
            finally:
                clear_registered_secrets()

    def test_env_file_permission_warning_and_missing_file_error(self):
        from puppetmaster.installers import McpEnvRequest, resolve_mcp_env

        with TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "env.zsh"
            env_file.write_text("export CODEX_HOME=/tmp/codex-api\n", encoding="utf-8")
            env_file.chmod(0o644)
            resolved = resolve_mcp_env(McpEnvRequest(env_files=(env_file,)))
            self.assertTrue(resolved.ok, msg=resolved.errors)
            self.assertEqual(resolved.env["CODEX_HOME"], "/tmp/codex-api")
            self.assertTrue(any("group/world readable" in m for m in resolved.messages))

            missing = resolve_mcp_env(McpEnvRequest(env_files=(Path(tmp) / "missing.env",)))
            self.assertFalse(missing.ok)
            self.assertTrue(any("env file not found" in e for e in missing.errors))

    @unittest.skipIf(
        sys.platform == "win32",
        "bash CLI stub is POSIX-only scaffolding; installer logic is OS-agnostic "
        "and covered on Linux + macOS",
    )
    def test_install_codex_env_file_uses_wrapper_without_raw_secret_in_outputs(self):
        from puppetmaster.installers import install_codex_mcp

        with TemporaryDirectory() as tmp:
            secret = "sk-" + "z" * 24
            env_file = Path(tmp) / "env.zsh"
            env_file.write_text(
                f"export OPENAI_API_KEY={secret}\nexport CODEX_HOME={Path(tmp) / 'api-home'}\n",
                encoding="utf-8",
            )
            env_file.chmod(0o600)
            codex_home = Path(tmp) / "codex"
            codex_home.mkdir()
            (codex_home / "config.toml").write_text(
                "[mcp_servers.puppetmaster]\n"
                f'command = "{sys.executable}"\n'
                'args = ["-m", "puppetmaster.mcp_server"]\n\n'
                "[mcp_servers.puppetmaster.env]\n"
                'LEGACY = "keep-me"\n',
                encoding="utf-8",
            )
            stub_log = Path(tmp) / "codex_calls.log"
            stub = Path(tmp) / "codex-stub"
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f'echo "$@" >> {stub_log}\n'
                'if [ "$1" = "mcp" ] && [ "$2" = "add" ] && [ "$3" = "--help" ]; then\n'
                '  echo "--env <KEY=VALUE>"\n'
                "  exit 0\n"
                "fi\n"
                'if [ "$1" = "mcp" ] && [ "$2" = "get" ]; then\n'
                '  echo "name: puppetmaster"\n'
                f'  echo "command: {sys.executable}"\n'
                '  echo "args: -m puppetmaster.mcp_server"\n'
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            wrapper = Path(tmp) / "codex-mcp-wrapper.py"
            managed_env = Path(tmp) / "codex-mcp.env.json"
            with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}, clear=False), \
                    patch("puppetmaster.installers._CODEX_WRAPPER_PATH", wrapper), \
                    patch("puppetmaster.installers._CODEX_MANAGED_ENV_PATH", managed_env):
                result = install_codex_mcp(
                    codex_executable=str(stub),
                    env_files=(env_file,),
                    skip_handshake=True,
                )
            self.assertEqual(result.status, "installed", msg=result.messages)
            self.assertTrue(wrapper.exists())
            self.assertTrue(managed_env.exists())
            self.assertEqual(managed_env.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(secret, wrapper.read_text("utf-8"))
            log = stub_log.read_text("utf-8")
            self.assertNotIn("--env", log)
            self.assertNotIn(secret, log)
            self.assertNotIn(secret, "\n".join(result.messages))
            managed = json.loads(managed_env.read_text("utf-8"))
            self.assertEqual(managed["LEGACY"], "keep-me")
            self.assertEqual(managed["OPENAI_API_KEY"], secret)

    def test_install_claude_reports_error_when_cli_missing(self):
        from puppetmaster.installers import install_claude_mcp

        result = install_claude_mcp(
            claude_executable="/nonexistent/claude-that-cannot-exist",
            skip_handshake=True,
        )
        self.assertEqual(result.status, "error")
        joined = " ".join(result.messages).lower()
        self.assertIn("not found", joined)

    @unittest.skipIf(
        sys.platform == "win32",
        "bash CLI stub is POSIX-only scaffolding; installer logic is OS-agnostic "
        "and covered on Linux + macOS",
    )
    def test_install_claude_invokes_mcp_add_user_scope_via_stub(self):
        """Stub the `claude` CLI and verify the user-scope `mcp add` argv."""
        from puppetmaster.installers import install_claude_mcp, mcp_server_args

        with TemporaryDirectory() as tmp:
            stub_log = Path(tmp) / "claude_calls.log"
            stub = Path(tmp) / "claude"
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f'echo "$@" >> {stub_log}\n'
                'if [ "$1" = "mcp" ] && [ "$2" = "get" ]; then\n'
                '  echo "No MCP server found with name: puppetmaster" >&2\n'
                "  exit 1\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            result = install_claude_mcp(
                claude_executable=str(stub),
                skip_handshake=True,
            )
            self.assertEqual(
                result.status,
                "installed",
                msg=f"expected install, got {result.status}: {result.messages}",
            )
            log = stub_log.read_text("utf-8")
            self.assertIn("mcp get puppetmaster", log)
            self.assertIn(
                f"mcp add --scope user puppetmaster -- {sys.executable} "
                + " ".join(mcp_server_args()),
                log,
                msg=f"unexpected claude args. full log:\n{log}",
            )


class InstallHermesMcpTests(unittest.TestCase):
    """Tests for :func:`install_hermes_mcp` / :func:`uninstall_hermes_mcp`.

    Hermes owns ``~/.hermes/config.yaml``; the installer edits it directly
    (idempotent, preserving every other key) rather than shelling out to the
    interactive ``hermes mcp add``. These tests target a tempdir config so the
    user's real ``~/.hermes`` is never touched.
    """

    def setUp(self):
        try:
            import yaml  # noqa: F401
        except Exception:
            self.skipTest("PyYAML not installed; install puppetmaster-ai[hermes]")

    def _load(self, path):
        import yaml

        return yaml.safe_load(path.read_text("utf-8"))

    def test_install_hermes_preserves_other_servers_and_keys(self):
        from puppetmaster.installers import install_hermes_mcp
        import yaml

        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.yaml"
            prior = {
                "model": {"default": "nous/hermes", "provider": "nous"},
                "mcp_servers": {
                    "navdata": {"url": "https://example.com/sse"},
                    "puppetmaster": {
                        "command": "python",
                        "args": ["-m", "puppetmaster.mcp_server"],
                        "env": {"PUPPETMASTER_STATE_DIR": "/keep/me"},
                        "tools": {"include": ["puppetmaster_doctor"]},
                    },
                },
            }
            target.write_text(yaml.safe_dump(prior, sort_keys=False), encoding="utf-8")
            result = install_hermes_mcp(
                target_path=target,
                python_executable=sys.executable,
                skip_handshake=True,
            )
            self.assertEqual(result.status, "installed")
            data = self._load(target)
            self.assertEqual(data["model"]["default"], "nous/hermes")
            self.assertEqual(
                data["mcp_servers"]["navdata"]["url"],
                "https://example.com/sse",
                msg="install must not touch unrelated MCP servers",
            )
            entry = data["mcp_servers"]["puppetmaster"]
            self.assertEqual(entry["command"], sys.executable)
            self.assertEqual(
                entry["env"]["PUPPETMASTER_STATE_DIR"],
                "/keep/me",
                msg="install must preserve user-set env keys",
            )
            self.assertEqual(
                entry["tools"]["include"],
                ["puppetmaster_doctor"],
                msg="install must preserve a user's tool-include filter",
            )


class InstallHermesSkillTests(unittest.TestCase):
    """Tests for :func:`install_hermes_skill` — shipping the bundled Puppetmaster
    skill into Hermes' skills dir so a fresh `pip install` has procedural
    knowledge, not just the per-turn hook nudge."""

    def test_install_skill_does_not_clobber_customized_without_force(self):
        from puppetmaster.installers import install_hermes_skill

        with TemporaryDirectory() as tmp:
            skills = Path(tmp)
            target = skills / "autonomous-ai-agents" / "puppetmaster"
            target.mkdir(parents=True)
            (target / "SKILL.md").write_text("# my customized skill\n", encoding="utf-8")
            out = install_hermes_skill(skills_dir=skills)
            self.assertEqual(out.status, "skipped")
            # The user's content is preserved.
            self.assertIn(
                "customized", (target / "SKILL.md").read_text(encoding="utf-8")
            )
            # ...until they opt in with force.
            forced = install_hermes_skill(skills_dir=skills, force=True)
            self.assertEqual(forced.status, "updated")
            self.assertIn(
                "name: puppetmaster",
                (target / "SKILL.md").read_text(encoding="utf-8"),
            )

    def test_install_skill_dry_run_writes_nothing(self):
        from puppetmaster.installers import install_hermes_skill

        with TemporaryDirectory() as tmp:
            skills = Path(tmp)
            out = install_hermes_skill(skills_dir=skills, dry_run=True)
            self.assertEqual(out.status, "would_install")
            self.assertFalse(
                (skills / "autonomous-ai-agents" / "puppetmaster").exists()
            )

class PromoteSkillCandidateTests(unittest.TestCase):
    """Tests for the candidate→live-skill promotion half of the learn flywheel.

    Promotion must be explicit and non-destructive — the plugin never
    auto-promotes, and a human-invoked promote must not silently clobber a
    customized live skill.
    """

    def _write_candidate(self, candidates_dir, dir_name, *, body="# learned\n", meta=None):
        import json as _json

        target = candidates_dir / dir_name
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text(body, encoding="utf-8")
        if meta is not None:
            (target / "candidate.json").write_text(
                _json.dumps(meta), encoding="utf-8"
            )
        return target

    def test_promote_by_slug_writes_live_skill(self):
        from puppetmaster.installers import promote_skill_candidate

        with TemporaryDirectory() as tmp:
            cands = Path(tmp) / "skills-candidates"
            skills = Path(tmp) / "skills"
            self._write_candidate(
                cands, "20260624-fix-the-thing", meta={"job_id": "job_abc"}
            )
            out = promote_skill_candidate(
                "fix-the-thing", candidates_dir=cands, skills_dir=skills
            )
            self.assertEqual(out.status, "promoted")
            live = skills / "fix-the-thing" / "SKILL.md"
            self.assertTrue(live.is_file())
            # Provenance is preserved out-of-band, not as part of the live skill.
            self.assertTrue((skills / "fix-the-thing" / ".promoted-from.json").is_file())
            # The candidate is left in place (non-destructive).
            self.assertTrue((cands / "20260624-fix-the-thing" / "SKILL.md").is_file())

    def test_promote_is_idempotent_then_blocks_on_diff(self):
        from puppetmaster.installers import promote_skill_candidate

        with TemporaryDirectory() as tmp:
            cands = Path(tmp) / "skills-candidates"
            skills = Path(tmp) / "skills"
            self._write_candidate(cands, "20260624-thing", body="# v1\n")
            first = promote_skill_candidate("thing", candidates_dir=cands, skills_dir=skills)
            self.assertEqual(first.status, "promoted")
            again = promote_skill_candidate("thing", candidates_dir=cands, skills_dir=skills)
            self.assertEqual(again.status, "unchanged")
            # A user hand-edits the live skill; promotion must not clobber it.
            (skills / "thing" / "SKILL.md").write_text("# hand edited\n", encoding="utf-8")
            blocked = promote_skill_candidate("thing", candidates_dir=cands, skills_dir=skills)
            self.assertEqual(blocked.status, "skipped")
            self.assertIn("hand edited", (skills / "thing" / "SKILL.md").read_text())
            forced = promote_skill_candidate(
                "thing", candidates_dir=cands, skills_dir=skills, force=True
            )
            self.assertEqual(forced.status, "promoted")
            self.assertIn("# v1", (skills / "thing" / "SKILL.md").read_text())

    def test_promote_unknown_slug_is_not_found(self):
        from puppetmaster.installers import promote_skill_candidate

        with TemporaryDirectory() as tmp:
            cands = Path(tmp) / "skills-candidates"
            skills = Path(tmp) / "skills"
            self._write_candidate(cands, "20260624-real-one")
            out = promote_skill_candidate(
                "does-not-exist", candidates_dir=cands, skills_dir=skills
            )
            self.assertEqual(out.status, "not_found")
            self.assertIn("real-one", out.reason)

    def test_promote_ambiguous_slug_requires_dir_name(self):
        from puppetmaster.installers import promote_skill_candidate

        with TemporaryDirectory() as tmp:
            cands = Path(tmp) / "skills-candidates"
            skills = Path(tmp) / "skills"
            self._write_candidate(cands, "20260101-dup")
            self._write_candidate(cands, "20260624-dup")
            out = promote_skill_candidate("dup", candidates_dir=cands, skills_dir=skills)
            self.assertEqual(out.status, "ambiguous")
            # The exact directory name disambiguates.
            exact = promote_skill_candidate(
                "20260624-dup", candidates_dir=cands, skills_dir=skills
            )
            self.assertEqual(exact.status, "promoted")

    def test_promote_dry_run_writes_nothing(self):
        from puppetmaster.installers import promote_skill_candidate

        with TemporaryDirectory() as tmp:
            cands = Path(tmp) / "skills-candidates"
            skills = Path(tmp) / "skills"
            self._write_candidate(cands, "20260624-thing")
            out = promote_skill_candidate(
                "thing", candidates_dir=cands, skills_dir=skills, dry_run=True
            )
            self.assertEqual(out.status, "would_promote")
            self.assertFalse((skills / "thing").exists())

class HermesSkillInjectionTests(unittest.TestCase):
    """Tests for the skill -> worker return leg of the learn flywheel.

    The load-bearing pieces — selection, the per-turn TOKEN budget cap, and
    persona-isolation — are asserted STRUCTURALLY (on the constructed
    prompt/command), never on model behavior. See
    docs/specs/hermes-skill-injection.md.
    """

    def _write_skill(self, skills_dir, slug, *, description, body):
        target = skills_dir / slug
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text(
            f"---\nname: {slug}\ndescription: {description}\n---\n\n{body}\n",
            encoding="utf-8",
        )
        return target

    def test_discover_parses_frontmatter_and_strips_body(self):
        from puppetmaster.skill_injection import discover_hermes_skills

        with TemporaryDirectory() as tmp:
            skills = Path(tmp)
            self._write_skill(
                skills, "release-notes",
                description="Generate release notes from a git range",
                body="# Release notes\nUse git log to summarize commits.",
            )
            found = discover_hermes_skills(skills_dir=skills)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].name, "release-notes")
            self.assertIn("git range", found[0].description)
            self.assertIn("Use git log", found[0].body)
            # Frontmatter is stripped from the injected body.
            self.assertNotIn("description:", found[0].body)

    def test_rae_empty_instruction_selects_nothing(self):
        from puppetmaster.skill_injection import SkillDoc, select_skills_for_task

        skill = SkillDoc(
            "release-notes",
            "Generate release notes from a git range",
            "Use git log.",
            "/x/rn",
        )
        for instruction in ("", "   ", "\n", "the and or"):
            self.assertEqual(
                select_skills_for_task(instruction, [skill], token_budget=2000),
                [],
            )

    def test_persona_isolation_holds_structurally(self):
        # KEYSTONE: assert on the constructed prompt + command, not on tone.
        from puppetmaster.adapters import build_hermes_chat_command, prompt_with_skills
        from puppetmaster.models import Task

        task = Task(
            job_id="job_x", role="explore", instruction="ship release notes",
            payload={
                "injected_skills": [
                    {"name": "release-notes", "body": "SKILL_BODY_MARKER use git log"}
                ]
            },
        )
        prompt = prompt_with_skills("BASE PROMPT", task)
        # Skill bodies present...
        self.assertIn("SKILL_BODY_MARKER", prompt)
        # ...persona / rules layer absent (we never read SOUL.md / AGENTS.md).
        for forbidden in ("SOUL.md", "AGENTS.md", "calibrated honesty"):
            self.assertNotIn(forbidden, prompt)
        # --ignore-rules stays set: the persona/rules layer remains suppressed.
        command = build_hermes_chat_command(prompt=prompt)
        self.assertIn("--ignore-rules", command)
        # The worker's access surface is unchanged — the default toolsets never
        # grant skills / memory / session_search (those would re-open isolation).
        from puppetmaster.adapters import (
            DEFAULT_HERMES_ANALYZE_TOOLSETS,
            DEFAULT_HERMES_IMPLEMENT_TOOLSETS,
        )

        for toolset in (DEFAULT_HERMES_IMPLEMENT_TOOLSETS, DEFAULT_HERMES_ANALYZE_TOOLSETS):
            self.assertNotIn("skills", toolset)
            self.assertNotIn("memory", toolset)
            self.assertNotIn("session_search", toolset)

    def test_orchestrator_injects_and_bumps_estimated_tokens_in(self):
        from puppetmaster.router import estimate_tokens_in, signals_from_worker_spec

        with TemporaryDirectory() as tmp:
            # HERMES_HOME points directly at the hermes home, so skills live at
            # $HERMES_HOME/skills (see installers.hermes_skills_dir).
            home = Path(tmp) / "home"
            self._write_skill(
                home / "skills", "release-notes",
                description="release notes from a git range",
                body="USE GIT LOG to summarize commits into notes",
            )
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            orch = Orchestrator(store)
            job = store.create_job("g")
            spec = WorkerSpec(
                role="explore",
                instruction="write release notes for this git range",
                payload={"inject_skills": True},
            )
            base = estimate_tokens_in(signals_from_worker_spec(spec))
            with patch.dict(os.environ, {"HERMES_HOME": str(home)}, clear=False):
                out = orch._with_injected_skills(job, [spec])
            payload = out[0].payload
            self.assertIn("injected_skills", payload)
            # Stored as a LIST so it is not counted in routing's payload_size_chars.
            self.assertIsInstance(payload["injected_skills"], list)
            # Cost-honest bump: estimated_tokens_in = base + packet (read by the
            # router for both chosen-cost and baseline, keeping the receipt honest).
            self.assertGreater(payload["estimated_tokens_in"], base)
            events = {e["event"] for e in store.read_events(job.id)}
            self.assertIn("skills.injected", events)

    def test_orchestrator_emits_none_discovered_when_enabled_but_empty(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp) / "empty-home"
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            orch = Orchestrator(store)
            job = store.create_job("g")
            spec = WorkerSpec(
                role="explore", instruction="do something",
                payload={"inject_skills": True},
            )
            with patch.dict(os.environ, {"HERMES_HOME": str(home)}, clear=False):
                out = orch._with_injected_skills(job, [spec])
            # Observable failure, not a silent no-op.
            self.assertNotIn("injected_skills", out[0].payload)
            events = {e["event"] for e in store.read_events(job.id)}
            self.assertIn("skills.none_discovered", events)
            from puppetmaster.adapters import prompt_with_skills
            from puppetmaster.models import Task

            task = Task(
                job_id=job.id,
                role=out[0].role,
                instruction=out[0].instruction,
                payload=dict(out[0].payload or {}),
            )
            self.assertEqual(prompt_with_skills("BASE", task), "BASE")


class InstallHermesPluginTests(unittest.TestCase):
    """Tests for :func:`install_hermes_plugin` — shipping the bundled
    puppetmaster-learn plugin into Hermes' plugins dir so the auto-/learn
    flywheel is present after a fresh `pip install`."""

    def test_install_plugin_idempotent(self):
        from puppetmaster.installers import install_hermes_plugin

        with TemporaryDirectory() as tmp:
            plugins = Path(tmp)
            install_hermes_plugin(plugins_dir=plugins)
            again = install_hermes_plugin(plugins_dir=plugins)
            self.assertEqual(again.status, "unchanged")


class PuppetmasterLearnPluginTests(unittest.TestCase):
    """Tests for the bundled plugin's pure helpers. The plugin is not importable
    as a normal package (its dir name has a hyphen and must not import
    puppetmaster), so we load it by file path via importlib."""

    @staticmethod
    def _load_plugin_module():
        import importlib.util

        from puppetmaster.installers import bundled_plugin_dir

        src = bundled_plugin_dir()
        assert src is not None, "bundled plugin must be packaged"
        spec = importlib.util.spec_from_file_location(
            "puppetmaster_learn_under_test", src / "__init__.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_write_candidate_writes_files_and_is_idempotent(self):
        mod = self._load_plugin_module()
        job = {
            "id": "job-xyz789",
            "goal": "Add structured logging to the ingest pipeline",
            "findings": [{"title": "Logs had no request id"}],
            "cwd": "/tmp/project",
        }
        candidate = mod.build_skill_candidate(job)

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            path = mod._write_candidate(
                candidate["slug"], candidate["skill_md"], candidate["meta"], home=home
            )
            self.assertIsNotNone(path)
            written = Path(path)
            self.assertTrue((written / "SKILL.md").is_file())
            self.assertTrue((written / "candidate.json").is_file())
            recorded = json.loads((written / "candidate.json").read_text(encoding="utf-8"))
            self.assertEqual(recorded["job_id"], "job-xyz789")

            # Second call for the same job_id is a no-op (idempotent).
            again = mod._write_candidate(
                candidate["slug"], candidate["skill_md"], candidate["meta"], home=home
            )
            self.assertIsNone(again)
            dirs = [p for p in (home / "skills-candidates").iterdir() if p.is_dir()]
            self.assertEqual(len(dirs), 1)

            # Another job with the same goal on the same day gets its own folder.
            other = dict(candidate["meta"], job_id="job-second1")
            second = mod._write_candidate(candidate["slug"], candidate["skill_md"], other, home=home)
            self.assertEqual(Path(second).name, f"{written.name}-bsecond1")
            self.assertEqual(json.loads((written / "candidate.json").read_text(encoding="utf-8"))["job_id"],
                             "job-xyz789")

    def _fake_cli(self, mod, *, completed_at, finding_count=2, patch_emitted=False, status="complete"):
        """Patch the plugin's CLI calls with canned `last` / `status` / `artifacts` output."""
        responses = {
            "last": {"job_id": "job_fake1", "status": status, "finding_count": finding_count},
            "status": {
                "job": {"goal": "Audit the retry path. Then fix it.", "completed_at": completed_at},
                "outcome": {"patch_artifact_emitted": patch_emitted},
            },
            "artifacts": [
                {"type": "routing", "payload": {}},
                {"type": "finding", "payload": {"claim": "Two bugs.", "report": "Two bugs.\n```json\n" + json.dumps(
                    {"artifacts": [{"kind": "FINDING", "title": "retry ignored jitter", "body": "**Location**: net.py:7"},
                                   {"kind": "VERIFICATION", "title": "read net.py"},
                                   {"name": "FINDINGS", "content": [{"summary": "timeout never reset",
                                                                     "file": "net.py", "line": 9}]}]}) + "\n```"}},
                {"type": "finding", "payload": {"claim": "{", "report": "```json\n" + json.dumps(
                    {"artifacts": [{"kind": "findings", "body": {"findings": [
                        {"title": "lock held across await", "file": "pool.py", "line": 3, "severity": "high"}]}}]})
                    + "\n```"}},
                {"type": "finding", "payload": {"claim": "{"}},
                {"type": "finding", "payload": {"claim": "Cache key drops the tenant.", "file": "cache.py", "line": 4,
                                                "description": "Two tenants share one entry.", "fix": "Key on tenant."}},
            ],
        }
        calls = []

        def run(argv, **kwargs):
            verb = argv[1]
            calls.append(verb)
            body = responses[verb]
            stdout = body if isinstance(body, str) else json.dumps(body)
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

        return calls, patch.multiple(
            mod,
            _puppetmaster_command=MagicMock(return_value=["puppetmaster"]),
            subprocess=MagicMock(run=run, DEVNULL=subprocess.DEVNULL,
                                 TimeoutExpired=subprocess.TimeoutExpired),
        )

    def test_distill_writes_one_candidate_per_durable_job(self):
        from datetime import datetime, timezone

        mod = self._load_plugin_module()
        calls, patched = self._fake_cli(mod, completed_at=datetime.now(timezone.utc).isoformat())
        with TemporaryDirectory() as tmp, patched, patch.object(
            mod, "_hermes_home", return_value=Path(tmp)
        ):
            path = mod.distill_latest_job(tmp, since=time.time() - 60)
            self.assertIsNotNone(path)
            skill_md = (Path(path) / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn('description: "Audit the retry path"', skill_md)
            self.assertIn("1. **retry ignored jitter**\n   **Location**: net.py:7", skill_md)
            self.assertIn("2. **timeout never reset** (`net.py:9`)", skill_md)
            self.assertIn("3. **lock held across await** (`pool.py:3`, high)", skill_md)
            self.assertIn("4. **Cache key drops the tenant.** (`cache.py:4`)\n   Two tenants share one entry.\n"
                          "   Fix: Key on tenant.", skill_md)
            self.assertNotIn("**{**", skill_md)
            self.assertNotIn("read net.py", skill_md)
            self.assertEqual(calls, ["last", "status", "artifacts"])
            # The same job a second time stops after `last` and writes nothing.
            self.assertIsNone(mod.distill_latest_job(tmp, since=time.time() - 60))
            self.assertEqual(calls[3:], ["last"])

    def test_finalize_uses_the_session_row_not_the_gateway_cwd(self):
        # A Hermes gateway finalizes many sessions; its own cwd is not the session's.
        import types

        mod = self._load_plugin_module()
        with TemporaryDirectory() as project:
            rows = {"s1": {"cwd": project, "started_at": 1794428360.5}, "gone": {"cwd": "/no/such/dir"}}

            class FakeSessionDB:
                closed = 0

                def __init__(self, read_only=False):
                    assert read_only

                def get_session(self, sid):
                    return rows.get(sid)

                def close(self):
                    FakeSessionDB.closed += 1

            state = types.ModuleType("hermes_state")
            state.SessionDB = FakeSessionDB
            with patch.dict(sys.modules, {"hermes_state": state}), \
                    patch.object(mod, "distill_latest_job", return_value=None) as d:
                mod._on_session_finalize(session_id="s1", platform="cli")
                self.assertEqual(d.call_args.args[0], project)
                self.assertEqual(d.call_args.kwargs["since"], 1794428360.5)
                mod._on_session_finalize(session_id="gone", platform="cli")
                self.assertEqual(d.call_args.args[0], os.environ.get("TERMINAL_CWD") or os.getcwd())
                self.assertNotEqual(d.call_args.kwargs["since"], 1794428360.5)
            self.assertEqual(FakeSessionDB.closed, 2)
        with patch.dict(sys.modules, {"hermes_state": None}):
            self.assertEqual(mod._session_scope("s1", 5.0)[1], 5.0)

    def test_finalize_returns_notice_and_moves_the_session_window(self):
        mod = self._load_plugin_module()
        with patch.object(mod, "_session_row", return_value={}):
            with patch.object(mod, "distill_latest_job", return_value="/h/skills-candidates/20261111-x"), \
                    patch.object(mod.time, "time", return_value=100.0):
                notice = mod._on_session_finalize(session_id="s1", platform="cli")
            self.assertIn("promote-candidate 20261111-x", notice)
            with patch.object(mod, "distill_latest_job", return_value=None) as d, \
                    patch.object(mod.time, "time", return_value=200.0):
                self.assertIsNone(mod._on_session_finalize(session_id="s2", platform="cli"))
            self.assertEqual(d.call_args.kwargs["since"], 100.0)
            with patch.object(mod, "distill_latest_job", side_effect=RuntimeError("boom")):
                self.assertIsNone(mod._on_session_finalize(session_id="s3", platform="cli"))

    def test_cli_child_gets_no_provider_keys(self):
        mod = self._load_plugin_module()
        parent = {"OPENAI_API_KEY": "sk-openai", "ANTHROPIC_API_KEY": "sk-ant", "OPENROUTER_API_KEY": "sk-or",
                  "PUPPETMASTER_STATE_DIR": "/pm/state", "PATH": os.environ.get("PATH", "/usr/bin")}
        completed = subprocess.CompletedProcess(["puppetmaster"], 0, stdout='{"job_id": "j1"}', stderr="")
        with patch.dict(os.environ, parent), patch.object(mod.subprocess, "run", return_value=completed) as run:
            self.assertEqual(mod._run_json(["puppetmaster"], ".", ["last", "--json"]), {"job_id": "j1"})
        env = run.call_args.kwargs["env"]
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
            self.assertNotIn(key, env)
        self.assertEqual(env["PATH"], parent["PATH"])
        self.assertEqual(env["PUPPETMASTER_STATE_DIR"], "/pm/state")

    def test_puppetmaster_command_skips_a_missing_mcp_interpreter(self):
        import types

        from puppetmaster.installers import build_hermes_mcp_entry

        mod = self._load_plugin_module()
        with TemporaryDirectory() as tmp:
            python = Path(tmp) / "python"
            python.write_text("", encoding="utf-8")
            entries = {
                "missing": {"command": str(Path(tmp) / "gone" / "python"), "args": ["-m", "puppetmaster", "mcp"]},
                "present": {"command": str(python), "args": ["-m", "puppetmaster", "mcp"]},
                # The entry that `puppetmaster setup` writes for Hermes.
                "setup": build_hermes_mcp_entry(str(python)),
            }
            for label, entry in entries.items():
                config = types.ModuleType("hermes_cli.config")
                config.load_config_readonly = lambda entry=entry: {"mcp_servers": {"puppetmaster": entry}}
                with self.subTest(label), patch.object(mod.shutil, "which", return_value=None), \
                        patch.dict(sys.modules, {"hermes_cli": types.ModuleType("hermes_cli"),
                                                      "hermes_cli.config": config}):
                    expected = None if label == "missing" else [str(python), "-c", mod._MODULE_START]
                    self.assertEqual(mod._puppetmaster_command(), expected)

class EnableHermesLearnPluginTests(unittest.TestCase):
    """`puppetmaster setup` turns the learn flywheel on through Hermes' own plugin switch."""

    def test_enable_runs_hermes_plugins_enable(self):
        from puppetmaster.cli import commands_install as ci

        self.assertTrue(ci._enable_hermes_learn_plugin(dry_run=True)[0])
        with patch.object(ci.shutil, "which", return_value=None):
            ok, detail = ci._enable_hermes_learn_plugin(dry_run=False)
        self.assertFalse(ok)
        self.assertIn("hermes plugins enable puppetmaster-learn", detail)
        done = subprocess.CompletedProcess([], 0, stdout="enabled", stderr="")
        with patch.object(ci.shutil, "which", return_value="/bin/hermes"), \
                patch.object(ci.subprocess, "run", return_value=done) as run:
            self.assertTrue(ci._enable_hermes_learn_plugin(dry_run=False)[0])
        self.assertEqual(run.call_args.args[0], ["/bin/hermes", "plugins", "enable", "puppetmaster-learn"])


class HermesRegistryCredentialTests(unittest.TestCase):
    """Credential-aware filtering of the curated Hermes catalog.

    The router must never seed a Hermes model whose provider has no usable
    credential, or it will confidently route a worker to a guaranteed runtime
    failure. These tests isolate ``$HOME`` (so the developer's real
    ``~/.hermes`` never leaks in) and the process environment.
    """

    def _isolated(self, tmp, env):
        """Patch ``Path.home`` to a tempdir and replace os.environ with ``env``."""
        from pathlib import Path as _P

        return (
            patch("puppetmaster.adapters.Path.home", return_value=_P(tmp)),
            patch.dict(os.environ, env, clear=True),
        )

    def test_oauth_providers_counted(self):
        from puppetmaster.adapters import available_hermes_providers

        with TemporaryDirectory() as tmp:
            hermes_dir = Path(tmp) / ".hermes"
            hermes_dir.mkdir()
            (hermes_dir / "auth.json").write_text(
                json.dumps({"providers": {"nous": {"token": "x"}}}), encoding="utf-8"
            )
            home_patch, env_patch = self._isolated(tmp, {})
            with home_patch, env_patch:
                self.assertEqual(available_hermes_providers(), {"nous"})

    def test_merge_reports_skipped_models(self):
        from puppetmaster.static_catalog import merge_curated_into_registry

        merged, report = merge_curated_into_registry(
            "hermes", "api", [], allowed_providers={"gemini"}
        )
        seeded = {s.adapter_model_name for s in merged if s.adapter == "hermes"}
        self.assertIn("gemini-2.5-flash", seeded)
        self.assertNotIn("gpt-5", seeded)
        skipped_models = {s["model"] for s in report["skipped"]}
        self.assertIn("gpt-5", skipped_models)
        self.assertIn("claude-sonnet-4-5", skipped_models)
        providers = {s["provider"] for s in report["skipped"]}
        self.assertEqual(providers, {"openai-api", "anthropic"})


class InstallRulesTests(unittest.TestCase):
    """Tests for :mod:`puppetmaster.rules`.

    These tests exercise the merge-block protocol (the only nontrivial
    part of the rule installer) without touching the user's real
    ``~/.cursor``, ``~/.codex``, or ``~/.claude`` directories by
    targeting a tempdir cwd and explicitly listing targets.
    """

    def test_install_rules_unfiltered_default_still_writes_cursor_in_git_repo(self):
        """enabled_adapters=None (standalone install-rules) preserves behavior."""
        from puppetmaster.rules import install_rules

        with TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            (cwd / ".git").mkdir()
            result = install_rules(cwd=cwd)
            self.assertTrue((cwd / ".cursor" / "rules" / "puppetmaster.mdc").is_file())

    def test_install_rules_dry_run_writes_nothing(self):
        from puppetmaster.rules import install_rules

        with TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            result = install_rules(cwd=cwd, targets=["cursor", "agents"], dry_run=True)
            self.assertEqual(result.overall_status, "would_install")
            self.assertFalse((cwd / ".cursor" / "rules" / "puppetmaster.mdc").exists())
            self.assertFalse((cwd / "AGENTS.md").exists())

    def test_install_rules_idempotent_on_rerun(self):
        from puppetmaster.rules import install_rules

        with TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            install_rules(cwd=cwd, targets=["cursor", "agents"])
            agents_mtime = (cwd / "AGENTS.md").stat().st_mtime_ns
            mdc_mtime = (cwd / ".cursor" / "rules" / "puppetmaster.mdc").stat().st_mtime_ns
            time.sleep(0.01)
            result = install_rules(cwd=cwd, targets=["cursor", "agents"])
            self.assertEqual(result.overall_status, "unchanged")
            self.assertEqual(
                (cwd / "AGENTS.md").stat().st_mtime_ns,
                agents_mtime,
                msg="unchanged run must not rewrite AGENTS.md",
            )
            self.assertEqual(
                (cwd / ".cursor" / "rules" / "puppetmaster.mdc").stat().st_mtime_ns,
                mdc_mtime,
                msg="unchanged run must not rewrite .mdc",
            )

    def test_install_rules_preserves_unrelated_user_content_on_rerun(self):
        from puppetmaster.rules import install_rules

        with TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            install_rules(cwd=cwd, targets=["agents"])
            agents_path = cwd / "AGENTS.md"
            existing = agents_path.read_text("utf-8")
            agents_path.write_text(
                "# User wrote this AFTER puppetmaster installed\n\n"
                + existing
                + "\n# Trailing user content too\n",
                encoding="utf-8",
            )
            result = install_rules(cwd=cwd, targets=["agents"], force=True)
            self.assertIn(result.overall_status, {"installed", "unchanged"})
            final = agents_path.read_text("utf-8")
            self.assertIn("# User wrote this AFTER puppetmaster installed", final)
            self.assertIn("# Trailing user content too", final)
            self.assertIn("puppetmaster:rules:begin", final)
            self.assertEqual(
                final.count("puppetmaster:rules:begin"),
                1,
                msg="force-rerun must not duplicate the puppetmaster block",
            )

    def test_install_rules_hermes_idempotent_on_rerun(self):
        from puppetmaster.rules import install_rules, hermes_soul_path

        with TemporaryDirectory() as home_tmp:
            with patch.dict(os.environ, {"HERMES_HOME": home_tmp}):
                soul = hermes_soul_path()
                install_rules(targets=["hermes_global"])
                result = install_rules(targets=["hermes_global"])
                self.assertEqual(result.outcomes[0].status, "unchanged")
                self.assertEqual(
                    soul.read_text(encoding="utf-8").count("puppetmaster:rules:begin"),
                    1,
                    msg="re-run must not duplicate the Hermes block",
                )

    def test_install_rules_auto_detects_hermes_with_global(self):
        """--global picks up hermes_global when ~/.hermes exists (HERMES_HOME).

        ``enabled_adapters`` is pinned to ``{"hermes"}`` so the run stays
        hermetic — it must not touch the host's real ~/.codex / ~/.claude.
        """
        from puppetmaster.rules import install_rules

        with TemporaryDirectory() as home_tmp, TemporaryDirectory() as work_tmp:
            with patch.dict(os.environ, {"HERMES_HOME": home_tmp}):
                result = install_rules(
                    cwd=Path(work_tmp),
                    install_global=True,
                    enabled_adapters={"hermes"},
                )
                targets = {o.target for o in result.outcomes}
                self.assertIn("hermes_global", targets)
                self.assertNotIn("codex_global", targets)
                self.assertNotIn("claude_global", targets)

    def test_uninstall_rules_strips_hermes_block_preserving_content(self):
        from puppetmaster.rules import install_rules, uninstall_rules, hermes_soul_path

        with TemporaryDirectory() as home_tmp:
            with patch.dict(os.environ, {"HERMES_HOME": home_tmp}):
                soul = hermes_soul_path()
                soul.write_text("# Persona\nkeep me\n", encoding="utf-8")
                install_rules(targets=["hermes_global"])
                result = uninstall_rules(targets=["hermes_global"])
                self.assertEqual(result.outcomes[0].status, "removed")
                text = soul.read_text(encoding="utf-8")
                self.assertIn("# Persona", text)
                self.assertIn("keep me", text)
                self.assertNotIn("puppetmaster:rules:begin", text)


class ModelBillingFieldTests(unittest.TestCase):

    def test_billing_survives_json_round_trip_and_drops_default(self) -> None:
        from puppetmaster.model_registry import (
            ModelSpec,
            load_registry,
            save_registry,
        )

        specs = [
            ModelSpec(id="a", adapter="cursor", adapter_model_name="x", billing="plan"),
            ModelSpec(id="b", adapter="openai", adapter_model_name="y", billing="api"),
            ModelSpec(id="c", adapter="claude-code", adapter_model_name="z"),
        ]
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            save_registry(specs, path)
            raw = path.read_text(encoding="utf-8")
            # default "unknown" should be dropped from the serialized form.
            self.assertNotIn('"billing": "unknown"', raw)
            self.assertIn('"billing": "plan"', raw)

            loaded = {s.id: s for s in load_registry(path)}
            self.assertEqual(loaded["a"].billing, "plan")
            self.assertEqual(loaded["b"].billing, "api")
            self.assertEqual(loaded["c"].billing, "unknown")


class BillingAwareRoutingTests(unittest.TestCase):
    def _mixed_registry(self):
        from puppetmaster.model_registry import ModelSpec

        # A plan-billed model and an api-billed model at the SAME capability and
        # the same cost. prefer_plan_billed should break the tie toward plan.
        return [
            ModelSpec(
                id="plan-mid",
                adapter="cursor",
                adapter_model_name="plan-v1",
                capability_score=80,
                input_per_mtok_usd=0.0,
                output_per_mtok_usd=0.0,
                billing="plan",
                tags=["balanced"],
            ),
            ModelSpec(
                id="api-mid",
                adapter="openai",
                adapter_model_name="api-v1",
                capability_score=80,
                input_per_mtok_usd=0.0,
                output_per_mtok_usd=0.0,
                billing="api",
                tags=["balanced"],
            ),
        ]

    def test_prefer_plan_billed_off_falls_back_to_capability_tiebreak(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        signal = TaskSignals(
            instruction="implement a feature",
            role="implement",
            explicit_min_capability=78,
            prefer_plan_billed=False,
        )
        # With no plan preference and equal cost+capability, the tie falls to the
        # first by capability ordering; both are valid, but plan must NOT be forced.
        decision = route_task(signal, self._mixed_registry(), policy="balanced")
        self.assertIn(decision.model.id, {"plan-mid", "api-mid"})

    def test_allow_api_billing_false_blocks_api_models(self) -> None:
        from puppetmaster.model_registry import ModelSpec
        from puppetmaster.router import NoEligibleModelError, TaskSignals, route_task

        # Registry has ONLY api-billed models; plan-only must refuse rather than
        # silently spend out-of-pocket.
        api_only = [
            ModelSpec(
                id="api-frontier",
                adapter="openai",
                adapter_model_name="api-v1",
                capability_score=96,
                input_per_mtok_usd=5.0,
                output_per_mtok_usd=30.0,
                billing="api",
            )
        ]
        signal = TaskSignals(
            instruction="hard audit",
            role="audit",
            allow_api_billing=False,
        )
        with self.assertRaises(NoEligibleModelError):
            route_task(signal, api_only, policy="balanced")


class RegistryReconciliationTests(unittest.TestCase):

    def test_reconcile_detection_exception_keeps_spec(self) -> None:
        from puppetmaster.model_registry import ModelSpec
        from puppetmaster.platform_billing import reconcile_registry

        specs = [
            ModelSpec(
                id="cursor/composer",
                adapter="cursor",
                adapter_model_name="composer",
                billing="plan",
            )
        ]

        def detect(adapter: str):
            raise RuntimeError("probe failed")

        result = reconcile_registry(specs, detect=detect)
        self.assertEqual(len(result.specs), 1)
        self.assertEqual(result.specs[0].id, "cursor/composer")
        self.assertEqual(result.dropped, [])


class AutoRoutingReconciliationTests(unittest.TestCase):
    def test_apply_auto_routing_reconciles_registry_and_audits_drops(self) -> None:
        from puppetmaster.model_registry import ModelSpec, save_registry
        from puppetmaster.models import ArtifactType
        from puppetmaster.orchestrator import Orchestrator
        from puppetmaster.platform_billing import BillingStatus
        from puppetmaster.store_factory import create_store
        from puppetmaster.workers import WorkerSpec

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(
                [
                    ModelSpec(
                        id="cursor/composer",
                        adapter="cursor",
                        adapter_model_name="composer",
                        capability_score=82,
                        billing="plan",
                    ),
                    ModelSpec(
                        id="claude-code/opus",
                        adapter="claude-code",
                        adapter_model_name="opus",
                        capability_score=82,
                        input_per_mtok_usd=5.0,
                        output_per_mtok_usd=25.0,
                        billing="unknown",
                    ),
                ],
                registry_path,
            )
            state_dir = Path(tmp) / ".puppetmaster"
            store = create_store("file", state_dir)
            store.init()
            orchestrator = Orchestrator(store)
            job = store.create_job("reconcile routing")

            def detect(adapter: str) -> BillingStatus:
                if adapter == "cursor":
                    return BillingStatus(
                        adapter=adapter,
                        billing="unknown",
                        healthy=False,
                        detail="CURSOR_API_KEY is not set",
                        evidence=[],
                    )
                return BillingStatus(
                    adapter=adapter,
                    billing="plan",
                    healthy=True,
                    detail="oauth",
                    evidence=[],
                )

            spec = WorkerSpec(
                role="implement",
                instruction="implement a feature",
                adapter="local",
                payload={
                    "auto_route": True,
                    "registry_path": str(registry_path),
                    "routing_policy": "balanced",
                },
                depends_on_roles=[],
            )

            with patch(
                "puppetmaster.platform_billing.detect_adapter_billing_cached",
                side_effect=detect,
            ):
                tasks = orchestrator._create_tasks(job, [spec])

            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0].adapter, "claude-code")
            self.assertEqual(tasks[0].payload.get("router_model_id"), "claude-code/opus")

            events = store.read_events(job.id)
            reconciled = [
                e for e in events if e.get("event") == "router.registry_reconciled"
            ]
            self.assertEqual(len(reconciled), 1)
            self.assertEqual(len(reconciled[0]["payload"]["dropped"]), 1)

            routing = [
                a
                for a in store.list_artifacts(job.id)
                if a.type == ArtifactType.ROUTING
            ]
            self.assertEqual(len(routing), 1)
            rejected_ids = {entry["id"] for entry in routing[0].payload["rejected"]}
            self.assertIn("cursor/composer", rejected_ids)

class PlatformBillingDetectionTests(unittest.TestCase):

    def test_hermes_billing_none_api_oauth(self) -> None:
        from puppetmaster.platform_billing import detect_hermes_billing

        import json as _json

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            # No credentials anywhere -> unknown + unhealthy (Hermes can't run).
            none = detect_hermes_billing(env={}, home=home)
            self.assertEqual(none.billing, "unknown")
            self.assertFalse(none.healthy)

            # A provider API key (process env) -> api / out-of-pocket.
            api = detect_hermes_billing(env={"ANTHROPIC_API_KEY": "k"}, home=home)
            self.assertEqual(api.billing, "api")
            self.assertTrue(api.healthy)
            self.assertIn("hermes_api_key:ANTHROPIC_API_KEY", api.evidence)

            # A key in ~/.hermes/.env is detected the same way.
            (home / ".hermes").mkdir()
            (home / ".hermes" / ".env").write_text(
                "GEMINI_API_KEY=abc123\n", encoding="utf-8"
            )
            from_file = detect_hermes_billing(env={}, home=home)
            self.assertEqual(from_file.billing, "api")
            self.assertIn("hermes_api_key:GEMINI_API_KEY", from_file.evidence)

        with TemporaryDirectory() as tmp2:
            home2 = Path(tmp2)
            (home2 / ".hermes").mkdir()
            (home2 / ".hermes" / "auth.json").write_text(
                _json.dumps({"providers": {"anthropic": {"token": "x"}}}),
                encoding="utf-8",
            )
            # OAuth login only -> plan / covered.
            plan = detect_hermes_billing(env={}, home=home2)
            self.assertEqual(plan.billing, "plan")
            self.assertTrue(plan.healthy)
            self.assertIn("hermes_oauth:anthropic", plan.evidence)

    def test_claude_billing_api_key_vs_oauth_vs_none(self) -> None:
        from puppetmaster.platform_billing import detect_claude_billing

        import json as _json

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            # api key wins.
            s = detect_claude_billing(env={"ANTHROPIC_API_KEY": "k"}, home=home)
            self.assertEqual(s.billing, "api")
            self.assertTrue(s.healthy)
            # A real oauthAccount (uuid/email) -> plan, with seat/org in detail.
            (home / ".claude.json").write_text(
                _json.dumps(
                    {
                        "oauthAccount": {
                            "accountUuid": "abc-123",
                            "emailAddress": "me@example.com",
                            "seatTier": "max",
                            "organizationName": "Acme",
                        }
                    }
                ),
                encoding="utf-8",
            )
            s2 = detect_claude_billing(env={}, home=home)
            self.assertEqual(s2.billing, "plan")
            self.assertTrue(s2.healthy)
            self.assertIn("seat_tier:max", s2.evidence)
            self.assertIn("Acme", s2.detail)

        # A config-only ~/.claude.json (no oauthAccount) is NOT proof of auth —
        # it survives a logout, so it must read as unauthenticated.
        with TemporaryDirectory() as tmp_cfg:
            home = Path(tmp_cfg)
            (home / ".claude.json").write_text("{}", encoding="utf-8")
            s_cfg = detect_claude_billing(env={}, home=home)
            self.assertEqual(s_cfg.billing, "unknown")
            self.assertFalse(s_cfg.healthy)

        # Credentials-file fallback -> plan.
        with TemporaryDirectory() as tmp_cred:
            home = Path(tmp_cred)
            (home / ".claude").mkdir()
            (home / ".claude" / ".credentials.json").write_text(
                '{"claudeAiOauth": {"accessToken": "x"}}', encoding="utf-8"
            )
            s_cred = detect_claude_billing(env={}, home=home)
            self.assertEqual(s_cred.billing, "plan")

        with TemporaryDirectory() as tmp2:
            s3 = detect_claude_billing(env={}, home=Path(tmp2))
            self.assertEqual(s3.billing, "unknown")
            self.assertFalse(s3.healthy)

    def test_claude_billing_bedrock_settings_json_aws_file(self) -> None:
        import json as _json

        from puppetmaster.platform_billing import detect_claude_billing

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".claude").mkdir()
            (home / ".claude" / "settings.json").write_text(
                _json.dumps({"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}),
                encoding="utf-8",
            )
            (home / ".aws").mkdir()
            (home / ".aws" / "credentials").write_text(
                "[default]\naws_access_key_id = x\n", encoding="utf-8"
            )
            s = detect_claude_billing(env={}, home=home)
            self.assertTrue(s.healthy)
            self.assertIn("claude_bedrock:enabled", s.evidence)
            self.assertIn("aws_credentials:config_file", s.evidence)

    def test_claude_billing_bedrock_no_credentials(self) -> None:
        from puppetmaster.platform_billing import detect_claude_billing

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            s = detect_claude_billing(
                env={"CLAUDE_CODE_USE_BEDROCK": "1"},
                home=home,
            )
            self.assertEqual(s.billing, "api")
            self.assertFalse(s.healthy)
            self.assertIn("claude_bedrock:enabled", s.evidence)
            self.assertIn("aws_credentials:missing", s.evidence)
            self.assertIn("AWS_BEARER_TOKEN_BEDROCK", s.detail)
            self.assertIn("aws configure", s.detail)

    def test_claude_billing_bedrock_disabled_regression(self) -> None:
        import json as _json

        from puppetmaster.platform_billing import detect_claude_billing

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            # unset -> existing oauth/api-key behavior.
            (home / ".claude.json").write_text(
                _json.dumps(
                    {
                        "oauthAccount": {
                            "accountUuid": "abc",
                            "seatTier": "pro",
                        }
                    }
                ),
                encoding="utf-8",
            )
            s_unset = detect_claude_billing(env={}, home=home)
            self.assertEqual(s_unset.billing, "plan")
            self.assertTrue(s_unset.healthy)

            s_zero = detect_claude_billing(
                env={"CLAUDE_CODE_USE_BEDROCK": "0"},
                home=home,
            )
            self.assertEqual(s_zero.billing, "plan")
            self.assertTrue(s_zero.healthy)

            s_api = detect_claude_billing(
                env={"ANTHROPIC_API_KEY": "k"},
                home=Path(tmp),
            )
            self.assertEqual(s_api.billing, "api")
            self.assertTrue(s_api.healthy)

    def test_codex_billing_reads_auth_file_first(self) -> None:
        import json as _json

        from puppetmaster.platform_billing import detect_codex_billing

        # auth_mode=apikey -> api, no subprocess.
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".codex").mkdir()
            (home / ".codex" / "auth.json").write_text(
                _json.dumps({"OPENAI_API_KEY": "sk-x", "auth_mode": "apikey"}),
                encoding="utf-8",
            )

            def _boom(cmd):
                raise AssertionError("subprocess must not run when auth.json present")

            s = detect_codex_billing(run=_boom, env={}, home=home)
            self.assertEqual(s.billing, "api")
            self.assertIn("codex_auth:apikey", s.evidence)

        # auth_mode=chatgpt (or tokens block) -> plan.
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".codex").mkdir()
            (home / ".codex" / "auth.json").write_text(
                _json.dumps({"auth_mode": "chatgpt", "tokens": {"access": "x"}}),
                encoding="utf-8",
            )
            s = detect_codex_billing(run=lambda cmd: (1, "", ""), env={}, home=home)
            self.assertEqual(s.billing, "plan")
            self.assertIn("codex_auth:chatgpt", s.evidence)


class CursorDiscoveryTests(unittest.TestCase):
    def _ok_run(self, models):
        import json as _json

        def run(command, env):
            return (0, _json.dumps({"ok": True, "models": models}), "")

        return run

    def test_fetch_catalog_handles_failures(self) -> None:
        from puppetmaster.cursor_discovery import (
            CursorDiscoveryError,
            fetch_cursor_catalog,
        )

        with self.assertRaises(CursorDiscoveryError):
            fetch_cursor_catalog(
                env={"CURSOR_API_KEY": "k"}, run=lambda c, e: (1, "", "boom")
            )
        with self.assertRaises(CursorDiscoveryError):
            fetch_cursor_catalog(
                env={"CURSOR_API_KEY": "k"}, run=lambda c, e: (0, "not json", "")
            )
        with self.assertRaises(CursorDiscoveryError):
            fetch_cursor_catalog(
                env={"CURSOR_API_KEY": "k"}, run=lambda c, e: (0, '{"ok": false}', "")
            )

    def test_catalog_inherits_fable_5_frontier_kin(self) -> None:
        from puppetmaster.cursor_discovery import catalog_to_specs
        from puppetmaster.model_registry import ModelSpec

        existing = [
            ModelSpec(
                id="claude-code/fable-5",
                adapter="claude-code",
                adapter_model_name="claude-fable-5",
                capability_score=100,
                context_window=1_000_000,
                tags=["frontier", "mythos-class", "long-context"],
            )
        ]
        catalog = [{"id": "fable-5", "displayName": "Claude Fable 5"}]
        spec = catalog_to_specs(catalog, existing)[0]
        self.assertEqual(spec.capability_score, 100)
        self.assertEqual(spec.adapter_model_name, "fable-5")
        self.assertEqual(spec.billing, "plan")
        self.assertIn("mythos-class", spec.tags)

    def test_catalog_does_not_expand_variants_into_alias_rows(self) -> None:
        from puppetmaster.cursor_discovery import catalog_to_specs

        catalog = [
            {
                "id": "grok-4.5",
                "displayName": "Cursor Grok 4.5",
                "variants": [
                    {
                        "params": [
                            {"id": "effort", "value": "high"},
                            {"id": "fast", "value": "true"},
                        ],
                        "isDefault": True,
                    },
                    {
                        "params": [
                            {"id": "effort", "value": "low"},
                            {"id": "fast", "value": "false"},
                        ],
                    },
                ],
            }
        ]
        specs = catalog_to_specs(catalog, [])
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].adapter_model_name, "grok-4.5")
        self.assertEqual(specs[0].id, "cursor/grok-4-5")
        ids = {s.id for s in specs} | {s.adapter_model_name for s in specs}
        self.assertFalse(any("high-fast" in value for value in ids))

    def test_merge_preserves_stale_by_default_and_prunes_explicitly(self) -> None:
        from puppetmaster.cursor_discovery import merge_catalog_into_registry
        from puppetmaster.model_registry import ModelSpec

        existing = [
            ModelSpec(id="cursor/old", adapter="cursor", adapter_model_name="old-v1"),
            ModelSpec(id="claude/x", adapter="claude-code", adapter_model_name="x"),
        ]
        catalog = [{"id": "fresh-v1", "displayName": "Fresh"}]
        merged, report = merge_catalog_into_registry(existing, catalog)
        ids = {s.id for s in merged}
        self.assertIn("claude/x", ids)  # non-cursor preserved
        self.assertIn("cursor/old", ids)  # refresh does not silently prune
        self.assertEqual(report["dropped_stale_cursor_models"], [])
        self.assertIn("old-v1", report["stale_cursor_models"])
        self.assertIn("fresh-v1", report["added"])

        pruned, prune_report = merge_catalog_into_registry(
            existing, catalog, prune=True
        )
        pruned_ids = {s.id for s in pruned}
        self.assertNotIn("cursor/old", pruned_ids)
        self.assertIn("old-v1", prune_report["dropped_stale_cursor_models"])

    def test_fetch_catalog_surfaces_node_libuv_failure(self) -> None:
        from puppetmaster.cursor_discovery import (
            CursorDiscoveryError,
            fetch_cursor_catalog,
        )

        def broken_node(_command, _env):
            return (
                1,
                "",
                "Error: Could not initialize libuv. Node discovery failed.",
            )

        with self.assertRaises(CursorDiscoveryError) as ctx:
            fetch_cursor_catalog(env={"CURSOR_API_KEY": "k"}, run=broken_node)
        self.assertIn("libuv", str(ctx.exception).lower())

class CursorModelPinTests(unittest.TestCase):
    def _grok_registry(self):
        from puppetmaster.model_registry import ModelSpec

        return [
            ModelSpec(
                id="cursor/grok-4-5",
                adapter="cursor",
                adapter_model_name="grok-4.5",
                capability_score=97,
                billing="plan",
                enabled=True,
            )
        ]

    def test_agentic_swarm_pin_stamps_provider(self) -> None:
        from puppetmaster.model_registry import ModelSpec, save_registry
        from puppetmaster.swarm_launch import build_analysis_swarm_specs

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(
                [
                    ModelSpec(
                        id="agentic/meta/muse-spark-1.1",
                        adapter="agentic",
                        adapter_model_name="meta/muse-spark-1.1",
                        enabled=True,
                        payload_defaults={"provider": "openrouter"},
                        tags=["tools"],
                        capability_score=96,
                    )
                ],
                registry_path,
            )
            with patch.dict(
                os.environ, {"PUPPETMASTER_MODELS_PATH": str(registry_path)}
            ):
                specs = build_analysis_swarm_specs(
                    "audit finalize scoring",
                    ["explore"],
                    adapter="agentic",
                    cwd=tmp,
                    model="meta/muse-spark-1.1",
                    auto_route=False,
                )
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].payload.get("provider"), "openrouter")
        self.assertEqual(specs[0].payload.get("model"), "meta/muse-spark-1.1")


class PreflightTests(unittest.TestCase):

    def test_blocks_api_when_disallowed(self) -> None:
        from puppetmaster.preflight import preflight_check

        r = preflight_check(
            "openai", allow_api_billing=False, env={"OPENAI_API_KEY": "k"}
        )
        self.assertFalse(r.ok)
        self.assertIn("api billing disabled", r.reason)

    def test_cursor_model_not_in_catalog_blocks(self) -> None:
        from puppetmaster.preflight import preflight_check

        r = preflight_check(
            "cursor",
            "ghost-model",
            env={"CURSOR_API_KEY": "k"},
            catalog_fetcher=lambda: [{"id": "real-model"}],
        )
        self.assertFalse(r.ok)
        self.assertIn("not in the Cursor plan catalog", r.reason)

    def test_cursor_catalog_unavailable_degrades_to_ok(self) -> None:
        from puppetmaster.cursor_discovery import CursorDiscoveryError
        from puppetmaster.preflight import preflight_check

        def boom():
            raise CursorDiscoveryError("offline")

        r = preflight_check(
            "cursor", "any", env={"CURSOR_API_KEY": "k"}, catalog_fetcher=boom
        )
        self.assertTrue(r.ok)
        self.assertIn("catalog unverified", r.reason)

    def test_cursor_registry_pin_survives_catalog_refresh_failure(self) -> None:
        from puppetmaster.cursor_discovery import CursorDiscoveryError
        from puppetmaster.model_registry import ModelSpec, save_registry
        from puppetmaster.preflight import preflight_check

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(
                [
                    ModelSpec(
                        id="cursor/grok-4-5",
                        adapter="cursor",
                        adapter_model_name="grok-4.5",
                        capability_score=97,
                        billing="plan",
                        enabled=True,
                    )
                ],
                registry_path,
            )

            def boom():
                raise CursorDiscoveryError("node/libuv discovery failed")

            with patch.dict(
                os.environ,
                {"PUPPETMASTER_MODELS_PATH": str(registry_path)},
                clear=False,
            ):
                for raw_pin in ("cursor/grok-4-5", "grok-4.5"):
                    result = preflight_check(
                        "cursor",
                        raw_pin,
                        env={"CURSOR_API_KEY": "k"},
                        catalog_fetcher=boom,
                    )
                    self.assertTrue(result.ok, msg=raw_pin)
                    self.assertEqual(result.model, "grok-4.5")
                    self.assertIn("preflight:registry_pin_fallback", result.evidence)
                    self.assertIn("preflight:resolved_pin:cursor/grok-4-5", result.evidence)

    def test_live_probe_registry_pin_fallback_on_catalog_failure(self) -> None:
        from puppetmaster.cursor_discovery import CursorDiscoveryError
        from puppetmaster.model_registry import ModelSpec, save_registry
        from puppetmaster.preflight import live_probe

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(
                [
                    ModelSpec(
                        id="cursor/grok-4-5",
                        adapter="cursor",
                        adapter_model_name="grok-4.5",
                        capability_score=97,
                        billing="plan",
                        enabled=True,
                    )
                ],
                registry_path,
            )

            def boom():
                raise CursorDiscoveryError("node/libuv discovery failed")

            probed: list[tuple[str, Optional[str]]] = []

            def prober(adapter: str, model: Optional[str]):
                probed.append((adapter, model))
                return (0, "ok", "")

            with patch.dict(
                os.environ,
                {"PUPPETMASTER_MODELS_PATH": str(registry_path)},
                clear=False,
            ):
                result = live_probe(
                    "cursor",
                    "cursor/grok-4-5",
                    catalog_fetcher=boom,
                    prober=prober,
                )
            self.assertTrue(result.ok)
            self.assertEqual(result.model, "grok-4.5")
            self.assertIn("live_probe:registry_pin_fallback", result.evidence)
            self.assertEqual(probed, [("cursor", "grok-4.5")])

    def test_probe_cursor_uses_devnull_utf8_and_hidden_console(self) -> None:
        import subprocess
        from unittest.mock import patch

        from puppetmaster.preflight import _probe_cursor

        captured: dict = {}

        def fake_run(*args, **kwargs):
            captured.update(kwargs)
            return subprocess.CompletedProcess(args[0], 0, stdout="ok", stderr="")

        with patch("subprocess.run", side_effect=fake_run):
            rc, out, err = _probe_cursor(
                "grok-4.5",
                {"CURSOR_API_KEY": "k", "PUPPETMASTER_NODE": "node"},
            )

        self.assertEqual(rc, 0)
        self.assertIs(captured.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(captured.get("encoding"), "utf-8")
        self.assertEqual(captured.get("errors"), "replace")
        if os.name == "nt":
            self.assertIn("creationflags", captured)

    def test_fresh_empty_non_agentic_catalog_blocks(self) -> None:
        from puppetmaster.model_registry import ModelSpec, save_registry, write_discovery_meta
        from puppetmaster.platform_billing import BillingStatus
        from puppetmaster.preflight import preflight_check

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(
                [
                    ModelSpec(
                        id="openai/live",
                        adapter="openai",
                        adapter_model_name="gpt-5",
                        capability_score=80,
                        billing="api",
                    )
                ],
                registry_path,
            )
            write_discovery_meta(
                "openai",
                0,
                registry_path,
                model_ids=[],
            )
            with patch.dict(
                os.environ,
                {
                    "PUPPETMASTER_MODELS_PATH": str(registry_path),
                    "PUPPETMASTER_CATALOG_CACHE_TTL_SECONDS": "3600",
                },
                clear=False,
            ):
                result = preflight_check(
                    "openai",
                    "gpt-5",
                    billing_status=BillingStatus(
                        adapter="openai",
                        billing="api",
                        healthy=True,
                        detail="key",
                        evidence=[],
                    ),
                )

            self.assertFalse(result.ok)
            self.assertIn("absent from the recent openai catalog", result.reason)
            self.assertIn("preflight:cached_model_not_in_catalog", result.evidence)
            self.assertNotIn("preflight:cached_catalog_empty", result.evidence)

    def test_fresh_empty_agentic_catalog_fails_open_unverified(self) -> None:
        from puppetmaster.model_registry import ModelSpec, save_registry, write_discovery_meta
        from puppetmaster.platform_billing import BillingStatus
        from puppetmaster.preflight import preflight_check

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(
                [
                    ModelSpec(
                        id="agentic/gpt-5",
                        adapter="agentic",
                        adapter_model_name="gpt-5",
                        capability_score=90,
                        billing="api",
                    )
                ],
                registry_path,
            )
            write_discovery_meta(
                "agentic",
                0,
                registry_path,
                model_ids=[],
            )
            with patch.dict(
                os.environ,
                {
                    "PUPPETMASTER_MODELS_PATH": str(registry_path),
                    "PUPPETMASTER_CATALOG_CACHE_TTL_SECONDS": "3600",
                },
                clear=False,
            ):
                result = preflight_check(
                    "agentic",
                    "gpt-5",
                    billing_status=BillingStatus(
                        adapter="agentic",
                        billing="api",
                        healthy=True,
                        detail="openai key",
                        evidence=[],
                    ),
                )

            self.assertTrue(result.ok)
            self.assertIn("catalog unverified", result.reason)
            self.assertIn("preflight:cached_catalog_empty", result.evidence)
            self.assertNotIn("preflight:cached_model_not_in_catalog", result.evidence)

    def test_fresh_nonempty_agentic_catalog_blocks_absent_model(self) -> None:
        from puppetmaster.model_registry import ModelSpec, save_registry, write_discovery_meta
        from puppetmaster.platform_billing import BillingStatus
        from puppetmaster.preflight import preflight_check

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(
                [
                    ModelSpec(
                        id="agentic/gpt-5",
                        adapter="agentic",
                        adapter_model_name="gpt-5",
                        capability_score=90,
                        billing="api",
                    )
                ],
                registry_path,
            )
            write_discovery_meta(
                "agentic",
                1,
                registry_path,
                model_ids=["other-model"],
            )
            with patch.dict(
                os.environ,
                {
                    "PUPPETMASTER_MODELS_PATH": str(registry_path),
                    "PUPPETMASTER_CATALOG_CACHE_TTL_SECONDS": "3600",
                },
                clear=False,
            ):
                result = preflight_check(
                    "agentic",
                    "gpt-5",
                    billing_status=BillingStatus(
                        adapter="agentic",
                        billing="api",
                        healthy=True,
                        detail="openai key",
                        evidence=[],
                    ),
                )

            self.assertFalse(result.ok)
            self.assertIn("absent from the recent agentic catalog", result.reason)
            self.assertIn("preflight:cached_model_not_in_catalog", result.evidence)


class AdapterCliPresenceTests(unittest.TestCase):
    """`adapter_cli_present` closes the gap billing detection can't see: an
    adapter that reads billing-healthy off a stale auth file but whose CLI
    binary is gone."""

    def test_executable_honors_env_override(self) -> None:
        from puppetmaster.preflight import adapter_cli_executable

        self.assertEqual(
            adapter_cli_executable(
                "claude-code", env={"CLAUDE_CODE_COMMAND": "/opt/claude"}
            ),
            "/opt/claude",
        )
        self.assertEqual(
            adapter_cli_executable("codex", env={"CODEX_COMMAND": "codex-next"}),
            "codex-next",
        )
        self.assertEqual(
            adapter_cli_executable("antigravity", env={"ANTIGRAVITY_COMMAND": "/opt/agy2"}),
            "/opt/agy2",
        )
        self.assertEqual(
            adapter_cli_executable(
                "antigravity", env={"AGY_COMMAND": "/opt/agy", "ANTIGRAVITY_COMMAND": "/opt/agy2"}
            ),
            "/opt/agy",
        )

class BedrockModelResolutionTests(unittest.TestCase):
    """Claude Code on Bedrock rejects short Cursor-style model names; resolution
    must forward a real Bedrock id or omit --model with a precise note rather
    than letting Bedrock reject e.g. `claude-opus-4-8`."""

    def test_bedrock_short_name_omits_model_with_actionable_note(self) -> None:
        from puppetmaster.adapters import resolve_claude_code_model

        with TemporaryDirectory() as tmp:
            model, note = resolve_claude_code_model(
                {"model": "claude-opus-4-8"},
                env={"CLAUDE_CODE_USE_BEDROCK": "1"},
                home=Path(tmp),
            )
            self.assertIsNone(model)  # --model omitted, not forwarded to Bedrock
            self.assertIsNotNone(note)
            self.assertIn("ANTHROPIC_MODEL", note)
            self.assertIn("Bedrock", note)

class BedrockProviderTests(unittest.TestCase):
    """First-class agentic ``provider=bedrock`` (stdlib Converse; no live AWS)."""

    def test_bearer_path_builds_correct_url_and_headers(self) -> None:
        from puppetmaster import bedrock, providers

        captured = {}

        def _capture(url, *, headers, body, timeout):
            captured["url"] = url
            captured["headers"] = headers
            captured["body"] = body
            return {
                "output": {
                    "message": {
                        "role": "assistant",
                        "content": [{"text": "ok"}],
                    }
                },
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
            }

        with patch.object(bedrock, "_post_bedrock", side_effect=_capture):
            turn = providers.provider_chat(
                provider="bedrock",
                model="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
                messages=[{"role": "user", "content": "hi"}],
                env={
                    "AWS_BEARER_TOKEN_BEDROCK": "bedrock-tok",
                    "AWS_REGION": "us-west-2",
                },
            )
        self.assertEqual(turn.text, "ok")
        self.assertIn(
            "bedrock-runtime.us-west-2.amazonaws.com/model/",
            captured["url"],
        )
        self.assertTrue(captured["url"].endswith("/converse"))
        self.assertEqual(
            captured["headers"].get("Authorization"), "Bearer bedrock-tok"
        )
        self.assertEqual(
            captured["headers"].get("Content-Type"), "application/json"
        )
        self.assertIn("messages", captured["body"])
        self.assertIn("inferenceConfig", captured["body"])
        self.assertNotIn("anthropic_version", captured["body"])
        self.assertNotIn("model", captured["body"])
        self.assertNotIn("x-api-key", {k.lower() for k in captured["headers"]})

    def test_short_model_id_rejected_with_actionable_message(self) -> None:
        from puppetmaster import providers

        with self.assertRaises(providers.ProviderError) as ctx:
            providers.provider_chat(
                provider="bedrock",
                model="claude-opus-4-8",
                messages=[{"role": "user", "content": "hi"}],
                env={"AWS_BEARER_TOKEN_BEDROCK": "tok"},
            )
        self.assertEqual(ctx.exception.reason, "invalid_model")
        self.assertIn("inference profile", str(ctx.exception).lower())
        self.assertIn("claude-opus-4-8", str(ctx.exception))

    def test_provider_key_pool_bedrock_bearer_only_not_access_keys(self) -> None:
        from puppetmaster.providers import provider_key_pool

        env = {
            "AWS_BEARER_TOKEN_BEDROCK": "bearer-1",
            "AWS_BEARER_TOKEN_BEDROCK_2": "bearer-2",
            "AWS_ACCESS_KEY_ID": "AKIATESTSHOULDNOTPOOL",
            "AWS_SECRET_ACCESS_KEY": "secret",
        }
        self.assertEqual(
            provider_key_pool("bedrock", env=env),
            ["bearer-1", "bearer-2"],
        )
        # IAM-only: empty pool (agentic falls back to [None]; bedrock_chat
        # resolves SigV4 itself).
        self.assertEqual(
            provider_key_pool(
                "bedrock",
                env={
                    "AWS_ACCESS_KEY_ID": "AKIATEST",
                    "AWS_SECRET_ACCESS_KEY": "secret",
                },
            ),
            [],
        )

    def test_diversify_and_merge_bedrock_registry(self) -> None:
        from puppetmaster.bedrock import (
            diversify_chat_model_ids,
            merge_bedrock_discovered_into_registry,
        )
        from puppetmaster.model_registry import ModelSpec

        ids = diversify_chat_model_ids([
            "amazon.nova-micro-v1:0",
            "amazon.nova-lite-v1:0:24k",
            "deepseek.v3.2",
            "zai.glm-4.7-flash",
            "us.anthropic.claude-haiku-4-5-20251001-v1:0",
            "anthropic.claude-haiku-4-5-20251001-v1:0",
            "moonshotai.kimi-k2.5",
        ])
        self.assertIn("deepseek.v3.2", ids)
        self.assertIn("zai.glm-4.7-flash", ids)
        self.assertNotIn("amazon.nova-lite-v1:0:24k", ids)
        # Prefer us. profile over bare anthropic when both present.
        self.assertIn("us.anthropic.claude-haiku-4-5-20251001-v1:0", ids)

        existing = [
            ModelSpec(
                id="agentic/keep-me",
                adapter="agentic",
                adapter_model_name="gpt-4o-mini",
                payload_defaults={"provider": "openai-api"},
                billing="api",
            ),
            ModelSpec(
                id="agentic/old-bedrock",
                adapter="agentic",
                adapter_model_name="us.anthropic.claude-haiku-4-5-20251001-v1:0",
                payload_defaults={"provider": "bedrock"},
                billing="api",
            ),
        ]
        with patch(
            "puppetmaster.bedrock.list_chat_model_ids",
            return_value=["deepseek.v3.2", "zai.glm-5"],
        ), patch(
            "puppetmaster.provider_health.read_bedrock_invoke_health",
            return_value="verified",
        ), patch(
            "puppetmaster.provider_health.bedrock_health_report",
            return_value={
                "credentials_present": True,
                "invoke_health": "verified",
                "auto_routable": True,
                "region": "us-east-1",
                "detail": "verified",
            },
        ):
            merged, report = merge_bedrock_discovered_into_registry(
                existing, env={"AWS_ACCESS_KEY_ID": "A", "AWS_SECRET_ACCESS_KEY": "S"}
            )
        self.assertTrue(report["available"])
        self.assertEqual(report["added"], 2)
        self.assertEqual(report["removed"], 1)
        providers = {
            (s.payload_defaults or {}).get("provider") for s in merged
        }
        self.assertIn("openai-api", providers)
        self.assertIn("bedrock", providers)
        bedrock_ids = [
            s.adapter_model_name
            for s in merged
            if (s.payload_defaults or {}).get("provider") == "bedrock"
        ]
        self.assertEqual(sorted(bedrock_ids), ["deepseek.v3.2", "zai.glm-5"])

    def test_happy_path_parses_assistant_turn_with_tool_use(self) -> None:
        from puppetmaster import bedrock, providers

        canned = {
            "output": {
                "message": {
                    "role": "assistant",
                    "content": [
                        {"text": "analysis"},
                        {
                            "toolUse": {
                                "toolUseId": "toolu_1",
                                "name": "edit_file",
                                "input": {"path": "a.py"},
                            }
                        },
                    ],
                }
            },
            "stopReason": "tool_use",
            "usage": {"inputTokens": 20, "outputTokens": 8, "totalTokens": 28},
        }
        with patch.object(bedrock, "_post_bedrock", return_value=canned):
            turn = providers.provider_chat(
                provider="bedrock",
                model="anthropic.claude-3-5-haiku-20241022-v1:0",
                messages=[
                    {"role": "system", "content": "be terse"},
                    {"role": "user", "content": "go"},
                ],
                tools=[{
                    "type": "function",
                    "function": {
                        "name": "edit_file",
                        "description": "d",
                        "parameters": {"type": "object"},
                    },
                }],
                env={"AWS_BEARER_TOKEN_BEDROCK": "tok"},
            )
        self.assertEqual(turn.text, "analysis")
        self.assertEqual(len(turn.tool_calls), 1)
        self.assertEqual(turn.tool_calls[0]["name"], "edit_file")
        self.assertEqual(turn.tool_calls[0]["arguments"], {"path": "a.py"})
        self.assertEqual(turn.finish_reason, "tool_use")
        self.assertEqual(turn.usage["total_tokens"], 28)

    def test_sigv4_path_signs_authorization_header(self) -> None:
        from puppetmaster import bedrock

        captured = {}

        def _capture(url, *, headers, body, timeout):
            captured["url"] = url
            captured["headers"] = headers
            return {
                "output": {
                    "message": {
                        "role": "assistant",
                        "content": [{"text": "signed"}],
                    }
                },
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
            }

        with patch.object(bedrock, "_post_bedrock", side_effect=_capture):
            turn = bedrock.bedrock_chat(
                model="us.anthropic.claude-haiku-4-5-20251001-v1:0",
                messages=[{"role": "user", "content": "hi"}],
                env={
                    "AWS_ACCESS_KEY_ID": "AKIATEST",
                    "AWS_SECRET_ACCESS_KEY": "secret",
                    "AWS_REGION": "us-east-1",
                },
                amz_date="20260712T120000Z",
            )
        self.assertEqual(turn.text, "signed")
        auth = captured["headers"].get("Authorization", "")
        self.assertTrue(auth.startswith("AWS4-HMAC-SHA256 Credential=AKIATEST/"))
        self.assertIn("bedrock/aws4_request", auth)
        self.assertIn("Signature=", auth)
        self.assertEqual(captured["headers"].get("X-Amz-Date"), "20260712T120000Z")
        self.assertTrue(captured["url"].endswith("/converse"))

    def test_converse_stamps_cache_points_when_prompt_cache_on(self) -> None:
        from puppetmaster import bedrock

        body = bedrock.build_converse_body(
            messages=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "u1"},
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "u2"},
            ],
            tools=[{
                "type": "function",
                "function": {
                    "name": "edit_file",
                    "description": "d",
                    "parameters": {"type": "object"},
                },
            }],
            extra={"max_tokens": 16},
        )
        self.assertTrue(
            any(isinstance(b, dict) and "cachePoint" in b for b in body["system"])
        )
        self.assertEqual(body["toolConfig"].get("cachePoint"), {"type": "default"})
        msgs = body["messages"]
        self.assertTrue(
            any(isinstance(b, dict) and "cachePoint" in b for b in msgs[-1]["content"])
        )
        self.assertTrue(
            any(isinstance(b, dict) and "cachePoint" in b for b in msgs[-2]["content"])
        )

    def test_converse_skips_cache_points_when_prompt_cache_off(self) -> None:
        from puppetmaster import bedrock

        with patch.dict(os.environ, {"PUPPETMASTER_PROMPT_CACHE": "0"}, clear=False):
            body = bedrock.build_converse_body(
                messages=[
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "hi"},
                ],
                tools=None,
                extra={},
            )
        self.assertFalse(
            any(isinstance(b, dict) and "cachePoint" in b for b in body.get("system") or [])
        )
        self.assertFalse(
            any(
                isinstance(b, dict) and "cachePoint" in b
                for b in (body["messages"][-1].get("content") or [])
            )
        )

    def test_converse_usage_folds_cache_into_prompt_tokens(self) -> None:
        from puppetmaster import bedrock

        turn = bedrock._assistant_turn_from_converse({
            "output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}},
            "stopReason": "end_turn",
            "usage": {
                "inputTokens": 10,
                "outputTokens": 4,
                "totalTokens": 4425,
                "cacheReadInputTokens": 4411,
                "cacheWriteInputTokens": 0,
            },
        })
        self.assertEqual(turn.usage["prompt_tokens"], 4421)
        self.assertEqual(turn.usage["cached_tokens"], 4411)
        self.assertEqual(turn.usage["cache_write_tokens"], 0)
        self.assertEqual(turn.usage["completion_tokens"], 4)


class StitcherMemoryPromotionGateTests(unittest.TestCase):
    def _artifact(
        self,
        *,
        artifact_type,
        payload,
        confidence=0.9,
    ):
        from puppetmaster.models import Artifact

        return Artifact(
            job_id="j",
            task_id="t",
            type=artifact_type,
            created_by="w",
            payload=payload,
            confidence=confidence,
            evidence=["e"],
        )

    def _promoted_memories(self, artifacts):
        from puppetmaster.stitcher import Stitcher

        return Stitcher(object())._promote_memories(artifacts)

    def _promoted_statements(self, artifacts):
        return [memory.statement for memory in self._promoted_memories(artifacts)]

    def test_same_task_pass_without_decision_pointer_does_not_promote_decision(self) -> None:
        from puppetmaster.models import ArtifactType

        finding = self._artifact(
            artifact_type=ArtifactType.FINDING,
            payload={"claim": "race in task claim path"},
        )
        decision = self._artifact(
            artifact_type=ArtifactType.DECISION,
            payload={"decision": "use sqlite for hot path"},
        )
        verification = self._artifact(
            artifact_type=ArtifactType.VERIFICATION,
            payload={"check": "race in task claim path", "result": "passed"},
        )
        memories = self._promoted_memories([finding, decision, verification])
        self.assertIn("race in task claim path", [memory.statement for memory in memories])
        self.assertNotIn("swarm.decisions", [memory.scope for memory in memories])

    def test_six_hundred_char_guard_trips(self) -> None:
        from puppetmaster.models import ArtifactType

        long_check = "x" * 601
        artifact = self._artifact(
            artifact_type=ArtifactType.VERIFICATION,
            payload={"check": long_check, "result": "passed"},
        )
        self.assertEqual(self._promoted_statements([artifact]), [])

class DashboardTests(unittest.TestCase):
    def _seed_store(self, tmp):
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
        from puppetmaster.store import SwarmStore

        store = SwarmStore(Path(tmp) / ".puppetmaster")
        store.init()
        job = store.create_job("dashboard demo goal")
        task = Task(
            job_id=job.id,
            role="implement",
            instruction="do the thing",
            adapter="cursor",
            status=TaskStatus.COMPLETE,
            payload={"model": "gpt-5.5"},
            attempts=2,
        )
        store.save_task(task)
        store.save_artifact(
            Artifact(
                job_id=job.id, task_id=task.id, type=ArtifactType.FINDING,
                created_by="worker-implement", payload={"claim": "found the bug"},
                confidence=0.95, evidence=["foo.py"],
            )
        )
        store.save_artifact(
            Artifact(
                job_id=job.id, task_id=task.id, type=ArtifactType.ROUTING,
                created_by="router",
                payload={
                    "model_id": "cursor/gpt-5-5", "adapter": "cursor", "policy": "balanced",
                    "estimated_cost_usd": 0.0,
                },
                confidence=1.0, evidence=["policy:balanced"],
            )
        )
        store.save_artifact(
            Artifact(
                job_id=job.id, task_id=task.id, type=ArtifactType.ROUTING,
                created_by="router-fallback",
                payload={
                    "model_id": "cursor/gpt-5-5", "adapter": "cursor", "policy": "balanced",
                    "reason": "policy=balanced: cheapest sufficient model", "estimated_cost_usd": 0.0,
                },
                confidence=0.9, evidence=["fallback:from=claude-code"],
            )
        )
        store.save_artifact(
            Artifact(
                job_id=job.id, task_id=task.id, type=ArtifactType.VERIFICATION,
                created_by="worker-implement-old",
                payload={"check": "x", "result": "failed", "failure": "billing_or_quota", "adapter": "claude-code"},
                confidence=0.55, evidence=["adapter:claude-code"],
            )
        )
        return store, job

    def test_build_job_snapshot(self) -> None:
        from puppetmaster.dashboard import build_job_snapshot

        with TemporaryDirectory() as tmp:
            store, job = self._seed_store(tmp)
            snap = build_job_snapshot(store, job.id)

            self.assertEqual(snap["job"]["id"], job.id)
            self.assertEqual(snap["job"]["goal"], "dashboard demo goal")
            self.assertEqual(len(snap["tasks"]), 1)
            self.assertEqual(snap["tasks"][0]["model"], "gpt-5.5")
            self.assertEqual(snap["tasks"][0]["attempts"], 2)
            self.assertEqual(snap["counts"]["finding"], 1)
            self.assertEqual(snap["artifacts"]["finding"][0]["statement"], "found the bug")
            # the router-fallback routing artifact is surfaced as a reroute
            self.assertEqual(len(snap["reroutes"]), 1)
            self.assertIn("balanced", snap["reroutes"][0]["reason"])
            # the billing failure surfaces as an alert
            self.assertTrue(any("billing_or_quota" in a for a in snap["alerts"]))

    def test_build_job_snapshot_swarm_fields(self) -> None:
        """Job snapshot swarm fields: tokens, routing rollup, verification score."""
        import json

        from puppetmaster.dashboard import build_job_snapshot
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("swarm tracker snapshot goal")
            task_a = Task(
                job_id=job.id,
                role="implement",
                instruction="build feature",
                adapter="cursor",
                status=TaskStatus.COMPLETE,
                payload={"model": "gpt-5.5"},
                attempts=1,
            )
            task_b = Task(
                job_id=job.id,
                role="review",
                instruction="review feature",
                adapter="claude-code",
                status=TaskStatus.COMPLETE,
                payload={"model": "claude-sonnet"},
                attempts=1,
            )
            store.save_task(task_a)
            store.save_task(task_b)

            rejected = [
                {"id": "cursor/gpt-4", "reason": "capability too low"},
                {"id": "openai/gpt-4o", "reason": "adapter mismatch"},
            ]
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task_a.id,
                    type=ArtifactType.ROUTING,
                    created_by="router",
                    payload={
                        "model_id": "cursor/gpt-5-5",
                        "adapter": "cursor",
                        "policy": "balanced",
                        "estimated_cost_usd": 0.12,
                        "reason": "policy=balanced: cheapest sufficient model (plan-billed)",
                        "rejected": rejected,
                        "tokens_in": 1000,
                        "tokens_out": 500,
                    },
                    confidence=1.0,
                    evidence=["policy:balanced"],
                )
            )
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task_b.id,
                    type=ArtifactType.ROUTING,
                    created_by="router",
                    payload={
                        "model_id": "cursor/gpt-5-5",
                        "adapter": "claude-code",
                        "policy": "balanced",
                        "estimated_cost_usd": 0.08,
                        "reason": "policy=balanced: cheapest sufficient model",
                        "rejected": rejected,
                        "tokens_in": 2000,
                        "tokens_out": 800,
                    },
                    confidence=1.0,
                    evidence=["policy:balanced"],
                )
            )
            # Duplicate router artifact for task_a — rollup must keep first only.
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task_a.id,
                    type=ArtifactType.ROUTING,
                    created_by="router",
                    payload={
                        "model_id": "cursor/other",
                        "adapter": "cursor",
                        "policy": "cheap",
                        "estimated_cost_usd": 0.01,
                        "reason": "duplicate should be ignored",
                        "rejected": [],
                    },
                    confidence=1.0,
                    evidence=["dup"],
                    created_at="2099-01-01T00:00:00+00:00",
                )
            )
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task_a.id,
                    type=ArtifactType.VERIFICATION,
                    created_by="worker-implement",
                    payload={"check": "tests pass", "result": "passed"},
                    confidence=0.9,
                    evidence=["pytest"],
                )
            )
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task_b.id,
                    type=ArtifactType.VERIFICATION,
                    created_by="worker-review",
                    payload={"check": "review ok", "result": "passed"},
                    confidence=0.7,
                    evidence=["diff"],
                )
            )

            snap = build_job_snapshot(store, job.id)
            json.dumps(snap)

            self.assertEqual(snap["worker_count"], 2)
            self.assertEqual(snap["primary_model"], "cursor/gpt-5-5")
            self.assertEqual(snap["tokens_total"], 4300)
            self.assertAlmostEqual(snap["verification_score"], 0.8)
            self.assertEqual(snap["primary_adapter"], "cursor")
            self.assertEqual(sorted(snap["adapters"]), ["claude-code", "cursor"])

            rollup = snap["routing_rollup"]
            self.assertEqual(len(rollup), 2)
            by_task = {row["task_id"]: row for row in rollup}
            self.assertEqual(by_task[task_a.id]["model_id"], "cursor/gpt-5-5")
            self.assertEqual(by_task[task_a.id]["rejected_count"], 2)
            self.assertEqual(len(by_task[task_a.id]["rejected"]), 2)
            self.assertEqual(by_task[task_b.id]["role"], "review")
            self.assertEqual(by_task[task_b.id]["policy"], "balanced")

    def test_dashboard_http_serves_index_and_job(self) -> None:
        import threading
        import urllib.request

        from puppetmaster.dashboard import serve

        with TemporaryDirectory() as tmp:
            store, job = self._seed_store(tmp)
            httpd = serve(
                Path(tmp) / ".puppetmaster",
                backend="file",
                host="127.0.0.1",
                port=0,
                open_browser=False,
                serve_forever=False,
            )
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn(b"Puppetmaster", r.read())
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/job?id={job.id}"
                ) as r:
                    data = json.loads(r.read())
                    self.assertEqual(data["job"]["id"], job.id)
                    self.assertEqual(len(data["tasks"]), 1)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs") as r:
                    jobs = json.loads(r.read())
                    self.assertTrue(any(j["id"] == job.id for j in jobs))
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_dashboard_rejects_traversal_job_id(self) -> None:
        """/api/job must reject ids that aren't plain job ids before they reach
        the store path join (no `..` / absolute-path traversal)."""
        import threading
        import urllib.error
        import urllib.parse
        import urllib.request

        from puppetmaster.dashboard import serve

        with TemporaryDirectory() as tmp:
            self._seed_store(tmp)
            httpd = serve(
                Path(tmp) / ".puppetmaster", backend="file", host="127.0.0.1",
                port=0, open_browser=False, serve_forever=False,
            )
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                evil = urllib.parse.quote("../../../../etc/passwd", safe="")
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/job?id={evil}")
                    self.fail("expected HTTP 400 for traversal id")
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 400)
                    self.assertIn(b"invalid id", exc.read())
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_dashboard_serve_closes_socket_on_interrupt(self) -> None:
        """The blocking serve_forever() branch must release the listening
        socket when interrupted. Before the fix, server_close() never ran
        anywhere in dashboard.py, so the port stayed bound after Ctrl-C."""
        from http.server import ThreadingHTTPServer

        from puppetmaster.dashboard import serve

        def fake_serve_forever(self, poll_interval=0.5):
            raise KeyboardInterrupt

        with TemporaryDirectory() as tmp:
            with patch.object(ThreadingHTTPServer, "serve_forever", fake_serve_forever):
                httpd = serve(
                    Path(tmp) / ".puppetmaster",
                    backend="file",
                    host="127.0.0.1",
                    port=0,
                    open_browser=False,
                    serve_forever=True,
                )
            self.assertEqual(httpd.socket.fileno(), -1)

    @unittest.skipUnless(os.name == "nt", "console Ctrl-C semantics are Windows-specific")
    def test_dashboard_ctrlc_e2e_windows_console(self) -> None:
        """The actual user report: a real CTRL_C_EVENT delivered to
        `python -m puppetmaster dashboard` must make it exit (within 5s,
        code 0) with its listening socket released.

        Off by default (opt in with PUPPETMASTER_RUN_CONSOLE_TESTS=1): this
        needs a genuine console-attach dance (FreeConsole/AttachConsole/
        GenerateConsoleCtrlEvent) that is fragile under hosts that inherit
        the console's "ignore Ctrl+C" flag (see the helper spawned below,
        and the SetConsoleCtrlHandler(NULL, FALSE) the child does to itself).
        The portable regression guard is
        test_dashboard_serve_runs_loop_on_main_thread above; this test is
        the belt-and-suspenders end-to-end check.
        """
        if os.environ.get("PUPPETMASTER_RUN_CONSOLE_TESTS") != "1":
            self.skipTest(
                "set PUPPETMASTER_RUN_CONSOLE_TESTS=1 to run console Ctrl-C e2e tests"
            )

        import socket
        import urllib.request

        repo_root = Path(__file__).resolve().parent.parent
        CREATE_NO_WINDOW = 0x08000000

        # Ask the OS for a free port rather than hardcoding one: a fixed port
        # collides with whatever else the machine (or a parallel CI job) is
        # running, and the failure would look exactly like the bug.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        # The AttachConsole()/GenerateConsoleCtrlEvent() dance must run in its
        # OWN process — doing it in this process would detach the test
        # runner's own console. Write the helper to a temp file and spawn it.
        helper_src = (
            "import ctypes, sys\n"
            "from ctypes import wintypes\n"
            'kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)\n'
            "kernel32.AttachConsole.argtypes = [wintypes.DWORD]\n"
            "kernel32.AttachConsole.restype = wintypes.BOOL\n"
            "kernel32.FreeConsole.restype = wintypes.BOOL\n"
            "kernel32.SetConsoleCtrlHandler.argtypes = [wintypes.LPVOID, wintypes.BOOL]\n"
            "kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL\n"
            "kernel32.GenerateConsoleCtrlEvent.argtypes = [wintypes.DWORD, wintypes.DWORD]\n"
            "kernel32.GenerateConsoleCtrlEvent.restype = wintypes.BOOL\n"
            "pid = int(sys.argv[1])\n"
            "out = {}\n"
            "kernel32.FreeConsole()\n"
            "ok = kernel32.AttachConsole(pid)\n"
            'out["attach_ok"] = bool(ok)\n'
            "if not ok:\n"
            "    print(out, flush=True)\n"
            "    raise SystemExit(2)\n"
            "kernel32.SetConsoleCtrlHandler(None, True)\n"
            "buf = (wintypes.DWORD * 64)()\n"
            "n = kernel32.GetConsoleProcessList(buf, 64)\n"
            'out["console_pids"] = list(buf[:n])\n'
            'out["target_on_console"] = pid in out["console_pids"]\n'
            "ok = kernel32.GenerateConsoleCtrlEvent(0, 0)\n"
            'out["generate_ok"] = bool(ok)\n'
            "print(out, flush=True)\n"
            "raise SystemExit(0 if ok else 3)\n"
        )

        with TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / ".puppetmaster"
            helper_path = Path(tmp) / "send_ctrlc_helper.py"
            helper_path.write_text(helper_src, encoding="utf-8")

            # The "ignore Ctrl+C" flag is inherited by child processes and an
            # agent/CI shell commonly has it set — with it set the child would
            # ignore the CTRL_C_EVENT below and the test would fail exactly the
            # way the bug does. The child clears it for *itself* here, so the
            # unittest runner's own console behaviour is never modified.
            bootstrap = (
                "import ctypes, runpy, sys\n"
                "ctypes.WinDLL('kernel32', use_last_error=True)"
                ".SetConsoleCtrlHandler(None, False)\n"
                "sys.argv = ['puppetmaster', '--state-dir', sys.argv[1],\n"
                "            'dashboard', '--port', sys.argv[2], '--no-open']\n"
                "runpy.run_module('puppetmaster', run_name='__main__')\n"
            )
            cmd = [sys.executable, "-c", bootstrap, str(state_dir), str(port)]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                cwd=str(repo_root),
                creationflags=CREATE_NO_WINDOW,
            )
            try:
                deadline = time.time() + 15
                up = False
                while time.time() < deadline:
                    if proc.poll() is not None:
                        break
                    try:
                        with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/api/jobs", timeout=1
                        ) as r:
                            up = r.status == 200
                            break
                    except OSError:
                        time.sleep(0.2)
                self.assertIsNone(proc.poll(), "dashboard child exited before coming up")
                self.assertTrue(up, "dashboard child never answered on its port")

                helper = subprocess.run(
                    [sys.executable, str(helper_path), str(proc.pid)],
                    capture_output=True, text=True, creationflags=CREATE_NO_WINDOW,
                )
                # Both halves matter: attaching to the child's console proves we
                # aimed at the right target, and generate_ok proves the event was
                # actually raised. Without the second assertion a delivery failure
                # would fall through to "did not exit within 5s" — the exact
                # message the real bug produces.
                delivery_context = (
                    "CTRL_C_EVENT delivery to the child console could not be "
                    "verified, so a hang here would be indistinguishable from "
                    f"the bug: rc={helper.returncode} "
                    f"stdout={helper.stdout!r} stderr={helper.stderr!r}"
                )
                self.assertIn("'target_on_console': True", helper.stdout, delivery_context)
                self.assertIn("'generate_ok': True", helper.stdout, delivery_context)
                self.assertEqual(0, helper.returncode, delivery_context)

                sent_at = time.time()
                died_at = None
                while time.time() - sent_at < 5.0:
                    if proc.poll() is not None:
                        died_at = time.time()
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(
                    died_at, "dashboard did not exit within 5s of CTRL_C_EVENT"
                )
                self.assertEqual(proc.returncode, 0)

                listeners = subprocess.run(
                    [
                        "powershell", "-NoProfile", "-Command",
                        f"(Get-NetTCPConnection -LocalPort {port} -State Listen "
                        f"-EA SilentlyContinue | Measure-Object).Count",
                    ],
                    capture_output=True, text=True, creationflags=CREATE_NO_WINDOW,
                ).stdout.strip()
                self.assertEqual(
                    listeners, "0", "listening socket was not released after Ctrl-C"
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)

    def test_extract_metadata_falls_back_to_payload_token_counts(self) -> None:
        """Adapters without a Claude-style JSON stdout envelope (cursor/codex/
        openai) still stamp token_usage() counts top-level on the payload —
        the chips must surface those, flagged when estimated."""
        from puppetmaster.dashboard import _extract_metadata

        meta = _extract_metadata(
            {
                "model": "composer-2.5",
                "tokens_in": 2646,
                "tokens_out": 8866,
                "tokens_estimated": True,
                "stdout_capture": {"stdout_head_excerpt": "not json {"},
            }
        )
        self.assertEqual(meta["tokens_in"], 2646)
        self.assertEqual(meta["tokens_out"], 8866)
        self.assertTrue(meta["tokens_estimated"])

        envelope = json.dumps(
            {"usage": {"input_tokens": 10, "output_tokens": 20}, "num_turns": 3}
        )
        measured = _extract_metadata(
            {
                "tokens_in": 999,
                "tokens_estimated": True,
                "stdout_capture": {"stdout_head_excerpt": envelope},
            }
        )
        self.assertEqual(measured["tokens_in"], 10)
        self.assertEqual(measured["tokens_out"], 20)
        self.assertNotIn("tokens_estimated", measured)

    def test_build_job_snapshot_includes_task_activity_and_progress(self) -> None:
        """Each task row carries its instruction plus an artifact-backed
        activity timeline, and PATCH diffs attach to exactly the task that
        produced them (never repeated across cards)."""
        from puppetmaster.dashboard import build_job_snapshot
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus

        with TemporaryDirectory() as tmp:
            store, job = self._seed_store(tmp)
            patched_task = store.list_tasks(job.id)[0]
            other_task = Task(
                job_id=job.id, role="review", instruction="look it over",
                adapter="cursor", status=TaskStatus.RUNNING, payload={}, attempts=1,
            )
            store.save_task(other_task)
            store.save_artifact(
                Artifact(
                    job_id=job.id, task_id=patched_task.id, type=ArtifactType.PATCH,
                    created_by="worker-implement",
                    payload={
                        "change": "add helper",
                        "files": ["helper.py"],
                        "unified_diff": "diff --git a/helper.py b/helper.py\n+x\n",
                        "diff_truncated": False,
                        "diff_total_chars": 40,
                    },
                    confidence=1.0, evidence=["worktree"],
                )
            )

            snap = build_job_snapshot(store, job.id)

            self.assertEqual(snap["progress"], {"complete": 1, "running": 1})
            by_id = {row["id"]: row for row in snap["tasks"]}
            patched_row = by_id[patched_task.id]
            self.assertEqual(patched_row["instruction"], "do the thing")
            activity_types = [item["type"] for item in patched_row["activity"]]
            self.assertIn("routing", activity_types)
            self.assertIn("patch", activity_types)
            patch_item = next(
                item for item in patched_row["activity"] if item["type"] == "patch"
            )
            self.assertEqual(patch_item["diff"]["files"], ["helper.py"])
            routing_item = next(
                item for item in patched_row["activity"] if item["type"] == "routing"
            )
            self.assertIn("Routed to", routing_item["text"])
            other_types = [item["type"] for item in by_id[other_task.id]["activity"]]
            self.assertNotIn("patch", other_types)

    def test_renderer_js_neutralizes_xss_and_preserves_digits(self) -> None:
        """Execute the actual client-side renderer under node: script tags and
        javascript: links must come out inert, and ordinary digits must survive
        the code-span stash (regression: bare numeric placeholders once turned
        every number in prose into `undefined`)."""
        import shutil

        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        from puppetmaster.dashboard import RENDERER_JS

        harness = RENDERER_JS + r"""
const assert = require("assert");
assert.ok(md("We found 3 issues across 12 files").includes("3 issues across 12 files"));
assert.ok(md("Run `pytest` — 537 passed").includes("537 passed"));
assert.ok(md("Run `pytest` — 537 passed").includes("<code>pytest</code>"));
const xss = md("<script>alert(1)</script> [x](javascript:alert(2))");
assert.ok(!xss.includes("<script>"));
assert.ok(!xss.includes("javascript:"));
assert.ok(xss.includes("&lt;script&gt;"));
// A forged sentinel in artifact text must not dereference the stash.
assert.ok(!md("\uE000 0 \uE000").includes("undefined"));
// Loose lists (blank lines between items) stay one list, so numbering
// continues instead of every item restarting at 1.
assert.ok(md("1. first\n\n2. second").includes("<ol><li>first</li><li>second</li></ol>"));
console.log("renderer-ok");
"""
        completed = subprocess.run(
            [node, "-e", harness], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("renderer-ok", completed.stdout)

class EnsurePlanCatalogTests(unittest.TestCase):
    """First-run guarantee: auto-routed work always has a plan-billed frontier
    to land on, so it never falls off to a per-token / depleted account."""

    def _status(self, healthy=True, billing="plan"):
        from puppetmaster.platform_billing import BillingStatus

        return BillingStatus(
            adapter="cursor", billing=billing, healthy=healthy, detail="t", evidence=[]
        )

    def _registry_path(self, tmp):
        from puppetmaster.cursor_discovery import PLAN_FRONTIER_MIN_CAPABILITY
        from puppetmaster.model_registry import save_registry, starter_registry

        path = Path(tmp) / "models.json"
        # Thin starter: drop every plan-billed model at/above the frontier
        # floor so discovery tests still exercise the no-frontier first-run
        # path. (Grok 4.5 at 97 and Fable 5 at 100 both clear the floor.)
        thin = [
            s
            for s in starter_registry()
            if not (
                s.billing == "plan"
                and s.capability_score >= PLAN_FRONTIER_MIN_CAPABILITY
            )
        ]
        save_registry(thin, path)
        return path

    def test_discovers_when_authenticated_and_no_frontier(self) -> None:
        from puppetmaster.cursor_discovery import (
            ensure_cursor_plan_catalog,
            has_plan_frontier,
        )
        from puppetmaster.model_registry import load_registry, read_discovery_meta

        with TemporaryDirectory() as tmp:
            path = self._registry_path(tmp)
            self.assertFalse(has_plan_frontier(load_registry(path)))  # starter is thin
            report = ensure_cursor_plan_catalog(
                path,
                billing_detector=lambda: self._status(),
                catalog_fetcher=lambda: [
                    {"id": "claude-opus-4-8", "displayName": "Opus 4.8"},
                    {"id": "gpt-5.5", "displayName": "GPT-5.5"},
                ],
            )
            self.assertEqual(report["action"], "discovered")
            merged = load_registry(path)
            # The plan now carries a frontier model (cap inherited from claude-code/opus-4-8).
            self.assertTrue(has_plan_frontier(merged))
            self.assertTrue(
                any(s.adapter == "cursor" and s.adapter_model_name == "claude-opus-4-8"
                    and s.billing == "plan" for s in merged)
            )
            self.assertTrue(read_discovery_meta(path).get("cursor"))

    def test_does_not_reenumerate_after_prior_discovery(self) -> None:
        from puppetmaster.cursor_discovery import ensure_cursor_plan_catalog
        from puppetmaster.model_registry import write_discovery_meta

        with TemporaryDirectory() as tmp:
            path = self._registry_path(tmp)
            write_discovery_meta("cursor", 3, path)  # we've tried before
            called = {"fetch": False}

            def fetch():
                called["fetch"] = True
                return [{"id": "claude-opus-4-8"}]

            report = ensure_cursor_plan_catalog(
                path, billing_detector=lambda: self._status(), catalog_fetcher=fetch
            )
            self.assertEqual(report["action"], "skip")
            self.assertEqual(report["reason"], "already_discovered")
            self.assertFalse(called["fetch"])


class AwaitJobTests(unittest.TestCase):

    def test_await_times_out_for_running_job(self) -> None:
        from puppetmaster.cli import await_job_state
        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("never finishes")
            state = await_job_state(store, job.id, timeout_seconds=0.3, poll_interval_seconds=0.05)
            self.assertFalse(state["terminal"])
            self.assertTrue(state["timed_out"])

class PreflightDispatchGateTests(unittest.TestCase):
    def _task(self, adapter="cursor", payload=None):
        from puppetmaster.models import Task

        return Task(
            job_id="j",
            role="implement",
            instruction="do work",
            adapter=adapter,
            payload=payload or {},
        )

    def test_run_returns_blocked_artifact_and_failed_status(self) -> None:
        from unittest.mock import patch

        from puppetmaster.models import TaskStatus
        from puppetmaster.preflight import PreflightResult
        from puppetmaster.workers import LocalWorker

        blocked = PreflightResult(
            ok=False,
            adapter="claude-code",
            model=None,
            billing="api",
            reason="api billing disabled",
            evidence=["preflight:api_blocked"],
        )
        worker = LocalWorker("implement")
        with patch("puppetmaster.preflight.preflight_check", return_value=blocked):
            run, artifacts = worker.run(self._task(adapter="claude-code"), "goal")
        self.assertEqual(run.status, TaskStatus.FAILED)
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0].payload["failure"], "preflight_blocked")


class TelemetryTests(unittest.TestCase):

    def test_enable_and_override_logic(self) -> None:
        from puppetmaster.telemetry import telemetry_enabled

        self.assertTrue(telemetry_enabled({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://x:4318"}))
        self.assertTrue(telemetry_enabled({"OTEL_TRACES_EXPORTER": "console"}))
        # explicit off wins even with an endpoint set.
        self.assertFalse(
            telemetry_enabled(
                {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://x:4318", "PUPPETMASTER_OTEL_ENABLED": "false"}
            )
        )
        # explicit on wins with nothing else.
        self.assertTrue(telemetry_enabled({"PUPPETMASTER_OTEL_ENABLED": "true"}))

    def test_build_job_trace_shape(self) -> None:
        from puppetmaster.models import (
            Artifact,
            ArtifactType,
            Job,
            Task,
            TaskStatus,
        )
        from puppetmaster.telemetry import build_job_trace

        job = Job(goal="audit the thing")
        t_ok = Task(
            job_id=job.id, role="explore", instruction="x", adapter="cursor",
            status=TaskStatus.COMPLETE,
        )
        t_bad = Task(
            job_id=job.id, role="implement", instruction="y", adapter="claude-code",
            status=TaskStatus.FAILED,
        )
        routing = Artifact(
            job_id=job.id, task_id=t_ok.id, type=ArtifactType.ROUTING, created_by="router",
            payload={"model_id": "cursor/claude-opus-4-8", "adapter": "cursor",
                     "policy": "balanced", "estimated_cost_usd": 0.0},
            confidence=0.9, evidence=["role:explore"],
        )
        failed = Artifact(
            job_id=job.id, task_id=t_bad.id, type=ArtifactType.VERIFICATION, created_by="w",
            payload={"check": "preflight", "result": "blocked", "failure": "preflight_blocked"},
            confidence=0.95, evidence=["adapter:claude-code"],
        )
        trace = build_job_trace(job, [t_ok, t_bad], [routing, failed])
        self.assertEqual(trace.job_id, job.id)
        self.assertEqual(len(trace.tasks), 2)
        spans = {t.task_id: t for t in trace.tasks}
        self.assertEqual(spans[t_ok.id].model, "cursor/claude-opus-4-8")
        self.assertEqual(spans[t_bad.id].failure, "preflight_blocked")
        # attributes render without the OTel SDK.
        self.assertIn("puppetmaster.job.id", trace.attributes())
        self.assertIn("gen_ai.system", spans[t_ok.id].attributes())

class WorkerRuntimeFailureStatusTests(unittest.TestCase):
    """The fix for the defect: a recoverable adapter failure (or a preflight
    block) must record the task FAILED, not COMPLETE."""

    def _store_job_task(self, tmp, adapter="claude-code"):
        from puppetmaster.models import Task, TaskStatus
        from puppetmaster.store import SwarmStore

        store = SwarmStore(Path(tmp) / ".puppetmaster")
        job = store.create_job("ship it")
        store.update_job_status(job.id, __import__("puppetmaster.models", fromlist=["JobStatus"]).JobStatus.RUNNING)
        task = Task(job_id=job.id, role="implement", instruction="do", adapter=adapter, status=TaskStatus.QUEUED)
        store.save_task(task)
        return store, job, task

    def test_recoverable_artifact_marks_task_failed(self) -> None:
        from unittest.mock import patch

        from puppetmaster.models import AgentRun, Artifact, ArtifactType, TaskStatus
        from puppetmaster.worker_runtime import WorkerRuntime

        with TemporaryDirectory() as tmp:
            store, job, task = self._store_job_task(tmp)

            class _FakeWorker:
                def __init__(self, role, worker_id=None):
                    self.role = role

                def run(self, t, goal):
                    run = AgentRun(job_id=t.job_id, task_id=t.id, role=t.role, worker_id="w", status=TaskStatus.COMPLETE)
                    art = Artifact(
                        job_id=t.job_id, task_id=t.id, type=ArtifactType.VERIFICATION,
                        created_by="w", payload={"check": "x", "result": "blocked", "failure": "billing_or_quota"},
                        confidence=0.5, evidence=["adapter:claude-code"],
                    )
                    return run, [art]

            runtime = WorkerRuntime(store=store, job_id=job.id, role="implement", worker_id="w")
            with patch("puppetmaster.worker_runtime.LocalWorker", _FakeWorker):
                runtime.run_once()
            self.assertEqual(store.get_task_by_id(task.id).status, TaskStatus.FAILED)

    def test_job_with_all_tasks_failed_reads_failed(self) -> None:
        """A job whose every task failed must not stitch into COMPLETE."""
        from puppetmaster.models import JobStatus, Task, TaskStatus
        from puppetmaster.orchestrator import Orchestrator
        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("dead swarm")
            for role in ("explore", "audit"):
                store.save_task(Task(
                    job_id=job.id, role=role, instruction="x",
                    adapter="agentic", status=TaskStatus.FAILED,
                ))
            orch = Orchestrator(store)
            self.assertEqual(orch._final_job_status(job), JobStatus.FAILED)
            events = store.read_events(job.id)
            self.assertTrue(any(e["event"] == "job.all_tasks_failed" for e in events))

    def test_job_with_partial_failures_stays_complete(self) -> None:
        from puppetmaster.models import JobStatus, Task, TaskStatus
        from puppetmaster.orchestrator import Orchestrator
        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("partial swarm")
            store.save_task(Task(job_id=job.id, role="explore", instruction="x",
                                 adapter="agentic", status=TaskStatus.COMPLETE))
            store.save_task(Task(job_id=job.id, role="audit", instruction="x",
                                 adapter="agentic", status=TaskStatus.FAILED))
            orch = Orchestrator(store)
            self.assertEqual(orch._final_job_status(job), JobStatus.COMPLETE)

class AutoFallbackTests(unittest.TestCase):
    def _setup(self, tmp, registry=None):
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
        from puppetmaster.store import SwarmStore

        store = SwarmStore(Path(tmp) / ".puppetmaster")
        job = store.create_job("fix the bug")
        authority = _persist_test_registry(tmp, registry) if registry is not None else {}
        task = Task(
            job_id=job.id, role="implement", instruction="implement the fix",
            adapter="claude-code", status=TaskStatus.FAILED,
            payload={
                "auto_route": True,
                "model": "claude-opus-4-8",
                "router_model_id": "claude-code/opus-4-8",
                **authority,
            },
        )
        store.save_task(task)
        store.save_artifact(Artifact(
            job_id=job.id, task_id=task.id, type=ArtifactType.VERIFICATION, created_by="w",
            payload={"check": "x", "result": "blocked", "failure": "billing_or_quota"},
            confidence=0.5, evidence=["adapter:claude-code"],
        ))
        return store, job, task

    def test_reroutes_to_funded_alternate_adapter(self) -> None:
        from unittest.mock import patch

        from puppetmaster.model_registry import ModelSpec
        from puppetmaster.models import TaskStatus
        from puppetmaster.orchestrator import Orchestrator
        from puppetmaster.platform_billing import BillingStatus

        registry = [
            ModelSpec(id="claude-code/opus-4-8", adapter="claude-code", adapter_model_name="claude-opus-4-8", capability_score=99, input_per_mtok_usd=5, output_per_mtok_usd=25, billing="unknown"),
            ModelSpec(id="cursor/gpt-5-5", adapter="cursor", adapter_model_name="gpt-5.5", capability_score=90, billing="plan", tags=["cursor"]),
        ]

        def _billing(adapter, **kw):
            if adapter == "cursor":
                return BillingStatus(adapter="cursor", billing="plan", healthy=True, detail="ok", evidence=[])
            return BillingStatus(adapter=adapter, billing="unknown", healthy=False, detail="no", evidence=[])

        with TemporaryDirectory() as tmp:
            store, job, task = self._setup(tmp, registry)
            orch = Orchestrator(store)
            with patch("puppetmaster.platform_billing.detect_adapter_billing", side_effect=_billing):
                rerouted = orch._reroute_recoverable_failures(job)
            self.assertEqual(rerouted, 1)
            updated = store.get_task_by_id(task.id)
            self.assertEqual(updated.status, TaskStatus.QUEUED)
            self.assertEqual(updated.adapter, "cursor")
            self.assertEqual(updated.payload["fallback_attempts"], 1)
            self.assertEqual(updated.payload["fallback_from_adapter"], "claude-code")

    def test_fallback_skips_explicit_model_pin(self) -> None:
        from unittest.mock import patch

        from puppetmaster.model_registry import ModelSpec
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
        from puppetmaster.orchestrator import Orchestrator
        from puppetmaster.platform_billing import BillingStatus
        from puppetmaster.store import SwarmStore

        registry = [
            ModelSpec(
                id="cursor/gpt-5-5",
                adapter="cursor",
                adapter_model_name="gpt-5.5",
                capability_score=90,
                billing="plan",
            ),
            ModelSpec(
                id="claude-code/opus-4-8",
                adapter="claude-code",
                adapter_model_name="claude-opus-4-8",
                capability_score=99,
                billing="plan",
            ),
        ]

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("pinned cursor run")
            task = Task(
                job_id=job.id,
                role="implement",
                instruction="implement the fix",
                adapter="cursor",
                status=TaskStatus.FAILED,
                payload={"model": "grok-4.5"},
            )
            store.save_task(task)
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task.id,
                    type=ArtifactType.VERIFICATION,
                    created_by="w",
                    payload={
                        "check": "x",
                        "result": "blocked",
                        "failure": "billing_or_quota",
                        "adapter": "cursor",
                    },
                    confidence=0.5,
                    evidence=["adapter:cursor"],
                )
            )
            orch = Orchestrator(store)
            with patch("puppetmaster.model_registry.load_registry", return_value=registry), \
                 patch(
                     "puppetmaster.platform_billing.detect_adapter_billing",
                     return_value=BillingStatus(
                         adapter="claude-code",
                         billing="plan",
                         healthy=True,
                         detail="ok",
                         evidence=[],
                     ),
                 ), \
                 patch("puppetmaster.platform_lock.is_adapter_enabled", return_value=True), \
                 patch("puppetmaster.preflight.adapter_cli_present", return_value=True):
                rerouted = orch._reroute_recoverable_failures(job)
            self.assertEqual(rerouted, 0)
            updated = store.get_task_by_id(task.id)
            self.assertEqual(updated.adapter, "cursor")
            self.assertEqual(updated.payload.get("model"), "grok-4.5")

    def test_fallback_skips_adapter_with_missing_cli(self) -> None:
        """Regression (Rishi): a stale auth file keeps claude-code/codex reading
        billing-healthy after the CLI is uninstalled. Fallback must NOT cascade
        into a binary that isn't there — it must leave the task FAILED instead."""
        from unittest.mock import patch

        from puppetmaster.model_registry import ModelSpec
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
        from puppetmaster.orchestrator import Orchestrator
        from puppetmaster.platform_billing import BillingStatus
        from puppetmaster.store import SwarmStore

        registry = [
            ModelSpec(
                id="claude-code/opus-4-8",
                adapter="claude-code",
                adapter_model_name="claude-opus-4-8",
                capability_score=99,
                input_per_mtok_usd=5,
                output_per_mtok_usd=25,
                billing="unknown",
            ),
        ]

        def _healthy(adapter, **kw):
            # Billing reads healthy off the stale ~/.claude.json — the trap.
            return BillingStatus(
                adapter=adapter, billing="plan", healthy=True, detail="oauth", evidence=[]
            )

        def _make(tmp):
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("fix the bug")
            task = Task(
                job_id=job.id,
                role="implement",
                instruction="implement the fix",
                adapter="cursor",
                status=TaskStatus.FAILED,
                payload={
                    "auto_route": True,
                    "model": "x",
                    "router_model_id": "cursor/x",
                    **_persist_test_registry(tmp, registry),
                },
            )
            store.save_task(task)
            store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task.id,
                    type=ArtifactType.VERIFICATION,
                    created_by="w",
                    payload={"check": "x", "result": "blocked", "failure": "billing_or_quota", "adapter": "cursor"},
                    confidence=0.5,
                    evidence=["adapter:cursor"],
                )
            )
            return store, job, task

        # CLI uninstalled -> no reroute, task stays FAILED (no doomed cascade).
        with TemporaryDirectory() as tmp:
            store, job, task = _make(tmp)
            orch = Orchestrator(store)
            with patch("puppetmaster.platform_billing.detect_adapter_billing", side_effect=_healthy), \
                 patch("puppetmaster.platform_lock.is_adapter_enabled", return_value=True), \
                 patch("puppetmaster.preflight.adapter_cli_present", return_value=False):
                rerouted = orch._reroute_recoverable_failures(job)
            self.assertEqual(rerouted, 0)
            self.assertEqual(store.get_task_by_id(task.id).status, TaskStatus.FAILED)

        # Same setup, CLI installed -> the fallback proceeds normally.
        with TemporaryDirectory() as tmp:
            store, job, task = _make(tmp)
            orch = Orchestrator(store)
            with patch("puppetmaster.platform_billing.detect_adapter_billing", side_effect=_healthy), \
                 patch("puppetmaster.platform_lock.is_adapter_enabled", return_value=True), \
                 patch("puppetmaster.preflight.adapter_cli_present", return_value=True):
                rerouted = orch._reroute_recoverable_failures(job)
            self.assertEqual(rerouted, 1)
            self.assertEqual(store.get_task_by_id(task.id).adapter, "claude-code")


class CommandProbeResolutionTests(unittest.TestCase):
    """`_resolve_probe_command` must launch Windows .cmd shims correctly.

    Regression: ``doctor`` probed bare ``npm``, which on Windows raised
    FileNotFoundError (WinError 2) because subprocess(shell=False) can't run a
    .cmd shim — surfacing a misleading ``error`` row even when npm was installed.
    """

    def test_windows_cmd_shim_routed_through_command_processor(self) -> None:
        from unittest.mock import patch

        from puppetmaster.diagnostics import _resolve_probe_command

        cmd_path = r"C:\Program Files\nodejs\npm.cmd"
        with patch("puppetmaster.diagnostics.os.name", "nt"), patch(
            "puppetmaster.diagnostics.shutil.which", return_value=cmd_path
        ), patch.dict("os.environ", {"COMSPEC": r"C:\Windows\System32\cmd.exe"}):
            self.assertEqual(
                _resolve_probe_command(["npm", "--version"]),
                [r"C:\Windows\System32\cmd.exe", "/c", cmd_path, "--version"],
            )


class LiveProbeTests(unittest.TestCase):

    def test_live_probe_cursor_uses_catalog(self) -> None:
        from puppetmaster.preflight import live_probe

        catalog = [{"id": "gpt-5.5"}]
        # Catalog ok + a real generation that succeeds -> ok (inject the
        # generation prober so the test stays hermetic / never shells to node).
        ok = live_probe(
            "cursor", "gpt-5.5",
            catalog_fetcher=lambda: catalog,
            prober=lambda a, m: (0, "ok", ""),
        )
        self.assertTrue(ok.ok)
        # Model not in the plan catalog -> blocks before any generation.
        missing = live_probe(
            "cursor", "nope",
            catalog_fetcher=lambda: catalog,
            prober=lambda a, m: (0, "ok", ""),
        )
        self.assertFalse(missing.ok)
        self.assertIn("live_probe:model_not_in_catalog", missing.evidence)

    def test_live_probe_cursor_generation_unrunnable_does_not_block(self) -> None:
        """If the generation probe itself can't run (node missing), don't block a
        plan the catalog already validated — degrade to unverified."""
        from puppetmaster.preflight import live_probe

        catalog = [{"id": "gpt-5.5"}]
        result = live_probe(
            "cursor", "gpt-5.5",
            catalog_fetcher=lambda: catalog,
            prober=lambda a, m: (127, "", "node not found"),
        )
        self.assertTrue(result.ok)
        self.assertIn("live_probe:skipped_unverified", result.evidence)

    def test_preflight_check_live_blocks_on_billing(self) -> None:
        from puppetmaster.platform_billing import BillingStatus
        from puppetmaster.preflight import preflight_check

        healthy = BillingStatus(adapter="claude-code", billing="plan", healthy=True, detail="oauth", evidence=["claude_oauth:present"])
        result = preflight_check(
            "claude-code", "claude-opus-4-8",
            live=True,
            prober=lambda a, m: (1, "", "credit balance is too low"),
            billing_status=healthy,
        )
        self.assertFalse(result.ok)
        self.assertIn("live_probe:billing_or_quota", result.evidence)

    def test_probe_openai_falls_back_to_legacy_max_tokens(self) -> None:
        """OpenAI-compatible endpoints that predate the rename reject
        ``max_completion_tokens``; the probe then retries with ``max_tokens``."""
        import io
        import json as _json
        import urllib.error
        import urllib.request
        from puppetmaster import preflight

        sent_params = []

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(request, timeout=None):
            body = _json.loads(request.data.decode("utf-8"))
            if "max_completion_tokens" in body:
                sent_params.append("max_completion_tokens")
                err_body = io.BytesIO(
                    b'{"error":{"code":"unsupported_parameter",'
                    b'"message":"max_completion_tokens not supported"}}'
                )
                raise urllib.error.HTTPError(
                    "url", 400, "Bad Request", {}, err_body
                )
            sent_params.append("max_tokens")
            return _Resp(b'{"choices":[]}')

        original = urllib.request.urlopen
        urllib.request.urlopen = fake_urlopen
        try:
            rc, out, err = preflight._probe_openai(None, {"OPENAI_API_KEY": "k"})
        finally:
            urllib.request.urlopen = original

        self.assertEqual(rc, 0)
        self.assertEqual(sent_params, ["max_completion_tokens", "max_tokens"])

class SubscriptionPlanCatalogTests(unittest.TestCase):
    """Curated catalogs + first-run auto-merge for the CLI agent loops
    (Claude Code OAuth, Codex/ChatGPT) that can't self-enumerate models."""

    def _status(self, adapter, healthy=True, billing="plan"):
        from puppetmaster.platform_billing import BillingStatus

        return BillingStatus(
            adapter=adapter, billing=billing, healthy=healthy, detail="t", evidence=[]
        )

    def _registry_path(self, tmp):
        from puppetmaster.cursor_discovery import PLAN_FRONTIER_MIN_CAPABILITY
        from puppetmaster.model_registry import save_registry, starter_registry

        path = Path(tmp) / "models.json"
        # Same thin-starter rule as EnsurePlanCatalogTests: strip every
        # plan-billed model at/above the frontier floor (Grok 4.5 + Fable 5).
        thin = [
            s
            for s in starter_registry()
            if not (
                s.billing == "plan"
                and s.capability_score >= PLAN_FRONTIER_MIN_CAPABILITY
            )
        ]
        save_registry(thin, path)
        return path

    def test_discovers_when_claude_subscription_and_no_frontier(self) -> None:
        from puppetmaster.cursor_discovery import has_plan_frontier
        from puppetmaster.model_registry import load_registry, read_discovery_meta
        from puppetmaster.static_catalog import ensure_subscription_plan_catalog

        with TemporaryDirectory() as tmp:
            path = self._registry_path(tmp)
            self.assertFalse(has_plan_frontier(load_registry(path)))

            def detector(adapter):
                return self._status(adapter, healthy=(adapter == "claude-code"),
                                    billing="plan" if adapter == "claude-code" else "unknown")

            report = ensure_subscription_plan_catalog(path, billing_detector=detector)
            self.assertEqual(report["action"], "discovered")
            self.assertEqual(report["adapter"], "claude-code")
            merged = load_registry(path)
            self.assertTrue(has_plan_frontier(merged))
            meta = read_discovery_meta(path)
            self.assertTrue(meta.get("claude"))
            self.assertTrue(meta["claude"].get("model_ids"))

    def test_discovery_origin_defaults_live_for_legacy_entries(self) -> None:
        """Sidecars written before the field exists must stay readable."""
        from puppetmaster.model_registry import (
            DISCOVERY_ORIGIN_LIVE,
            discovery_origin,
            write_discovery_meta,
        )

        legacy = {"cursor": {"refreshed_at": "2026-01-01T00:00:00Z", "count": 3}}
        self.assertEqual(discovery_origin(legacy, "cursor"), DISCOVERY_ORIGIN_LIVE)
        self.assertEqual(discovery_origin(legacy, "absent"), DISCOVERY_ORIGIN_LIVE)
        self.assertEqual(
            discovery_origin({"x": {"origin": "nonsense"}}, "x"), DISCOVERY_ORIGIN_LIVE
        )

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            # Default stays live so every existing caller is unchanged.
            write_discovery_meta("cursor", 2, path)
            from puppetmaster.model_registry import read_discovery_meta

            self.assertEqual(
                read_discovery_meta(path)["cursor"]["origin"], DISCOVERY_ORIGIN_LIVE
            )
            with self.assertRaises(ValueError):
                write_discovery_meta("cursor", 2, path, origin="bogus")

    def test_legacy_claude_sidecar_without_origin_reads_curated(self) -> None:
        """Pre-field claude sidecars were curated applies, not live fetches."""
        from puppetmaster.diagnostics import _catalog_freshness_check
        from puppetmaster.model_registry import (
            DISCOVERY_ORIGIN_CURATED,
            DISCOVERY_ORIGIN_LIVE,
            discovery_origin,
        )

        legacy = {"claude": {"refreshed_at": "2020-01-01T00:00:00Z", "count": 7}}
        self.assertEqual(discovery_origin(legacy, "claude"), DISCOVERY_ORIGIN_CURATED)
        self.assertEqual(
            discovery_origin(
                {"hermes": {"origin": "", "refreshed_at": "2020-01-01T00:00:00Z"}},
                "hermes",
            ),
            DISCOVERY_ORIGIN_CURATED,
        )
        self.assertEqual(
            discovery_origin(
                {"claude": {"origin": "nonsense", "refreshed_at": "x"}},
                "claude",
            ),
            DISCOVERY_ORIGIN_LIVE,
        )

        with patch(
            "puppetmaster.model_registry.read_discovery_meta", return_value=legacy
        ), patch(
            "puppetmaster.model_registry.discovery_catalog_changed", return_value=False
        ), patch(
            "puppetmaster.model_registry.discovery_registry_drift",
            return_value={"status": "match"},
        ):
            check = _catalog_freshness_check()
        self.assertEqual(check.status, "ok")
        self.assertIn("curated", check.detail)
        self.assertIn("claude", check.detail)
        self.assertNotIn("catalog stale", check.detail)
        self.assertNotIn("catalog fresh", check.detail)

    def test_doctor_labels_curated_catalog_instead_of_ageing_it(self) -> None:
        """A curated catalog does not go stale with wall-clock time and cannot
        be refreshed by re-running discovery, so `doctor` must neither nag
        about its age nor claim a live check happened."""
        from puppetmaster.diagnostics import _catalog_freshness_check
        from puppetmaster.model_registry import DISCOVERY_ORIGIN_CURATED

        old = "2020-01-01T00:00:00Z"
        meta = {
            "cursor": {"refreshed_at": old, "count": 3, "origin": "live"},
            "claude": {
                "refreshed_at": old,
                "count": 8,
                "origin": DISCOVERY_ORIGIN_CURATED,
            },
        }
        with patch(
            "puppetmaster.model_registry.read_discovery_meta", return_value=meta
        ), patch(
            "puppetmaster.model_registry.discovery_catalog_changed", return_value=False
        ), patch(
            "puppetmaster.model_registry.discovery_registry_drift",
            return_value={"status": "match"},
        ):
            check = _catalog_freshness_check()
        self.assertEqual(check.status, "warn")
        # The live source is aged and named in the stale list...
        self.assertIn("cursor", check.detail)
        # ...the curated one is not dragged into it.
        self.assertNotIn("claude", check.detail.split("registry")[0])

    def test_discover_probe_persists_curated_origin_for_claude_and_hermes(self) -> None:
        """`--probe` and `--write` both stamp the report origin onto the sidecar."""
        from types import SimpleNamespace

        from puppetmaster import cli
        from puppetmaster.cli.commands_models import _discover_one_source
        from puppetmaster.model_registry import (
            DISCOVERY_ORIGIN_CURATED,
            read_discovery_meta,
        )
        from puppetmaster.platform_billing import BillingStatus

        with patch(
            "puppetmaster.platform_billing.detect_adapter_billing",
            return_value=BillingStatus(
                adapter="claude-code",
                billing="plan",
                healthy=True,
                detail="t",
                evidence=[],
            ),
        ):
            _, claude_report, _ = _discover_one_source("claude", [])
        self.assertEqual(claude_report["origin"], DISCOVERY_ORIGIN_CURATED)

        with patch(
            "puppetmaster.adapters.available_hermes_providers", return_value=set()
        ):
            _, hermes_report, _ = _discover_one_source("hermes", [])
        self.assertEqual(hermes_report["origin"], DISCOVERY_ORIGIN_CURATED)

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            for source, persist_write in (("claude", False), ("hermes", True)):
                args = SimpleNamespace(
                    source=source,
                    json=False,
                    write=persist_write,
                    probe=not persist_write,
                    registry_path=None,
                    prune=False,
                )
                with patch.object(
                    cli,
                    "_discover_one_source",
                    return_value=(
                        [],
                        {
                            "source": source,
                            "discovered_count": 2,
                            "added": [],
                            "origin": DISCOVERY_ORIGIN_CURATED,
                        },
                        [{"id": "m1"}, {"id": "m2"}],
                    ),
                ):
                    rc = cli._run_models_discover(args, path)
                self.assertEqual(rc, 0)
                self.assertEqual(
                    read_discovery_meta(path)[source]["origin"],
                    DISCOVERY_ORIGIN_CURATED,
                )

    def test_skips_when_no_subscription_adapter(self) -> None:
        from puppetmaster.static_catalog import ensure_subscription_plan_catalog

        with TemporaryDirectory() as tmp:
            path = self._registry_path(tmp)
            report = ensure_subscription_plan_catalog(
                path,
                billing_detector=lambda a: self._status(a, healthy=True, billing="api"),
            )
            self.assertEqual(report["action"], "skip")
            self.assertEqual(report["reason"], "no_subscription_adapter")


class ApiDiscoveryTests(unittest.TestCase):
    def test_fetch_openai_models_parses_data(self) -> None:
        import json as _json

        from puppetmaster.api_discovery import fetch_openai_models

        body = _json.dumps({"data": [{"id": "gpt-5.5"}, {"id": "gpt-5.4-mini"}, {"bad": 1}]})
        catalog = fetch_openai_models(env={"OPENAI_API_KEY": "k"}, getter=lambda u, h: (200, body))
        self.assertEqual([m["id"] for m in catalog], ["gpt-5.5", "gpt-5.4-mini"])

    def test_merge_adds_without_dropping(self) -> None:
        from puppetmaster.api_discovery import merge_api_catalog_into_registry
        from puppetmaster.model_registry import ModelSpec

        existing = [
            ModelSpec(id="openai/legacy", adapter="openai", adapter_model_name="gpt-old", capability_score=40, billing="api"),
            ModelSpec(id="cursor/x", adapter="cursor", adapter_model_name="composer-2.5", capability_score=55, billing="plan"),
        ]
        merged, report = merge_api_catalog_into_registry("openai", "api", existing, [{"id": "gpt-5.5"}])
        names = {(s.adapter, s.adapter_model_name) for s in merged}
        self.assertIn(("openai", "gpt-old"), names)  # not dropped
        self.assertIn(("openai", "gpt-5.5"), names)  # added
        self.assertIn(("cursor", "composer-2.5"), names)  # preserved
        self.assertIn("gpt-5.5", report["added"])

class CatalogStalenessTests(unittest.TestCase):

    def test_probe_records_pending_diff_without_mutating_registry(self) -> None:
        from puppetmaster.model_registry import (
            ModelSpec,
            catalog_content_hash,
            catalog_membership_hash,
            discovery_catalog_changed,
            discovery_registry_diff,
            load_registry,
            read_discovery_meta,
            save_registry,
            write_discovery_meta,
        )

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            specs = [
                ModelSpec(
                    id="claude-code/current",
                    adapter="claude-code",
                    adapter_model_name="current",
                    capability_score=80,
                    billing="plan",
                )
            ]
            save_registry(specs, registry_path)
            catalog = [{"id": "current"}, {"id": "new", "capability": 90}]
            pending = discovery_registry_diff(
                specs, "anthropic", [item["id"] for item in catalog]
            )
            write_discovery_meta(
                "anthropic",
                len(catalog),
                registry_path,
                model_ids=[item["id"] for item in catalog],
                catalog_hash=catalog_content_hash(catalog),
                mode="probe",
                pending_diff=pending,
            )

            self.assertEqual(
                read_discovery_meta(registry_path)["anthropic"]["pending_diff"]["added"],
                ["new"],
            )
            self.assertTrue(discovery_catalog_changed(
                read_discovery_meta(registry_path), "anthropic"
            ))
            self.assertEqual(
                read_discovery_meta(registry_path)["anthropic"]["catalog_hash"],
                catalog_content_hash(catalog),
            )
            self.assertEqual(
                catalog_membership_hash(["new", "current"]),
                catalog_membership_hash(["current", "new"]),
            )
            self.assertEqual(
                [spec.adapter_model_name for spec in load_registry(registry_path)],
                ["current"],
            )

    def test_anthropic_source_maps_to_claude_code_registry(self) -> None:
        from puppetmaster.model_registry import (
            ModelSpec,
            discovery_registry_drift,
            save_registry,
            write_discovery_meta,
        )

        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(
                [
                    ModelSpec(
                        id="claude-code/current",
                        adapter="claude-code",
                        adapter_model_name="current",
                        billing="api",
                    )
                ],
                registry_path,
            )
            write_discovery_meta(
                "anthropic",
                1,
                registry_path,
                model_ids=["current"],
            )
            self.assertEqual(
                discovery_registry_drift(registry_path, source="anthropic")["status"],
                "match",
            )

class TelemetryContextAndMetricsTests(unittest.TestCase):
    def test_traceparent_roundtrip(self) -> None:

        from puppetmaster.telemetry import new_traceparent, parse_traceparent

        tp = new_traceparent()
        self.assertRegex(tp, r"^00-[0-9a-f]{32}-[0-9a-f]{16}-01$")
        parsed = parse_traceparent(tp)
        self.assertIsNotNone(parsed)
        self.assertIsNone(parse_traceparent("garbage"))
        self.assertIsNone(parse_traceparent(None))

    def test_live_telemetry_enabled_logic(self) -> None:
        from puppetmaster.telemetry import live_telemetry_enabled

        self.assertFalse(live_telemetry_enabled({"PUPPETMASTER_OTEL_LIVE": "true"}))  # tracing off
        self.assertTrue(
            live_telemetry_enabled(
                {"PUPPETMASTER_OTEL_ENABLED": "true", "PUPPETMASTER_OTEL_LIVE": "true"}
            )
        )
        self.assertFalse(live_telemetry_enabled({"PUPPETMASTER_OTEL_ENABLED": "true"}))

    def test_build_job_metrics(self) -> None:
        from puppetmaster.models import Job, Task, TaskStatus
        from puppetmaster.telemetry import build_job_metrics, build_job_trace

        job = Job(goal="g")
        tasks = [
            Task(job_id=job.id, role="a", instruction="x", adapter="cursor", status=TaskStatus.COMPLETE),
            Task(job_id=job.id, role="b", instruction="y", adapter="claude-code", status=TaskStatus.FAILED),
        ]
        metrics = build_job_metrics(build_job_trace(job, tasks, []))
        self.assertEqual(metrics["jobs"], 1)
        self.assertEqual(metrics["tasks"], 2)
        self.assertIn(str(TaskStatus.COMPLETE), metrics["tasks_by_status"])

    def test_build_task_span(self) -> None:
        from puppetmaster.models import Job, Task, TaskStatus
        from puppetmaster.telemetry import build_task_span

        job = Job(goal="g")
        task = Task(
            job_id=job.id, role="implement", instruction="x", adapter="cursor",
            status=TaskStatus.COMPLETE, payload={"router_model_id": "cursor/gpt-5-5"},
        )
        span = build_task_span(task, [])
        self.assertEqual(span.model, "cursor/gpt-5-5")
        self.assertEqual(span.role, "implement")


class PlatformLockTests(unittest.TestCase):
    """The platform lock restricts which adapters Puppetmaster may use,
    enforced at routing, auto-discovery, and auto-fallback."""

    def _path(self, tmp: str) -> Path:
        return Path(tmp) / "models.json"

    def test_write_preserves_foreign_keys(self) -> None:
        # platform.json is shared with other harnesses: Marionette stamps a
        # "harness_initialized" marker and keys its first-run defaults on it.
        # A full-document replace here strips that marker, so the next
        # Marionette boot re-applies its defaults and silently undoes the
        # operator's `platform enable`. Writes must read-modify-write.
        from puppetmaster import platform_lock as pl

        with TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=False):
            os.environ.pop(pl.ONLY_ENV, None)
            p = self._path(tmp)
            cfg = pl.platform_config_path(p)
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(
                json.dumps({"disabled": ["cursor"], "harness_initialized": True}),
                encoding="utf-8",
            )
            pl.enable({"cursor"}, p)
            data = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertNotIn("cursor", data["disabled"])
            self.assertIs(data.get("harness_initialized"), True)

    def test_unknown_adapter_never_blocked(self) -> None:
        from puppetmaster import platform_lock as pl

        with TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=False):
            os.environ.pop(pl.ONLY_ENV, None)
            p = self._path(tmp)
            pl.set_enabled({"cursor"}, p)
            # shell / internal adapters are not platform-billed → always allowed.
            self.assertTrue(pl.is_adapter_enabled("shell", p))
            self.assertFalse(pl.is_adapter_enabled("codex", p))
            self.assertTrue(pl.is_adapter_enabled("cursor", p))

    def test_cli_platform_only_and_status_json(self) -> None:
        from puppetmaster import platform_lock as pl

        with TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=False):
            os.environ.pop(pl.ONLY_ENV, None)
            p = self._path(tmp)
            rc = cli_main(["platform", "only", "cursor", "--registry-path", str(p)])
            self.assertEqual(rc, 0)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    ["platform", "status", "--registry-path", str(p), "--json"]
                )
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["enabled"], ["cursor"])
            self.assertTrue(data["restricted"])
            self.assertIn("claude-code", data["disabled"])

    def test_task_creation_refuses_lock_disabled_adapter(self) -> None:
        """The kernel gate: a spec hardcoded to a disabled platform must fail
        the job at task creation, never run (field report: an agentic-only
        lock still executed a swarm on Cursor because only routing checked
        the lock and the router's no-eligible-model fall-through passed the
        spec straight to dispatch)."""
        from puppetmaster import platform_lock as pl
        from puppetmaster.models import JobStatus
        from puppetmaster.platform_lock import PlatformLockedError

        specs = [WorkerSpec(role="audit", instruction="audit", adapter="cursor")]
        with TemporaryDirectory() as tmp, patch.dict(
            os.environ, {pl.ONLY_ENV: "agentic"}
        ):
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            with self.assertRaises(PlatformLockedError) as ctx:
                Orchestrator(store).run("locked platform", specs=specs)
            self.assertEqual(ctx.exception.adapters, ["cursor"])
            self.assertEqual(ctx.exception.enabled, ["agentic"])
            jobs = store.list_jobs()
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0].status, JobStatus.FAILED)
            events = store.read_events(jobs[0].id)
            locked = [e for e in events if e["event"] == "platform.locked"]
            self.assertEqual(len(locked), 1)
            self.assertEqual(locked[0]["payload"]["adapters"], ["cursor"])

    def test_mcp_platform_verbs_fail_fast_when_lock_disabled(self) -> None:
        """Platform-specific MCP verbs must refuse before spawning a launcher
        when their hardcoded platform is disabled by the lock."""
        from puppetmaster import mcp_server
        from puppetmaster import platform_lock as pl

        args = {"goal": "audit the repo"}
        with patch.dict(os.environ, {pl.ONLY_ENV: "agentic"}), patch.object(
            mcp_server, "start_cli"
        ) as spawn, patch.object(mcp_server, "run_worker_cli") as run_spawn:
            blocked_calls = [
                mcp_server.start_cursor_swarm(dict(args)),
                mcp_server.start_cursor(dict(args)),
                mcp_server.run_cursor(dict(args), review=True),
                mcp_server.start_claude(dict(args)),
                mcp_server.start_codex(dict(args)),
                mcp_server.start_openai(dict(args)),
                mcp_server.start_swarm({**args, "adapter": "cursor"}),
            ]
        for result in blocked_calls:
            self.assertTrue(result.get("isError"), msg=result)
            body = json.loads(result["content"][0]["text"])
            self.assertIn("platform lock", body["error"])
            self.assertEqual(body["enabled"], ["agentic"])
        spawn.assert_not_called()
        run_spawn.assert_not_called()

    def test_mcp_platform_verb_passes_when_enabled(self) -> None:
        from puppetmaster import mcp_server
        from puppetmaster import platform_lock as pl

        with TemporaryDirectory() as state_dir, patch.dict(os.environ, {pl.ONLY_ENV: "cursor"}), patch.object(
            mcp_server, "start_cli", return_value={"ok": True}
        ) as spawn:
            result = mcp_server.start_cursor_swarm({"goal": "audit the repo", "state_dir": state_dir})
        self.assertEqual(result, {"ok": True})
        spawn.assert_called_once()

    def test_env_override_wins_over_file(self) -> None:
        from puppetmaster import platform_lock as pl

        with TemporaryDirectory() as tmp:
            p = self._path(tmp)
            pl.set_enabled({"codex"}, p)  # file says codex only
            with patch.dict(os.environ, {pl.ONLY_ENV: "cursor,openai"}):
                self.assertEqual(pl.enabled_adapters(p), {"cursor", "openai"})
                self.assertEqual(pl.active_allowlist(p), frozenset({"cursor", "openai"}))

class AutoEscalationTests(unittest.TestCase):
    """Confidence-based mid-run escalation: a COMPLETE task whose verification
    confidence is below threshold gets re-dispatched one capability tier up."""

    def _setup(self, tmp, *, confidence, model_id, payload_extra=None):
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
        from puppetmaster.store import SwarmStore

        store = SwarmStore(Path(tmp) / ".puppetmaster")
        job = store.create_job("do the work")
        payload = {
            "auto_route": True,
            "router_model_id": model_id,
            "model": "x",
            **_persist_test_registry(tmp, self._registry()),
        }
        payload.update(payload_extra or {})
        task = Task(
            job_id=job.id, role="implement", instruction="implement the thing",
            adapter="cursor", status=TaskStatus.COMPLETE, payload=payload,
        )
        store.save_task(task)
        store.save_artifact(Artifact(
            job_id=job.id, task_id=task.id, type=ArtifactType.VERIFICATION,
            created_by="w", payload={"check": "self", "result": "done"},
            confidence=confidence, evidence=["adapter:cursor"],
        ))
        return store, job, task

    def _registry(self):
        from puppetmaster.model_registry import ModelSpec

        return [
            ModelSpec(id="cursor/composer-2-5", adapter="cursor", adapter_model_name="composer-2.5", capability_score=55, billing="plan", tags=["cursor"]),
            ModelSpec(id="cursor/gpt-5-5", adapter="cursor", adapter_model_name="gpt-5.5", capability_score=90, billing="plan", tags=["cursor"]),
        ]

    def _plan_billing(self, adapter, **kw):
        from puppetmaster.platform_billing import BillingStatus

        return BillingStatus(adapter=adapter, billing="plan", healthy=True, detail="ok", evidence=[])

    def _run_reroute(self, store, job):
        from unittest.mock import patch

        from puppetmaster.orchestrator import Orchestrator

        orch = Orchestrator(store)
        with patch("puppetmaster.platform_billing.detect_adapter_billing", side_effect=self._plan_billing), \
             patch("puppetmaster.platform_lock.is_adapter_enabled", return_value=True):
            return orch._reroute_low_confidence(job)

    def test_escalates_low_confidence_to_stronger_model(self) -> None:
        from puppetmaster.models import TaskStatus

        with TemporaryDirectory() as tmp:
            store, job, task = self._setup(
                tmp, confidence=0.5, model_id="cursor/composer-2-5",
                payload_extra={"min_confidence": 0.8},
            )
            rerouted = self._run_reroute(store, job)
            self.assertEqual(rerouted, 1)
            updated = store.get_task_by_id(task.id)
            self.assertEqual(updated.status, TaskStatus.QUEUED)
            self.assertEqual(updated.payload["router_model_id"], "cursor/gpt-5-5")
            self.assertEqual(updated.payload["escalation_attempts"], 1)
            self.assertEqual(updated.payload["escalated_from_model"], "cursor/composer-2-5")
            # A router-escalation ROUTING artifact records the why.
            arts = [a for a in store.list_artifacts(job.id) if a.created_by == "router-escalation"]
            self.assertEqual(len(arts), 1)
            self.assertEqual(arts[0].payload["escalated_from_model"], "cursor/composer-2-5")

    def test_bounded_by_max_attempts(self) -> None:
        from puppetmaster.orchestrator import _MAX_ESCALATION_ATTEMPTS

        with TemporaryDirectory() as tmp:
            store, job, task = self._setup(
                tmp, confidence=0.3, model_id="cursor/composer-2-5",
                payload_extra={"min_confidence": 0.9, "escalation_attempts": _MAX_ESCALATION_ATTEMPTS},
            )
            self.assertEqual(self._run_reroute(store, job), 0)


class RoutingAuditTests(unittest.TestCase):
    """The read-only self-audit recommender: aggregation + conservative
    suggestions + the store collector."""

    def _rec(self, model_id, *, conf=None, needed=40, cost=0.001,
             escalated=False, escalated_from=None, fell_back=False,
             adapter="cursor"):
        from puppetmaster.audit import TaskAuditRecord

        return TaskAuditRecord(
            model_id=model_id, adapter=adapter, capability_needed=needed,
            est_cost_usd=cost, confidence=conf, escalated=escalated,
            escalated_from=escalated_from, fell_back=fell_back,
        )

    def test_self_signal_is_diagnostic_only_not_routing_authority(self) -> None:
        from puppetmaster.audit import build_audit_report

        # weak/55 is the initial pick on 6 tasks; 4 escalate away to strong/80.
        records = []
        for _ in range(4):
            records.append(self._rec("strong/80", conf=0.95, escalated=True,
                                      escalated_from="weak/55"))
        for _ in range(2):
            records.append(self._rec("weak/55", conf=0.5))
        report = build_audit_report(
            records, {"weak/55": 55, "strong/80": 80}, min_sample=5
        )
        weak = next(m for m in report.models if m.model_id == "weak/55")
        self.assertEqual(weak.selections, 6)  # 2 retained + 4 escalated away
        self.assertAlmostEqual(weak.escalated_away_rate, 4 / 6, places=2)
        self.assertEqual(weak.flags, ["weak-self-signal"])
        self.assertIsNone(weak.suggested_score)
        self.assertEqual(report.suggestions, [])
        self.assertEqual(report.role_scorecard_suggestions, [])

    def test_well_calibrated_model_gets_no_suggestion(self) -> None:
        from puppetmaster.audit import build_audit_report

        records = [self._rec("ok/60", conf=0.8, needed=55) for _ in range(8)]
        report = build_audit_report(records, {"ok/60": 60})
        ok = next(m for m in report.models if m.model_id == "ok/60")
        self.assertEqual(ok.flags, [])
        self.assertIsNone(ok.suggested_score)
        self.assertEqual(report.suggestions, [])

    def _rec_with_tokens(self, model_id, *, est_in, est_out, act_in, act_out,
                         measured, cost=0.001):
        from puppetmaster.audit import TaskAuditRecord

        return TaskAuditRecord(
            model_id=model_id, adapter="cursor", capability_needed=40,
            est_cost_usd=cost, confidence=0.9, escalated=False,
            escalated_from=None, fell_back=False,
            est_tokens_in=est_in, est_tokens_out=est_out,
            actual_tokens_in=act_in, actual_tokens_out=act_out,
            actual_tokens_measured=measured,
        )

    def test_cost_drift_uses_injected_price_fn(self) -> None:
        from puppetmaster.audit import build_audit_report

        records = [
            self._rec_with_tokens("metered/70", est_in=1000, est_out=0,
                                  act_in=2000, act_out=0, measured=True, cost=0.001),
            # A task with no actuals must not anchor the cost-drift denominator,
            # even though its est_cost still counts toward headline est spend.
            self._rec("metered/70", conf=0.9, cost=0.005),
        ]
        # $1/Mtok input -> 2000 tokens actual = $0.002 actual vs $0.001 estimated.
        report = build_audit_report(
            records, {"metered/70": 70},
            actual_cost_fn=lambda mid, tin, tout: (tin / 1_000_000.0) * 1.0,
        )
        m = next(x for x in report.models if x.model_id == "metered/70")
        self.assertAlmostEqual(m.actual_spend_usd, 0.002, places=6)
        self.assertAlmostEqual(m.cost_drift_ratio, 2.0, places=3)
        self.assertAlmostEqual(report.total_actual_spend_usd, 0.002, places=6)
        # Denominator is the reconciled task's est ($0.001), NOT all-tasks est.
        self.assertAlmostEqual(report.total_est_spend_reconciled_usd, 0.001, places=6)
        self.assertAlmostEqual(report.cost_drift_ratio, 2.0, places=3)

    def test_collect_records_captures_token_usage(self) -> None:
        from puppetmaster.audit import build_audit_report, collect_records
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("recon goal")
            task = Task(
                job_id=job.id, role="implement", instruction="do it",
                adapter="cursor", status=TaskStatus.COMPLETE,
                payload={
                    "router_model_id": "m/60",
                    "router_capability_needed": 60,
                    "router_estimated_cost_usd": 0.001,
                },
            )
            store.save_task(task)
            store.save_artifact(Artifact(
                job_id=job.id, task_id=task.id, type=ArtifactType.ROUTING,
                created_by="router",
                payload={"model_id": "m/60", "adapter": "cursor",
                         "policy": "balanced", "capability_needed": 60,
                         "estimated_cost_usd": 0.001,
                         "estimated_tokens_in": 800, "estimated_tokens_out": 200},
                confidence=0.9, evidence=["role:implement"],
            ))
            store.save_artifact(Artifact(
                job_id=job.id, task_id=task.id, type=ArtifactType.VERIFICATION,
                created_by="w",
                payload={"check": "x", "result": "passed",
                         "tokens_in": 1200, "tokens_out": 300,
                         "tokens_estimated": False},
                confidence=0.92, evidence=["e"],
            ))

            records, jobs = collect_records(store)
            self.assertEqual(len(records), 1)
            r = records[0]
            self.assertEqual(r.est_tokens_total, 1000)
            self.assertEqual(r.actual_tokens_total, 1500)
            self.assertTrue(r.actual_tokens_measured)
            self.assertTrue(r.has_actuals)

            report = build_audit_report(records, {"m/60": 60})
            self.assertEqual(report.total_est_tokens, 1000)
            self.assertEqual(report.total_actual_tokens, 1500)
            self.assertAlmostEqual(report.token_drift_ratio, 1.5, places=3)


class CodegraphUsageTests(unittest.TestCase):
    """The local, numbers-only codegraph usage log + its aggregation."""

    def _with_log(self, tmp):
        import os
        os.environ["PUPPETMASTER_CODEGRAPH_USAGE_LOG"] = str(Path(tmp) / "usage.jsonl")
        os.environ.pop("PUPPETMASTER_CODEGRAPH_USAGE", None)

    def tearDown(self) -> None:
        import os
        os.environ.pop("PUPPETMASTER_CODEGRAPH_USAGE_LOG", None)
        os.environ.pop("PUPPETMASTER_CODEGRAPH_USAGE", None)

    def test_record_is_numbers_only_and_aggregates(self) -> None:
        from puppetmaster import codegraph_usage as cu

        with TemporaryDirectory() as tmp:
            self._with_log(tmp)
            cu.record_query(command="context", cwd="/repo", result_chars=4000,
                            latency_ms=120.0, ok=True, caller="mcp", query_chars=30)
            cu.record_query(command="search", cwd="/repo", result_chars=800,
                            latency_ms=40.0, ok=True, caller="swarm", query_chars=12)
            recs = cu.load_usage()
            self.assertEqual(len(recs), 2)
            # cwd is a privacy-preserving hash, not the raw path.
            import hashlib
            expected = hashlib.sha256(str(Path("/repo").resolve()).encode("utf-8")).hexdigest()[:12]
            self.assertEqual(recs[0]["cwd"], expected)
            # numbers-only: never stores the query text itself.
            self.assertNotIn("query", recs[0])
            self.assertEqual(recs[0]["context_tokens"], 1000)  # 4000 // 4
            agg = cu.aggregate(recs, exploration_baseline_tokens=8000,
                               input_price_per_mtok=1.0)
            self.assertEqual(agg["queries"], 2)
            self.assertEqual(agg["context_tokens_fed"], 1200)  # 1000 + 200
            self.assertEqual(agg["avoided_exploration_tokens_est"], 16000)
            self.assertEqual(agg["net_tokens_saved_est"], 14800)


class ReadsLogTests(unittest.TestCase):
    """The $0 follow-up reads counter — user-facing result reads only."""

    def _with_log(self, tmp):
        import os
        os.environ["PUPPETMASTER_READS_LOG"] = str(Path(tmp) / "reads.jsonl")
        os.environ.pop("PUPPETMASTER_READS_USAGE", None)

    def tearDown(self) -> None:
        import os
        os.environ.pop("PUPPETMASTER_READS_LOG", None)
        os.environ.pop("PUPPETMASTER_READS_USAGE", None)

    def test_disabled_writes_nothing(self) -> None:
        import os
        from puppetmaster import reads_log as rl

        with TemporaryDirectory() as tmp:
            self._with_log(tmp)
            os.environ["PUPPETMASTER_READS_USAGE"] = "0"
            rl.record_read("show", caller="cli")
            self.assertEqual(rl.load_reads(), [])

class MemoryCostLogTests(unittest.TestCase):
    """Promoted-memory injection overhead accounting."""

    def _with_log(self, tmp):
        os.environ["PUPPETMASTER_MEMORY_COST_LOG_PATH"] = str(Path(tmp) / "memory_cost.jsonl")
        os.environ.pop("PUPPETMASTER_MEMORY_COST_LOG", None)

    def tearDown(self) -> None:
        os.environ.pop("PUPPETMASTER_MEMORY_COST_LOG_PATH", None)
        os.environ.pop("PUPPETMASTER_MEMORY_COST_LOG", None)

    def test_savings_cli_includes_memory_injection_overhead(self) -> None:
        from argparse import Namespace
        from io import StringIO

        from puppetmaster import memory_cost_log as mcl
        from puppetmaster.cli.commands_gate import _run_savings_command

        with TemporaryDirectory() as tmp:
            self._with_log(tmp)
            mcl.record_memory_injection(
                job_id="job_cli",
                record_count=2,
                memory=[
                    {"scope": "swarm.findings", "statement": "alpha beta workers"},
                    {"scope": "swarm.decisions", "statement": "gamma delta workers"},
                ],
            )
            out = StringIO()
            with patch("sys.stdout", out):
                code = _run_savings_command(
                    Namespace(backend="file", window=None, json=False, all_projects=False),
                    Path(tmp) / ".puppetmaster",
                )
            self.assertEqual(code, 0)
            rendered = out.getvalue()
            self.assertIn("Memory injection overhead (spend, not savings)", rendered)
            self.assertIn("injection(s)", rendered)

class EnsureCursorSdkTests(unittest.TestCase):
    """Bootstrap @cursor/sdk for pip/pipx installs (wheels can't ship node_modules)."""

    def test_npm_install_never_writes_the_manifest_at_the_prefix(self) -> None:
        """`npm install --prefix X` also writes X/package.json without --no-save.

        The default prefix is ``puppetmaster/..`` -- site-packages for a pip
        install, but the *repo root* for an editable install, an sdist, or a
        Docker COPY of the source. There it rewrote the project's own tracked
        package.json, bumping @cursor/sdk past its pinned range so a later
        `git commit -a` shipped a dependency change nobody asked for. Node
        resolves node_modules without reading that manifest, so --no-save
        costs nothing and is the fix.
        """
        from types import SimpleNamespace

        from puppetmaster.installers import ensure_cursor_sdk

        with TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "repo"
            prefix.mkdir()
            manifest = prefix / "package.json"
            original = '{"optionalDependencies": {"@cursor/sdk": "^1.0.26"}}'
            manifest.write_text(original, encoding="utf-8")
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return SimpleNamespace(returncode=0, stdout="added 7 packages", stderr="")

            with patch(
                "puppetmaster.diagnostics._find_cursor_sdk_install",
                side_effect=[None, prefix / "node_modules" / "@cursor" / "sdk"],
            ), patch("puppetmaster.installers.subprocess.run", side_effect=fake_run):
                result = ensure_cursor_sdk(
                    package_root=prefix, npm_executable="/usr/local/bin/npm"
                )

            self.assertEqual(result.status, "installed")
            self.assertIn(
                "--no-save",
                calls[0],
                "without --no-save npm rewrites the manifest at the prefix",
            )
            # The flag must precede --prefix's value, not trail the whole
            # command, or npm treats it as a package name.
            self.assertLess(calls[0].index("--no-save"), calls[0].index("--prefix"))
            self.assertEqual(
                manifest.read_text(encoding="utf-8"),
                original,
                "the manifest at the prefix must be byte-identical afterwards",
            )


    def test_installs_via_npm_into_package_root(self) -> None:
        from types import SimpleNamespace

        from puppetmaster.installers import ensure_cursor_sdk

        sdk_path = Path("/fake/site-packages/node_modules/@cursor/sdk")
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout="added 13 packages", stderr="")

        with patch(
            "puppetmaster.diagnostics._find_cursor_sdk_install",
            side_effect=[None, sdk_path],
        ), patch("puppetmaster.installers.subprocess.run", side_effect=fake_run):
            result = ensure_cursor_sdk(
                package_root=Path("/fake/site-packages"),
                npm_executable="/usr/local/bin/npm",
            )
        self.assertEqual(result.status, "installed")
        self.assertEqual(result.location, str(sdk_path))
        self.assertEqual(
            calls[0],
            [
                "/usr/local/bin/npm",
                "install",
                "@cursor/sdk",
                "--no-save",
                "--prefix",
                "/fake/site-packages",
            ],
        )

    def test_error_when_npm_fails(self) -> None:
        from types import SimpleNamespace

        from puppetmaster.installers import ensure_cursor_sdk

        def fake_run(cmd, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="npm ERR! network timeout")

        with TemporaryDirectory() as tmp, \
                patch("puppetmaster.diagnostics._find_cursor_sdk_install", return_value=None), \
                patch("puppetmaster.installers.subprocess.run", side_effect=fake_run):
            result = ensure_cursor_sdk(
                package_root=Path(tmp),
                npm_executable="/usr/local/bin/npm",
            )
        self.assertEqual(result.status, "error")
        self.assertIn("npm ERR! network timeout", result.detail)


class SetupPlatformStepTests(unittest.TestCase):
    """The `setup` wizard's platform-lock step (non-interactive paths)."""

    def setUp(self) -> None:
        import os
        from puppetmaster import platform_lock as pl

        self._env_before = {
            "PUPPETMASTER_MODELS_PATH": os.environ.get("PUPPETMASTER_MODELS_PATH"),
            pl.ONLY_ENV: os.environ.get(pl.ONLY_ENV),
        }

    def _args(self, **kw):
        from types import SimpleNamespace
        base = {"platforms": None, "skip_platforms": False}
        base.update(kw)
        return SimpleNamespace(**base)

    def _isolated(self, tmp):
        import os
        from puppetmaster import platform_lock as pl
        os.environ["PUPPETMASTER_MODELS_PATH"] = str(Path(tmp) / "models.json")
        os.environ.pop(pl.ONLY_ENV, None)

    def tearDown(self) -> None:
        import os

        for key, value in self._env_before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_unknown_platform_returns_error_and_writes_nothing(self) -> None:
        from puppetmaster.cli import _setup_platform_step
        from puppetmaster import platform_lock as pl
        with TemporaryDirectory() as tmp:
            self._isolated(tmp)
            rc = _setup_platform_step(self._args(platforms="banana"))
            self.assertEqual(rc, 1)
            self.assertFalse(pl.is_restricted())

    def test_first_run_noninteractive_fails_without_platforms(self) -> None:
        """First-run non-interactive setup must not auto-lock to detected platforms."""
        from puppetmaster.cli import _setup_platform_step
        from puppetmaster import platform_lock as pl

        with TemporaryDirectory() as tmp:
            self._isolated(tmp)
            detected = {"cursor": False, "claude-code": True, "codex": True, "openai": False, "hermes": False}
            with patch("puppetmaster.cli._detected_platforms", return_value=detected), \
                    patch("sys.stdin.isatty", return_value=False):
                rc = _setup_platform_step(self._args())
            self.assertEqual(rc, 1)
            self.assertFalse(pl.is_configured())
            self.assertFalse(pl.is_restricted())

    def test_noninteractive_respects_existing_lock(self) -> None:
        from puppetmaster.cli import _setup_platform_step
        from puppetmaster import platform_lock as pl

        with TemporaryDirectory() as tmp:
            self._isolated(tmp)
            pl.set_enabled({"cursor"})
            detected = {"cursor": False, "claude-code": True, "codex": False, "openai": False, "hermes": False}
            with patch("puppetmaster.cli._detected_platforms", return_value=detected), \
                    patch("sys.stdin.isatty", return_value=False):
                rc = _setup_platform_step(self._args())
            self.assertEqual(rc, 0)
            self.assertEqual(pl.enabled_adapters(), {"cursor"})

    def test_explicit_platforms_all_enables_every_adapter(self) -> None:
        from puppetmaster.cli import _setup_platform_step
        from puppetmaster import platform_lock as pl

        with TemporaryDirectory() as tmp:
            self._isolated(tmp)
            rc = _setup_platform_step(self._args(platforms="all"))
            self.assertEqual(rc, 0)
            self.assertTrue(pl.is_configured())
            self.assertEqual(pl.enabled_adapters(), set(pl.KNOWN_ADAPTERS))
            self.assertFalse(pl.is_restricted())

    def test_interactive_first_run_reprompts_then_locks(self) -> None:
        from puppetmaster.cli import _setup_platform_step
        from puppetmaster import platform_lock as pl

        with TemporaryDirectory() as tmp:
            self._isolated(tmp)
            detected = {a: False for a in pl.KNOWN_ADAPTERS}
            detected["cursor"] = True
            inputs = iter(["", "cursor"])
            with patch("puppetmaster.cli._detected_platforms", return_value=detected), \
                    patch("sys.stdin.isatty", return_value=True), \
                    patch("builtins.input", lambda _prompt="": next(inputs)):
                rc = _setup_platform_step(self._args())
            self.assertEqual(rc, 0)
            self.assertEqual(pl.enabled_adapters(), {"cursor"})

    def test_state_display_flags_undetected_platforms(self) -> None:
        from puppetmaster.cli import _setup_platform_step

        with TemporaryDirectory() as tmp:
            self._isolated(tmp)
            detected = {"cursor": False, "claude-code": True, "codex": True, "openai": False, "hermes": False}
            buf = io.StringIO()
            with patch("puppetmaster.cli._detected_platforms", return_value=detected):
                with contextlib.redirect_stdout(buf):
                    rc = _setup_platform_step(self._args(platforms="cursor"))
            self.assertEqual(rc, 0)
            output = buf.getvalue()
            self.assertIn("not detected on this machine", output)
            self.assertIn("enabled anyway (explicit --platforms)", output)

class RoutingBaselineSnapshotTests(unittest.TestCase):
    """The router stamps a decision-time savings baseline onto every decision."""

    def _registry(self):
        from puppetmaster.model_registry import ModelSpec
        return [
            ModelSpec(id="cheap/40", adapter="cursor", adapter_model_name="c",
                      capability_score=40, input_per_mtok_usd=0.1, output_per_mtok_usd=0.2),
            ModelSpec(id="frontier/95", adapter="cursor", adapter_model_name="f",
                      capability_score=95, input_per_mtok_usd=5.0, output_per_mtok_usd=25.0),
        ]

    def test_baseline_respects_billing_gate_no_overclaim(self) -> None:
        # Regression: with API billing forbidden, the baseline can't be an
        # API model the run could never have used — that would overclaim savings.
        from puppetmaster.model_registry import ModelSpec
        from puppetmaster.router import route_task, TaskSignals

        registry = [
            ModelSpec(id="plan/only", adapter="claude-code", adapter_model_name="p",
                      capability_score=60, input_per_mtok_usd=0.0,
                      output_per_mtok_usd=0.0, billing="plan", tags=["plan"]),
            ModelSpec(id="api/giant", adapter="openai", adapter_model_name="g",
                      capability_score=99, input_per_mtok_usd=5.0,
                      output_per_mtok_usd=30.0, billing="api", tags=["openai"]),
        ]
        d = route_task(
            TaskSignals(role="explore", instruction="tiny lookup",
                        allow_api_billing=False),
            registry, policy="balanced",
        )
        p = d.to_artifact_payload()
        # baseline must be the plan model, and savings must be zero (no overclaim).
        self.assertEqual(p["baseline_model_id"], "plan/only")
        self.assertEqual(p["baseline_cost_usd"], 0.0)

class SavingsLedgerTests(unittest.TestCase):
    """Policy-aware savings aggregation with the two honesty rules."""

    def _rec(self, policy, chosen, baseline, has_baseline=True,
             picked="cheap/40", baseline_id="frontier/95"):
        from puppetmaster.savings import RoutingRecord
        return RoutingRecord(policy=policy, chosen_cost_usd=chosen,
                             baseline_cost_usd=baseline, has_baseline=has_baseline,
                             picked_model_id=picked, baseline_model_id=baseline_id)

    def test_counterfactual_prices_tokens_against_reference(self) -> None:
        from puppetmaster.savings import (
            RoutingRecord,
            compute_counterfactual,
            resolve_counterfactual_model,
        )
        from puppetmaster.model_registry import ModelSpec

        registry = [
            ModelSpec(id="plan/top", adapter="cursor", adapter_model_name="t",
                      capability_score=90, input_per_mtok_usd=0.0,
                      output_per_mtok_usd=0.0, billing="plan"),
            ModelSpec(id="api/frontier", adapter="openai", adapter_model_name="f",
                      capability_score=88, input_per_mtok_usd=5.0,
                      output_per_mtok_usd=30.0, billing="api"),
        ]
        # Default reference = highest-capability *priced* model, not the $0 giant.
        ref = resolve_counterfactual_model(registry)
        self.assertEqual(ref.id, "api/frontier")

        recs = [
            RoutingRecord(policy="balanced", chosen_cost_usd=0.0,
                          baseline_cost_usd=0.0, has_baseline=False,
                          tokens_in=1_000_000, tokens_out=1_000_000),
        ]
        cf = compute_counterfactual(recs, ref)
        self.assertTrue(cf.reference_priced)
        # 1M in @ $5 + 1M out @ $30 = $35 naive; actual $0 (plan) -> avoided $35.
        self.assertAlmostEqual(cf.naive_cost_usd, 35.0, places=4)
        self.assertAlmostEqual(cf.actual_cost_usd, 0.0, places=4)
        self.assertAlmostEqual(cf.avoided_usd, 35.0, places=4)
        self.assertEqual(cf.tasks, 1)

    def test_collect_dedups_router_artifacts_by_task_id(self) -> None:
        from puppetmaster.savings import collect_routing_records
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("g")
            task = Task(job_id=job.id, role="implement", instruction="x",
                        adapter="cursor", status=TaskStatus.COMPLETE)
            store.save_task(task)
            # Two 'router' artifacts for the SAME task (e.g. a re-dispatch) must
            # be counted once, not twice — no inflated savings.
            for _ in range(2):
                store.save_artifact(Artifact(
                    job_id=job.id, task_id=task.id, type=ArtifactType.ROUTING,
                    created_by="router",
                    payload={"model_id": "cheap/40", "adapter": "cursor",
                             "policy": "balanced", "estimated_cost_usd": 0.0,
                             "baseline_cost_usd": 0.05},
                    confidence=0.9, evidence=["r"]))
            records, _, _ = collect_routing_records([store])
            self.assertEqual(len(records), 1)

class PuppetmasterFrictionFixTests(unittest.TestCase):
    """Coverage for the JAD-migration friction-log fixes (stalled reaper, mode
    banner, show fallback, finalize, wait, codegraph flag hoist, routing flags)."""

    def _store(self, tmp: str):
        store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
        store.init()
        return store

    def test_default_worker_routed_to_claude_code_plans_and_skips_guard(self) -> None:
        """A default worker (the ``implement`` planning role) auto-routed to
        claude-code must run at ``permission_mode=plan`` and skip the
        write-capable worktree guard — sourced from the real DEFAULT_WORKERS
        payload, not a hand-written one."""
        from puppetmaster.workers import DEFAULT_WORKERS

        spec = next(s for s in DEFAULT_WORKERS if s.role == "implement")
        streamed = StreamedProcess(
            returncode=0,
            stdout='{"result":"Produced an implementation plan; no edits."}',
            stderr="",
            timed_out=False,
            live_log_path=None,
        )
        task = Task(
            id="t-default-claude-plan",
            job_id="job-default-claude-plan",
            role=spec.role,
            instruction=spec.instruction,
            adapter="claude-code",
            payload={**spec.payload, "cwd": ".", "disable_codegraph": True},
        )
        dirty = {
            "sha": "s",
            "tree": "t",
            "changed_files": ["puppetmaster/workers.py"],
            "untracked_files": [],
            "diff": "diff --git a/puppetmaster/workers.py b/puppetmaster/workers.py",
        }
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/claude"), patch(
            "puppetmaster.adapters.git_snapshot", side_effect=[dirty, dirty]
        ), patch("puppetmaster.adapters.worktree_guard") as guard, patch(
            "puppetmaster.adapters.run_streamed_subprocess", return_value=streamed
        ) as run:
            artifacts = ClaudeCodeAdapter().run(task, "goal", "worker")

        guard.assert_not_called()
        command = run.call_args.kwargs["command"]
        # Read-only intent stays "plan" in Puppetmaster, but the CLI must not run
        # Claude Code's plan mode (it files the report under ~/.claude/plans).
        mode = command[command.index("--permission-mode") + 1]
        self.assertEqual(mode, "dontAsk")
        self.assertEqual(command[command.index("--allowedTools") + 1], "Read,Grep,Glob")
        self.assertEqual(command[command.index("--disallowedTools") + 1], "Edit,Write,NotebookEdit")
        self.assertEqual(artifacts[0].payload["permission_mode"], "plan")
        self.assertIn("permission_mode:plan", artifacts[0].evidence)

    def test_browser_swarm_specs_fans_out_independent_workers(self) -> None:
        from puppetmaster.browser import browser_swarm_specs

        specs = browser_swarm_specs(
            ["QA route classes", "QA airports", "QA maintenance"], cwd="/repo"
        )
        self.assertEqual(len(specs), 3)
        roles = [s.role for s in specs]
        self.assertEqual(roles, ["browser-1", "browser-2", "browser-3"])
        # Independent: no cross-worker dependencies, so they run in parallel.
        self.assertTrue(all(not s.depends_on_roles for s in specs))
        # A single task keeps the clean "browser" role.
        self.assertEqual(browser_swarm_specs(["only one"], cwd="/repo")[0].role, "browser")

    def test_mcp_browser_swarm_command_builds_cli_argv(self) -> None:
        from puppetmaster.mcp_server import browser_swarm_command

        command = browser_swarm_command(
            {
                "tasks": ["QA route classes", "QA airports"],
                "cwd": "/repo",
                "min_capability": 85,
                "worker_mode": "subprocess",
                "adapter": "agentic",
            }
        )
        self.assertEqual(command[0], "browser")
        self.assertIn("QA route classes", command)
        self.assertIn("QA airports", command)
        self.assertIn("--cwd", command)
        self.assertEqual(command[command.index("--min-capability") + 1], "85")
        self.assertEqual(command[command.index("--adapter") + 1], "agentic")
        with self.assertRaises(ValueError):
            browser_swarm_command({"tasks": []})

    # --- edit verb (Tier 2: lightweight single in-place edit) -----------
    def test_build_edit_payload_defaults_are_cheap_inplace(self) -> None:
        from puppetmaster.workers import build_edit_payload

        p = build_edit_payload(
            instruction="fix the bug", cwd="/repo", adapter="hermes"
        )
        # In-place: dirty tree allowed, no isolated worktree guard.
        self.assertTrue(p["allow_dirty"])
        self.assertTrue(p["allow_non_worktree"])
        # Actually edits (→ swarm_mode == edit).
        self.assertEqual(p["mode"], "implement")
        # Cheap auto-routing by default, pinned to the chosen adapter only.
        self.assertTrue(p["auto_route"])
        self.assertEqual(p["routing_policy"], "cheap")
        self.assertEqual(p["allowed_adapters"], ["hermes"])
        # CodeGraph stays on (no disable flag).
        self.assertNotIn("disable_codegraph", p)

    def test_pick_implement_adapter_priority_and_lock(self) -> None:
        from puppetmaster.workers import (
            NoImplementAdapterError,
            pick_implement_adapter,
        )

        # Priority order honored when several enabled AND all runnable: cursor
        # wins. (Availability is injected so the test doesn't depend on the host
        # actually having CURSOR_API_KEY + @cursor/sdk.)
        self.assertEqual(
            pick_implement_adapter(
                {"hermes", "cursor", "codex"}, is_available=lambda a: True
            ),
            "cursor",
        )
        # Falls through to the only enabled one (single explicit choice is
        # honored verbatim — availability is never second-guessed here).
        self.assertEqual(pick_implement_adapter({"hermes"}), "hermes")
        # Explicit request honored when enabled.
        self.assertEqual(
            pick_implement_adapter({"hermes", "codex"}, "codex"), "codex"
        )
        # Requested-but-disabled raises with context.
        with self.assertRaises(NoImplementAdapterError) as ctx:
            pick_implement_adapter({"hermes"}, "cursor")
        self.assertEqual(ctx.exception.requested, "cursor")
        # Non-implement adapter raises.
        with self.assertRaises(NoImplementAdapterError):
            pick_implement_adapter({"openai"}, "openai")
        # Nothing enabled raises.
        with self.assertRaises(NoImplementAdapterError):
            pick_implement_adapter(set())

    def test_pick_implement_adapter_prefers_available_over_cursor_default(self) -> None:
        """BLOCKER 1 regression: no lock (every adapter "enabled") + Cursor not
        runnable + Claude runnable must auto-pick claude-code, not silently land
        on cursor and then die on a missing CURSOR_API_KEY/Node/@cursor/sdk."""
        from puppetmaster import platform_lock as pl
        from puppetmaster.workers import pick_implement_adapter

        enabled = set(pl.KNOWN_ADAPTERS)  # what enabled_adapters() returns with no lock
        picked = pick_implement_adapter(
            enabled, is_available=lambda a: a == "claude-code"
        )
        self.assertEqual(picked, "claude-code")

    def test_pick_implement_adapter_raises_when_none_runnable(self) -> None:
        """BLOCKER 1 regression: when no enabled implement adapter is runnable,
        raise an actionable error rather than falling back to cursor."""
        from puppetmaster import platform_lock as pl
        from puppetmaster.workers import (
            NoImplementAdapterError,
            pick_implement_adapter,
        )

        enabled = set(pl.KNOWN_ADAPTERS)
        with self.assertRaises(NoImplementAdapterError) as ctx:
            pick_implement_adapter(enabled, is_available=lambda a: False)
        message = str(ctx.exception)
        # The message must name what to install/configure (actionable), and must
        # NOT silently resolve to a single 'cursor' pick.
        self.assertIn("claude-code", message)
        self.assertIn("install", message.lower())

    def test_edit_verb_e2e_through_orchestrator(self) -> None:
        """End-to-end: an edit spec runs through the real Orchestrator with a
        stub edit-capable adapter that makes a real on-disk change, completes,
        classifies the run as ``edit``, satisfies the auto-attached require_diff
        gate, and persists the worker's PATCH artifact. Network-free (the adapter
        is faked) — asserts the wiring spec → run → gate → edit mode → artifact,
        not the LLM (the live LLM path is verified separately via the CLI E2E).
        """
        import subprocess as _sp

        from puppetmaster.models import Artifact, ArtifactType
        from puppetmaster.orchestrator import Orchestrator
        from puppetmaster.workers import build_edit_spec

        with TemporaryDirectory() as tmp:
            # A real git repo so the require_diff gate (auto-attached for
            # mode=implement) can observe an actual change.
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "x.py").write_text("bug\n", encoding="utf-8")
            for cmd in (
                ["git", "init", "-q"],
                ["git", "config", "user.email", "t@t.co"],
                ["git", "config", "user.name", "t"],
                ["git", "add", "-A"],
                ["git", "commit", "-qm", "init"],
            ):
                _sp.run(cmd, cwd=repo, check=True, capture_output=True)

            store = self._store(tmp)
            spec = build_edit_spec(
                instruction="fix the bug", adapter="hermes", cwd=str(repo),
                auto_route=False,  # wiring test: don't depend on a model registry
            )

            class _FakeEditAdapter:
                def run(self, task, goal, worker_id):
                    # Make the real edit the require_diff gate expects.
                    (repo / "x.py").write_text("fixed\n", encoding="utf-8")
                    return [
                        Artifact(
                            job_id=task.job_id,
                            task_id=task.id,
                            type=ArtifactType.PATCH,
                            created_by=worker_id,
                            payload={
                                "change": "rewrite x.py: bug -> fixed",
                                "diff": "--- a/x.py\n+++ b/x.py\n@@\n-bug\n+fixed\n",
                                "files": ["x.py"],
                                "worker_diff_present": True,
                            },
                            confidence=0.9,
                            evidence=["adapter:hermes"],
                        )
                    ]

            with patch(
                "puppetmaster.workers.get_adapter", return_value=_FakeEditAdapter()
            ):
                result = Orchestrator(store).run(
                    "fix the bug", specs=[spec], lease_seconds=5,
                    worker_mode="inline",
                )

            self.assertEqual(result.mode, "edit")
            self.assertEqual(result.job.status, JobStatus.COMPLETE)
            self.assertTrue(
                any(a.type == ArtifactType.PATCH for a in result.artifacts),
                "edit run should persist a PATCH artifact",
            )
            # The require_diff gate is auto-attached for mode=implement and must
            # have observed the real change.
            self.assertEqual((repo / "x.py").read_text(encoding="utf-8"), "fixed\n")

    def test_mcp_edit_command_no_auto_route_flag(self) -> None:
        from puppetmaster import mcp_server

        cmd = mcp_server.edit_command(
            {"instruction": "x", "cwd": "/r", "auto_route": False}
        )
        self.assertIn("--no-auto-route", cmd)

    def test_mcp_run_edit_rejects_disabled_adapter(self) -> None:
        from puppetmaster import mcp_server

        with patch(
            "puppetmaster.platform_lock.enabled_adapters", return_value={"hermes"}
        ):
            result = mcp_server.run_edit(
                {"instruction": "x", "cwd": ".", "adapter": "cursor"}
            )
        self.assertTrue(result.get("isError"))

    # --- #2 / #4: stalled-job reaper -----------------------------------
    def test_reaper_does_not_take_a_reused_pid_for_the_orchestrator(self) -> None:
        from puppetmaster.liveness import reap_stalled_jobs

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("goal")
            store.update_job_status(job.id, JobStatus.RUNNING)
            # This process is alive, but it is not the process that recorded
            # the heartbeat: the pid was given to it later.
            store.write_json(
                store.job_dir(job.id) / "orchestrator.json",
                {
                    "pid": os.getpid(),
                    "identity": "an-earlier-process",
                    "host": __import__("socket").gethostname(),
                    "started_at": seconds_from_now(-30),
                    "heartbeat_at": seconds_from_now(-30),
                },
            )
            reaped = reap_stalled_jobs(store)
            self.assertEqual([r["reason"] for r in reaped], ["orchestrator_pid_gone"])

    def test_reaper_requeues_stale_tasks(self) -> None:
        from puppetmaster.liveness import reap_stalled_jobs

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("goal")
            store.update_job_status(job.id, JobStatus.RUNNING)
            # Fresh heartbeat from THIS process => orchestrator looks alive, so
            # the job is not stalled, but the dead worker's task is requeued.
            store.write_json(
                store.job_dir(job.id) / "orchestrator.json",
                {
                    "pid": os.getpid(),
                    "host": __import__("socket").gethostname(),
                    "started_at": seconds_from_now(-5),
                    "heartbeat_at": seconds_from_now(-1),
                },
            )
            stale = Task(
                job_id=job.id, role="r", instruction="i",
                status=TaskStatus.RUNNING,
                lease_owner="dead-worker",
                lease_expires_at=seconds_from_now(-30),
            )
            store.save_task(stale)
            reap_stalled_jobs(store)
            self.assertEqual(store.get_job(job.id).status, JobStatus.RUNNING)
            self.assertEqual(
                store.get_task_by_id(stale.id).status, TaskStatus.QUEUED
            )

    def test_finalize_stitches_and_completes(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("goal")
            store.update_job_status(job.id, JobStatus.RUNNING)
            rc = cli_main(
                ["--state-dir", str(store.root), "--backend", "sqlite", "finalize", job.id]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(store.get_job(job.id).status, JobStatus.COMPLETE)
            self.assertTrue(
                (store.job_dir(job.id) / "summaries" / "stitched.md").is_file()
            )

    def test_finalize_cli_run_fails_a_failed_job_with_degraded_artifacts(self) -> None:
        """A worker that exited non-zero leaves a failed job; the CLI must not exit 0."""
        from dataclasses import replace

        from puppetmaster.cli import finalize_cli_run
        from puppetmaster.orchestrator import RunResult

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = replace(store.create_job("goal"), status=JobStatus.FAILED)
            artifact = Artifact(
                job_id=job.id, task_id="t1", type=ArtifactType.VERIFICATION,
                created_by="w1", confidence=0.9, evidence=["adapter:hermes"],
                payload={"check": "run", "result": "failed"},
            )
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                rc = finalize_cli_run(RunResult(job=job, artifacts=[artifact], summary="",
                                                summary_path=Path(tmp) / "s.md", mode="edit"))
        self.assertEqual(rc, 1)

    # --- #6: codegraph global-flag hoisting ----------------------------
    def test_hoist_global_codegraph_flags(self) -> None:
        from puppetmaster.cli import _hoist_global_codegraph_flags

        cwd, timeout, remaining = _hoist_global_codegraph_flags(
            ["init", "--cwd", "/repo", "--timeout", "30"]
        )
        self.assertEqual(cwd, "/repo")
        self.assertEqual(timeout, 30)
        self.assertEqual(remaining, ["init"])

        cwd, _, remaining = _hoist_global_codegraph_flags(["search", "--cwd=/r", "foo"])
        self.assertEqual(cwd, "/r")
        self.assertEqual(remaining, ["search", "foo"])

        # Flags after a literal `--` are forwarded to codegraph untouched.
        cwd, _, remaining = _hoist_global_codegraph_flags(["--", "--cwd", "x"])
        self.assertIsNone(cwd)
        self.assertEqual(remaining, ["--", "--cwd", "x"])

    # --- #7: direct-adapter routing flags ------------------------------
    def test_routing_payload_from_args(self) -> None:
        from argparse import Namespace

        from puppetmaster.cli import routing_payload_from_args

        off = Namespace(auto_route=False)
        self.assertEqual(routing_payload_from_args(off, adapter="cursor"), {})

        on = Namespace(
            auto_route=True, routing_policy="cheap", max_cost_usd=0.5, min_capability=70
        )
        payload = routing_payload_from_args(on, adapter="cursor")
        self.assertTrue(payload["auto_route"])
        self.assertEqual(payload["allowed_adapters"], ["cursor"])
        self.assertEqual(payload["routing_policy"], "cheap")
        self.assertEqual(payload["max_cost_usd"], 0.5)
        self.assertEqual(payload["min_capability"], 70)

        # An allowlist alone still routes within it. Without routing, a
        # direct claude implement allowed only claude-code/opus-5-5 ran the
        # adapter's default claude-opus-5.
        pinned = Namespace(auto_route=False, allowed_models=["claude-code/opus-5-5"])
        payload = routing_payload_from_args(pinned, adapter="claude-code")
        self.assertTrue(payload["auto_route"])
        self.assertEqual(payload["allowed_adapters"], ["claude-code"])
        self.assertEqual(payload["allowed_model_ids"], ["claude-code/opus-5-5"])

    def test_direct_single_adapter_cli_sets_disable_memory_payload(self) -> None:
        captured = []

        def fake_run(self, goal, **kwargs):  # noqa: ANN001
            captured.append((goal, kwargs["specs"]))
            return object()

        with TemporaryDirectory() as tmp, patch(
            "puppetmaster.cli.Orchestrator.run", autospec=True, side_effect=fake_run
        ), patch("puppetmaster.cli.finalize_cli_run", return_value=0):
            state_dir = str(Path(tmp) / "state")
            cases = [
                ("claude-code", ["claude", "fresh claude", "--cwd", tmp, "--disable-memory"]),
                (
                    "openai",
                    ["openai", "fresh openai", "--cwd", tmp, "--disable-codegraph", "--disable-memory"],
                ),
                (
                    "codex",
                    ["codex", "fresh codex", "--cwd", tmp, "--disable-codegraph", "--disable-memory"],
                ),
            ]
            for adapter, command in cases:
                with self.subTest(adapter=adapter):
                    rc = cli_main(["--state-dir", state_dir, *command])
                    self.assertEqual(rc, 0)

        self.assertEqual([specs[0].adapter for _, specs in captured], ["claude-code", "openai", "codex"])
        self.assertEqual(
            [specs[0].payload.get("disable_memory") for _, specs in captured],
            [True, True, True],
        )

    def test_await_returns_nonzero_for_stalled(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("goal")
            store.update_job_status(job.id, JobStatus.STALLED)
            rc = cli_main(
                ["--state-dir", str(store.root), "--backend", "sqlite", "await", job.id]
            )
            self.assertEqual(rc, 1)

    def test_mcp_await_marks_stalled_as_error(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("goal")
            store.update_job_status(job.id, JobStatus.STALLED)
            result = call_tool(
                "puppetmaster_await_job",
                {
                    "cwd": tmp,
                    "state_dir": str(store.root),
                    "backend": "sqlite",
                    "job_id": job.id,
                    "timeout_seconds": 1,
                },
            )
            payload = json.loads(result["content"][0]["text"])
            self.assertTrue(result["isError"])
            self.assertEqual(payload["status"], "stalled")

class PuppetmasterLoudFailureTests(unittest.TestCase):
    """Tier-1 reliability: a run that did zero work must never look like success.

    Covers the blocked->FAILED veto (#1) and the built-in run-quality verdict
    (#10) that lets the parent stop eyeballing artifact composition.
    """

    def _blocked_artifact(self):
        from puppetmaster.adapters import verification_artifact
        from puppetmaster.models import Task

        task = Task(job_id="job_x", role="cursor", instruction="do the thing")
        return verification_artifact(
            task=task,
            worker_id="w1",
            adapter="cursor",
            check=task.instruction,
            result="blocked",
            confidence=0.8,
            evidence=["status:dirty-repo"],
            payload={"failure": "dirty_worktree"},
        )

    def _finding_artifact(self):
        from puppetmaster.models import Artifact, ArtifactType

        return Artifact(
            job_id="job_x",
            task_id="task_x",
            type=ArtifactType.FINDING,
            created_by="w1",
            confidence=0.9,
            evidence=["e"],
            payload={"finding": "something real", "detail": "x"},
        )

    def test_quality_degraded_for_agentic_failure_marker(self) -> None:
        from puppetmaster.adapters import verification_artifact
        from puppetmaster.models import Artifact, ArtifactType, Task
        from puppetmaster.quality import assess_run_quality

        task = Task(job_id="job_x", role="explore", instruction="x")
        verification = verification_artifact(
            task=task,
            worker_id="w1",
            adapter="agentic",
            check="x",
            result="degraded",
            confidence=0.65,
            evidence=["adapter:agentic"],
            payload={
                "stop_reason": "model_stopped",
                "failure": "empty_or_unstructured_agentic_result",
            },
        )
        risk = Artifact(
            job_id=task.job_id,
            task_id=task.id,
            type=ArtifactType.RISK,
            created_by="w1",
            confidence=0.85,
            evidence=["adapter:agentic", "result:empty-or-unstructured"],
            payload={"risk": "Agentic worker completed without structured findings."},
        )
        verdict = assess_run_quality([verification, risk])
        self.assertEqual(verdict["quality"], "degraded")
        self.assertFalse(verdict["trustworthy"])

    def test_quality_degraded_for_max_turns_without_findings(self) -> None:
        from puppetmaster.adapters import verification_artifact
        from puppetmaster.models import Task
        from puppetmaster.quality import assess_run_quality

        task = Task(job_id="job_x", role="explore", instruction="x")
        verification = verification_artifact(
            task=task,
            worker_id="w1",
            adapter="agentic",
            check="x",
            result="passed",
            confidence=0.9,
            evidence=["adapter:agentic"],
            payload={"stop_reason": "max_turns", "turns": 14},
        )
        verdict = assess_run_quality([verification])
        self.assertEqual(verdict["quality"], "degraded")
        self.assertIn("degraded/empty SDK results", verdict["reasons"][0])

    def test_warn_run_quality_treats_running_empty_job_as_in_progress(self) -> None:
        """A still-running job with no artifacts yet must not be warned as low-confidence."""
        from puppetmaster.cli import _warn_run_quality
        from puppetmaster.models import JobStatus

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("implement in flight")
            store.update_job_status(job.id, JobStatus.RUNNING)

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                _warn_run_quality(store, job.id)
            message = err.getvalue()
            self.assertIn("in progress", message)
            self.assertNotIn("low-confidence", message)

    def test_warn_run_quality_warns_when_finished_job_is_empty(self) -> None:
        """A terminal job that produced nothing still gets the low-confidence warning."""
        from puppetmaster.cli import _warn_run_quality
        from puppetmaster.models import JobStatus

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("finished but empty")
            store.update_job_status(job.id, JobStatus.COMPLETE)

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                _warn_run_quality(store, job.id)
            message = err.getvalue()
            self.assertIn("low-confidence", message)
            self.assertIn("empty", message)

    def test_worker_timeout_emits_blocked_artifact(self) -> None:
        """A killed-on-timeout worker records a blocked artifact so the run can't look done."""
        from puppetmaster.models import Task
        from puppetmaster.quality import assess_run_quality

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("long playwright run")
            task = Task(job_id=job.id, role="implement", instruction="e2e")
            store.save_task(task)

            Orchestrator(store)._emit_timeout_artifact(job, [task], timeout_seconds=600)

            artifacts = store.list_artifacts(job.id)
            self.assertTrue(artifacts)
            verdict = assess_run_quality(artifacts)
            self.assertEqual(verdict["quality"], "blocked")
            self.assertIn("worker_timeout", verdict["blocking_failures"])

    def test_extended_but_quiet_run_is_not_reported_as_hitting_the_cap(self) -> None:
        """Because the progress signal is really liveness, nearly every worker
        gets extended -- so `extended` must not be read as "reached the
        ceiling". A run extended at 110s and killed at 150s under a 270s cap
        stopped emitting events; saying it "hit the 270s hard cap" would be the
        same class of misreporting this change exists to remove."""
        from puppetmaster.models import Task

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("quiet after extension")
            task = Task(job_id=job.id, role="explore", instruction="audit")
            store.save_task(task)

            Orchestrator(store)._emit_timeout_artifact(
                job,
                [task],
                90,
                elapsed_seconds=150,
                hard_cap_seconds=270,
                extended=True,
            )

            payload = store.list_artifacts(job.id)[0].payload
            self.assertTrue(payload["extended"])
            self.assertEqual(payload["limit_hit"], "went_quiet_after_extension")
            self.assertIn("killed after 150s", payload["message"])
            self.assertIn("stopped emitting events", payload["message"])
            self.assertNotIn("hit the 270s hard cap", payload["message"])

    def test_limit_hit_tolerates_elapsed_truncation_at_the_cap(self) -> None:
        """`elapsed_seconds` is int(float), so a kill at 269.7s against a 270s
        cap arrives as 269 -- the real job this came from reported exactly that.
        The fallback classifier must still call it a cap kill."""
        self.assertEqual(Orchestrator._timeout_limit_hit(269, 270, True), "hard_cap")
        self.assertEqual(Orchestrator._timeout_limit_hit(270, 270, True), "hard_cap")
        self.assertEqual(
            Orchestrator._timeout_limit_hit(150, 270, True),
            "went_quiet_after_extension",
        )
        self.assertEqual(Orchestrator._timeout_limit_hit(91, 270, False), "base_timeout")
        self.assertEqual(Orchestrator._timeout_limit_hit(None, None, False), "base_timeout")

    def test_cap_near_the_base_is_still_reported_as_a_cap_kill(self) -> None:
        """A ceiling within one poll of the base timeout is reached on the first
        post-base check, so no extension is ever recorded. Keying the label off
        `extended` would then describe a worker that was actively emitting
        events as having "hit its base timeout without further progress" --
        newly reachable now that an explicit cap is used as given."""
        import subprocess as sp
        import time

        from puppetmaster.models import Task

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("tight ceiling")
            task = Task(job_id=job.id, role="cursor", instruction="e2e")

            class BusyProc:
                """Alive and emitting, but one poll already overruns the tight
                ceiling -- so the kill happens before any extension is recorded."""

                def __init__(self) -> None:
                    self.returncode = -15
                    self.calls = 0
                    self.killed = False

                def wait(self, timeout=None):
                    if self.killed:
                        return -15
                    self.calls += 1
                    store.emit(job.id, "run.heartbeat", {"n": self.calls})
                    time.sleep(0.15)
                    raise sp.TimeoutExpired(cmd="x", timeout=timeout)

                def terminate(self):
                    self.killed = True

                def kill(self):
                    self.killed = True

            orch = Orchestrator(store)
            # A real ceiling just above the base: reached on the first post-base
            # check, so `extended` is never recorded.
            with patch.object(
                Orchestrator, "_worker_wait_timeout", staticmethod(lambda tasks: 0)
            ), patch.object(
                Orchestrator, "_worker_hard_cap", staticmethod(lambda tasks, base: 0.1)
            ):
                with self.assertRaises(RuntimeError):
                    orch._wait_for_worker(BusyProc(), job, [task])

            events = [e["event"] for e in store.read_events(job.id)]
            self.assertNotIn("worker.timeout_extended", events)
            payload = [
                e for e in store.read_events(job.id) if e["event"] == "worker.timed_out"
            ][0]["payload"]
            self.assertEqual(payload["limit_hit"], "hard_cap")
            self.assertFalse(payload["extended"])

            # The message must not claim an extension the payload denies.
            message = [
                a
                for a in store.list_artifacts(job.id)
                if a.payload.get("check") == "worker.timeout"
            ][0].payload["message"]
            self.assertIn("hard cap", message)
            self.assertNotIn("was extended", message)
            # A cap kill points at the knob that moves the ceiling.
            self.assertIn("max_timeout_seconds", message)

    def test_explicit_hard_cap_is_used_as_given(self) -> None:
        """`max_timeout_seconds` was folded in with `max(base * 3, explicit)`, so
        an explicit ceiling could only ever raise it: asking for 1800s on a 630s
        base silently produced 1890s and there was no way to bound a run more
        tightly than 3x."""
        from puppetmaster.models import Task

        def bounds(payload: dict) -> tuple:
            tasks = [
                Task(job_id="j", role="explore", instruction="i", payload=payload)
            ]
            base = Orchestrator._worker_wait_timeout(tasks)
            return base, Orchestrator._worker_hard_cap(tasks, base)

        self.assertEqual(bounds({"timeout_seconds": 600}), (630, 1890))
        self.assertEqual(
            bounds({"timeout_seconds": 600, "max_timeout_seconds": 1800}), (630, 1800)
        )
        self.assertEqual(
            bounds({"timeout_seconds": 600, "max_timeout_seconds": 3600}), (630, 3600)
        )
        # A cap under the base would kill the worker before its own timeout and
        # make timeout_seconds meaningless, so it floors at the base.
        self.assertEqual(
            bounds({"timeout_seconds": 600, "max_timeout_seconds": 60}), (630, 630)
        )
        # The adapters read 600.0 and "600" as 600, so the supervisor does too.
        for limit in (600.0, "600"):
            self.assertEqual(bounds({"timeout_seconds": limit, "max_timeout_seconds": 1800.0}), (630, 1800))
        self.assertEqual(bounds({"timeout_seconds": "junk"}), (90, 270))
        # Junk falls back to 3x rather than producing a nonsense ceiling.
        for junk in (True, 0, -5):
            self.assertEqual(
                bounds({"timeout_seconds": 600, "max_timeout_seconds": junk}),
                (630, 1890),
                msg=f"max_timeout_seconds={junk!r}",
            )

    def test_worker_wait_extends_while_progressing(self) -> None:
        """A4: a worker still emitting events past base timeout is extended, not killed."""
        import subprocess as sp
        from puppetmaster.models import Task

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("long verify")
            task = Task(job_id=job.id, role="cursor", instruction="e2e")

            class ProgressingProc:
                """Times out a few times while emitting events, then exits clean."""
                def __init__(self) -> None:
                    self.calls = 0
                    self.returncode = 0

                def wait(self, timeout=None):
                    self.calls += 1
                    store.emit(job.id, "run.heartbeat", {"n": self.calls})
                    if self.calls <= 3:
                        raise sp.TimeoutExpired(cmd="x", timeout=timeout)
                    return 0

                def terminate(self):
                    raise AssertionError("must not kill a progressing worker")

            orch = Orchestrator(store)
            with patch.object(Orchestrator, "_worker_wait_timeout", staticmethod(lambda tasks: 0)), \
                 patch.object(Orchestrator, "_worker_hard_cap", staticmethod(lambda tasks, base: 9999)):
                orch._wait_for_worker(ProgressingProc(), job, [task])
            events = [e["event"] for e in store.read_events(job.id)]
            self.assertIn("worker.timeout_extended", events)
            self.assertNotIn("worker.timed_out", events)

    def test_one_roles_tight_cap_does_not_starve_an_uncapped_sibling(self) -> None:
        """`_wait_for_worker` is handed every task in the batch, not one role.
        Using the explicit ceiling as given would let a short-capped role set the
        ceiling for a long-running sibling that never asked for one -- with
        `{timeout_seconds: 3600}` beside `{timeout_seconds: 600,
        max_timeout_seconds: 900}` the batch base is 3630, so a naive
        `max(base, explicit)` collapses the ceiling onto the base and the long
        role gets no extension at all."""
        from puppetmaster.models import Task

        def cap(payloads: list) -> tuple:
            tasks = [
                Task(job_id="j", role=f"r{i}", instruction="i", payload=p)
                for i, p in enumerate(payloads)
            ]
            base = Orchestrator._worker_wait_timeout(tasks)
            return base, Orchestrator._worker_hard_cap(tasks, base)

        self.assertEqual(
            cap(
                [
                    {"timeout_seconds": 3600},
                    {"timeout_seconds": 600, "max_timeout_seconds": 900},
                ]
            ),
            (3630, 10890),
        )
        # When every task carries a ceiling, the largest is used as given.
        self.assertEqual(
            cap(
                [
                    {"timeout_seconds": 600, "max_timeout_seconds": 900},
                    {"timeout_seconds": 600, "max_timeout_seconds": 1200},
                ]
            ),
            (630, 1200),
        )


class WorkerAttributionTests(unittest.TestCase):
    """Reading a worker's own event stream for write attribution."""

    def test_codex_events_name_edited_files_and_command_paths(self) -> None:
        from puppetmaster.worker_attribution import (
            codex_event_references,
            path_is_referenced,
        )

        events = [
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {
                "type": "file_change",
                "changes": [{"path": "pkg/roman.py", "kind": "update"}],
            }},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "echo done >>events.jsonl",
            }},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "python -m pytest tests -q",
            }},
            {"type": "turn.completed", "usage": {"input_tokens": 1}},
        ]
        refs = codex_event_references(events)
        self.assertEqual(refs.paths, ["events.jsonl", "pkg/roman.py"])
        self.assertTrue(path_is_referenced("pkg/roman.py", refs))
        self.assertTrue(path_is_referenced("events.jsonl", refs))
        # A bare directory argument is not a write target.
        self.assertFalse(path_is_referenced("tests", refs))
        self.assertFalse(path_is_referenced("other.py", refs))

    def test_path_tokens_keeps_only_path_like_arguments(self) -> None:
        from puppetmaster.worker_attribution import path_tokens

        self.assertEqual(path_tokens("echo hi >> logs/run.jsonl"), ["logs/run.jsonl"])
        self.assertEqual(path_tokens(["cat", "events.jsonl"]), ["events.jsonl"])
        self.assertEqual(path_tokens("sh -c 'cat >>events.jsonl'"), ["events.jsonl"])
        self.assertEqual(
            path_tokens('bash -lc "printf x >> artifacts/events.jsonl"'),
            ["artifacts/events.jsonl"],
        )
        self.assertEqual(path_tokens("python -m pytest tests -q"), [])

    def test_no_codex_event_stream_means_no_evidence(self) -> None:
        from puppetmaster.worker_attribution import codex_event_references

        self.assertIsNone(codex_event_references([]))
        self.assertIsNone(codex_event_references([{"type": "thread.started"}]))

    def test_claude_tool_use_blocks_name_files_and_commands(self) -> None:
        from puppetmaster.worker_attribution import (
            claude_tool_use_references,
            path_is_referenced,
        )

        stream = "\n".join([
            json.dumps({"type": "system", "session_id": "s1"}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Edit", "input": {"file_path": "pkg/roman.py"}},
                {"type": "tool_use", "name": "Bash", "input": {"command": "cat events.jsonl"}},
            ]}}),
            json.dumps({"type": "result", "session_id": "s1"}),
        ])
        refs = claude_tool_use_references(stream)
        self.assertEqual(refs.paths, ["events.jsonl", "pkg/roman.py"])
        self.assertTrue(path_is_referenced("events.jsonl", refs))
        # The default json output format carries no tool use: no evidence.
        self.assertIsNone(
            claude_tool_use_references(json.dumps({"type": "result", "result": "done"}))
        )


class PuppetmasterGateTests(unittest.TestCase):
    """Non-bypassable completion gates (#2 commit, #11 drift ratchet)."""

    def _store(self, tmp: str):
        store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
        store.init()
        return store

    def _git_repo(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        for args in (
            ["git", "init", "-q"],
            ["git", "config", "user.email", "t@t.t"],
            ["git", "config", "user.name", "t"],
        ):
            subprocess.run(args, cwd=str(path), check=True, capture_output=True)
        (path / "seed.txt").write_text("seed\n")
        subprocess.run(["git", "add", "-A"], cwd=str(path), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "seed"], cwd=str(path), check=True, capture_output=True
        )

    def _task(self, **payload):
        from puppetmaster.models import Task

        return Task(job_id="job_g", role="cursor", instruction="x", payload=payload)

    def test_gate_specs_resolved_from_convenience_flags(self) -> None:
        from puppetmaster.gates import task_gate_specs

        task = self._task(require_diff=True, commit={"author": "a <a@a>"})
        kinds = {s["kind"] for s in task_gate_specs(task)}
        self.assertEqual(kinds, {"require_diff", "committed"})
        self.assertEqual(task_gate_specs(self._task()), [])

    def test_implement_no_diff_fails_loudly(self) -> None:
        """A3 end-to-end: an implement task that changed nothing FAILS its gate."""
        from puppetmaster.gates import evaluate_task_gates

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            repo = Path(tmp) / "repo"
            self._git_repo(repo)
            task = self._task(mode="implement", cwd=str(repo))
            result = evaluate_task_gates(task, [], store, worker_id="w1", cwd=repo)
            self.assertFalse(result.passed)
            self.assertIn("require_diff", result.failed_reason)

    def test_command_gate_exit_code(self) -> None:
        from puppetmaster.gates import evaluate_task_gates

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            repo = Path(tmp) / "repo"
            self._git_repo(repo)
            # Portable exit-0 / exit-1 commands (`true`/`false` don't exist on
            # Windows shells).
            exit_zero = f'"{sys.executable}" -c "raise SystemExit(0)"'
            exit_one = f'"{sys.executable}" -c "raise SystemExit(1)"'
            ok = self._task(gates=[{"kind": "command", "command": exit_zero}], cwd=str(repo))
            self.assertTrue(evaluate_task_gates(ok, [], store, worker_id="w1", cwd=repo).passed)
            bad = self._task(gates=[{"kind": "command", "command": exit_one}], cwd=str(repo))
            self.assertFalse(evaluate_task_gates(bad, [], store, worker_id="w1", cwd=repo).passed)

    def test_committed_gate_fails_when_dirty_then_autocommits(self) -> None:
        from puppetmaster.gates import evaluate_task_gates

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            repo = Path(tmp) / "repo"
            self._git_repo(repo)
            (repo / "work.txt").write_text("uncommitted\n")
            # Without auto, a dirty tree fails the commit post-condition.
            strict = self._task(gates=[{"kind": "committed"}], cwd=str(repo))
            self.assertFalse(evaluate_task_gates(strict, [], store, worker_id="w1", cwd=repo).passed)
            # With auto, the runtime commits the work and the gate passes.
            auto = self._task(
                gates=[{"kind": "committed", "auto": True, "message": "feat: x"}], cwd=str(repo)
            )
            self.assertTrue(evaluate_task_gates(auto, [], store, worker_id="w1", cwd=repo).passed)

    def _attributed_run(self, task, files, *, referenced=None, baseline=None, extra=None):
        """Artifacts for a run whose adapter attributed its own delta."""
        from puppetmaster.models import Artifact, ArtifactType
        from puppetmaster.worker_attribution import (
            BASELINE_DIRTY_KEY,
            REFERENCED_PATHS_KEY,
        )

        attribution = {}
        if referenced is not None or baseline is not None:
            attribution = {
                REFERENCED_PATHS_KEY: list(referenced or []),
                BASELINE_DIRTY_KEY: list(baseline or []),
                **(extra or {}),
            }
        receipt = Artifact(job_id=task.job_id, task_id=task.id, type=ArtifactType.VERIFICATION,
                           created_by="w", confidence=0.9, evidence=["adapter:codex"],
                           payload={"check": "c", "result": "passed", "worker_diff_present": True,
                                    "worker_delta_attributed": True, **attribution})
        patch = Artifact(job_id=task.job_id, task_id=task.id, type=ArtifactType.PATCH,
                         created_by="w", confidence=0.9, evidence=["adapter:codex"],
                         payload={"change": "c", "files": list(files),
                                  "worker_diff_present": True, "worker_delta_attributed": True})
        return [receipt, patch]

    def test_recursive_scope_covers_direct_children_but_not_a_neighbor(self) -> None:
        # PM 1.42 r35 canary: renders/region_001/**/* rejected the worker's own
        # renders/region_001/revision_3_validation.json (fnmatch "**/" needs a dir).
        from puppetmaster.gates import _gate_write_scope, evaluate_task_gates

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            repo = Path(tmp) / "repo"
            self._git_repo(repo)
            own = ["renders/region_001/**/*"]
            task = self._task(write_scope=own, cwd=str(repo))
            inside = ["renders/region_001/revision_3_validation.json",
                      "renders/region_001/check/revision_3_validation.json"]
            result = evaluate_task_gates(task, self._attributed_run(task, inside, referenced=inside),
                                         store, worker_id="w1", cwd=repo)
            self.assertTrue(result.passed, result.failed_reason)

            neighbor = ["renders/region_005/revision_3_validation.json", "renders/region_0010/x.json"]
            result = evaluate_task_gates(task, self._attributed_run(task, neighbor, referenced=neighbor),
                                         store, worker_id="w1", cwd=repo)
            self.assertFalse(result.passed)
            self.assertIn("renders/region_005", result.failed_reason)
            self.assertIn("renders/region_0010", result.failed_reason)

            # Sibling scopes and pilot claims use the same match contract.
            sibling_file = "renders/region_005/revision_3_validation.json"
            sibling = _gate_write_scope("s", {"scope": own}, self._attributed_run(task, [sibling_file]),
                                        repo, sibling_scopes=["renders/region_005/**/*"])
            self.assertTrue(sibling.passed, sibling.detail)
            claimed = _gate_write_scope("c", {"scope": own},
                                        self._attributed_run(task, ["notes/a.md"], referenced=[], baseline=[]),
                                        repo, pilot_claims=["notes/**/*"])
            self.assertTrue(claimed.passed, claimed.detail)
            self.assertEqual(claimed.detail["pilot_claimed"], ["notes/a.md"])

    def test_write_scope_gate_reports_a_concurrent_writers_change(self) -> None:
        """A file dirty before the run that the worker never named is not its write."""
        from puppetmaster.gates import evaluate_task_gates

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            repo = Path(tmp) / "repo"
            self._git_repo(repo)
            (repo / "events.jsonl").write_text('{"host": 1}\n')
            (repo / "mine.py").write_text("x = 1\n")
            task = self._task(write_scope=["mine.py"], cwd=str(repo))

            # The host process kept appending to events.jsonl during the window.
            concurrent = self._attributed_run(
                task, ["mine.py", "events.jsonl"],
                referenced=["mine.py"], baseline=["events.jsonl"],
            )
            result = evaluate_task_gates(task, concurrent, store, worker_id="w1", cwd=repo)
            self.assertTrue(result.passed)
            detail = next(r.detail for r in result.results if r.kind == "write_scope")
            self.assertEqual(detail["concurrent_changes"], ["events.jsonl"])

            # A command the worker ran named it: still its write, still a failure.
            from puppetmaster.worker_attribution import codex_event_references

            ran_it = codex_event_references([{"type": "item.completed", "item": {
                "type": "command_execution", "command": "echo done >> events.jsonl",
            }}])
            touched = self._attributed_run(
                task, ["mine.py", "events.jsonl"],
                referenced=ran_it.paths, baseline=["events.jsonl"],
            )
            blamed = evaluate_task_gates(task, touched, store, worker_id="w1", cwd=repo)
            self.assertFalse(blamed.passed)
            self.assertIn("outside declared scope", blamed.failed_reason)

            # A file_change outside scope is the worker's write even when dirty first.
            edited_it = codex_event_references([{"type": "item.completed", "item": {
                "type": "file_change", "changes": [{"path": "events.jsonl"}],
            }}])
            edited = self._attributed_run(
                task, ["mine.py", "events.jsonl"],
                referenced=edited_it.paths, baseline=["events.jsonl"],
            )
            self.assertFalse(
                evaluate_task_gates(task, edited, store, worker_id="w1", cwd=repo).passed
            )

            # A new out-of-scope file is never excused: nothing proves another writer.
            (repo / "new.py").write_text("y = 2\n")
            fresh = self._attributed_run(
                task, ["mine.py", "new.py"], referenced=["mine.py"], baseline=["events.jsonl"],
            )
            self.assertFalse(
                evaluate_task_gates(task, fresh, store, worker_id="w1", cwd=repo).passed
            )

            # No event stream to consult -> today's behavior.
            unattributed = self._attributed_run(task, ["mine.py", "events.jsonl"])
            self.assertFalse(
                evaluate_task_gates(task, unattributed, store, worker_id="w1", cwd=repo).passed
            )

    def test_write_scope_gate_honors_peer_scopes_from_other_jobs(self) -> None:
        """Flow map items run one job each in a shared workspace; peers arrive in the payload."""
        from puppetmaster.gates import evaluate_task_gates

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            repo = Path(tmp) / "repo"
            self._git_repo(repo)
            (repo / "shapes").mkdir()
            for name in ("circle.py", "square.py"):
                (repo / "shapes" / name).write_text("x = 1\n")
            lone = self._task(write_scope=["shapes/circle.py"], cwd=str(repo))
            self.assertFalse(evaluate_task_gates(lone, [], store, worker_id="w1", cwd=repo).passed)
            peered = self._task(write_scope=["shapes/circle.py"], peer_write_scopes=["shapes/square.py"],
                                cwd=str(repo))
            self.assertTrue(evaluate_task_gates(peered, [], store, worker_id="w1", cwd=repo).passed)
            # A peer path that overlaps the task's own scope is a collision, never excused.
            from puppetmaster.gates import _sibling_scopes

            overlapping = self._task(write_scope=["shapes/circle.py"],
                                     peer_write_scopes=["shapes/square.py", "shapes/*"], cwd=str(repo))
            self.assertEqual(_sibling_scopes(store, overlapping), ["shapes/square.py"])

    def test_predict_write_conflicts_flags_overlapping_scopes(self) -> None:
        """B3/C1: overlapping declared scopes are predicted before dispatch."""
        from puppetmaster.conflicts import predict_write_conflicts, scopes_overlap

        self.assertTrue(scopes_overlap(["src/api/**"], ["src/api/routes.py"]))
        self.assertFalse(scopes_overlap(["src/api/**"], ["src/ui/**"]))

        conflicts = predict_write_conflicts([
            ("t1", ["src/api/**"]),
            ("t2", ["src/api/routes.py"]),
            ("t3", ["docs/**"]),
            ("t4", []),  # undeclared -> skipped
        ])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["tasks"], ["t1", "t2"])

    def test_affected_specs_rules_template_and_command(self) -> None:
        """B2: changed files map to specs via declarative rules and via a command."""
        from puppetmaster.affected import affected_specs

        mapping = {"rules": [
            {"match": "src/*", "specs": ["tests/{stem}_test.py"]},
            {"match": "src/api/*", "specs": ["tests/api_smoke.py"]},
        ]}
        specs = affected_specs(["src/foo.py", "src/api/routes.py"], mapping)
        self.assertIn("tests/foo_test.py", specs)
        self.assertIn("tests/routes_test.py", specs)
        self.assertIn("tests/api_smoke.py", specs)
        # Stable + de-duplicated, and an empty changed set yields nothing.
        self.assertEqual(len(specs), len(set(specs)))
        self.assertEqual(affected_specs([], mapping), [])
        # Command strategy: receives changed files on stdin, prints specs.
        # (A portable `cat`: Windows has no cat/POSIX coreutils.)
        echo_stdin = (
            f'"{sys.executable}" -c '
            '"import sys; sys.stdout.write(sys.stdin.read())"'
        )
        self.assertEqual(
            affected_specs(["a.py", "b.py"], {"command": echo_stdin}),
            ["a.py", "b.py"],
        )
        # A mapping with neither rules nor command is a usage error.
        with self.assertRaises(ValueError):
            affected_specs(["a.py"], {})

    def test_worktree_ports_are_deterministic_and_distinct(self) -> None:
        """B1: each worktree gets a stable, non-colliding port block."""
        from puppetmaster.ports import worktree_port_base, worktree_port_env, apply_worktree_ports

        with TemporaryDirectory() as a, TemporaryDirectory() as b:
            base_a = worktree_port_base(a)
            base_b = worktree_port_base(b)
            # Deterministic: same path -> same base.
            self.assertEqual(base_a, worktree_port_base(a))
            # Distinct worktrees almost surely get distinct blocks.
            self.assertNotEqual(base_a, base_b)
            # Range stays below Linux's ephemeral floor (32768) for cross-OS safety.
            self.assertTrue(10000 <= base_a < 32768)

            env = worktree_port_env(a)
            self.assertEqual(env["PORT"], str(base_a))
            self.assertEqual(env["PUPPETMASTER_PORT_BASE"], str(base_a))
            self.assertEqual(env["PUPPETMASTER_PORT_0"], str(base_a))

            # apply_worktree_ports respects an already-pinned PORT unless overridden.
            pinned = {"PORT": "3000"}
            apply_worktree_ports(pinned, a)
            self.assertEqual(pinned["PORT"], "3000")
            self.assertEqual(pinned["PUPPETMASTER_PORT_BASE"], str(base_a))
            apply_worktree_ports(pinned, a, override_port=True)
            self.assertEqual(pinned["PORT"], str(base_a))

    def test_committed_gate_excludes_generated_artifacts(self) -> None:
        """C2: configured generated artifacts are kept out of the auto-commit."""
        from puppetmaster.gates import evaluate_task_gates

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            repo = Path(tmp) / "repo"
            self._git_repo(repo)
            (repo / "real.txt").write_text("real change\n")
            (repo / "parity-scoreboard.json").write_text("{\"generated\": true}\n")
            task = self._task(
                gates=[{
                    "kind": "committed", "auto": True, "message": "feat: real",
                    "exclude": ["parity-scoreboard.json"],
                }],
                cwd=str(repo),
            )
            evald = evaluate_task_gates(task, [], store, worker_id="w1", cwd=repo)
            self.assertTrue(evald.passed)

            committed = subprocess.run(
                ["git", "show", "--name-only", "--pretty=format:", "HEAD"],
                cwd=str(repo), capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn("real.txt", committed)
            self.assertNotIn("parity-scoreboard.json", committed)
            # And it's gitignored so it won't resurface in future diffs.
            self.assertIn("parity-scoreboard.json", (repo / ".gitignore").read_text())


class ReviewGateTests(unittest.TestCase):
    """The ``review`` gate: a strictly-stronger model judges the diff before a
    task may COMPLETE. The live judge call is injected so the suite never hits a
    model, and the env flag is controlled so default behavior stays unchanged."""

    def _store(self, tmp):
        store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
        store.init()
        return store

    def _git_repo(self, path, *, with_change):
        path.mkdir(parents=True, exist_ok=True)
        for args in (
            ["git", "init", "-q"],
            ["git", "config", "user.email", "t@t.t"],
            ["git", "config", "user.name", "t"],
        ):
            subprocess.run(args, cwd=str(path), check=True, capture_output=True)
        (path / "seed.txt").write_text("seed\n")
        subprocess.run(["git", "add", "-A"], cwd=str(path), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "seed"], cwd=str(path), check=True, capture_output=True
        )
        if with_change:
            (path / "feature.py").write_text("def f():\n    return 1\n")

    def _task(self, **payload):
        from puppetmaster.models import Task

        return Task(job_id="job_r", role="cursor", instruction="add feature f", payload=payload)

    def _registry(self):
        from puppetmaster.model_registry import ModelSpec

        return [
            ModelSpec(id="cursor/composer-2-5", adapter="cursor", adapter_model_name="composer-2.5", capability_score=55, billing="plan", tags=["cursor"]),
            ModelSpec(id="cursor/gpt-5-5", adapter="cursor", adapter_model_name="gpt-5.5", capability_score=90, billing="plan", tags=["cursor"]),
        ]

    def _task_with_registry(self, tmp, registry=None, **payload):
        models = self._registry() if registry is None else registry
        return self._task(**payload, **_persist_test_registry(tmp, models))

    # ----- pure helpers -----

    def test_resolve_judge_peer_when_implementer_top_tier(self) -> None:
        from puppetmaster.gates import resolve_judge_model

        with TemporaryDirectory() as tmp, patch(
            "puppetmaster.platform_lock.is_adapter_enabled", return_value=True
        ):
            judge = resolve_judge_model(self._task_with_registry(
                tmp, router_model_id="cursor/gpt-5-5"
            ), {})
        # No strictly-stronger model exists; the strongest available (the peer
        # top tier) is used rather than skipping review entirely.
        self.assertEqual(judge.id, "cursor/gpt-5-5")

    def test_default_judge_disabled_without_env(self) -> None:
        from unittest.mock import Mock

        from puppetmaster.gates import default_judge_review

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PUPPETMASTER_REVIEW_GATE", None)
            verdict = default_judge_review(
                prompt="p", judge=Mock(id="cursor/gpt-5-5", adapter="cursor"),
                cwd=Path("."), timeout=10, task=self._task(),
            )
        self.assertFalse(verdict.available)
        self.assertTrue(verdict.passed)  # unavailable judge is a no-op, not a block

    def test_default_judge_fail_closed_on_unparseable(self) -> None:
        from unittest.mock import Mock

        from puppetmaster.gates import default_judge_review
        from puppetmaster.models import Artifact, ArtifactType

        judge = Mock(id="cursor/gpt-5-5", adapter="cursor", adapter_model_name="gpt-5.5")
        noise = Artifact(
            job_id="job_r", task_id="t", type=ArtifactType.VERIFICATION,
            created_by="judge", payload={"check": "c", "result": "passed", "stdout": "no verdict here"},
            confidence=0.9, evidence=["adapter:cursor"],
        )
        fake_adapter = Mock()
        fake_adapter.run.return_value = [noise]
        with patch.dict(os.environ, {"PUPPETMASTER_REVIEW_GATE": "1"}), \
             patch("puppetmaster.adapters.get_adapter", return_value=fake_adapter):
            verdict = default_judge_review(
                prompt="p", judge=judge, cwd=Path("."), timeout=10, task=self._task(),
            )
        self.assertTrue(verdict.available)
        self.assertFalse(verdict.passed)  # a judge that ran but gave no verdict → reject

    def test_default_judge_reads_verdict_from_stdout(self) -> None:
        from unittest.mock import Mock

        from puppetmaster.gates import _REVIEW_VERDICT_MARKER, default_judge_review
        from puppetmaster.models import Artifact, ArtifactType

        judge = Mock(id="cursor/gpt-5-5", adapter="cursor", adapter_model_name="gpt-5.5")
        out = Artifact(
            job_id="job_r", task_id="t", type=ArtifactType.VERIFICATION,
            created_by="judge",
            payload={"check": "c", "result": "passed", "stdout": f"{_REVIEW_VERDICT_MARKER} {{\"pass\": true, \"severity\": \"none\"}}"},
            confidence=0.9, evidence=["adapter:cursor"],
        )
        fake_adapter = Mock()
        fake_adapter.run.return_value = [out]
        with patch.dict(os.environ, {"PUPPETMASTER_REVIEW_GATE": "1"}), \
             patch("puppetmaster.adapters.get_adapter", return_value=fake_adapter):
            verdict = default_judge_review(
                prompt="p", judge=judge, cwd=Path("."), timeout=10, task=self._task(),
            )
        self.assertTrue(verdict.available)
        self.assertTrue(verdict.passed)

    # ----- gate behavior (injected judge) -----

    def _eval_review(self, tmp, *, with_change, judge_verdict, spec_extra=None):
        from unittest.mock import Mock

        import puppetmaster.gates as gates
        from puppetmaster.gates import evaluate_task_gates

        store = self._store(tmp)
        repo = Path(tmp) / "repo"
        self._git_repo(repo, with_change=with_change)
        payload = {"review": True, "cwd": str(repo)}
        payload.update(spec_extra or {})
        task = self._task(**payload)
        fake_model = Mock(id="cursor/gpt-5-5")
        with patch.object(gates, "resolve_judge_model", return_value=fake_model), \
             patch.object(gates, "_REVIEW_JUDGE", return_value=judge_verdict):
            return evaluate_task_gates(task, [], store, worker_id="w1", cwd=repo)

    def test_requested_review_blocks_when_judge_unavailable(self) -> None:
        from puppetmaster.gates import ReviewVerdict

        with TemporaryDirectory() as tmp:
            evald = self._eval_review(
                tmp, with_change=True,
                judge_verdict=ReviewVerdict(
                    available=False,
                    passed=True,
                    reasons=["judge process unavailable"],
                ),
            )
            self.assertFalse(evald.passed)
            self.assertIn("requested review unavailable", evald.failed_reason)
            review = [
                a for a in evald.artifacts if (a.payload or {}).get("kind") == "review"
            ]
            self.assertEqual(len(review), 1)
            payload = review[0].payload
            self.assertEqual(payload["review_status"], "unavailable")
            self.assertEqual(payload["judge"], "cursor/gpt-5-5")
            self.assertEqual(payload["judge_model"], "cursor/gpt-5-5")
            self.assertTrue(payload["review_requested"])
            self.assertTrue(payload["review_required"])
            self.assertFalse(payload["passed"])

    def test_deterministic_sampling(self) -> None:
        from puppetmaster.gates import _review_sampled

        self.assertTrue(_review_sampled("any-task", 1.0))
        self.assertFalse(_review_sampled("any-task", 0.0))
        # Stable across calls for the same id.
        self.assertEqual(_review_sampled("t-123", 0.5), _review_sampled("t-123", 0.5))

    def _save_epoch(self, store, job_id, evaluators) -> None:
        from puppetmaster.models import Artifact, ArtifactType

        store.save_artifact(
            Artifact(
                job_id=job_id,
                task_id=job_id,
                type=ArtifactType.DECISION,
                created_by="test",
                confidence=1.0,
                evidence=["evaluator:epoch"],
                payload={
                    "kind": "evaluator_epoch",
                    "decision": "freeze evaluator epoch at job start",
                    "why": "test epoch",
                    "evaluators": evaluators,
                },
            )
        )

    def _eval_review_capture_prompt(self, tmp, *, epoch=None, spec_extra=None, judge_verdict=None):
        from unittest.mock import Mock

        import puppetmaster.gates as gates
        from puppetmaster.gates import ReviewVerdict, evaluate_task_gates

        store = self._store(tmp)
        repo = Path(tmp) / "repo"
        self._git_repo(repo, with_change=True)
        payload = {"review": True, "cwd": str(repo)}
        payload.update(spec_extra or {})
        task = self._task(**payload)
        if epoch is not None:
            self._save_epoch(store, task.job_id, epoch)
        captured = {}

        def fake_judge(**kwargs):
            captured["prompt"] = kwargs.get("prompt")
            return judge_verdict or ReviewVerdict(available=True, passed=True)

        fake_model = Mock(id="cursor/gpt-5-5")
        with patch.object(gates, "resolve_judge_model", return_value=fake_model), \
             patch.object(gates, "_REVIEW_JUDGE", side_effect=fake_judge):
            evald = evaluate_task_gates(task, [], store, worker_id="w1", cwd=repo)
        return evald, captured

    def _drafts_dir(self, tmp) -> str:
        return str(Path(tmp) / ".puppetmaster")

    def test_review_gate_records_draft_on_epoch_rejection(self) -> None:
        from puppetmaster.evaluators import load_drafts
        from puppetmaster.gates import ReviewVerdict

        epoch = [
            {
                "slot_id": "review-judge",
                "version": 2,
                "role": "review",
                "instruction": "Check scope.",
                "criteria": {"scope": "complete"},
            }
        ]
        with TemporaryDirectory() as tmp:
            evald, _ = self._eval_review_capture_prompt(
                tmp,
                epoch=epoch,
                judge_verdict=ReviewVerdict(
                    available=True,
                    passed=False,
                    severity="major",
                    reasons=["incorrect logic"],
                    detail={"raw_verdict": {"pass": False}},
                ),
            )
            self.assertFalse(evald.passed)
            drafts = load_drafts(self._drafts_dir(tmp), "review-judge")
            self.assertEqual(len(drafts), 1)
            self.assertEqual(drafts[0]["reasons"], ["incorrect logic"])
            payload = [a.payload for a in evald.artifacts if (a.payload or {}).get("kind") == "review"][0]
            self.assertTrue(payload.get("draft_recorded"))

    def test_review_gate_draft_store_error_does_not_change_verdict(self) -> None:
        from puppetmaster.gates import ReviewVerdict

        epoch = [
            {
                "slot_id": "review-judge",
                "version": 1,
                "role": "review",
                "instruction": "x",
                "criteria": {"y": 1},
            }
        ]
        with TemporaryDirectory() as tmp:
            with patch(
                "puppetmaster.evaluators.record_draft_criteria",
                side_effect=RuntimeError("boom"),
            ):
                evald, _ = self._eval_review_capture_prompt(
                    tmp,
                    epoch=epoch,
                    judge_verdict=ReviewVerdict(
                        available=True,
                        passed=False,
                        reasons=["bad"],
                        detail={"raw_verdict": {"pass": False}},
                    ),
                )
            self.assertFalse(evald.passed)
            payload = [a.payload for a in evald.artifacts if (a.payload or {}).get("kind") == "review"][0]
            self.assertFalse(payload.get("draft_recorded"))

    # ----- auto-attach wiring -----

    def test_review_auto_attached_for_implement_when_env_set(self) -> None:
        from puppetmaster.gates import task_gate_specs

        with patch.dict(os.environ, {"PUPPETMASTER_REVIEW_GATE": "1"}):
            kinds = [s["kind"] for s in task_gate_specs(self._task(mode="implement"))]
            self.assertIn("review", kinds)
            # Ordered last so the cheap gates run before the expensive judge.
            self.assertEqual(kinds[-1], "review")
            # A single task opts out even with the global flag on.
            self.assertNotIn(
                "review",
                [s["kind"] for s in task_gate_specs(self._task(mode="implement", review=False))],
            )


class ReviewEscalationTests(unittest.TestCase):
    """Objective escalation: a task a review gate rejected is re-routed one
    capability tier up (vs. the self-reported-confidence escalation)."""

    def _registry(self):
        from puppetmaster.model_registry import ModelSpec

        return [
            ModelSpec(id="cursor/composer-2-5", adapter="cursor", adapter_model_name="composer-2.5", capability_score=55, billing="plan", tags=["cursor"]),
            ModelSpec(id="cursor/gpt-5-5", adapter="cursor", adapter_model_name="gpt-5.5", capability_score=90, billing="plan", tags=["cursor"]),
        ]

    def _plan_billing(self, adapter, **kw):
        from puppetmaster.platform_billing import BillingStatus

        return BillingStatus(adapter=adapter, billing="plan", healthy=True, detail="ok", evidence=[])

    def _setup(self, tmp, *, model_id, passed=False, payload_extra=None):
        from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
        from puppetmaster.store import SwarmStore

        store = SwarmStore(Path(tmp) / ".puppetmaster")
        job = store.create_job("do the work")
        payload = {
            "auto_route": True,
            "router_model_id": model_id,
            "model": "x",
            "mode": "implement",
            **_persist_test_registry(tmp, self._registry()),
        }
        payload.update(payload_extra or {})
        task = Task(
            job_id=job.id, role="implement", instruction="implement the thing",
            adapter="cursor", status=TaskStatus.FAILED, payload=payload,
        )
        store.save_task(task)
        store.save_artifact(Artifact(
            job_id=job.id, task_id=task.id, type=ArtifactType.GATE,
            created_by="w", payload={"gate": "review", "kind": "review", "passed": passed, "reason": "judge rejected"},
            confidence=0.9, evidence=["gate:review", "failed" if not passed else "passed"],
        ))
        return store, job, task

    def _run_reroute(self, store, job):
        from puppetmaster.orchestrator import Orchestrator

        orch = Orchestrator(store)
        with patch("puppetmaster.platform_billing.detect_adapter_billing", side_effect=self._plan_billing), \
             patch("puppetmaster.platform_lock.is_adapter_enabled", return_value=True):
            return orch._reroute_failed_review(job)

    def test_reroute_escalates_rejected_diff(self) -> None:
        from puppetmaster.models import TaskStatus

        with TemporaryDirectory() as tmp:
            store, job, task = self._setup(tmp, model_id="cursor/composer-2-5")
            self.assertEqual(self._run_reroute(store, job), 1)
            updated = store.get_task_by_id(task.id)
            self.assertEqual(updated.status, TaskStatus.QUEUED)
            self.assertEqual(updated.payload["router_model_id"], "cursor/gpt-5-5")
            self.assertEqual(updated.payload["review_escalation_attempts"], 1)
            arts = [a for a in store.list_artifacts(job.id) if a.created_by == "router-review-escalation"]
            self.assertEqual(len(arts), 1)

    def test_reroute_bounded_by_max_attempts(self) -> None:
        from puppetmaster.orchestrator import _MAX_ESCALATION_ATTEMPTS

        with TemporaryDirectory() as tmp:
            store, job, task = self._setup(
                tmp, model_id="cursor/composer-2-5",
                payload_extra={"review_escalation_attempts": _MAX_ESCALATION_ATTEMPTS},
            )
            self.assertEqual(self._run_reroute(store, job), 0)

    def test_review_rejection_is_reachable_not_fail_closed(self) -> None:
        """Regression guard (redteam): a review rejection must NOT make
        _run_workers raise before the escalation sweep runs — it's pending
        re-route, like a recoverable failure — but a task with no budget left
        is terminal and the job must fail closed."""
        from dataclasses import replace

        from puppetmaster.orchestrator import Orchestrator, _MAX_ESCALATION_ATTEMPTS

        with TemporaryDirectory() as tmp:
            store, job, task = self._setup(tmp, model_id="cursor/composer-2-5")
            orch = Orchestrator(store)
            self.assertFalse(orch._should_fail_closed(job, {task.id}))
            store.save_task(
                replace(
                    task,
                    payload={**task.payload, "review_escalation_attempts": _MAX_ESCALATION_ATTEMPTS},
                )
            )
            self.assertTrue(orch._should_fail_closed(job, {task.id}))

class PuppetmasterSalvageAndLivenessTests(unittest.TestCase):
    """#3 salvage structured content from raw stdout; #9 loud liveness."""

    def _store(self, tmp: str):
        store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
        store.init()
        return store

    def test_analyze_salvages_findings_from_stdout_on_failure(self) -> None:
        from puppetmaster.models import Task

        task = Task(
            job_id="job", role="reviewer", instruction="review",
            adapter="cursor", payload={"prompt": "review", "cwd": "."},
        )
        # A non-zero run whose structured findings nonetheless sit in stdout —
        # previously lost; now salvaged before declaring degraded/failed.
        completed = StreamedProcess(
            returncode=2,
            stdout=json.dumps([{"type": "finding", "claim": "recovered finding", "evidence": ["e"]}]),
            stderr="",
            timed_out=False,
            live_log_path=None,
        )
        with patch("puppetmaster.adapters.run_streamed_subprocess", return_value=completed):
            artifacts = CursorAdapter().run(task, "goal", "worker-cursor")
        claims = [a.payload.get("claim") for a in artifacts if str(a.type) == "finding"]
        self.assertIn("recovered finding", claims)

    def test_worker_cli_env_prepends_source_root(self) -> None:
        from puppetmaster.codegraph import inject_worker_cli_env, puppetmaster_source_root

        root = puppetmaster_source_root()
        env = inject_worker_cli_env({})
        self.assertTrue(env["PYTHONPATH"].startswith(root))
        # An existing PYTHONPATH is preserved after the injected root.
        env2 = inject_worker_cli_env({"PYTHONPATH": "/existing"})
        self.assertTrue(env2["PYTHONPATH"].startswith(root))
        self.assertIn("/existing", env2["PYTHONPATH"])

    def test_scrub_foreign_interpreter_env_drops_python_path(self) -> None:
        """A foreign Python worker (Hermes) must not inherit the parent's
        PYTHONPATH/PYTHONHOME, or it imports Puppetmaster's site-packages and
        crashes on a cross-interpreter version clash."""
        from puppetmaster.codegraph import scrub_foreign_interpreter_env

        env = scrub_foreign_interpreter_env(
            {"PYTHONPATH": "/pyenv/3.9/site-packages", "PYTHONHOME": "/pyenv/3.9", "PATH": "/usr/bin"}
        )
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("PYTHONHOME", env)
        # Unrelated vars are left intact.
        self.assertEqual(env["PATH"], "/usr/bin")

    def test_liveness_summary_flags_dead_pid(self) -> None:
        from puppetmaster.liveness import liveness_summary

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("goal")
            store.update_job_status(job.id, JobStatus.RUNNING)
            store.write_json(
                store.job_dir(job.id) / "orchestrator.json",
                {
                    "pid": 999999999,
                    "host": socket.gethostname(),
                    "started_at": seconds_from_now(-30),
                    "heartbeat_at": seconds_from_now(-30),
                },
            )
            summary = liveness_summary(store, store.get_job(job.id))
            self.assertFalse(summary["pid_alive"])
            self.assertIn("dead", summary["verdict"])

class PuppetmasterLifecycleTests(unittest.TestCase):
    """Durable-state GC (#8) and effort rollup (#7)."""

    def _store(self, tmp: str):
        store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
        store.init()
        return store

    def test_gc_only_reaps_old_terminal_jobs(self) -> None:
        from puppetmaster.lifecycle import gc_terminal_jobs

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            running = store.create_job("running")
            store.update_job_status(running.id, JobStatus.RUNNING)
            done = store.create_job("done")
            store.update_job_status(done.id, JobStatus.COMPLETE)

            # Dry-run with a 0-day window reaps the terminal job, not the running one.
            reaped = gc_terminal_jobs(store, older_than_days=0, force=False)
            ids = {r["job_id"] for r in reaped}
            self.assertIn(done.id, ids)
            self.assertNotIn(running.id, ids)
            self.assertFalse(reaped[0]["deleted"])
            self.assertIsNotNone(store.get_job(done.id))  # dry-run didn't delete

            # A 7-day window leaves the just-created terminal job alone.
            self.assertEqual(gc_terminal_jobs(store, older_than_days=7, force=False), [])

            # Force actually deletes.
            gc_terminal_jobs(store, older_than_days=0, force=True)
            self.assertNotIn(done.id, {j.id for j in store.list_jobs()})

    def test_delete_job_refuses_unsafe_ids(self) -> None:
        """delete_job must never rglob outside its own jobs tree (D1 data-loss guard)."""
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("real job")
            sentinel = store.jobs_dir / "DO_NOT_DELETE.txt"
            sentinel.write_text("keep me", encoding="utf-8")

            for unsafe in ["", "   ", ".", "..", "../..", "/", "../../etc"]:
                with self.assertRaises(ValueError):
                    store.delete_job(unsafe)
            # The jobs tree and the real job survive every refusal.
            self.assertTrue(sentinel.exists())
            self.assertIsNotNone(store.get_job(job.id))
            # A legitimate id still deletes.
            store.delete_job(job.id)
            self.assertNotIn(job.id, {j.id for j in store.list_jobs()})

    def test_status_snapshot_surfaces_outcome_signals(self) -> None:
        """A2+F2: status carries a quality verdict + diff/commit presence."""
        from puppetmaster.models import Artifact, ArtifactType

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("implement something")
            # No artifacts yet -> empty/untrustworthy, no diff, no commit.
            snap = store.status_snapshot(job.id)
            self.assertIn("outcome", snap)
            self.assertEqual(snap["outcome"]["quality"], "empty")
            self.assertFalse(snap["outcome"]["patch_artifact_emitted"])
            self.assertFalse(snap["outcome"]["baseline_diff_present"])
            self.assertFalse(snap["outcome"]["worker_diff_present"])
            self.assertFalse(snap["outcome"]["patch_artifact_emitted"])
            self.assertFalse(snap["outcome"]["commit_present"])

            store.save_artifact(Artifact(
                job_id=job.id, task_id="t1", type=ArtifactType.VERIFICATION, created_by="w1",
                confidence=0.9, evidence=["e"],
                payload={
                    "check": "run",
                    "result": "passed",
                    "baseline_diff_present": True,
                    "worker_diff_present": False,
                },
            ))
            snap = store.status_snapshot(job.id)
            self.assertFalse(snap["outcome"]["patch_artifact_emitted"])
            self.assertTrue(snap["outcome"]["baseline_diff_present"])
            self.assertFalse(snap["outcome"]["worker_diff_present"])
            self.assertFalse(snap["outcome"]["patch_artifact_emitted"])

            store.save_artifact(Artifact(
                job_id=job.id, task_id="t1", type=ArtifactType.PATCH, created_by="w1",
                confidence=0.9, evidence=["e"],
                payload={
                    "change": "edit",
                    "files": ["a.py"],
                    "baseline_diff_present": True,
                    "worker_diff_present": True,
                    "patch_artifact_emitted": True,
                },
            ))
            store.save_artifact(Artifact(
                job_id=job.id, task_id="t1", type=ArtifactType.GATE, created_by="w1",
                confidence=0.95, evidence=["gate:committed", "passed"],
                payload={"gate": "committed", "kind": "committed", "passed": True},
            ))
            snap = store.status_snapshot(job.id)
            self.assertTrue(snap["outcome"]["patch_artifact_emitted"])
            self.assertTrue(snap["outcome"]["baseline_diff_present"])
            self.assertTrue(snap["outcome"]["worker_diff_present"])
            self.assertTrue(snap["outcome"]["patch_artifact_emitted"])
            self.assertTrue(snap["outcome"]["commit_present"])
            self.assertEqual(snap["outcome"]["artifact_count"], 3)

    def test_gc_all_projects_force_skips_active_worktree(self) -> None:
        """`gc --force --all-projects` must not delete the active project's state (D1)."""
        from puppetmaster.cli import _run_gc_command
        from types import SimpleNamespace

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            done = store.create_job("active worktree run")
            store.update_job_status(done.id, JobStatus.COMPLETE)

            args = SimpleNamespace(
                all_projects=True, force=True, older_than_days=0, json=True, backend="file"
            )
            with patch("puppetmaster.cli._gc_target_stores", return_value=[store]):
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    _run_gc_command(args, store)
            # The active project's terminal job is preserved, not deleted.
            self.assertIsNotNone(store.get_job(done.id))

    def test_rollup_filters_by_effort(self) -> None:
        from puppetmaster.lifecycle import rollup_stores, tag_job_effort

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            a = store.create_job("a")
            tag_job_effort(store, a.id, "EFF")
            b = store.create_job("b")  # untagged

            scoped = rollup_stores([store], effort_id="EFF")
            self.assertEqual(scoped["jobs"], 1)

            everything = rollup_stores([store], effort_id=None)
            self.assertEqual(everything["jobs"], 2)
            self.assertIn("EFF", everything["efforts_seen"])

class PuppetmasterUsageTests(unittest.TestCase):
    """Token-consumption capture & rollup (#5 metering, #6 estimate labeling)."""

    def test_cursor_turn_ended_usage_is_measured_with_cache(self) -> None:
        """The real Cursor `turn-ended` usage shape yields measured (not
        estimated) counts and preserves cache read/write tokens for the cost axis."""
        from puppetmaster.usage import token_usage, usage_from_sdk

        # Exactly the shape the streaming runner now accumulates and emits.
        sdk_usage = {
            "inputTokens": 48000,
            "outputTokens": 1200,
            "cacheReadTokens": 30000,
            "cacheWriteTokens": 500,
        }
        self.assertEqual(
            usage_from_sdk(sdk_usage),
            {
                "tokens_in": 48000,
                "tokens_out": 1200,
                "cache_read_tokens": 30000,
                "cache_write_tokens": 500,
            },
        )
        record = token_usage(sdk_usage=sdk_usage)
        self.assertFalse(record["tokens_estimated"])
        self.assertEqual(record["tokens_in"], 48000)
        self.assertEqual(record["tokens_out"], 1200)
        self.assertEqual(record["cache_read_tokens"], 30000)
        self.assertEqual(record["cache_write_tokens"], 500)

    def test_aggregate_splits_measured_and_estimated(self) -> None:
        from puppetmaster.models import Artifact, ArtifactType
        from puppetmaster.usage import aggregate_token_usage

        def va(task_id, tin, tout, estimated):
            return Artifact(
                job_id="j", task_id=task_id, type=ArtifactType.VERIFICATION,
                created_by="w", confidence=0.9, evidence=["e"],
                payload={
                    "check": "c", "result": "passed",
                    "tokens_in": tin, "tokens_out": tout, "tokens_estimated": estimated,
                },
            )

        roll = aggregate_token_usage(
            [va("t1", 100, 40, False), va("t2", 20, 10, True), va("t1", 999, 999, False)]
        )
        # t1 counted once (best-of: higher measured volume wins over the
        # earlier 100/40 stamp); t2 estimated.
        self.assertEqual(roll["measured_runs"], 1)
        self.assertEqual(roll["measured_tokens_in"], 999)
        self.assertEqual(roll["estimated_runs"], 1)
        self.assertEqual(roll["estimated_tokens_in"], 20)
        self.assertEqual(roll["total_tokens"], 999 + 999 + 20 + 10)

class PuppetmasterGateReplayCliTests(unittest.TestCase):
    """`puppetmaster gate` replays the runtime's completion gates outside a
    worker run, so a parent agent or CI can enforce the same post-conditions."""

    def _store(self, tmp: str):
        store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
        store.init()
        return store

    def _git_repo(self, root: Path) -> Path:
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.email=t@e.co", "-c", "user.name=T", "commit", "-m", "seed"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        return repo

    def _args(self, store, repo: Path, **overrides):
        from types import SimpleNamespace

        defaults = dict(
            cwd=str(repo),
            require_diff=False,
            gate_command=None,
            ratchet_command=None,
            metric=None,
            committed=False,
            gates_json=None,
            json=True,
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def test_ratchet_establishes_then_enforces_monotonic(self) -> None:
        from puppetmaster.cli import _run_gate_command

        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            repo = self._git_repo(Path(tmp))
            metric_file = repo / "metric.txt"
            metric_file.write_text("5", encoding="utf-8")
            # A tiny oracle that prints {"metrics": {"violations": N}} from a file.
            oracle = (
                f'"{sys.executable}" -c "import json,pathlib;'
                f"print(json.dumps({{'metrics': {{'violations': "
                f"int(pathlib.Path('metric.txt').read_text())}}}}))\""
            )
            args = self._args(store, repo, ratchet_command=oracle, metric="violations")
            # First run establishes baseline=5 → pass.
            self.assertEqual(_run_gate_command(args, store), 0)
            # Regress to 9 → ratchet loosened → fail.
            metric_file.write_text("9", encoding="utf-8")
            self.assertEqual(_run_gate_command(args, store), 1)
            # Tighten to 2 → pass and move baseline down.
            metric_file.write_text("2", encoding="utf-8")
            self.assertEqual(_run_gate_command(args, store), 0)


class PuppetmasterMcpVerbTests(unittest.TestCase):
    """gc / rollup / gate are first-class MCP verbs that shell to the CLI."""

    def test_gc_rollup_gate_build_expected_cli_commands(self) -> None:
        from unittest.mock import patch

        import puppetmaster.mcp_server as mcp

        captured: list = []

        def fake_run_cli(command, args):
            captured.append(command)
            return {"content": [], "isError": False}

        with patch.object(mcp, "run_cli", side_effect=fake_run_cli):
            mcp.run_gc({"older_than_days": 3, "all_projects": True, "force": True})
            mcp.run_rollup({"effort_id": "mig-1", "all_projects": True})
            mcp.run_gate(
                {
                    "gate_cwd": "/tmp/x",
                    "require_diff": True,
                    "command": "pytest -q",
                    "committed": True,
                    "gates": [{"kind": "ratchet", "command": "c", "metric": "m"}],
                }
            )

        gc_cmd, rollup_cmd, gate_cmd = captured
        self.assertEqual(
            gc_cmd, ["gc", "--json", "--older-than-days", "3", "--all-projects", "--force"]
        )
        self.assertEqual(rollup_cmd, ["rollup", "--json", "--effort", "mig-1", "--all-projects"])
        self.assertEqual(gate_cmd[:2], ["gate", "--json"])
        self.assertIn("--require-diff", gate_cmd)
        self.assertIn("--committed", gate_cmd)
        self.assertIn("--cwd", gate_cmd)
        self.assertIn("--command", gate_cmd)
        self.assertIn("--gates-json", gate_cmd)

    def test_dashboard_tool_reuses_running_server(self) -> None:
        import puppetmaster.mcp_server as mcp
        import puppetmaster.dashboard as dash

        self.assertIn("puppetmaster_dashboard", {tool.name for tool in mcp.tools()})
        # Reuse is identity-aware (dashboard_serves), not bare liveness — a
        # foreign responder on the same host:port must never count as "ours".
        # No tracked runfile (None) so the own-runfile pre-check falls
        # through to the literal-port probe, which this mocks True. A pid
        # from /api/meta is required so MCP can persist a runfile (CLI
        # `_reuse` already did); without it this path used to return a URL
        # that later stop=true could not tear down.
        identity = {"pid": 4242, "state_dir_id": "abc", "service": "puppetmaster-dashboard"}
        with patch.object(dash, "dashboard_serves", return_value=True), patch.object(
            dash, "read_dashboard_runfile", return_value=None
        ), patch.object(
            dash, "dashboard_identity", return_value=identity
        ), patch.object(
            dash, "write_dashboard_runfile"
        ) as write_runfile, patch.object(mcp, "_spawn_dashboard_server") as popen:
            result = mcp.call_tool(
                "puppetmaster_dashboard", {"cwd": "/tmp", "job_id": "job_abc"}
            )
        body = json.loads(result["content"][0]["text"])
        popen.assert_not_called()
        write_runfile.assert_called_once()
        written = write_runfile.call_args[0][1]
        self.assertEqual(written["pid"], 4242)
        self.assertEqual(written["port"], 8787)
        self.assertTrue(body["already_running"])
        self.assertFalse(body["started"])
        self.assertEqual(body["url"], "http://127.0.0.1:8787/?job=job_abc")

    def test_dashboard_tool_mobile_binds_external_and_returns_qr(self) -> None:
        import puppetmaster.mcp_server as mcp
        import puppetmaster.dashboard as dash

        spawned = MagicMock()
        spawned.pid = 7777
        spawned.poll.return_value = None
        runfile = {
            "pid": 7777, "host": "100.64.0.7", "port": 8787,
            "url": "http://100.64.0.7:8787/",
        }
        with patch.object(
            dash, "resolve_mobile_host", return_value=("100.64.0.7", "tailscale")
        ), patch.object(
            dash, "dashboard_serves", side_effect=[False, True]
        ), patch.object(
            dash, "read_dashboard_runfile", side_effect=[None, runfile]
        ), patch.object(
            mcp, "_spawn_dashboard_server", return_value=spawned
        ) as popen, patch.object(
            dash, "write_qr_png", return_value=True
        ):
            result = mcp.call_tool(
                "puppetmaster_dashboard", {"cwd": "/tmp", "mobile": True}
            )
        body = json.loads(result["content"][0]["text"])
        command = popen.call_args.args[0]
        self.assertIn("--host", command)
        self.assertIn("100.64.0.7", command)
        self.assertIn("--allow-external", command)
        self.assertEqual(body["url"], "http://100.64.0.7:8787/")
        self.assertEqual(body["source"], "tailscale")
        self.assertIn("qr_image_path", body)

    def test_dashboard_tool_mobile_errors_without_reachable_address(self) -> None:
        import puppetmaster.mcp_server as mcp
        import puppetmaster.dashboard as dash

        with patch.object(dash, "resolve_mobile_host", return_value=(None, "none")):
            result = mcp.call_tool(
                "puppetmaster_dashboard", {"cwd": "/tmp", "mobile": True}
            )
        self.assertTrue(result["isError"])
        body = json.loads(result["content"][0]["text"])
        self.assertEqual(body["error"], "no phone-reachable address")

    def test_dashboard_tool_stop_delegates_to_runfile(self) -> None:
        import puppetmaster.mcp_server as mcp
        import puppetmaster.dashboard as dash

        with patch.object(
            dash,
            "stop_background_dashboard",
            return_value={"stopped": True, "url": "http://127.0.0.1:8787/"},
        ) as stop, patch.object(mcp, "_spawn_dashboard_server") as popen:
            result = mcp.call_tool(
                "puppetmaster_dashboard", {"cwd": "/tmp", "stop": True}
            )
        body = json.loads(result["content"][0]["text"])
        stop.assert_called_once()
        popen.assert_not_called()
        self.assertTrue(body["stopped"])


class InvocationGateTests(unittest.TestCase):
    """Tests for the classifier-gated auto-invocation decision."""

    def test_kill_switch_disables_delegation(self):
        from puppetmaster.invocation_gate import should_delegate

        d = should_delegate("audit everything", env={"PUPPETMASTER_AUTO_INVOKE_DISABLED": "1"})
        self.assertFalse(d.should_delegate)
        self.assertIn("kill-switch", d.matched_signals)

    def test_codegraph_lookup_directive_points_at_codegraph(self):
        from puppetmaster.invocation_gate import should_delegate

        d = should_delegate("who calls the retry helper")
        directive = d.directive()
        self.assertIn("puppetmaster_codegraph_search", directive)
        self.assertIn("CodeGraph", directive)
        self.assertNotIn("read-only analysis only", directive)

    def test_lookup_explicit_inline_optout_wins_over_codegraph(self):
        """The explicit-inline opt-out must beat the always-delegate lookup rule —
        "just answer me / no puppetmaster" keeps even a lookup inline."""
        from puppetmaster.invocation_gate import should_delegate

        d = should_delegate("where is ClientError defined — no puppetmaster, just answer")
        self.assertFalse(d.should_delegate)
        self.assertIn("explicit-inline", d.matched_signals)

    def test_focused_edit_directive_steers_to_edit_verb(self):
        """A focused edit's directive must point at the lightweight ``edit`` verb
        (in-place, cheap, inline diff) and not a fan-out swarm."""
        from puppetmaster.invocation_gate import should_delegate

        d = should_delegate("add a CSV export endpoint to the billing service")
        self.assertEqual(d.suggested_verb, "puppetmaster_edit")
        directive = d.directive()
        self.assertIn("puppetmaster_edit", directive)
        self.assertIn("single", directive.lower())
        self.assertNotIn("read-only analysis only", directive)

    def test_review_directive_uses_configured_reviewer_framing(self):
        """Review routing names the user-selected platform and does not assume Cursor."""
        from puppetmaster.invocation_gate import should_delegate

        d = should_delegate("audit the auth module for security issues across the repo")
        self.assertEqual(d.suggested_verb, "puppetmaster_start_review")
        self.assertIn("configured default reviewer platform", d.directive())
        self.assertNotIn("read-only analysis only", d.directive())

    def test_last_mile_work_routes_to_edit_not_implement(self):
        """Work that builds on uncommitted changes must route to the in-place
        ``edit`` verb — an isolated-worktree implement job branched off HEAD
        can't see uncommitted modules and would clobber or rebuild them."""
        from puppetmaster.invocation_gate import should_delegate

        for prompt in (
            "finish the module I just wrote and add a test suite",
            "build on my uncommitted changes to wire the new adapter in",
            "implement the last mile on top of the code I just added",
            "wrap up this WIP and create the README caveats",
        ):
            d = should_delegate(prompt)
            self.assertTrue(d.should_delegate, prompt)
            self.assertEqual(d.suggested_verb, "puppetmaster_edit", prompt)
            self.assertIn("last-mile", d.matched_signals, prompt)

    def test_explicit_trigger_routes_by_shape_not_swarm_first(self):
        """An explicit trigger with no specific intent must offer the stock
        flow path for builds, not a read-only swarm before the build."""
        from puppetmaster.invocation_gate import should_delegate

        d = should_delegate("Use Puppetmaster for the modular voxel world in this repo.")
        self.assertEqual(d.capability_score, 100)
        directive = d.directive()
        self.assertIn("puppetmaster_flow", directive)
        self.assertIn("fail edge back to its build", directive)
        self.assertIn("puppetmaster_start_implement", directive)
        self.assertIn("read-only analysis only", directive)
        self.assertNotIn("This warrants a read-only analysis pass", directive)


class HookRunnerTests(unittest.TestCase):
    """Tests for host hook payload → response translation."""

    # When a Puppetmaster MCP server is alive, steering is in effect. Most hook
    # tests assert that behavior, so assume tools-available unless a test says
    # otherwise. (The "no server alive -> no-op" contract has its own tests.)
    _TOOLS_ON = {"PUPPETMASTER_HOOK_ASSUME_TOOLS": "1"}
    _TOOLS_OFF = {"PUPPETMASTER_HOOK_ASSUME_TOOLS": "0"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log_path = Path(tmp.name) / "invocation_decisions.jsonl"
        patcher = patch(
            "puppetmaster.hook_runner.decision_log_path", lambda env=None: log_path
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_user_prompt_injects_only_for_an_explicit_trigger(self):
        """Prompt wording cannot place a task against the solo falloff, so a
        broad-sounding prompt no longer injects a delegate directive; naming
        Puppetmaster still does. The sizing gate decides the rest from the plan."""
        from puppetmaster.hook_runner import handle_hook

        broad = handle_hook(
            {"prompt": "refactor the auth module across all files"},
            host="cursor", event="beforeSubmitPrompt", env=self._TOOLS_ON,
        )
        self.assertEqual(broad.context, "")
        r = handle_hook(
            {"prompt": "Use Puppetmaster to refactor the auth module across all files"},
            host="cursor", event="beforeSubmitPrompt", env=self._TOOLS_ON,
        )
        self.assertEqual(r.action, "allow")
        self.assertIn("Puppetmaster", r.context)
        out = r.to_host_json("cursor")
        self.assertEqual(out["permission"], "allow")
        self.assertIn("additionalContext", out)

    def test_hook_is_noop_when_no_mcp_server_available(self):
        """The core fix: with no Puppetmaster MCP server alive there is nothing
        to redirect to, so the hook must allow every native tool and inject no
        directive — never wedge a session toward an unreachable verb."""
        from puppetmaster.hook_runner import handle_hook

        # A recursive shell search would normally be redirected...
        redirected = handle_hook(
            {"tool_name": "shell", "command": "rg -r TODO ./src"},
            host="cursor", event="pre-tool", env=self._TOOLS_ON,
        )
        self.assertEqual(redirected.action, "deny")
        # ...but not when no server is available.
        for payload, event in (
            ({"tool_name": "shell", "command": "rg -r TODO ./src"}, "pre-tool"),
            ({"tool_name": "Task"}, "pre-tool"),
            ({"prompt": "audit the whole repo for security risks"}, "beforeSubmitPrompt"),
        ):
            r = handle_hook(payload, host="cursor", event=event, env=self._TOOLS_OFF)
            self.assertEqual(r.action, "allow")
            self.assertEqual(r.context, "")

    def test_hermes_pre_llm_call_injects_context_for_single_implement(self):
        """Hermes' pre_llm_call carries user_message under `extra`; a single,
        focused edit intent must inject a delegate directive as {"context": ...}
        and steer to the lightweight in-place ``edit`` verb (not a cursor verb,
        not a fan-out swarm)."""
        from puppetmaster.hook_runner import handle_hook

        payload = {
            "hook_event_name": "pre_llm_call",
            "session_id": "s1",
            "cwd": "/repo",
            "extra": {
                "user_message": "use puppetmaster to add a --verbose flag to the savings command and wire it through",
                "is_first_turn": True,
            },
        }
        r = handle_hook(payload, host="hermes", event="pre_llm_call", env=self._TOOLS_ON)
        self.assertEqual(r.action, "allow")
        self.assertTrue(r.decision.should_delegate)
        self.assertNotIn("swarm", r.decision.suggested_verb)
        out = r.to_host_json("hermes")
        self.assertIn("context", out)
        self.assertIn("Puppetmaster", out["context"])
        self.assertIn("not a fan-out swarm", out["context"])
        self.assertNotIn("cursor", out["context"])

    def test_hermes_pre_tool_call_blocks_broad_search(self):
        """A genuinely recursive shell search on Hermes is deny-redirected using
        Hermes' canonical block shape {"action": "block", "message": ...}.

        Matches Hermes' real wire shape from agent/shell_hooks._serialize_payload:
        top-level `tool_name` + `tool_input` (the tool's args dict).
        """
        from puppetmaster.hook_runner import handle_hook

        payload = {
            "hook_event_name": "pre_tool_call",
            "tool_name": "terminal",
            "tool_input": {"command": "grep -R TODO ."},
            "session_id": "s1",
            "cwd": "/repo",
        }
        r = handle_hook(payload, host="hermes", event="pre_tool_call", env=self._TOOLS_ON)
        self.assertEqual(r.action, "deny")
        out = r.to_host_json("hermes")
        self.assertEqual(out["action"], "block")
        self.assertIn("puppetmaster_codegraph_search", out["message"])

    def test_pre_tool_allows_readonly_shell_inspection(self):
        from puppetmaster.hook_runner import classify_tool

        for cmd in ("git log", "git log --oneline -20", "git show HEAD",
                    "git diff HEAD~1", "ls ~/.cursor", "cat foo.py | head -40",
                    "grep TODO app.py", "rg pattern src/app.ts"):
            redirect, _ = classify_tool("shell", cmd)
            self.assertFalse(redirect, cmd)

    def test_run_fails_open_on_garbage_stdin(self):
        from puppetmaster.hook_runner import run

        stdout = io.StringIO()
        rc = run(["--host", "cursor", "--event", "user-prompt"], stdin=io.StringIO("not json"), stdout=stdout)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout.getvalue())["permission"], "allow")

class ProviderProxyTests(unittest.TestCase):
    """Tests for the OpenAI-compatible enforcement proxy (pure logic)."""

    def test_extract_user_prompt_structured_content(self):
        from puppetmaster.provider_proxy import extract_user_prompt

        body = {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "text", "text": "there"}]}]}
        self.assertEqual(extract_user_prompt(body), "hi\nthere")

    def test_transform_injects_directive_when_delegating(self):
        from puppetmaster.provider_proxy import transform_chat_request

        body = {"messages": [{"role": "user", "content": "refactor the database layer across all modules"}]}
        new_body, decision = transform_chat_request(body)
        self.assertTrue(decision.should_delegate)
        self.assertEqual(new_body["messages"][0]["role"], "system")
        self.assertIn("Puppetmaster", new_body["messages"][0]["content"])

    def test_upstream_allowlist(self):
        from puppetmaster.provider_proxy import is_upstream_allowed

        self.assertTrue(is_upstream_allowed("https://api.openai.com/v1"))
        self.assertTrue(is_upstream_allowed("http://127.0.0.1:9999"))
        self.assertFalse(is_upstream_allowed("https://evil.example.com"))
        self.assertFalse(is_upstream_allowed("http://api.openai.com"))  # not https

    def test_advice_response_shape(self):
        from puppetmaster.invocation_gate import should_delegate
        from puppetmaster.provider_proxy import build_advice_response

        decision = should_delegate("audit the repo")
        resp = build_advice_response(decision)
        self.assertEqual(resp["object"], "chat.completion")
        self.assertIn("Puppetmaster", resp["choices"][0]["message"]["content"])

class HookInstallerTests(unittest.TestCase):
    """Tests for the deterministic hook installer (idempotent + non-destructive)."""

    def test_global_scope_is_idempotent_and_labeled(self):
        from puppetmaster.hook_installers import install_hooks

        with TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            install_hooks(scope="global", home=home)
            again = install_hooks(scope="global", home=home)
            self.assertEqual(again.overall_status, "unchanged")
            self.assertTrue(any("~/.cursor/hooks.json" in o.reason for o in again.outcomes))

    def test_gate_command_quotes_paths_with_spaces(self):
        from puppetmaster.hook_installers import _gate_command

        command = _gate_command(
            "claude", "user-prompt", python=r"C:\Program Files\Python312\python.exe"
        )
        self.assertTrue(command.startswith('"C:/Program Files/Python312/python.exe" -c "'))
        import shlex

        self.assertEqual(shlex.split(command)[0], "C:/Program Files/Python312/python.exe")


class HermesHookInstallerTests(unittest.TestCase):
    """Tests for the Hermes YAML hooks installer (idempotent + non-destructive)."""

    def setUp(self):
        try:
            import yaml  # noqa: F401
        except Exception:
            self.skipTest("PyYAML not installed; install puppetmaster-ai[hermes]")

    def _load(self, path):
        import yaml
        return yaml.safe_load(path.read_text("utf-8"))

    def test_install_preserves_other_config_and_user_hooks(self):
        """Must merge into an existing config.yaml: keep mcp_servers, other
        sections, and any user-authored hook entries untouched."""
        import yaml
        from puppetmaster.hook_installers import install_hermes_hooks

        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.yaml"
            target.write_text(yaml.safe_dump({
                "mcp_servers": {"puppetmaster": {"command": "python", "args": ["-m", "puppetmaster.mcp_server"]}},
                "model": "anthropic/claude-opus-4-8",
                "hooks": {
                    "pre_tool_call": [
                        {"matcher": "terminal", "command": "~/.hermes/agent-hooks/block-rm.sh"}
                    ]
                },
            }), encoding="utf-8")
            outcome = install_hermes_hooks(target_path=target, python="/usr/bin/python3")
            self.assertEqual(outcome.status, "installed")
            cfg = self._load(target)
            # Untouched config preserved.
            self.assertEqual(cfg["model"], "anthropic/claude-opus-4-8")
            self.assertIn("puppetmaster", cfg["mcp_servers"])
            # User's pre_tool_call hook survives alongside ours.
            cmds = [e.get("command", "") for e in cfg["hooks"]["pre_tool_call"]]
            self.assertIn("~/.hermes/agent-hooks/block-rm.sh", cmds)
            self.assertTrue(any("invocation-gate" in c for c in cmds))
            self.assertIn("pre_llm_call", cfg["hooks"])


class HostGatedIdleReapTests(unittest.TestCase):
    """Idle reaping only fires on hosts that transparently respawn (Cursor).

    Field reports: Codex "Transport closed" and Claude Code "Connection
    status failed" after an idle gap — both were the staleness watcher
    reaping a server its host would never respawn.
    """

    def test_cursor_markers_enable_idle_reap(self):
        from puppetmaster.mcp_server import _host_transparently_respawns

        self.assertTrue(_host_transparently_respawns({"CURSOR_TRACE_ID": "abc"}))
        self.assertTrue(_host_transparently_respawns({"CURSOR_AGENT": "1", "PATH": "/usr/bin"}))

    def test_claude_and_codex_markers_disable_idle_reap(self):
        from puppetmaster.mcp_server import _host_transparently_respawns

        # Claude/Codex markers win even when Cursor markers are also present
        # (e.g. env inherited through nested tooling) — bias toward not reaping.
        self.assertFalse(_host_transparently_respawns({"CLAUDECODE": "1", "CURSOR_TRACE_ID": "x"}))
        self.assertFalse(_host_transparently_respawns({"CLAUDE_CODE_ENTRYPOINT": "cli"}))
        self.assertFalse(_host_transparently_respawns({"CODEX_SANDBOX": "1", "CURSOR_AGENT": "1"}))

    def test_watcher_skips_idle_reap_when_disabled_for_host(self):
        from puppetmaster import mcp_server

        with mcp_server._INPUT_STATE_LOCK:
            prior = (mcp_server._LAST_INBOUND_MESSAGE_AT, mcp_server._ACTIVE_TOOL_CALLS)
            mcp_server._LAST_INBOUND_MESSAGE_AT = time.time() - 99999
            mcp_server._ACTIVE_TOOL_CALLS = 0
        try:
            stale_args = dict(
                stale_after_seconds=1.0,
                check_interval_seconds=1.0,
                on_shutdown=lambda: None,
            )
            gated = mcp_server._InputStalenessWatcher(reap_enabled=False, **stale_args)
            open_reap = mcp_server._InputStalenessWatcher(reap_enabled=True, **stale_args)
            self.assertFalse(gated._should_reap())
            self.assertTrue(open_reap._should_reap())
        finally:
            with mcp_server._INPUT_STATE_LOCK:
                mcp_server._LAST_INBOUND_MESSAGE_AT, mcp_server._ACTIVE_TOOL_CALLS = prior

    def test_parent_death_reap_is_host_gated(self):
        """Regression: a reparented-to-init (``getppid()==1``) server on a
        non-respawn host (Codex/Claude) must NOT self-reap. An exiting
        intermediate launcher reparents us to init while the real owner is
        alive and still holds the pipe; reaping there closes stdin and the
        host sees a false "Transport closed". stdin EOF is the authoritative
        owner-death signal on those hosts. Reap stays on for respawn hosts."""
        from puppetmaster import mcp_server

        with patch.object(
            mcp_server._InputStalenessWatcher, "_parent_is_dead", staticmethod(lambda: True)
        ):
            codex_like = mcp_server._InputStalenessWatcher(
                stale_after_seconds=99999.0,
                check_interval_seconds=1.0,
                on_shutdown=lambda: None,
                reap_enabled=False,
            )
            cursor_like = mcp_server._InputStalenessWatcher(
                stale_after_seconds=99999.0,
                check_interval_seconds=1.0,
                on_shutdown=lambda: None,
                reap_enabled=True,
            )
            self.assertFalse(codex_like._should_reap())
            self.assertTrue(cursor_like._should_reap())

    def test_codex_handshake_suppresses_reap_despite_respawn_env(self):
        """Regression: Codex scrubs CODEX_* from our env, so a Codex session
        launched from a Cursor terminal leaks CURSOR_* and freezes
        ``reap_enabled=True`` at startup. Once the handshake identifies a Codex
        client, parent-death must NOT reap — otherwise the server self-kills
        and Codex reports "Transport closed"."""
        from puppetmaster import mcp_server

        # Env-derived gate said "respawn host" (looks like Cursor).
        watcher = mcp_server._InputStalenessWatcher(
            stale_after_seconds=99999.0,
            check_interval_seconds=1.0,
            on_shutdown=lambda: None,
            reap_enabled=True,
        )
        prior_client = dict(mcp_server._CLIENT_INFO)
        try:
            mcp_server._CLIENT_INFO.clear()
            mcp_server._CLIENT_INFO.update({"name": "codex-mcp-client", "title": "Codex"})
            with patch.object(
                mcp_server._InputStalenessWatcher, "_parent_is_dead", staticmethod(lambda: True)
            ):
                self.assertFalse(watcher._should_reap())
        finally:
            mcp_server._CLIENT_INFO.clear()
            mcp_server._CLIENT_INFO.update(prior_client)

    def test_forced_flag_reenables_idle_reap(self):
        from puppetmaster.mcp_server import _input_staleness_forced

        os.environ["PUPPETMASTER_MCP_INPUT_STALE_FORCED"] = "1"
        try:
            self.assertTrue(_input_staleness_forced())
        finally:
            del os.environ["PUPPETMASTER_MCP_INPUT_STALE_FORCED"]
        self.assertFalse(_input_staleness_forced())


class InvocationGateCliTests(unittest.TestCase):
    """The should-delegate / install-hooks CLI surface."""

    def test_should_delegate_cli_json(self):
        from puppetmaster.cli import main as cli_main

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["should-delegate", "audit the whole repo for security holes", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["should_delegate"])


class SetupHooksStepTests(unittest.TestCase):
    """The `setup` wizard installs auto-invocation hooks as step 7."""

    def _args(self, **over):
        base = dict(
            skip_doctor=True, skip_models=True, skip_platforms=True,
            skip_rules=True, skip_hooks=False, global_rules=False,
            global_hooks=False, force=False, state_dir=None, platforms=None,
            skip_hermes_advanced=True, dry_run=False,
        )
        base.update(over)
        return MagicMock(**base)

    def test_setup_installs_hooks(self):
        import puppetmaster.cli as cli

        class _Res:
            status = "installed"
            messages: list = []

        with TemporaryDirectory() as tmp:
            cwd0 = Path.cwd()
            try:
                os.chdir(tmp)
                with patch.object(cli, "ensure_cursor_sdk", return_value=MagicMock(
                            status="unchanged", detail="stubbed: no real npm in tests")), \
                        patch.object(cli, "install_cursor_mcp", return_value=_Res()), \
                        patch.object(cli, "install_codex_mcp", return_value=_Res()), \
                        patch.object(cli, "install_claude_mcp", return_value=_Res()), \
                        patch.object(cli, "resolve_claude_command", return_value="claude"), \
                        patch("puppetmaster.platform_lock.is_configured", return_value=True), \
                        patch("puppetmaster.platform_lock.enabled_adapters",
                              return_value={"cursor", "claude-code"}):
                    rc = cli._run_setup(self._args())
                self.assertEqual(rc, 0)
                self.assertTrue((Path(tmp) / ".cursor" / "hooks.json").exists())
                self.assertTrue((Path(tmp) / ".claude" / "settings.json").exists())
            finally:
                os.chdir(cwd0)

    def test_setup_installs_hermes_hooks_when_hermes_enabled(self):
        """The wizard's Hermes step must wire Hermes' native shell hooks too —
        parity with the Cursor/Claude hooks in the final step. Regression guard:
        early versions only installed the Hermes MCP server and silently skipped
        its auto-invocation hooks, so `setup` left Hermes a non-delegating host.
        """
        import puppetmaster.cli as cli

        class _Res:
            status = "installed"
            messages: list = []

        captured = {"hermes_hooks": 0}

        def fake_hermes_hooks(**kwargs):
            captured["hermes_hooks"] += 1
            return MagicMock(status="installed", reason="wrote hermes hooks")

        with TemporaryDirectory() as tmp:
            cwd0 = Path.cwd()
            try:
                os.chdir(tmp)
                with patch.object(cli, "ensure_cursor_sdk", return_value=MagicMock(
                            status="unchanged", detail="stubbed: no real npm in tests")), \
                        patch.object(cli, "install_cursor_mcp", return_value=_Res()), \
                        patch.object(cli, "install_codex_mcp", return_value=_Res()), \
                        patch.object(cli, "install_hermes_mcp", return_value=_Res()), \
                        patch.object(cli, "install_hermes_hooks", side_effect=fake_hermes_hooks), \
                        patch.object(cli, "_seed_hermes_registry"), \
                        patch("shutil.which", return_value="/usr/local/bin/hermes"), \
                        patch("puppetmaster.platform_lock.is_configured", return_value=True), \
                        patch("puppetmaster.platform_lock.enabled_adapters",
                              return_value={"hermes"}):
                    rc = cli._run_setup(self._args())
                self.assertEqual(rc, 0)
                self.assertEqual(
                    captured["hermes_hooks"], 1,
                    "setup must install Hermes hooks when hermes is enabled",
                )
            finally:
                os.chdir(cwd0)


class UninstallTests(unittest.TestCase):
    """Tests for ``puppetmaster uninstall`` and its removal helpers."""

    def test_strip_block_preserves_surrounding_agents_content(self):
        from puppetmaster.rules import (
            BEGIN_MARKER,
            END_MARKER,
            render_agents_block,
            strip_block_from_text,
        )

        user_header = "# Project conventions\n\n- Keep tests green\n\n"
        user_footer = "\n# Trailing notes\n"
        existing = user_header + render_agents_block() + user_footer
        stripped, action = strip_block_from_text(existing)
        self.assertEqual(action, "removed")
        self.assertEqual(stripped, user_header + user_footer)
        self.assertNotIn(BEGIN_MARKER, stripped)
        self.assertNotIn(END_MARKER, stripped)

    def test_uninstall_cursor_mcp_preserves_other_servers(self):
        from puppetmaster.installers import uninstall_cursor_mcp

        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp.json"
            target.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "navdata": {"url": "https://example.com/sse"},
                            "puppetmaster": {
                                "command": sys.executable,
                                "args": ["-m", "puppetmaster.mcp_server"],
                            },
                        }
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            result = uninstall_cursor_mcp(target_path=target)
            self.assertEqual(result.status, "removed")
            data = json.loads(target.read_text("utf-8"))
            self.assertNotIn("puppetmaster", data["mcpServers"])
            self.assertEqual(data["mcpServers"]["navdata"]["url"], "https://example.com/sse")

    def test_remove_codex_puppetmaster_table(self):
        from puppetmaster.installers import _remove_codex_puppetmaster_table

        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(
                "[mcp_servers.other]\ncommand = \"echo\"\n\n"
                "[mcp_servers.puppetmaster]\n"
                "command = \"python\"\n"
                "args = [\"-m\", \"puppetmaster.mcp_server\"]\n"
                "tool_timeout_sec = 300\n\n"
                "[features]\nenabled = true\n",
                encoding="utf-8",
            )
            removed, messages = _remove_codex_puppetmaster_table(config)
            self.assertTrue(removed)
            text = config.read_text("utf-8")
            self.assertNotIn("[mcp_servers.puppetmaster]", text)
            self.assertIn("[mcp_servers.other]", text)
            self.assertIn("[features]", text)
            again, _ = _remove_codex_puppetmaster_table(config)
            self.assertFalse(again)

    def test_uninstall_codex_mcp_removes_managed_wrapper_files(self):
        from puppetmaster.installers import uninstall_codex_mcp

        with TemporaryDirectory() as tmp:
            codex_home = Path(tmp) / "codex"
            codex_home.mkdir()
            config = codex_home / "config.toml"
            config.write_text(
                "[mcp_servers.puppetmaster]\n"
                f'command = "{sys.executable}"\n'
                'args = ["-m", "puppetmaster.mcp_server"]\n',
                encoding="utf-8",
            )
            wrapper = Path(tmp) / "codex-mcp-wrapper.py"
            managed_env = Path(tmp) / "codex-mcp.env.json"
            wrapper.write_text("# managed\n", encoding="utf-8")
            managed_env.write_text("{}\n", encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}, clear=False), \
                    patch("puppetmaster.installers._CODEX_WRAPPER_PATH", wrapper), \
                    patch("puppetmaster.installers._CODEX_MANAGED_ENV_PATH", managed_env):
                result = uninstall_codex_mcp(codex_executable="/nonexistent/codex")
            self.assertEqual(result.status, "removed", msg=result.messages)
            self.assertFalse(wrapper.exists())
            self.assertFalse(managed_env.exists())
            self.assertNotIn("[mcp_servers.puppetmaster]", config.read_text("utf-8"))

    def test_uninstall_hooks_preserves_foreign_hooks(self):
        from puppetmaster.hook_installers import install_hooks, uninstall_hooks

        with TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            foreign = {
                "version": 1,
                "hooks": {
                    "beforeSubmitPrompt": [{"command": "echo user-hook"}],
                },
            }
            hooks_path = cwd / ".cursor" / "hooks.json"
            hooks_path.parent.mkdir(parents=True)
            hooks_path.write_text(json.dumps(foreign, indent=2) + "\n", encoding="utf-8")
            install_hooks(cwd=cwd, targets=["cursor"], scope="project")
            result = uninstall_hooks(cwd=cwd, targets=["cursor"], scopes=["project"])
            self.assertIn(result.overall_status, {"removed", "unchanged"})
            data = json.loads(hooks_path.read_text("utf-8"))
            self.assertEqual(data["hooks"]["beforeSubmitPrompt"], [{"command": "echo user-hook"}])

    def test_uninstall_is_idempotent(self):
        from puppetmaster.installers import install_cursor_mcp, uninstall_cursor_mcp
        from puppetmaster.rules import install_rules, uninstall_rules

        with TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            (cwd / ".git").mkdir()
            target = cwd / ".cursor" / "mcp.json"
            install_rules(cwd=cwd, targets=["cursor", "agents"])
            install_cursor_mcp(
                target_path=target,
                python_executable=sys.executable,
                skip_handshake=True,
            )
            uninstall_rules(cwd=cwd)
            uninstall_cursor_mcp(target_path=target)
            rules_again = uninstall_rules(cwd=cwd)
            mcp_again = uninstall_cursor_mcp(target_path=target)
            self.assertEqual(rules_again.overall_status, "unchanged")
            self.assertEqual(mcp_again.status, "unchanged")

    def test_uninstall_dry_run_writes_nothing(self):
        from puppetmaster import cli
        from puppetmaster.installers import install_cursor_mcp
        from puppetmaster.rules import install_rules

        with TemporaryDirectory() as tmp, TemporaryDirectory() as home_tmp:
            cwd = Path(tmp)
            (cwd / ".git").mkdir()
            target = cwd / ".cursor" / "mcp.json"
            install_rules(cwd=cwd, targets=["cursor", "agents"])
            install_cursor_mcp(
                target_path=target,
                python_executable=sys.executable,
                skip_handshake=True,
            )
            agents_before = (cwd / "AGENTS.md").read_text("utf-8")
            mcp_before = target.read_text("utf-8")
            cwd0 = os.getcwd()
            try:
                os.chdir(cwd)
                hermes_home = Path(home_tmp) / ".hermes"
                with patch.dict(
                    os.environ,
                    {"HOME": home_tmp, "HERMES_HOME": str(hermes_home)},
                ), patch.object(cli.Path, "home", return_value=Path(home_tmp)):
                    rc = cli._run_uninstall(
                        argparse.Namespace(
                            cwd=str(cwd),
                            dry_run=True,
                            purge_state=False,
                            yes=True,
                        )
                    )
                self.assertEqual(rc, 0)
            finally:
                os.chdir(cwd0)
            self.assertEqual((cwd / "AGENTS.md").read_text("utf-8"), agents_before)
            self.assertEqual(target.read_text("utf-8"), mcp_before)
            self.assertTrue((cwd / ".cursor" / "rules" / "puppetmaster.mdc").is_file())

class AuditFixTests(unittest.TestCase):
    def _concurrent_claim_race(
        self, store: SwarmStore, task: Task
    ) -> tuple[list[Optional[Task]], list[BaseException]]:
        barrier = threading.Barrier(2)
        results: list[Optional[Task]] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def claim(worker_id: str) -> None:
            barrier.wait()
            try:
                claimed = store.claim_task(task.id, worker_id, lease_seconds=60)
            except BaseException as exc:
                with lock:
                    errors.append(exc)
                return
            with lock:
                results.append(claimed)

        threads = [
            threading.Thread(target=claim, args=("worker-a",)),
            threading.Thread(target=claim, args=("worker-b",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        return results, errors

    def test_sqlite_concurrent_claim_has_exactly_one_winner(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("race claim")
            task = Task(job_id=job.id, role="coder", instruction="work")
            store.save_task(task)

            results, errors = self._concurrent_claim_race(store, task)

            # Both threads must have finished cleanly (no crash, none left
            # hanging on the lock) and recorded a result.
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 2)

            winners = [claimed for claimed in results if claimed is not None]
            self.assertEqual(len(winners), 1)
            self.assertEqual(store.get_task_by_id(task.id).lease_owner, winners[0].lease_owner)

    def test_max_attempts_exceeded_emits_event_on_file_and_sqlite(self) -> None:
        for store_cls in (SwarmStore, SQLiteSwarmStore):
            with self.subTest(backend=store_cls.backend_name):
                with TemporaryDirectory() as tmp:
                    store = store_cls(Path(tmp) / ".puppetmaster")
                    store.init()
                    job = store.create_job("max attempts event")
                    task = Task(
                        job_id=job.id,
                        role="coder",
                        instruction="poison",
                        attempts=store.max_task_attempts,
                    )
                    store.save_task(task)

                    claimed = store.claim_task(task.id, "worker-a")
                    failed = store.get_task_by_id(task.id)

                    self.assertIsNone(claimed)
                    self.assertEqual(failed.status, TaskStatus.FAILED)
                    events = store.read_events(job.id)
                    self.assertTrue(
                        any(
                            event["event"] == "task.max_attempts_exceeded"
                            and event["payload"].get("task_id") == task.id
                            for event in events
                        )
                    )

    def test_recover_stale_tasks_reclaims_expired_not_live_on_both_backends(self) -> None:
        for store_cls in (SwarmStore, SQLiteSwarmStore):
            with self.subTest(backend=store_cls.backend_name):
                with TemporaryDirectory() as tmp:
                    store = store_cls(Path(tmp) / ".puppetmaster")
                    store.init()
                    job = store.create_job("recover parity")
                    fresh = Task(job_id=job.id, role="fresh", instruction="live")
                    store.save_task(fresh)
                    store.claim_task(fresh.id, "worker-live", lease_seconds=600)
                    stale = Task(job_id=job.id, role="stale", instruction="dead")
                    store.save_task(stale)
                    claimed = store.claim_task(stale.id, "worker-dead", lease_seconds=60)
                    store.save_task(replace(claimed, lease_expires_at=seconds_from_now(-1)))

                    recovered = store.recover_stale_tasks(job.id)

                    self.assertEqual([task.id for task in recovered], [stale.id])
                    self.assertEqual(store.get_task_by_id(fresh.id).status, TaskStatus.RUNNING)
                    self.assertEqual(store.get_task_by_id(stale.id).status, TaskStatus.QUEUED)
                    events = store.read_events(job.id)
                    self.assertTrue(
                        any(
                            event["event"] == "task.recovered"
                            and event["payload"].get("task_id") == stale.id
                            for event in events
                        )
                    )

    # ----- Router hardening regressions ----------------------------------

    def _escalating_registry(self):
        from puppetmaster.model_registry import ModelSpec

        # Two sufficient (>= ~70) models: a CHEAP, higher-capability one and a
        # PRICEY, barely-sufficient one. Both api-billed so plan-rank doesn't
        # tip the tie-break. "cheapest sufficient" must choose the cheap one.
        return [
            ModelSpec(
                id="cheap-strong",
                adapter="claude-code",
                adapter_model_name="cheap-strong-v1",
                capability_score=85,
                input_per_mtok_usd=0.10,
                output_per_mtok_usd=0.40,
                billing="api",
                tags=[],
            ),
            ModelSpec(
                id="pricey-barely",
                adapter="claude-code",
                adapter_model_name="pricey-barely-v1",
                capability_score=72,
                input_per_mtok_usd=20.0,
                output_per_mtok_usd=80.0,
                billing="api",
                tags=[],
            ),
        ]

    def test_escalating_prefers_cheaper_higher_capability_sufficient(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        # Pin need=70 so both models (cap 85 and 72) clear the bar. The cheaper
        # model is also the higher-capability one, so the old capability-first
        # sort would have wrongly picked the pricey barely-sufficient model.
        signal = TaskSignals(
            instruction="add a feature", role="implement", explicit_min_capability=70
        )
        decision = route_task(signal, self._escalating_registry(), policy="escalating")
        self.assertEqual(decision.model.id, "cheap-strong")
        # The escalation chain still lists the alternative.
        rejected_ids = {spec.id for spec, _ in decision.rejected}
        self.assertIn("pricey-barely", rejected_ids)

    def test_numeric_routing_override_is_clamped_and_applied(self) -> None:
        from puppetmaster.router import TaskSignals, classify_capability_needed

        with TemporaryDirectory() as home:
            pmharness = Path(home) / ".pmharness"
            pmharness.mkdir()
            (pmharness / "routing.json").write_text(
                json.dumps({"overrides": {"explore": 999}}), encoding="utf-8"
            )
            signal = TaskSignals(instruction="look around", role="explore")
            with patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
                score = classify_capability_needed(signal)
            # 999 clamps to the 0..100 ceiling.
            self.assertEqual(score, 100)

    def test_signals_strict_bool_and_list_coercion(self) -> None:
        from puppetmaster.router import signals_from_worker_spec
        from puppetmaster.workers import WorkerSpec

        spec = WorkerSpec(
            role="implement",
            instruction="do it",
            payload={
                # Stringy 'false' must NOT enable the flag (bool('false') is True).
                "allow_api_billing": "false",
                "prefer_plan_billed": "no",
                # A single string must be one tag, not split into characters.
                "required_tags": "vision",
                "allowed_adapters": "openai",
            },
        )
        signals = signals_from_worker_spec(spec)
        self.assertFalse(signals.allow_api_billing)
        self.assertFalse(signals.prefer_plan_billed)
        self.assertEqual(signals.required_tags, ["vision"])
        self.assertEqual(signals.allowed_adapters, frozenset({"openai"}))

    # ----- Storage / concurrency regressions -----------------------------

    def test_sqlite_claims_blocked_task_after_dependency_completes(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("blocked then runnable")
            dep = Task(job_id=job.id, role="explore", instruction="dep")
            child = Task(
                job_id=job.id,
                role="implement",
                instruction="needs dep",
                depends_on=[dep.id],
            )
            store.save_task(dep)
            store.save_task(child)

            # First claim attempt while the dep is incomplete persists BLOCKED.
            self.assertIsNone(store.claim_task(child.id, "worker-a", lease_seconds=60))
            self.assertEqual(
                store.get_task_by_id(child.id).status, TaskStatus.BLOCKED
            )

            # Complete the dependency.
            claimed_dep = store.claim_task(dep.id, "worker-dep", lease_seconds=60)
            store.update_task_status(
                claimed_dep, TaskStatus.COMPLETE, worker_id="worker-dep"
            )

            # Now the previously-BLOCKED child must be claimable.
            claimed_child = store.claim_task(child.id, "worker-a", lease_seconds=60)
            self.assertIsNotNone(claimed_child)
            self.assertEqual(claimed_child.status, TaskStatus.RUNNING)
            self.assertEqual(claimed_child.lease_owner, "worker-a")

    def test_lease_token_fences_stale_same_worker_id_completion(self) -> None:
        for store_factory in (
            lambda root: SwarmStore(root),
            lambda root: SQLiteSwarmStore(root),
        ):
            with TemporaryDirectory() as tmp:
                store = store_factory(Path(tmp) / ".puppetmaster")
                store.init()
                job = store.create_job("lease token fence")
                task = Task(job_id=job.id, role="coder", instruction="work")
                store.save_task(task)

                first = store.claim_task(task.id, "worker-a", lease_seconds=0)
                self.assertIsNotNone(first.lease_id)

                # The lease expired (lease_seconds=0); a reclaim by the SAME
                # worker id stamps a NEW lease token.
                store.recover_stale_tasks(job.id)
                second = store.claim_task(task.id, "worker-a", lease_seconds=60)
                self.assertIsNotNone(second)
                self.assertNotEqual(first.lease_id, second.lease_id)

                # The stale claim (old lease_id) must NOT be able to complete the
                # new claim, even though the worker id matches.
                stale = store.update_task_status(
                    first, TaskStatus.COMPLETE, worker_id="worker-a"
                )
                self.assertEqual(stale.status, TaskStatus.RUNNING)

                # The current claim, carrying the fresh token, completes fine.
                done = store.update_task_status(
                    second, TaskStatus.COMPLETE, worker_id="worker-a"
                )
                self.assertEqual(done.status, TaskStatus.COMPLETE)

    # ----- Subprocess hardening regressions ------------------------------

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX-only")
    def test_timeout_kills_grandchild_process_group(self) -> None:
        from puppetmaster.adapters import run_streamed_subprocess

        # Parent spawns a long-lived grandchild, writes its PID, then sleeps past
        # the timeout. With start_new_session the timeout must reap the whole
        # group, so the grandchild is gone afterwards.
        with TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "grandchild.pid"
            script = (
                "import subprocess, sys, time\n"
                "child = subprocess.Popen(['sleep', '30'])\n"
                f"fh = open({str(pid_file)!r}, 'w')\n"
                "fh.write(str(child.pid))\n"
                "fh.flush()\n"
                "fh.close()\n"
                "sys.stdout.write('spawned\\n')\n"
                "sys.stdout.flush()\n"
                "time.sleep(30)\n"
            )
            task = Task(job_id="job_x", role="shell", instruction="spawn tree")
            result = run_streamed_subprocess(
                command=[sys.executable, "-c", script],
                env=None,
                task=task,
                sidecar_name="grandchild",
                timeout_seconds=2,
                heartbeat_seconds=30,
                start_new_session=True,
            )
            self.assertTrue(result.timed_out)

            deadline = time.monotonic() + 5
            grandchild_pid = None
            while time.monotonic() < deadline:
                if pid_file.exists() and pid_file.read_text().strip():
                    grandchild_pid = int(pid_file.read_text().strip())
                    break
                time.sleep(0.05)
            self.assertIsNotNone(grandchild_pid, "grandchild never recorded its pid")

            # Give the group-kill a beat to propagate, then assert the
            # grandchild is no longer alive.
            time.sleep(0.5)
            with self.assertRaises(OSError):
                # signal 0 probes liveness; raises if the process is gone.
                os.kill(grandchild_pid, 0)

    def test_shell_adapter_missing_executable_yields_failed_artifact(self) -> None:
        from puppetmaster.adapters import ShellAdapter

        task = Task(
            job_id="job_x",
            role="shell",
            instruction="run missing binary",
            payload={"command": ["definitely-not-a-real-binary-xyz"]},
        )
        artifacts = ShellAdapter().run(task, "goal", "worker-a")
        self.assertEqual(len(artifacts), 1)
        payload = artifacts[0].payload
        self.assertEqual(payload["result"], "failed")
        self.assertEqual(payload["failure"], "spawn_error")

    def test_acquire_lock_breaks_stale_task_lock(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            lock_path = store.locks_dir / "task_task123.lock"
            lock_path.write_text(
                json.dumps({"owner": "dead-worker", "at": time.time() - 120}),
                encoding="utf-8",
            )
            os.utime(lock_path, (time.time() - 120, time.time() - 120))
            self.assertTrue(store.acquire_lock("task:task123", "worker-b", ttl_seconds=30))

    def test_gate_engine_error_fails_closed_for_gated_tasks(self) -> None:
        from puppetmaster.gates import GateEvaluation
        from puppetmaster.worker_runtime import WorkerRuntime

        store = MagicMock()
        runtime = WorkerRuntime(
            store=store,
            job_id="job_x",
            role="coder",
            worker_id="worker-a",
        )
        task = Task(
            job_id="job_x",
            role="coder",
            instruction="do work",
            payload={"gates": [{"kind": "require_diff"}]},
        )
        with patch(
            "puppetmaster.gates.evaluate_task_gates",
            side_effect=RuntimeError("boom"),
        ):
            evaluation = runtime._evaluate_gates(task, [])
        self.assertIsInstance(evaluation, GateEvaluation)
        self.assertFalse(evaluation.passed)
        self.assertIn("gate_engine_error", evaluation.failed_reason or "")

    def test_heartbeat_lease_loss_sets_abort_signal(self) -> None:
        from puppetmaster.worker_runtime import WorkerRuntime

        store = MagicMock()
        store.heartbeat_run.side_effect = lambda run: run
        store.renew_task_lease.return_value = None
        runtime = WorkerRuntime(
            store=store,
            job_id="job_x",
            role="coder",
            worker_id="worker-a",
            poll_seconds=0.01,
            heartbeat_seconds=0.01,
        )
        stop = threading.Event()
        run = MagicMock()
        runtime._heartbeat_until_stopped(run, "task_x", stop)
        self.assertTrue(stop.is_set())
        self.assertTrue(runtime._lease_lost.is_set())

    def test_heartbeat_loop_survives_transient_sqlite_writer_contention(self) -> None:
        import sqlite3

        from puppetmaster.worker_runtime import WorkerRuntime

        store = MagicMock()
        renewed = MagicMock()
        runtime = WorkerRuntime(
            store=store,
            job_id="job_x",
            role="coder",
            worker_id="worker-a",
            lease_seconds=30,
            heartbeat_seconds=0.01,
        )
        stop = MagicMock()
        stop.wait.side_effect = [False, False, True]

        with patch.object(
            runtime,
            "_heartbeat_run_and_lease",
            side_effect=[
                sqlite3.OperationalError("database is locked"),
                (MagicMock(), renewed),
            ],
        ) as heartbeat:
            runtime._heartbeat_until_stopped(MagicMock(), "task_x", stop)

        self.assertEqual(heartbeat.call_count, 2)
        self.assertFalse(runtime._lease_lost.is_set())

    def test_redact_secrets_scrubs_argument_supplied_keys(self) -> None:
        from puppetmaster.redaction import (
            clear_registered_secrets,
            redact_secrets,
            register_secret_value,
        )

        clear_registered_secrets()
        secret = "sk-argument-supplied-test-key-1234567890"
        register_secret_value(secret)
        redacted = redact_secrets(f"Authorization: Bearer {secret}") or ""
        self.assertNotIn(secret, redacted)
        self.assertIn("<secret:redacted>", redacted)
        clear_registered_secrets()

    def test_redact_secrets_catches_common_token_shapes(self) -> None:
        from puppetmaster.redaction import redact_secrets

        # Fake fixtures assembled at runtime so secret scanners (e.g. GitHub
        # push protection) don't flag the literal source as a leaked token.
        fake_slack = "xoxb-" + "1234567890-1234567890-" + "abcdefghijklmnopqrst"
        fake_github = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz"
        samples = {
            fake_github: "ghp_<redacted>",
            "AKIAIOSFODNN7EXAMPLE": "AKIA<redacted>",
            fake_slack: "xoxb-<redacted>",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature": "eyJ<redacted>",
        }
        for raw, needle in samples.items():
            redacted = redact_secrets(raw) or ""
            self.assertIn(needle, redacted, msg=raw)
            self.assertNotIn(raw, redacted, msg=raw)


class SecurityHardeningTests(unittest.TestCase):
    """Privacy/security defaults from the cross-cutting hardening pass."""

    def test_validate_openai_base_url_rejects_non_https_remote(self) -> None:
        from puppetmaster.openai_security import validate_openai_base_url

        err = validate_openai_base_url("http://api.openai.com/v1")
        self.assertIsNotNone(err)
        self.assertIn("non-HTTPS", err)

    def test_run_streamed_subprocess_redacts_live_log_not_stdout(self) -> None:
        from puppetmaster.adapters import run_streamed_subprocess

        secret = "super-secret-openai-key-xyz123456"
        with TemporaryDirectory() as tmp:
            os.environ["PUPPETMASTER_STATE_DIR"] = tmp
            with patch.dict(os.environ, {"OPENAI_API_KEY": secret}, clear=False):
                task = Task(
                    id="t-redact-live",
                    job_id="job-redact-live",
                    role="codex-review",
                    adapter="codex",
                    instruction="x",
                    payload={},
                )
                result = run_streamed_subprocess(
                    command=[
                        sys.executable,
                        "-c",
                        "import os; print(os.environ.get('OPENAI_API_KEY', ''))",
                    ],
                    env=os.environ.copy(),
                    task=task,
                    sidecar_name="secret_probe",
                    timeout_seconds=10,
                )
                self.assertIn(secret, result.stdout)
                self.assertIsNotNone(result.live_log_path)
                live_text = Path(result.live_log_path).read_text(encoding="utf-8")
                self.assertNotIn(secret, live_text)
                self.assertIn("redacted", live_text.lower())
            os.environ.pop("PUPPETMASTER_STATE_DIR", None)

    def test_task_payload_api_keys_scrubbed_on_persist(self) -> None:
        for backend in ("file", "sqlite"):
            with self.subTest(backend=backend), TemporaryDirectory() as tmp:
                root = Path(tmp) / ".puppetmaster"
                store = SwarmStore(root) if backend == "file" else SQLiteSwarmStore(root)
                store.init()
                job = store.create_job("scrub secrets")
                task = Task(
                    id="task-secret",
                    job_id=job.id,
                    role="openai-review",
                    adapter="openai",
                    instruction="review",
                    payload={
                        "openai_api_key": "sk-live-in-memory",
                        "custom_token": "tok-live",
                        "model": "gpt-5.4-mini",
                    },
                )
                store.save_task(task)
                loaded = store.get_task_by_id(task.id)
                self.assertEqual(loaded.payload["openai_api_key"], "<redacted>")
                self.assertEqual(loaded.payload["custom_token"], "<redacted>")
                self.assertEqual(loaded.payload["model"], "gpt-5.4-mini")
                self.assertEqual(task.payload["openai_api_key"], "sk-live-in-memory")

    def test_fetch_openai_models_refuses_untrusted_base_url(self) -> None:
        from puppetmaster.api_discovery import ApiDiscoveryError, fetch_openai_models

        with self.assertRaises(ApiDiscoveryError) as ctx:
            fetch_openai_models(
                env={
                    "OPENAI_API_KEY": "sk-test",
                    "OPENAI_BASE_URL": "https://evil.example.com/v1",
                },
                getter=lambda u, h: (200, '{"data":[]}'),
            )
        self.assertIn("untrusted host", str(ctx.exception).lower())

    @unittest.skipUnless(os.name != "nt", "POSIX-only permission check")
    def test_sensitive_state_dirs_created_owner_only(self) -> None:
        from puppetmaster.fs_permissions import mkdir_private, supports_posix_modes

        if not supports_posix_modes():
            self.skipTest("POSIX modes unavailable")
        with TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "nested" / "state"
            mkdir_private(state_dir)
            mode = state_dir.stat().st_mode & 0o777
            self.assertEqual(mode, 0o700)

class CodegraphFreshnessTests(unittest.TestCase):
    """Index-freshness detection, surfacing, and background self-heal."""

    def setUp(self) -> None:
        from puppetmaster import codegraph as cg

        cg.reset_codegraph_autosync_state()
        self.addCleanup(cg.reset_codegraph_autosync_state)

    def _make_indexed_repo(self, tmp: str, *, db_mtime: float) -> Path:
        root = Path(tmp)
        (root / ".codegraph").mkdir(exist_ok=True)
        db = root / ".codegraph" / "codegraph.db"
        db.write_text("index", encoding="utf-8")
        os.utime(db, (db_mtime, db_mtime))
        return root

    def test_freshness_stale_when_source_newer_than_index_fs(self) -> None:
        from puppetmaster.codegraph import codegraph_freshness

        with TemporaryDirectory() as tmp:
            root = self._make_indexed_repo(tmp, db_mtime=10_000.0)
            src = root / "module.py"
            src.write_text("x = 1\n", encoding="utf-8")
            os.utime(src, (20_000.0, 20_000.0))  # newer than the index
            with patch("puppetmaster.codegraph._run_git", return_value=None):
                verdict = codegraph_freshness(tmp)
            self.assertEqual(verdict.state, "stale")
            self.assertGreaterEqual(verdict.changed_count, 1)
            self.assertIn("module.py", verdict.changed_sample)
            warning = verdict.warning_text()
            self.assertIsNotNone(warning)
            self.assertIn("STALE", warning)
            self.assertIn("codegraph sync", warning)

    def test_freshness_stale_via_git_dirty_file(self) -> None:
        import shutil as _shutil

        from puppetmaster.codegraph import codegraph_freshness

        if _shutil.which("git") is None:
            self.skipTest("git not available")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@t",
            }
            subprocess.run(["git", "init", "-q"], cwd=tmp, check=True, env=env)
            tracked = root / "tracked.py"
            tracked.write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=tmp, check=True, env=env)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp, check=True, env=env)
            # Index built in the past; then a dirty edit lands after it.
            self._make_indexed_repo(tmp, db_mtime=1_000.0)
            tracked.write_text("x = 2\n", encoding="utf-8")
            os.utime(tracked, (2_000_000_000.0, 2_000_000_000.0))
            verdict = codegraph_freshness(tmp)
            self.assertEqual(verdict.state, "stale")
            self.assertIn("tracked.py", verdict.changed_sample)

    def test_autosync_spawns_once_then_dedupes_within_cooldown(self) -> None:
        from puppetmaster.codegraph import CodegraphFreshness, maybe_autosync_codegraph

        with TemporaryDirectory() as tmp:
            self._make_indexed_repo(tmp, db_mtime=10_000.0)
            stale = CodegraphFreshness(state="stale", changed_count=3)
            with patch.dict(
                os.environ, {"PUPPETMASTER_CODEGRAPH_AUTOSYNC": "1"}
            ), patch(
                "puppetmaster.codegraph._spawn_codegraph_autosync",
                return_value={"ok": True, "action": "spawned"},
            ) as spawn:
                first = maybe_autosync_codegraph(tmp, stale)
                second = maybe_autosync_codegraph(tmp, stale)
            self.assertEqual(first["action"], "spawned")
            self.assertEqual(second["action"], "skipped")
            self.assertEqual(spawn.call_count, 1)

    def test_enrich_prompt_appends_stale_warning_and_triggers_autosync(self) -> None:
        from puppetmaster.codegraph import CodegraphFreshness, enrich_prompt_with_codegraph

        stale = CodegraphFreshness(state="stale", changed_count=2)
        with patch(
            "puppetmaster.codegraph.codegraph_context",
            return_value="auth.py:1 -> login()",
        ), patch(
            "puppetmaster.codegraph.codegraph_freshness", return_value=stale
        ), patch(
            "puppetmaster.codegraph.maybe_autosync_codegraph"
        ) as autosync:
            prompt, used = enrich_prompt_with_codegraph(
                "Inspect repo", task_description="map auth", cwd="/repo"
            )
        self.assertTrue(used)
        self.assertIn("STALE", prompt)
        autosync.assert_called_once()

    def test_mcp_status_attaches_freshness_block(self) -> None:
        import json

        from puppetmaster import mcp_server
        from puppetmaster.codegraph import CodegraphFreshness

        stale = CodegraphFreshness(state="stale", changed_count=4)
        with patch(
            "puppetmaster.mcp_server.codegraph_status_command",
            return_value={"ok": True, "command": "codegraph status", "stdout": "ok"},
        ), patch(
            "puppetmaster.mcp_server.codegraph_freshness", return_value=stale
        ), patch(
            "puppetmaster.mcp_server.maybe_autosync_codegraph"
        ) as autosync:
            result = mcp_server.run_codegraph_status({"cwd": "/repo"})
        payload = json.loads(result["content"][0]["text"])
        self.assertTrue(payload.get("index_stale"))
        self.assertEqual(payload["index_freshness"]["state"], "stale")
        self.assertIn("STALE", payload.get("hint", ""))
        autosync.assert_called_once()

    def test_doctor_codegraph_check_warns_when_index_stale(self) -> None:
        from puppetmaster import diagnostics
        from puppetmaster.codegraph import CodegraphFreshness

        stale = CodegraphFreshness(state="stale", changed_count=5)
        with patch(
            "puppetmaster.diagnostics.codegraph_available", return_value=True
        ), patch(
            "puppetmaster.diagnostics.codegraph_initialized", return_value=True
        ), patch(
            "puppetmaster.diagnostics.codegraph_status_command",
            return_value={"ok": True, "stdout": "Backend: native", "stderr": ""},
        ), patch(
            "puppetmaster.diagnostics.codegraph_native_sqlite_broken",
            return_value=False,
        ), patch(
            "puppetmaster.diagnostics.codegraph_freshness", return_value=stale
        ):
            check = diagnostics._codegraph_check(Path("/repo"))
        self.assertEqual(check.status, "warn")
        self.assertIn("STALE", check.detail)

class JsonPrefixDecodeTests(unittest.TestCase):
    """Trailing-brace trailers must not falsely degrade a good analyze run.

    A worker can emit valid JSON followed by a brace-bearing trailer (a
    Hermes -Q session/cost footer, a courtesy "Done {ok}", or a second JSON
    blob). The greedy first-opener-to-last-closer slice over-reaches into the
    trailer and json.loads raises, so the run was falsely marked
    empty_or_unstructured. The raw_decode fallback recovers the real payload
    while genuine prose still yields nothing.
    """

    def setUp(self) -> None:
        from puppetmaster.adapters import parse_cursor_artifact_payload

        self.parse = parse_cursor_artifact_payload
        self.good = {"findings": [{"type": "finding", "claim": "x"}]}
        self.good_json = json.dumps(self.good)

    def test_first_brace_is_false_opener_then_real_json(self) -> None:
        text = f"Use {{x}} then:\n{self.good_json}\n[session]"
        self.assertEqual(self.parse(text), self.good)

    def test_nested_artifact_wrappers_parse_as_typed_artifacts(self) -> None:
        """Codex sometimes emits {"finding": {...}} items. Treat them as
        structured artifacts instead of degraded stdout salvage.
        """
        from puppetmaster.adapters import cursor_result_artifacts

        task = Task(
            job_id="job",
            role="codex-review",
            instruction="inspect",
            adapter="codex",
            payload={},
        )
        text = json.dumps(
            {
                "artifacts": [
                    {"finding": {"claim": "x", "evidence": ["a.py:1"], "confidence": 0.9}},
                    {
                        "risk": {
                            "risk": "boom",
                            "mitigation": "check",
                            "evidence": ["b.py:2"],
                            "confidence": 0.8,
                        }
                    },
                    {
                        "decision": {
                            "decision": "ship",
                            "why": "tests pass",
                            "evidence": ["c.py:3"],
                            "confidence": 0.85,
                        }
                    },
                ]
            }
        )

        artifacts = cursor_result_artifacts(task, "worker-codex", text, adapter="codex")

        self.assertEqual(
            [a.type for a in artifacts],
            [ArtifactType.FINDING, ArtifactType.RISK, ArtifactType.DECISION],
        )
        self.assertEqual([a.evidence for a in artifacts], [["a.py:1"], ["b.py:2"], ["c.py:3"]])

    def test_flat_semantic_malformed_non_string_primary_is_rejected(self) -> None:
        from puppetmaster.adapters import cursor_result_artifacts

        task = Task(
            job_id="job",
            role="codex-review",
            instruction="inspect",
            adapter="codex",
            payload={},
        )
        for item in (
            {"claim": 123, "evidence": ["a.py:1"], "confidence": 0.9},
            {"risk": {"detail": "nested"}, "evidence": ["a.py:1"], "confidence": 0.9},
            {"decision": ["ship"], "evidence": ["a.py:1"], "confidence": 0.9},
        ):
            with self.subTest(item=item):
                text = json.dumps({"artifacts": [item]})
                self.assertEqual(
                    cursor_result_artifacts(task, "worker-codex", text, adapter="codex"),
                    [],
                )

    def test_flat_semantic_empty_primary_values_are_rejected(self) -> None:
        from puppetmaster.adapters import cursor_result_artifacts

        task = Task(
            job_id="job",
            role="codex-review",
            instruction="inspect",
            adapter="codex",
            payload={},
        )
        text = json.dumps(
            {
                "artifacts": [
                    {
                        "claim": "",
                        "risk": "   ",
                        "decision": None,
                        "evidence": ["a.py:1"],
                        "confidence": 0.9,
                    }
                ]
            }
        )

        self.assertEqual(
            cursor_result_artifacts(task, "worker-codex", text, adapter="codex"),
            [],
        )

    def test_flat_finding_summary_fallback_matches_typed_behavior(self) -> None:
        from puppetmaster.adapters import cursor_result_artifacts

        task = Task(
            job_id="job",
            role="codex-review",
            instruction="inspect",
            adapter="codex",
            payload={},
        )
        text = json.dumps(
            {
                "artifacts": [
                    {
                        "summary": "behavior",
                        "evidence": ["a.py:1"],
                        "confidence": 0.9,
                    }
                ]
            }
        )

        artifacts = cursor_result_artifacts(task, "worker-codex", text, adapter="codex")

        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0].type, ArtifactType.FINDING)
        self.assertEqual(artifacts[0].payload["claim"], "behavior")

    def test_codex_flat_lifecycle_promotion_preserves_metadata(self) -> None:
        """End-to-end: flat finding with risk metadata promotes without degrading."""
        agent_text = json.dumps(
            {
                "artifacts": [
                    {
                        "claim": "behavior",
                        "risk": "high",
                        "evidence": ["a.py:1"],
                        "confidence": 0.9,
                    }
                ]
            }
        )
        events_stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "th_test"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": agent_text},
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                    }
                ),
            ]
        )
        streamed = StreamedProcess(
            returncode=0,
            stdout=events_stdout,
            stderr="",
            timed_out=False,
            live_log_path=None,
        )
        task = Task(
            id="t-codex-flat-meta",
            job_id="job-codex-flat-meta",
            role="codex-review",
            adapter="codex",
            instruction="Review the repo.",
            payload={
                "cwd": str(Path.cwd()),
                "sandbox": "read-only",
                "disable_codegraph": True,
            },
        )
        clean = {"sha": "s", "changed_files": [], "untracked_files": [], "diff": ""}
        with patch(
            "puppetmaster.adapters.resolve_command", return_value="/usr/bin/codex"
        ), patch(
            "puppetmaster.adapters.git_snapshot", side_effect=[clean, clean]
        ), patch(
            "puppetmaster.adapters.run_streamed_subprocess", return_value=streamed
        ):
            artifacts = CodexAdapter().run(task, "goal", "worker")

        self.assertEqual(artifacts[0].payload["result"], "passed")
        self.assertIsNone(artifacts[0].payload["failure"])
        self.assertEqual(len(artifacts), 2)
        self.assertEqual(artifacts[1].type, ArtifactType.FINDING)
        self.assertEqual(artifacts[1].payload["claim"], "behavior")
        self.assertEqual(artifacts[1].payload["risk"], "high")


class AdapterProvenanceTests(unittest.TestCase):
    """Artifacts must record which adapter actually produced them.

    The shared parser previously hardcoded ``adapter:cursor-sdk`` as the
    evidence fallback, so a Hermes/Codex/OpenAI worker that emitted a
    finding/risk/decision without its own evidence was mislabeled as Cursor.
    """

    def _task(self) -> Task:
        return Task(
            job_id="job",
            role="pipeline-mapper",
            instruction="inspect repo",
            adapter="hermes",
            payload={"prompt": "Inspect repo", "cwd": "."},
        )

    def test_degraded_artifact_labels_adapter(self) -> None:
        from puppetmaster.adapters import cursor_degraded_artifact

        with patch.dict(os.environ, {"PUPPETMASTER_STATE_DIR": "/tmp"}):
            artifact = cursor_degraded_artifact(
                self._task(), "w", "blah", adapter="hermes"
            )
        self.assertIn("adapter:hermes", artifact.evidence)
        self.assertIn("hermes", artifact.payload["risk"])


class DirtyWorktreePathsNoteTests(unittest.TestCase):
    """The clean-tree block should name the offending paths, not just say 'dirty'."""

    def test_guard_message_includes_paths(self) -> None:
        from puppetmaster.adapters import HermesAdapter

        task = Task(
            job_id="job",
            role="impl",
            instruction="build it",
            adapter="hermes",
            payload={"cwd": ".", "mode": "implement"},
        )
        dirty = {
            "changed_files": ["a.py"],
            "untracked_files": ["junk/__pycache__/x.pyc"],
            "sha": "abc",
        }
        with patch(
            "puppetmaster.adapters.enrich_prompt_with_codegraph",
            return_value=("p", False),
        ), patch(
            "puppetmaster.adapters.resolve_command", return_value="/usr/bin/hermes"
        ), patch(
            "puppetmaster.adapters.git_snapshot", return_value=dirty
        ), patch(
            "puppetmaster.adapters.worktree_guard", return_value=None
        ), patch("puppetmaster.adapters.snapshot_has_diff", return_value=False):
            artifacts = HermesAdapter()._run_implement(task, "goal", "w")
        msg = artifacts[0].payload["message"]
        self.assertEqual(artifacts[0].payload["failure"], "dirty_worktree")
        self.assertIn("a.py (modified)", msg)
        self.assertIn("junk/__pycache__/x.pyc (untracked)", msg)


class RepoFileCensusTests(unittest.TestCase):
    """A worker must not be able to hallucinate an empty repo at conf 1.00.

    The cheapest, earliest analyze worker (explore, no deps, minimal effort)
    was asserting "the repository is empty" while siblings analyzed six files.
    An authoritative file census injected into the analyze prompt makes the
    emptiness claim falsifiable.
    """

    def test_census_missing_dir_is_safe(self) -> None:
        from puppetmaster.adapters import repo_file_census

        self.assertEqual(repo_file_census("/no/such/dir/xyz"), ([], 0))
        self.assertEqual(repo_file_census(None), ([], 0))


class HermesAnalyzeRetryTests(unittest.TestCase):
    """A clean Hermes analyze run that returns prose the parser can't structure
    (the minimal-effort flicker) gets one stricter JSON-only reprompt before it
    is accepted as degraded."""

    def _prose(self) -> "StreamedProcess":
        return StreamedProcess(
            returncode=0,
            stdout="The repository looks healthy; I found nothing notable.",
            stderr="",
            timed_out=False,
            live_log_path=None,
        )

    def _json(self) -> "StreamedProcess":
        body = json.dumps(
            {"artifacts": [{"type": "finding", "claim": "real bug", "evidence": ["cli.py:5"], "confidence": 0.9}]}
        )
        return StreamedProcess(
            returncode=0, stdout=body, stderr="", timed_out=False, live_log_path=None
        )

    def _task(self, **payload) -> Task:
        base = {"cwd": str(Path.cwd()), "disable_codegraph": True}
        base.update(payload)
        return Task(
            id="t-retry",
            job_id="job-retry",
            role="explore",
            adapter="hermes",
            instruction="Map the repo.",
            payload=base,
        )

    def test_retry_recovers_structured_output(self) -> None:
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/hermes"), patch(
            "puppetmaster.adapters.run_streamed_subprocess",
            side_effect=[self._prose(), self._json()],
        ) as run:
            artifacts = HermesAdapter().run(self._task(), "goal", "worker")
        self.assertEqual(run.call_count, 2)
        verification = artifacts[0]
        self.assertEqual(verification.payload["result"], "passed")
        self.assertIn("retry:recovered", verification.evidence)
        self.assertTrue(any(a.type == ArtifactType.FINDING for a in artifacts))

    def test_retry_can_be_disabled(self) -> None:
        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/hermes"), patch(
            "puppetmaster.adapters.run_streamed_subprocess",
            side_effect=[self._prose()],
        ) as run:
            artifacts = HermesAdapter().run(self._task(analyze_retry=False), "goal", "worker")
        self.assertEqual(run.call_count, 1)
        verification = artifacts[0]
        self.assertEqual(verification.payload["result"], "degraded")
        self.assertNotIn("retry:recovered", verification.evidence)
        self.assertNotIn("retry:exhausted", verification.evidence)


class StitcherDedupTests(unittest.TestCase):
    """N workers finding the same thing collapses to one bullet, not N near-dupes.

    Uses the real lexically-diverse paraphrases from the live stress test that
    a pure high token gate missed but that all cite the same files.
    """

    def _finding(self, claim: str, conf: float, by: str, evidence=None) -> Artifact:
        return Artifact(
            job_id="j",
            task_id="t",
            type=ArtifactType.FINDING,
            created_by=by,
            confidence=conf,
            evidence=evidence if evidence is not None else ["adapter:hermes"],
            payload={"claim": claim},
        )

    def test_paraphrased_findings_sharing_a_locus_collapse(self) -> None:
        from puppetmaster.stitcher import Stitcher

        ev = ["arithmetic.py:5-8", "adapter:hermes"]
        arts = [
            self._finding(
                "The 'multiply' function is implemented using repeated addition, "
                "which can be less efficient for large numbers",
                0.90,
                "w1",
                ev,
            ),
            self._finding(
                "Multiplication is implemented inefficiently using repeated addition",
                1.00,
                "w2",
                ev,
            ),
            self._finding(
                "The multiplication operation is implemented using repeated addition, "
                "which may be less efficient than Python's native",
                0.90,
                "w3",
                ev,
            ),
        ]
        bullets = Stitcher._bullet_payloads(arts, "claim", dedupe=True)
        self.assertEqual(len(bullets), 1)
        self.assertIn("reported by 3 workers", bullets[0])
        self.assertIn("grounding_status=cited", bullets[0])
        self.assertNotIn("confidence=", bullets[0])

    def test_distinct_bugs_at_same_file_stay_separate(self) -> None:
        """The collision guard: two unrelated bugs both citing cli.py must not
        merge just because they share a locus."""
        from puppetmaster.stitcher import Stitcher

        arts = [
            self._finding("KeyError on unsupported operators", 0.9, "w1", ["cli.py:5", "cli.py:9"]),
            self._finding("No division support in the CLI", 0.95, "w2", ["cli.py:5"]),
        ]
        bullets = Stitcher._bullet_payloads(arts, "claim", dedupe=True)
        self.assertEqual(len(bullets), 2)
        self.assertNotIn("reported by", " ".join(bullets))


class McpServerUpdateNudgeTests(unittest.TestCase):
    """A long-lived stdio MCP server can't hot-reload; surface newer on-disk
    code as a one-line nudge in every tool response instead of a silent gap."""

    def setUp(self) -> None:
        from puppetmaster import mcp_server

        self.mcp = mcp_server
        mcp_server.reset_server_update_cache()
        self.addCleanup(mcp_server.reset_server_update_cache)

    def test_note_is_cached_within_ttl(self) -> None:
        with patch.object(self.mcp, "_SERVER_RUNNING_VERSION", "0.9.63"), patch.object(
            self.mcp, "installed_puppetmaster_version", return_value="0.9.64"
        ) as disk:
            first = self.mcp.server_update_note(now=1000.0)
            second = self.mcp.server_update_note(now=1005.0)  # within 30s TTL
        self.assertEqual(first, second)
        self.assertEqual(disk.call_count, 1)

    def test_stale_note_reaches_the_json_content_body(self) -> None:
        from types import SimpleNamespace

        body = {"job_id": "job_x", "status": "complete"}
        fake = {
            "x": SimpleNamespace(
                handler=lambda args: {"content": [{"type": "text", "text": json.dumps(body)}]}
            )
        }
        with patch.object(self.mcp, "_tool_registry", return_value=fake), patch.object(
            self.mcp, "_SERVER_RUNNING_VERSION", "0.9.63"
        ), patch.object(
            self.mcp, "installed_puppetmaster_version", return_value="0.9.64"
        ):
            result = self.mcp.call_tool("x", {})
        parsed = json.loads(result["content"][0]["text"])
        self.assertEqual(parsed["job_id"], "job_x")
        self.assertIn("0.9.64", parsed["server_update_available"])


class PypiUpdateCheckTests(unittest.TestCase):
    """Opt-in PyPI update awareness: informational only, never auto-installs."""

    def setUp(self) -> None:
        from puppetmaster import update_check

        self.mod = update_check
        update_check.reset_pypi_update_cache()
        self.addCleanup(update_check.reset_pypi_update_cache)

    def test_pypi_note_cached_within_ttl(self) -> None:
        payload = json.dumps({"info": {"version": "9.0.0"}}).encode("utf-8")

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return payload

        with patch.dict(os.environ, {"PUPPETMASTER_PYPI_UPDATE_CHECK": "1"}, clear=False), patch.object(
            self.mod, "installed_puppetmaster_version", return_value="0.9.64"
        ), patch(
            "puppetmaster.update_check.urllib.request.urlopen", return_value=FakeResponse()
        ) as urlopen:
            first = self.mod.pypi_update_note(now=1000.0)
            second = self.mod.pypi_update_note(now=1000.0 + 60.0)
        self.assertEqual(first, second)
        self.assertEqual(urlopen.call_count, 1)


class SelfUpdateCommandTests(unittest.TestCase):
    def test_dry_run_prints_pip_command_without_invoking_pip(self) -> None:
        from puppetmaster.cli import _run_self_update
        from types import SimpleNamespace

        args = SimpleNamespace(dry_run=True)
        with patch("puppetmaster.cli.subprocess.run") as run, patch(
            "puppetmaster.cli.sys.executable", "/usr/bin/python3"
        ), patch("builtins.print") as printed:
            rc = _run_self_update(args)
        self.assertEqual(rc, 0)
        run.assert_not_called()
        printed.assert_called_once_with(
            "/usr/bin/python3 -m pip install -U puppetmaster-ai"
        )

class HermesToolSessionPruneTests(unittest.TestCase):
    """Puppetmaster prunes throwaway Hermes worker sessions (--source tool) after
    each worker run, so they don't pile up in Hermes' session store / desktop
    panel. It does this via Hermes' own ``sessions prune`` CLI (cascade-correct,
    only deletes ENDED sessions so a sibling worker is never disturbed)."""

    def test_prune_builds_correct_cli_command(self) -> None:
        import puppetmaster.adapters as adapters
        from types import SimpleNamespace

        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch("puppetmaster.adapters.resolve_command", return_value="/usr/bin/hermes"), \
                patch("puppetmaster.adapters.subprocess.run", side_effect=fake_run):
            adapters.prune_hermes_tool_sessions("hermes")

        cmd = captured["cmd"]
        self.assertEqual(cmd[:1], ["/usr/bin/hermes"])
        self.assertIn("sessions", cmd)
        self.assertIn("prune", cmd)
        self.assertIn("--source", cmd)
        self.assertIn("tool", cmd)
        self.assertIn("--older-than", cmd)
        self.assertIn("0", cmd)
        self.assertIn("--yes", cmd)

    def test_prune_only_targets_tool_source_never_user_sessions(self) -> None:
        """A guard so we can never delete a real user source (cli / tui / telegram)
        even if a task payload sets a weird source."""
        import puppetmaster.adapters as adapters

        with patch("puppetmaster.adapters.subprocess.run") as run:
            adapters.prune_hermes_tool_sessions("hermes", source="cli")
            adapters.prune_hermes_tool_sessions("hermes", source="telegram")
        run.assert_not_called()


class CursorDecouplingTests(unittest.TestCase):
    """Standalone install / doctor / discover paths must not assume Cursor.

    These cover the CLI entrypoints (not just the library helpers) since the
    leftover Cursor coupling lived specifically in the direct commands, which
    skipped the platform-lock filter that ``setup`` applies.
    """

    def _chdir(self, target: Path):
        import os as _os

        prior = Path.cwd()
        _os.chdir(target)
        self.addCleanup(_os.chdir, prior)

    def _temp_repo_cwd(self) -> Path:
        """A TemporaryDirectory we chdir into, torn down Windows-safely.

        The temp dir's cleanup is registered *before* the chdir-restore, so
        ``addCleanup``'s LIFO order restores the original cwd first and only
        then removes the directory. On Windows a directory that is still a
        process's cwd cannot be deleted (``WinError 32``); a plain
        ``with TemporaryDirectory()`` whose ``__exit__`` runs before the
        ``addCleanup`` chdir-restore would therefore fail teardown there.
        """
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        target = Path(tmp.name)
        self._chdir(target)
        return target

    # --- NAG 4: standalone install-rules ----------------------------------
    def test_install_rules_cli_skips_cursor_when_lock_excludes_it(self):
        from puppetmaster.cli import main as cli_main

        tmp = self._temp_repo_cwd()
        subprocess.run(["git", "init", "-q"], cwd=tmp, check=True, capture_output=True)
        with patch(
            "puppetmaster.platform_lock.enabled_adapters",
            return_value={"claude-code", "hermes"},
        ), patch("puppetmaster.platform_lock.is_configured", return_value=True):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["install-rules"])
        self.assertEqual(rc, 0)
        self.assertTrue((tmp / "AGENTS.md").is_file())
        self.assertFalse(
            (tmp / ".cursor" / "rules" / "puppetmaster.mdc").exists(),
            msg="non-cursor lock must not write .cursor/rules from a git repo",
        )

    # --- NAG 5: standalone install-hooks ----------------------------------
    def test_install_hooks_cli_skips_cursor_when_lock_excludes_it(self):
        from puppetmaster.cli import main as cli_main

        tmp = self._temp_repo_cwd()
        with patch(
            "puppetmaster.platform_lock.enabled_adapters",
            return_value={"claude-code"},
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["install-hooks"])
        self.assertEqual(rc, 0)
        self.assertFalse(
            (tmp / ".cursor" / "hooks.json").exists(),
            msg="non-cursor lock must not write .cursor/hooks.json",
        )
        self.assertTrue((tmp / ".claude" / "settings.json").is_file())

    def test_models_discover_default_cursor_only_unavailable_prints_hint(self):
        from puppetmaster import cli

        with TemporaryDirectory() as tmp:
            args = MagicMock(source=None, json=False, write=False, registry_path=None)
            with patch(
                "puppetmaster.platform_lock.is_restricted", return_value=True
            ), patch(
                "puppetmaster.platform_lock.enabled_adapters", return_value={"cursor"}
            ), patch.object(
                cli,
                "_discover_one_source",
                side_effect=cli._DiscoverSourceError("CURSOR_API_KEY not set"),
            ):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    rc = cli._run_models_discover(args, Path(tmp) / "models.json")
            self.assertEqual(rc, 1)
            self.assertIn("hint:", err.getvalue())


class OutputStyleTests(unittest.TestCase):

    def test_orchestrator_seam_respects_env_and_payload(self) -> None:
        from puppetmaster.output_style import OUTPUT_STYLE_ENV

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            orch = Orchestrator(store)
            specs = [
                WorkerSpec(role="explore", instruction="map the repo"),
                WorkerSpec(
                    role="review",
                    instruction="review the diff",
                    payload={"output_style": "off"},
                ),
                WorkerSpec(
                    role="audit",
                    instruction="audit endpoints",
                    payload={"output_style": "lithic"},
                ),
            ]
            with patch.dict(os.environ, {OUTPUT_STYLE_ENV: "terse"}):
                out = orch._with_output_style(specs)

            # env default applies to the un-opinionated spec
            self.assertIn("OUTPUT STYLE (terse)", out[0].instruction)
            self.assertEqual(out[0].payload.get("output_style"), "terse")
            # payload "off" opts this spec out even though env is on
            self.assertEqual(out[1].instruction, "review the diff")
            # payload tier wins over env tier
            self.assertIn("OUTPUT STYLE (lithic)", out[2].instruction)

    def test_normalize_custom_text_keeps_real_directives(self) -> None:
        from puppetmaster.output_style import normalize_custom_text

        self.assertEqual(normalize_custom_text("  Answer in haiku.  "), "Answer in haiku.")
        for disabled in (None, "", "   ", "off", "none", "false"):
            self.assertIsNone(normalize_custom_text(disabled))

    def test_read_style_file_handles_missing_and_empty(self) -> None:
        from puppetmaster.output_style import read_style_file

        self.assertIsNone(read_style_file(None))
        self.assertIsNone(read_style_file("/no/such/directive/file.txt"))
        with TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.txt"
            empty.write_text("   \n", encoding="utf-8")
            self.assertIsNone(read_style_file(str(empty)))
            real = Path(tmp) / "rules.txt"
            real.write_text("OUTPUT: bullet points only.\n", encoding="utf-8")
            self.assertEqual(read_style_file(str(real)), "OUTPUT: bullet points only.")

    def test_resolve_output_precedence_and_custom_label(self) -> None:
        from puppetmaster.output_style import resolve_output

        # payload custom text wins over everything, labeled "custom" and verbatim
        self.assertEqual(
            resolve_output(
                payload_style="terse",
                payload_text="just the diff",
                env_style="lithic",
                env_text="env rules",
            ),
            ("custom", "just the diff"),
        )
        # payload tier beats env layers
        label, directive = resolve_output(
            payload_style="lithic", payload_text=None, env_style="terse", env_text="env rules"
        )
        self.assertEqual(label, "lithic")
        self.assertIn("OUTPUT STYLE (lithic)", directive)
        # env custom text beats env tier when payload is silent
        self.assertEqual(
            resolve_output(
                payload_style=None, payload_text=None, env_style="terse", env_text="env rules"
            ),
            ("custom", "env rules"),
        )
        # explicit payload disable suppresses env defaults for this spec
        self.assertIsNone(
            resolve_output(
                payload_style="off", payload_text=None, env_style="terse", env_text="env rules"
            )
        )
        # nothing set anywhere → off
        self.assertIsNone(
            resolve_output(payload_style=None, payload_text=None, env_style=None, env_text=None)
        )


class KeysWizardTests(unittest.TestCase):
    """`puppetmaster keys` — writes provider keys into an MCP config env block."""

    def setUp(self) -> None:
        # These tests register throwaway secret values for redaction; clear the
        # process-global registry before and after so they never leak into
        # other tests (e.g. the patch-redaction test) running in the same run.
        from puppetmaster.redaction import clear_registered_secrets

        clear_registered_secrets()
        self.addCleanup(clear_registered_secrets)

    def _read_env(self, path: Path) -> dict:
        config = json.loads(path.read_text(encoding="utf-8"))
        return config["mcpServers"]["puppetmaster"]["env"]

    def test_set_writes_key_into_new_mcp_config_and_never_echoes_value(self) -> None:
        from puppetmaster.cli.commands_keys import _apply_key
        from puppetmaster.providers import get_provider

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            secret = "sk-" + "a" * 30
            ok, message = _apply_key(get_provider("openai"), secret, path)
            self.assertTrue(ok, msg=message)
            self.assertEqual(self._read_env(path)["OPENAI_API_KEY"], secret)
            # The result message must be safe to print — no raw secret in it.
            self.assertNotIn(secret, message)
            # The file holds a credential, so it must not be world/group readable.
            # POSIX-only: Windows does not map chmod's group/other permission bits.
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_set_preserves_existing_entry_and_other_env_keys(self) -> None:
        from puppetmaster.cli.commands_keys import _apply_key
        from puppetmaster.providers import get_provider

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "puppetmaster": {
                                "command": "/custom/python",
                                "args": ["-m", "puppetmaster.mcp_server"],
                                "env": {"CURSOR_API_KEY": "keep-me"},
                            },
                            "other": {"command": "x"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            ok, _ = _apply_key(get_provider("anthropic"), "sk-ant-" + "b" * 24, path)
            self.assertTrue(ok)
            config = json.loads(path.read_text(encoding="utf-8"))
            entry = config["mcpServers"]["puppetmaster"]
            self.assertEqual(entry["command"], "/custom/python")  # not clobbered
            self.assertEqual(entry["env"]["CURSOR_API_KEY"], "keep-me")  # preserved
            self.assertIn("ANTHROPIC_API_KEY", entry["env"])
            self.assertIn("other", config["mcpServers"])  # untouched neighbour

    def test_wizard_sets_selected_provider_then_quits(self) -> None:
        from puppetmaster.cli.commands_keys import KeyWizard, _keyed_providers

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            # Providers are listed alphabetically by label (1-based wizard menu).
            # Resolve Anthropic's index so adding providers (e.g. AWS Bedrock)
            # does not silently retarget this test.
            providers = _keyed_providers()
            anthropic_idx = next(
                i for i, d in enumerate(providers, 1) if d.slug == "anthropic"
            )
            wizard = KeyWizard(
                path,
                io.StringIO(f"{anthropic_idx}\nq\n"),
                io.StringIO(),
                env={},
                read_secret=lambda prompt: "sk-ant-" + "c" * 24,
            )
            self.assertEqual(wizard.run(), 0)
            self.assertIn("ANTHROPIC_API_KEY", self._read_env(path))

    def test_wizard_exits_cleanly_on_closed_stdin(self) -> None:
        from puppetmaster.cli.commands_keys import KeyWizard

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            wizard = KeyWizard(path, io.StringIO(""), io.StringIO(), env={})
            self.assertEqual(wizard.run(), 1)  # closed stdin, nothing written

    def test_status_reports_process_and_stored_without_values(self) -> None:
        from puppetmaster.cli.commands_keys import _run_status

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            secret = "sk-" + "d" * 30
            path.write_text(
                json.dumps(
                    {"mcpServers": {"puppetmaster": {"env": {"OPENAI_API_KEY": secret}}}}
                ),
                encoding="utf-8",
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = _run_status(path, {"ANTHROPIC_API_KEY": "visible-in-env"})
            text = out.getvalue()
            self.assertEqual(rc, 0)
            self.assertNotIn(secret, text)  # stored value never printed
            self.assertIn("OpenAI", text)
            self.assertIn("Anthropic", text)

class DashboardMobileTests(unittest.TestCase):
    """`dashboard --mobile` host resolution + the responsive CSS pass."""

    def test_resolve_mobile_host_falls_back_to_lan(self) -> None:
        import puppetmaster.dashboard as dash

        with patch.object(dash, "_detect_tailscale_ip", return_value=None), patch.object(
            dash, "_detect_lan_ip", return_value="192.168.1.5"
        ):
            self.assertEqual(dash.resolve_mobile_host(), ("192.168.1.5", "lan"))

    def test_resolve_mobile_host_none_when_isolated(self) -> None:
        import puppetmaster.dashboard as dash

        with patch.object(dash, "_detect_tailscale_ip", return_value=None), patch.object(
            dash, "_detect_lan_ip", return_value=None
        ):
            self.assertEqual(dash.resolve_mobile_host(), (None, "none"))

    def test_lan_ip_ignores_loopback(self) -> None:
        import puppetmaster.dashboard as dash

        class _LoopbackSock:
            def connect(self, *_a):  # noqa: D401 - test double
                return None

            def getsockname(self):
                return ("127.0.0.1", 0)

            def close(self):
                return None

        with patch("socket.socket", return_value=_LoopbackSock()):
            self.assertIsNone(dash._detect_lan_ip())

    def test_background_runfile_roundtrip_and_stop_is_idempotent(self) -> None:
        import puppetmaster.dashboard as dash

        with tempfile.TemporaryDirectory() as state_dir:
            # A pid that cannot be alive so stop() takes the "stale" path.
            dash.write_dashboard_runfile(
                state_dir,
                {"pid": 2_147_483_600, "host": "127.0.0.1", "port": 8787, "url": "http://x"},
            )
            info = dash.read_dashboard_runfile(state_dir)
            self.assertEqual(info["url"], "http://x")

            result = dash.stop_background_dashboard(state_dir)
            self.assertTrue(result["stopped"])
            # Runfile is cleared so a later status/stop won't chase a dead pid.
            self.assertIsNone(dash.read_dashboard_runfile(state_dir))

            # Stopping again is a no-op, not an error.
            again = dash.stop_background_dashboard(state_dir)
            self.assertFalse(again["stopped"])

    def test_qr_ascii_returns_string_when_qrcode_present(self) -> None:
        import puppetmaster.dashboard as dash

        try:
            import qrcode  # noqa: F401
        except ImportError:
            self.skipTest("optional 'qrcode' package not installed")
        art = dash.qr_ascii("http://100.64.0.7:8787/")
        self.assertIsInstance(art, str)
        self.assertTrue(art.strip())

    def test_tailscale_binary_falls_back_to_macos_app_bundle(self) -> None:
        # The macOS GUI app leaves the CLI off PATH; detection must still find it
        # in the app bundle, or --mobile silently degrades to a LAN-only address.
        import puppetmaster.dashboard as dash

        bundle = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        with patch("shutil.which", return_value=None), patch(
            "os.path.exists", side_effect=lambda p: p == bundle
        ), patch("os.access", return_value=True):
            self.assertEqual(dash._tailscale_binary(), bundle)

class DashboardPhaseStripTests(unittest.TestCase):
    """The job-detail PhaseStrip: server-side phase derivation + inlined markup."""

    def _store(self, tmp):
        from puppetmaster.store import SwarmStore

        store = SwarmStore(Path(tmp) / ".puppetmaster")
        store.init()
        return store

    def _routing_artifact(self, store, job_id, task_id=""):
        from puppetmaster.models import Artifact, ArtifactType

        store.save_artifact(
            Artifact(
                job_id=job_id, task_id=task_id, type=ArtifactType.ROUTING,
                created_by="router",
                payload={"model_id": "cursor/gpt-5-5", "adapter": "cursor", "policy": "balanced"},
                confidence=1.0, evidence=["policy:balanced"],
            )
        )

    def _task(self, store, job_id, status):
        from puppetmaster.models import Task

        store.save_task(Task(job_id=job_id, role="implement", instruction="x", adapter="cursor", status=status))

    def _phase(self, store, job_id):
        from puppetmaster.dashboard import build_job_snapshot

        return build_job_snapshot(store, job_id)["phase"]

    def test_phase_routing_when_routing_but_no_tasks(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = store.create_job("goal")
            self._routing_artifact(store, job.id)
            phase = self._phase(store, job.id)
            self.assertEqual(phase["key"], "routing")
            self.assertEqual(phase["index"], 1)
            self.assertEqual(phase["label"], "routing")

    def test_phase_failed_without_tasks_falls_back_to_routing_or_dispatch(self) -> None:
        from puppetmaster.dashboard import _job_phase

        self.assertEqual(_job_phase("failed", [], {})["index"], 0)
        self.assertEqual(_job_phase("failed", [], {"routing": 1})["index"], 1)


class EvaluatorEpochTests(unittest.TestCase):
    def _seed_registry(self, state_dir: str) -> None:
        import shutil

        from puppetmaster.evaluators import registry_path

        sample = Path(__file__).resolve().parents[1] / "docs" / "sample-evaluator-registry.json"
        os.makedirs(os.path.dirname(registry_path(state_dir)), exist_ok=True)
        shutil.copy(sample, registry_path(state_dir))

    def test_epoch_frozen_after_registry_update(self) -> None:
        from puppetmaster.evaluators import (
            EvaluatorSpec,
            evaluator_epoch_for_job,
            register_evaluator,
        )
        from puppetmaster.orchestrator import Orchestrator
        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / ".puppetmaster"
            store = SwarmStore(root)
            self._seed_registry(str(root))
            result = Orchestrator(store).run("first job", roles=["explore"], worker_mode="inline")
            epoch_v1 = evaluator_epoch_for_job(store, result.job.id)
            v1_test = next(
                e for e in epoch_v1["evaluators"] if e["slot_id"] == "test-verifier"
            )

            register_evaluator(
                str(root),
                EvaluatorSpec(
                    slot_id="test-verifier",
                    version=2,
                    role="test",
                    instruction="promoted",
                    criteria={},
                    active=True,
                    parent_version=1,
                ),
            )

            frozen = evaluator_epoch_for_job(store, result.job.id)
            frozen_test = next(
                e for e in frozen["evaluators"] if e["slot_id"] == "test-verifier"
            )
            self.assertEqual(frozen_test["version"], v1_test["version"])

    def test_wave5_epoch_shape_still_stamps(self) -> None:
        from puppetmaster.evaluators import epoch_evaluator_for_role, stamp_verification_artifacts
        from puppetmaster.models import Artifact, ArtifactType, Task

        epoch = {
            "evaluators": [
                {"slot_id": "test-verifier", "version": 1, "role": "test"},
            ]
        }
        self.assertEqual(epoch_evaluator_for_role(epoch, "test")["slot_id"], "test-verifier")
        task = Task(job_id="j", role="test", instruction="verify")
        art = Artifact(
            job_id="j",
            task_id="t",
            type=ArtifactType.VERIFICATION,
            created_by="local",
            confidence=0.9,
            evidence=["x"],
            payload={"check": "c", "result": "passed"},
        )
        stamped = stamp_verification_artifacts(task, [art], epoch)
        self.assertEqual(stamped[0].payload.get("evaluator_slot"), "test-verifier")
        self.assertEqual(stamped[0].payload.get("evaluator_version"), 1)


class JobStatusToleranceTests(unittest.TestCase):
    """A persisted status this build doesn't know must never poison every
    list_jobs() reader into an exception/empty feed (that is exactly how the
    Marionette swarm tracker went blank after a host wrote 'cancelled' into a
    store read by an older puppetmaster)."""

    def test_sqlite_list_jobs_survives_poisoned_status_row(self) -> None:
        import json as _json
        import sqlite3 as _sqlite3

        from puppetmaster.models import JobStatus
        from puppetmaster.sqlite_store import SQLiteSwarmStore

        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.init()
            ok_job = store.create_job("fine")
            store.update_job_status(ok_job.id, JobStatus.RUNNING)
            con = _sqlite3.connect(str(Path(tmp) / "state.sqlite3"))
            con.execute(
                "INSERT INTO jobs (id, data) VALUES (?, ?)",
                ("job_bad", _json.dumps({
                    "id": "job_bad", "goal": "poison",
                    "status": "not-a-real-status",
                    "created_at": "2026-07-08T00:00:00+00:00",
                })),
            )
            con.commit()
            con.close()
            jobs = store.list_jobs()
            statuses = {j.id: j.status for j in jobs}
            self.assertEqual(statuses[ok_job.id], JobStatus.RUNNING)
            self.assertEqual(statuses["job_bad"], JobStatus.STALLED)

    def test_cancelled_counts_as_terminal_for_await(self) -> None:
        from puppetmaster.cli import await_job_state
        from puppetmaster.models import JobStatus
        from puppetmaster.sqlite_store import SQLiteSwarmStore

        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(tmp)
            store.init()
            job = store.create_job("g")
            store.update_job_status(job.id, JobStatus.CANCELLED)
            state = await_job_state(store, job.id, timeout_seconds=1)
            self.assertTrue(state["terminal"])
            self.assertEqual(state["status"], "cancelled")

class EvaluatorDraftStoreTests(unittest.TestCase):

    def test_clear_returns_removed_count(self) -> None:
        from puppetmaster.evaluators import clear_drafts, load_drafts, record_draft_criteria

        with TemporaryDirectory() as tmp:
            record_draft_criteria(
                tmp,
                slot_id="s",
                source_job_id="j1",
                source_task_id="t1",
                reasons=["a"],
                severity="none",
            )
            record_draft_criteria(
                tmp,
                slot_id="s",
                source_job_id="j2",
                source_task_id="t2",
                reasons=["b"],
                severity="none",
            )
            self.assertEqual(clear_drafts(tmp, "s"), 2)
            self.assertEqual(load_drafts(tmp, "s"), [])

class EvaluatorDraftsCliTests(unittest.TestCase):
    def _seed_registry(self, state_dir: str) -> None:
        import shutil

        from puppetmaster.evaluators import registry_path

        sample = Path(__file__).resolve().parents[1] / "docs" / "sample-evaluator-registry.json"
        os.makedirs(os.path.dirname(registry_path(state_dir)), exist_ok=True)
        shutil.copy(sample, registry_path(state_dir))

    def _anchor_path(self) -> str:
        return str(Path(__file__).resolve().parents[1] / "docs" / "sample-anchor-set.json")

    def test_cli_drafts_list_and_json_and_clear(self) -> None:
        import contextlib
        import io

        from puppetmaster.evaluators import record_draft_criteria

        with TemporaryDirectory() as tmp:
            state_dir = str(Path(tmp) / ".puppetmaster")
            record_draft_criteria(
                state_dir,
                slot_id="test-verifier",
                source_job_id="job_a",
                source_task_id="task_a",
                reasons=["missing tests"],
                severity="major",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--state-dir", state_dir, "evaluators", "drafts"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("test-verifier: 1 draft(s)", out)
            self.assertIn("[major] missing tests (job job_a)", out)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--state-dir", state_dir, "evaluators", "drafts", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(len(payload), 1)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    ["--state-dir", state_dir, "evaluators", "drafts", "--clear", "test-verifier"]
                )
            self.assertEqual(rc, 0)
            self.assertIn("Cleared 1 draft(s) for test-verifier.", buf.getvalue())

    def test_cli_drafts_empty(self) -> None:
        import contextlib
        import io

        with TemporaryDirectory() as tmp:
            state_dir = str(Path(tmp) / ".puppetmaster")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--state-dir", state_dir, "evaluators", "drafts"])
            self.assertEqual(rc, 0)
            self.assertIn("No draft criteria recorded.", buf.getvalue())

    def test_promote_from_drafts_folds_and_clears(self) -> None:
        import contextlib
        import io

        from puppetmaster.evaluators import active_evaluators, load_drafts, record_draft_criteria

        with TemporaryDirectory() as tmp:
            state_dir = str(Path(tmp) / ".puppetmaster")
            self._seed_registry(state_dir)
            record_draft_criteria(
                state_dir,
                slot_id="test-verifier",
                source_job_id="job_1",
                source_task_id="task_1",
                reasons=["reject partial work"],
                severity="major",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--state-dir",
                        state_dir,
                        "evaluators",
                        "promote",
                        "--slot-id",
                        "test-verifier",
                        "--instruction",
                        "promoted with drafts",
                        "--anchor-set",
                        self._anchor_path(),
                        "--from-drafts",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn("folded 1 draft note(s)", buf.getvalue())
            self.assertIn("cleared 1 draft(s)", buf.getvalue())
            active = active_evaluators(state_dir)
            self.assertEqual(active["test-verifier"].criteria.get("draft_note_1"), "reject partial work")
            self.assertEqual(load_drafts(state_dir, "test-verifier"), [])

    def test_promote_from_drafts_not_cleared_when_battery_fails(self) -> None:
        from puppetmaster.evaluators import load_drafts, record_draft_criteria

        with TemporaryDirectory() as tmp:
            state_dir = str(Path(tmp) / ".puppetmaster")
            self._seed_registry(state_dir)
            record_draft_criteria(
                state_dir,
                slot_id="test-verifier",
                source_job_id="job_1",
                source_task_id="task_1",
                reasons=["keep me"],
                severity="minor",
            )
            rc = cli_main(
                [
                    "--state-dir",
                    state_dir,
                    "evaluators",
                    "promote",
                    "--slot-id",
                    "test-verifier",
                    "--instruction",
                    "should fail battery",
                    "--anchor-set",
                    self._anchor_path(),
                    "--from-drafts",
                    "--min-pass-rate",
                    "1.1",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(len(load_drafts(state_dir, "test-verifier")), 1)

class EvaluatorEpochSurfacingTests(unittest.TestCase):
    def _save_epoch_artifact(self, store, job) -> None:
        from puppetmaster.models import Artifact, ArtifactType

        store.save_artifact(
            Artifact(
                job_id=job.id,
                task_id=job.id,
                type=ArtifactType.DECISION,
                created_by="evaluator-registry",
                confidence=1.0,
                evidence=["evaluator:epoch"],
                payload={
                    "kind": "evaluator_epoch",
                    "decision": "freeze evaluator epoch at job start",
                    "why": "test",
                    "evaluators": [
                        {
                            "slot_id": "test-verifier",
                            "version": 2,
                            "role": "test",
                            "instruction": "hidden",
                            "criteria": {"min_confidence": 0.8},
                        }
                    ],
                },
            )
        )

    def test_build_job_snapshot_includes_evaluator_epoch_lineage(self) -> None:
        from puppetmaster.dashboard import build_job_snapshot
        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            job = store.create_job("epoch surfacing")
            self._save_epoch_artifact(store, job)
            snap = build_job_snapshot(store, job.id)
            self.assertEqual(
                snap["evaluator_epoch"],
                [{"slot_id": "test-verifier", "version": 2, "role": "test"}],
            )
            for row in snap["evaluator_epoch"]:
                self.assertNotIn("criteria", row)
                self.assertNotIn("instruction", row)

    def test_cli_evaluators_epoch_prints_frozen_set(self) -> None:
        import contextlib
        import io

        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            state_dir = str(Path(tmp) / ".puppetmaster")
            store = SwarmStore(state_dir)
            store.init()
            job = store.create_job("cli epoch")
            self._save_epoch_artifact(store, job)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--state-dir", state_dir, "evaluators", "epoch", job.id])
            self.assertEqual(rc, 0)
            self.assertIn("test-verifier v2 role=test criteria=1", buf.getvalue())


class MemoryCliTests(unittest.TestCase):
    def _seed_memory(self, state_dir: str) -> None:
        from puppetmaster.models import MemoryRecord
        from puppetmaster.store import SwarmStore

        store = SwarmStore(state_dir)
        store.init()
        store.promote_memory(
            MemoryRecord(
                scope="swarm.findings",
                statement="workers use the store",
                evidence=["e"],
                source_artifacts=["a1"],
                confidence=0.9,
            )
        )
        store.promote_memory(
            MemoryRecord(
                scope="swarm.decisions",
                statement="prefer sqlite backend",
                evidence=["e"],
                source_artifacts=["a2"],
                confidence=0.85,
            )
        )

    def test_cli_memory_json_matches_store(self) -> None:
        import contextlib
        import io

        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            state_dir = str(Path(tmp) / ".puppetmaster")
            self._seed_memory(state_dir)
            store = SwarmStore(state_dir)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--state-dir", state_dir, "--backend", "file", "memory", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload, store.list_memory())

    def test_cli_memory_prune_scope_and_unfiltered_guard(self) -> None:
        import contextlib
        import io

        from puppetmaster.store import SwarmStore

        with TemporaryDirectory() as tmp:
            state_dir = str(Path(tmp) / ".puppetmaster")
            self._seed_memory(state_dir)
            store = SwarmStore(state_dir)
            self.assertEqual(len(store.list_memory()), 2)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--state-dir", state_dir, "--backend", "file", "memory", "--prune"])
            self.assertEqual(rc, 2)
            self.assertIn("Refusing to prune all promoted memory", buf.getvalue())
            self.assertEqual(len(store.list_memory()), 2)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    ["--state-dir", state_dir, "--backend", "file", "memory", "--prune", "--scope", "swarm.findings"]
                )
            self.assertEqual(rc, 0)
            self.assertIn("Pruned 1 memory record(s).", buf.getvalue())
            remaining = store.list_memory()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["scope"], "swarm.decisions")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--state-dir", state_dir, "--backend", "file", "memory", "--prune", "--yes"])
            self.assertEqual(rc, 0)
            self.assertIn("Pruned 1 memory record(s).", buf.getvalue())
            self.assertEqual(store.list_memory(), [])

class WinConsoleTests(unittest.TestCase):
    """The Windows hidden-console default must cover every subprocess site
    without clobbering deliberate console choices."""

    def test_hide_child_consoles_is_noop_off_windows_or_when_disabled(self):
        from puppetmaster import win_console

        if os.name != "nt":
            self.assertFalse(win_console.hide_child_consoles())
            return
        original = os.environ.get("PUPPETMASTER_SHOW_CONSOLES")
        os.environ["PUPPETMASTER_SHOW_CONSOLES"] = "1"
        try:
            self.assertFalse(win_console.hide_child_consoles())
        finally:
            if original is None:
                os.environ.pop("PUPPETMASTER_SHOW_CONSOLES", None)
            else:
                os.environ["PUPPETMASTER_SHOW_CONSOLES"] = original

    @unittest.skipUnless(os.name == "nt", "Windows console semantics")
    def test_hide_child_consoles_installs_and_children_still_run(self):
        from puppetmaster import win_console

        self.assertTrue(win_console.hide_child_consoles())
        self.assertIs(subprocess.Popen.__init__, win_console._hidden_popen_init)
        proc = subprocess.run(
            [sys.executable, "-c", "print('ok')"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("ok", proc.stdout)

if __name__ == "__main__":
    unittest.main()


class ClaudeReadOnlyToolPolicyTests(unittest.TestCase):
    def test_caller_disallow_list_keeps_patterns_and_adds_edit_tools(self) -> None:
        from puppetmaster.adapters.claude_code import read_only_disallowed_tools

        self.assertEqual(
            read_only_disallowed_tools({"disallowed_tools": "Bash(git push:*), WebFetch"}, write_capable=False),
            ["Bash(git push:*)", "WebFetch", "Edit", "Write", "NotebookEdit"],
        )
        self.assertEqual(
            read_only_disallowed_tools({"disallowed_tools": ["Write"]}, write_capable=False),
            ["Write", "Edit", "NotebookEdit"],
        )
        self.assertEqual(read_only_disallowed_tools({"disallowed_tools": "X"}, write_capable=True), "X")


class AdapterReadOnlySwarmModeTests(unittest.TestCase):
    def test_adapter_read_only_settings_make_the_swarm_analysis(self) -> None:
        from puppetmaster.workers import WorkerSpec, swarm_mode

        plan = WorkerSpec("r", "review", adapter="claude-code", payload={"permission_mode": "plan"})
        sandboxed = WorkerSpec("r", "review", adapter="codex", payload={"sandbox": "read-only"})
        editing = WorkerSpec("i", "fix", adapter="claude-code", payload={"permission_mode": "acceptEdits"})
        self.assertEqual(swarm_mode([plan]), "analysis")
        self.assertEqual(swarm_mode([sandboxed]), "analysis")
        self.assertEqual(swarm_mode([plan, editing]), "edit")
