"""Public launches must not create jobs that cannot pass first admission."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from puppetmaster.budget import BudgetAdmissionError, BudgetPolicy
from puppetmaster.cli._dispatch import _main
from puppetmaster.invocation import execution_scope, invocation
from puppetmaster.models import Task
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.store import SwarmStore
from puppetmaster.workers import WorkerSpec

import unittest


def _spec(adapter, **payload):
    return WorkerSpec(role=adapter, instruction="test", adapter=adapter, payload=payload)


def _stop(job):
    raise InterruptedError(job.id)


def _launch_until_tasks(store, adapter, policy, **payload):
    """Create the job and its tasks, then stop before workers."""
    original = Orchestrator._create_tasks
    box = {}

    def create_then_stop(self, job, specs):
        tasks = original(self, job, specs)
        box["job_id"] = job.id
        box["payload"] = dict(tasks[0].payload)
        raise InterruptedError(job.id)

    with patch.object(Orchestrator, "_create_tasks", create_then_stop):
        try:
            Orchestrator(store).run(
                "test", specs=[_spec(adapter, **payload)], budget_policy=policy)
        except InterruptedError:
            pass
        else:
            raise AssertionError("launch did not stop after creating tasks")
    return box["job_id"], box["payload"]


def _first_admit(store, job_id, adapter, payload):
    task = Task(job_id=job_id, role=adapter, instruction="test",
                adapter=adapter, payload=dict(payload))
    store.save_task(task)
    with execution_scope(store, SimpleNamespace(id="run"), task):
        with invocation():
            return store.budget_snapshot(job_id)


class PublicBudgetLaunchTests(unittest.TestCase):

    def test_cli_token_and_usd_caps_fail_closed(self):
        original = Orchestrator.run

        def stop_after_create(instance, *args, **kwargs):
            kwargs["on_job_created"] = _stop
            return original(instance, *args, **kwargs)

        for verb, extra in (
                ("agentic", ["--mode", "analyze", "--budget-max-tokens-in", "60000"]),
                ("codex", ["--budget-max-tokens-in", "60000"]),
                ("agentic", ["--mode", "analyze", "--budget-max-usd", "0.25"]),
                ("codex", ["--budget-max-usd", "0.25"])):
            with self.subTest(verb=verb, extra=extra[-2:]), TemporaryDirectory() as root, \
                    patch.object(Orchestrator, "run", autospec=True,
                                 side_effect=stop_after_create):
                with self.assertRaisesRegex(ValueError, r"budget_max_"):
                    _main(["--state-dir", root, verb, "test", *extra])
                self.assertEqual(SwarmStore(Path(root)).list_jobs(), [])

    def test_attempts_only_still_admits_without_allowance(self):
        with TemporaryDirectory() as root:
            store = SwarmStore(Path(root))
            job_id, payload = _launch_until_tasks(
                store, "agentic", BudgetPolicy(max_attempts=2), timeout_seconds=900)
            self.assertNotIn("budget_allowance", payload)
            _first_admit(store, job_id, "agentic", payload)

    def test_pending_reconciliation_still_blocks(self):
        with TemporaryDirectory() as root:
            store = SwarmStore(Path(root))
            policy = BudgetPolicy(max_elapsed_seconds=300, max_attempts=2)
            job_id, payload = _launch_until_tasks(
                store, "codex", policy, timeout_seconds=120)
            _first_admit(store, job_id, "codex", payload)
            self.assertEqual(
                store.budget_snapshot(job_id)["reservations"][0]["state"],
                "pending_reconciliation")
            task = Task(job_id=job_id, role="codex", instruction="retry",
                        adapter="codex", payload=payload)
            store.save_task(task)
            # The second attempt waits for the first to settle; it never does
            # here, so the wait ends and admission still fails closed.
            with self.assertRaisesRegex(BudgetAdmissionError, "waited"), \
                    patch("puppetmaster.invocation.DEFAULT_BUDGET_WAIT_SECONDS", 0.2), \
                    patch("puppetmaster.invocation.BUDGET_WAIT_POLL_SECONDS", 0.05), \
                    execution_scope(store, SimpleNamespace(id="run-2"), task):
                with invocation():
                    self.fail("pending unknown liability admitted a second invocation")


if __name__ == "__main__":
    unittest.main()
