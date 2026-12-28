from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from puppetmaster import identity, projections, rate_limit_headers, sqlite_store
from puppetmaster.adapters.agentic import AgenticAdapter, _coerce_submit_findings
from puppetmaster.failure import TIMEOUT, classify_provider_failure
from puppetmaster.models import Task
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.providers import _is_opencode_host
from puppetmaster.rate_limit_state import quota_admission_error
from puppetmaster.store import SwarmStore
from puppetmaster.worker_attribution import path_tokens
from puppetmaster.workers import WorkerSpec


class TaskGraphTests(unittest.TestCase):
    """Faults that the audit of 1.59.0 found beside the change."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = SwarmStore(Path(folder.name))
        self.orchestrator = Orchestrator(self.store)
        self.job = self.store.create_job("g")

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
    def test_a_redirect_with_no_space_names_its_file(self):
        self.assertEqual(path_tokens("echo x>>src/a.py 2>err.log <in.txt"), ["src/a.py", "err.log", "in.txt"])

    def test_an_item_with_no_type_keeps_its_kind(self):
        items, _criteria = _coerce_submit_findings({"artifacts": [{"risk": "r"}, {"decision": "d"}, {"claim": "c"}]})
        self.assertEqual([item["type"] for item in items], ["risk", "decision", "finding"])

    def test_the_browser_in_a_list_of_toolsets(self):
        for toolsets, expected in ((["file", "browser"], True), ("file, browser", True), (["file"], False), (7, False)):
            task = Task(job_id="j", role="r", instruction="x", payload={"toolsets": toolsets})
            self.assertIs(AgenticAdapter()._browser_enabled(task), expected)

    def test_only_the_host_makes_an_opencode_address(self):
        for url, expected in {
            "https://opencode.ai/zen": True, "https://api.opencode.ai:443/x": True, "opencode.ai/zen": True,
            "https://proxy.example/opencode.ai": False, "https://opencode.ai.example/": False, "http://[": False, "": False,
        }.items():
            self.assertIs(_is_opencode_host(url), expected, url)

    def test_times_of_a_provider(self):
        for zone in ("GMT", "-0000", "+0000"):
            self.assertEqual(rate_limit_headers.reset_at(f"Thu, 01 Jan 1970 01:00:00 {zone}"), 3600)
        self.assertEqual(quota_admission_error("k", reset_at=50, now=20).retry_after, 30)
        self.assertEqual(classify_provider_failure("http_status:408", 408), TIMEOUT)

    def test_which_database_errors_are_a_lock(self):
        for text, expected in {"database is locked": True, "database table is locked: x": True,
                               "no such table: blocked_jobs": False}.items():
            self.assertIs(sqlite_store._is_sqlite_lock_error(sqlite3.OperationalError(text)), expected)

    def test_two_spellings_of_one_database_share_the_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "sub").mkdir()
            with sqlite_store._writer_turn(Path(folder) / "s.sqlite3", 1):
                with self.assertRaises(sqlite3.OperationalError):
                    with sqlite_store._writer_turn(Path(folder) / "sub" / ".." / "s.sqlite3", 0.01, required=True):
                        pass


if __name__ == "__main__":
    unittest.main()
