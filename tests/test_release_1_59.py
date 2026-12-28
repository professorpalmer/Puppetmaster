from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from puppetmaster import identity, projections, rate_limit_headers, sqlite_store
from puppetmaster.adapters.agentic import AgenticAdapter, _coerce_submit_findings, _items_to_artifacts
from puppetmaster.adapters._context_budget import compress_history
from puppetmaster.failure import RATE_LIMIT, TIMEOUT, classify_provider_failure
from puppetmaster.mcp_server import require_job_id
from puppetmaster.models import Task, TaskStatus
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.providers import _is_opencode_host
from puppetmaster.rate_limit_state import quota_admission_error
from puppetmaster.store import SwarmStore
from puppetmaster.worker_attribution import path_tokens
from puppetmaster.workers import WorkerSpec, normalize_role_specs


class TaskGraphTests(unittest.TestCase):
    """Faults that the audit of 1.59.0 found beside the change."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = SwarmStore(Path(folder.name))
        self.orchestrator = Orchestrator(self.store)
        self.job = self.store.create_job("g")

    def test_a_dependency_on_the_own_role_name_waits_for_the_others(self):
        tasks = self.orchestrator._create_tasks(self.job, [
            WorkerSpec("r", "a", adapter="local"), WorkerSpec("r", "b", adapter="local"),
            WorkerSpec("r", "c", adapter="local", depends_on_roles=["r", "r"])])
        self.assertEqual(tasks[2].depends_on, [tasks[0].id, tasks[1].id])
        with self.assertRaises(ValueError):
            self.orchestrator._create_tasks(self.job, [WorkerSpec("s", "a", adapter="local", depends_on_roles=["s"])])

    def test_a_chain_behind_a_failed_task_is_settled(self):
        def settled(first):
            tasks = [Task(job_id="j", role="r", instruction="x", id="a", status=first),
                     Task(job_id="j", role="r", instruction="x", id="b", status=TaskStatus.BLOCKED, depends_on=["a"]),
                     Task(job_id="j", role="r", instruction="x", id="c", status=TaskStatus.BLOCKED, depends_on=["b"])]
            return self.orchestrator._daemon_settled(self.job, {"b", "c"}, tasks)

        self.assertTrue(settled(TaskStatus.FAILED))
        self.assertFalse(settled(TaskStatus.RUNNING))

    def test_blank_role_names_give_the_default(self):
        self.assertEqual([spec.name for spec in normalize_role_specs([" "], "g")[0]], ["analysis"])

    def test_an_empty_list_of_criteria_uses_the_block(self):
        tasks = self.orchestrator._create_tasks(self.job, [
            WorkerSpec("a", "Do it\nAcceptance criteria:\n- one\n", adapter="local", payload={"acceptance_criteria": []})])
        self.assertEqual(len(tasks[0].payload["acceptance_criteria"]), 1)

    def test_an_empty_set_of_tasks_runs_none(self):
        self.store.save_task(Task(job_id=self.job.id, role="explore", instruction="x"))
        self.orchestrator._run_inline_workers(self.job, self.store.list_tasks(self.job.id), allowed_task_ids=set())
        self.assertEqual([task.status.value for task in self.store.list_tasks(self.job.id)], ["queued"])

    def test_the_prerequisites_of_each_task_with_the_role(self):
        tasks = [Task(job_id="j", role="work", instruction="x", id="a"), Task(job_id="j", role="dep", instruction="x", id="d"),
                 Task(job_id="j", role="work", instruction="x", id="b", depends_on=["d"])]
        with patch.object(self.orchestrator, "_spawn_worker") as spawn, \
                patch.object(self.orchestrator, "_await_workers"), patch.object(self.orchestrator, "_end_workers"):
            self.orchestrator._run_prerequisites(self.job, tasks, "work")
        self.assertEqual([call.args[1] for call in spawn.call_args_list], ["dep"])

    def test_a_routing_decision_goes_to_the_routed_task(self):
        tasks = [Task(job_id="j", role="r", instruction="x", id=name, payload=payload) for name, payload in (
            ("no model", {"route_revision": 1}),
            ("other model", {"route_revision": 1, "router_model_id": "n"}),
            ("routed", {"route_revision": 1, "router_model_id": "m"}))]
        with patch.object(self.store, "save_artifacts") as save:
            found = self.orchestrator._emit_routing_artifacts(self.job, tasks, [("r", {"route_revision": 1, "model_id": "m"})])
        self.assertEqual(found, {"routed"})
        self.assertEqual([artifact.task_id for artifact in save.call_args.args[0]], ["routed"])


class StoreStartTests(unittest.TestCase):
    def test_a_reader_during_the_start_of_the_store(self):
        """The identity of the store is known to other threads after the commit only."""
        with tempfile.TemporaryDirectory() as folder:
            store = SwarmStore(Path(folder))
            seen = []
            real = projections.create_schema

            def create(connection):
                real(connection)
                seen.append(store._incarnation)

            bootstrap = identity.bootstrap

            def after(*args, **kwargs):
                value = bootstrap(*args, **kwargs)
                seen.append(store._incarnation)
                return value

            with patch.object(projections, "create_schema", create), patch.object(identity, "bootstrap", after):
                job = store.create_job("g")
            self.assertEqual(seen, [None, None])
            self.assertIsNotNone(store._incarnation)
            self.assertEqual(store.latest_job().id, job.id)


class SmallReadersTests(unittest.TestCase):
    def test_results_that_the_model_did_not_read_stay(self):
        calls = [{"id": str(i), "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}} for i in range(8)]
        results = [{"role": "tool", "tool_call_id": str(i), "content": "page %d" % i} for i in range(8)]
        messages = [{"role": "user", "content": "task"}, {"role": "assistant", "content": "", "tool_calls": calls}, *results]
        compress_history(messages, budget_tokens=10 ** 9, turn_count=12)
        self.assertEqual([m["content"] for m in messages if m["role"] == "tool"], ["page %d" % i for i in range(8)])
        messages += [{"role": "assistant", "content": "read"}, *({"role": "user", "content": "x"} for _ in range(4))]
        compress_history(messages, budget_tokens=10 ** 9, turn_count=12)
        self.assertNotIn("page 0", [m["content"] for m in messages])

    def test_an_empty_job_id_uses_the_reference(self):
        self.assertEqual(require_job_id({"job_id": "", "job_ref": {"job_id": "j1"}}), "j1")
        with self.assertRaises(ValueError):
            require_job_id({"job_id": "j2", "job_ref": {"job_id": "j1"}})

    def test_a_redirect_with_no_space_names_its_file(self):
        self.assertEqual(path_tokens("echo x>>src/a.py 2>err.log <in.txt"), ["src/a.py", "err.log", "in.txt"])
        self.assertEqual(path_tokens("cat $HOME/a.txt *.py $(./b.sh)"), ["$HOME/a.txt", "*.py", "./b.sh"])

    def test_an_item_with_no_type_keeps_its_kind(self):
        items, _criteria = _coerce_submit_findings({"artifacts": [{"risk": "r"}, {"decision": "d"}, {"claim": "c"}]})
        self.assertEqual([item["type"] for item in items], ["risk", "decision", "finding"])
        nested = {"artifacts": [{"risk": {"claim": "a"}}, {"payload": {"type": "decision", "claim": "b"}}]}
        made = _items_to_artifacts(Task(job_id="j", role="r", instruction="x"), "w", _coerce_submit_findings(nested)[0])
        self.assertEqual([(artifact.type.value, artifact.payload.get("claim") or artifact.payload.get("risk")
                           or artifact.payload.get("decision")) for artifact in made], [("risk", "a"), ("decision", "b")])

    def test_the_browser_in_a_list_of_toolsets(self):
        for toolsets, expected in ((["file", "browser"], True), ("file, browser", True), (["file"], False), (7, False)):
            task = Task(job_id="j", role="r", instruction="x", payload={"toolsets": toolsets})
            self.assertIs(AgenticAdapter()._browser_enabled(task), expected)
        for value, expected in ((True, True), ("yes", True), ("false", False), ("off", False), (0, False)):
            task = Task(job_id="j", role="r", instruction="x", payload={"allow_browser": value, "allow_web": value})
            self.assertIs(AgenticAdapter()._browser_enabled(task), expected)
            names = {tool["function"]["name"] for tool in AgenticAdapter()._tool_schema(implement=False, task=task)}
            self.assertIs("web_search" in names, expected)

    def test_only_the_host_makes_an_opencode_address(self):
        for url, expected in {
            "https://opencode.ai/zen": True, "https://api.opencode.ai:443/x": True, "opencode.ai/zen": True,
            "https://proxy.example/opencode.ai": False, "https://opencode.ai.example/": False, "opencode.ai/zen?next=https://x": True, "http://[": False, "": False,
        }.items():
            self.assertIs(_is_opencode_host(url), expected, url)

    def test_times_of_a_provider(self):
        for zone in ("GMT", "-0000", "+0000"):
            self.assertEqual(rate_limit_headers.reset_at(f"Thu, 01 Jan 1970 01:00:00 {zone}"), 3600)
        self.assertEqual(quota_admission_error("k", reset_at=50, now=20).retry_after, 30)
        self.assertEqual(rate_limit_headers.reset_at(0, now=5), 5)
        self.assertEqual(classify_provider_failure("http_status:408", 408), TIMEOUT)
        self.assertEqual(classify_provider_failure("x", 429, body="Request blocked by upstream provider"), RATE_LIMIT)

    def test_which_database_errors_are_a_lock(self):
        for text, expected in {"database is locked": True, "database table is locked: x": True,
                               "no such table: blocked_jobs": False, "no such table: locked": False}.items():
            self.assertIs(sqlite_store._is_sqlite_lock_error(sqlite3.OperationalError(text)), expected)

    def test_two_spellings_of_one_database_share_the_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "sub").mkdir()
            with sqlite_store._writer_turn(Path(folder) / "s.sqlite3", 1):
                with self.assertRaises(sqlite3.OperationalError):
                    with sqlite_store._writer_turn(Path(folder) / "sub" / ".." / "s.sqlite3", 0.01, required=True):
                        pass



class PathTokenTests(unittest.TestCase):
    def test_quoted_words_are_one_path_and_a_script_is_read(self):
        for command, tokens in (
            ("cat 'my file.txt' b.py", ["my file.txt", "b.py"]),
            ("bash -lc \"cat 'my file.txt' && rm b.py\"", ["my file.txt", "b.py"]),
            ("bash -lc 'rm a.py b.py'", ["a.py", "b.py"]),
            ("FOO='a b.txt' run --out='c d.txt' --log=e.txt", ["a b.txt", "c d.txt", "e.txt"]),
            ("echo 'open a.py b", ["a.py"]),
            ("cat 'a b.txt'>out.txt '[id]/page.tsx' [c.py]", ["a b.txt", "out.txt", "[id]/page.tsx", "c.py"]),
            ("(cat a.py) '[id]/[slug]' (app)/page.tsx {b.py,", ["a.py", "[id]/[slug]", "(app)/page.tsx", "b.py"]),
        ):
            with self.subTest(command=command):
                self.assertEqual(path_tokens(command), tokens)

    def test_a_long_command_is_read_fast(self):
        started = time.monotonic()
        path_tokens("cat 'x y " * 20_000)
        path_tokens("rm 'a b.txt' " * 5_000)
        self.assertLess(time.monotonic() - started, 5)


if __name__ == "__main__":
    unittest.main()
