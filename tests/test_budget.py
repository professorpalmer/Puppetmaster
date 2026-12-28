"""Stage-one reservation contract; no provider calls or global dispatch changes."""
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic_env  # noqa: F401

from puppetmaster.attempts import ExecutionAttempt
from puppetmaster.budget import BudgetPolicy, BudgetLiability, BudgetAdmissionError, BudgetConflictError
from puppetmaster.models import Task, TaskStatus
from puppetmaster.store import SwarmStore
from puppetmaster.sqlite_store import SQLiteSwarmStore


def api(amount=1, **kwargs):
    return BudgetLiability(billing="api", cost_state="known", api_usd=amount, **kwargs)


class BudgetContract:
    store_type = SwarmStore

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = self.store_type(self.root)
        self.job = self.store.create_job("budget", budget_policy=BudgetPolicy(max_usd=2))
        self.task = Task(job_id=self.job.id, role="test", instruction="budget")
        self.store.save_task(self.task)
        self.attempt = ExecutionAttempt(self.job.id, self.task.id, "run", "invocation",
                                        "2026-09-06T00:00:00+00:00", "codex")

    def reserve(self, amount=1, attempt=None):
        return self.store.reserve_dispatch(attempt or self.attempt, api(amount))

    def adopt(self):
        return self.store.adopt_dispatch(self.job.id, self.attempt.attempt_id, adoption_id="owner")

    def reconcile(self, liability, key="final", final=True):
        return self.store.reconcile_reservation(
            self.job.id, self.attempt.attempt_id, reconciliation_id=key,
            liability=liability, final=final, evidence="authoritative cumulative SDK snapshot")

    def test_reopen_legacy_identity_and_provider(self):
        self.attempt = replace(self.attempt, provider="openai")
        self.reserve()
        self.store = self.store_type(self.root)
        with self.assertRaisesRegex(BudgetConflictError, "invocation identity conflict"):
            self.store.record_attempt(replace(self.attempt, provider=None))
        self.assertTrue(self.store.record_attempt(self.attempt))
        self.assertFalse(self.store.record_attempt(self.attempt))
        # Old reservation JSON has no provider; missing and explicit None agree.
        other = replace(self.attempt, attempt_id="legacy", provider=None)
        record = self.reserve(attempt=other)
        del record["attempt"]["provider"]
        with self.store._budget_scope(self.job.id):
            self.store._save_budget_record(record)
        self.assertEqual(self.reserve(attempt=other), record)
        self.assertTrue(self.store.record_attempt(other))

    def test_admission_duplicate_conflict_and_terminal_replay(self):
        record = self.reserve(2)
        self.assertEqual(self.reserve(2), record)
        with self.assertRaises(BudgetConflictError):
            self.reserve(1)
        with self.assertRaises(BudgetConflictError):
            self.reserve(2, replace(self.attempt, run_id="other"))
        with self.assertRaises(BudgetAdmissionError):
            self.reserve(1, replace(self.attempt, attempt_id="second"))
        adopted = self.adopt()
        self.assertEqual(adopted, self.adopt())
        with self.assertRaises(BudgetConflictError):
            self.store.adopt_dispatch(self.job.id, self.attempt.attempt_id, adoption_id="other")
        settled = self.reconcile(api(1))
        self.assertEqual(settled["state"], "settled")
        self.assertEqual(self.reconcile(api(1)), settled)
        self.assertEqual(self.reserve(2), settled)
        with self.assertRaises(BudgetConflictError):
            self.reconcile(api(2))
        with self.assertRaises(BudgetConflictError):
            self.reconcile(api(1), key="different")
        self.reserve(1, replace(self.attempt, attempt_id="second"))

    def test_crash_pending_reopen_and_reset(self):
        self.reserve(2)
        self.adopt()
        reopened = self.store_type(self.root)
        snap = reopened.budget_snapshot(self.job.id)
        self.assertEqual(snap["reservations"][0]["state"], "dispatching")
        self.assertEqual(snap["totals"]["marginal_usd"]["total"], 2)
        self.reconcile(BudgetLiability(), key="crashed", final=False)
        snap = self.store.budget_snapshot(self.job.id)
        self.assertIsNone(snap["totals"]["marginal_usd"]["total"])
        with self.assertRaises(BudgetAdmissionError):
            self.reserve(0, replace(self.attempt, attempt_id="second"))
        self.store.save_task(replace(self.task, status=TaskStatus.FAILED, attempts=8))
        self.store.reset_subgraph(self.job.id, [self.task.id])
        self.assertEqual(reopened.budget_snapshot(self.job.id), snap)
        self.assertEqual(self.reconcile(api(1))["state"], "settled")

    def test_release_requires_non_dispatch_and_proof_replay(self):
        self.reserve(2)
        with self.assertRaises(ValueError):
            self.store.release_undispatched(self.job.id, self.attempt.attempt_id, non_dispatch_proof="")
        result = self.store.release_undispatched(self.job.id, self.attempt.attempt_id,
                                               non_dispatch_proof="preflight refused")
        self.assertEqual(result, self.store.release_undispatched(
            self.job.id, self.attempt.attempt_id, non_dispatch_proof="preflight refused"))
        with self.assertRaises(BudgetConflictError):
            self.adopt()
        self.assertEqual(self.store.budget_snapshot(self.job.id)["totals"]["attempts"], 0)
        other = replace(self.attempt, attempt_id="second")
        self.reserve(2, other)
        self.store.adopt_dispatch(self.job.id, other.attempt_id, adoption_id="owner")
        with self.assertRaises(BudgetConflictError):
            self.store.release_undispatched(self.job.id, other.attempt_id, non_dispatch_proof="timeout")

    def test_plan_api_separation(self):
        plan = BudgetLiability(billing="plan", cost_state="known", plan_marginal_usd=0,
                               api_equivalent_usd=100)
        self.store.reserve_dispatch(self.attempt, plan)
        self.adopt()
        self.reconcile(plan)
        self.reserve(2, replace(self.attempt, attempt_id="api"))
        totals = self.store.budget_snapshot(self.job.id)["totals"]
        self.assertEqual(totals["marginal_usd"]["total"], 2)
        self.assertEqual(totals["api_usd"]["total"], 2)
        self.assertEqual(totals["plan_marginal_usd"]["total"], 0)
        self.assertEqual(totals["api_equivalent_usd"]["total"], 100)

    def test_independent_limits_and_unknown(self):
        for policy, allowance in [
            (BudgetPolicy(max_tokens_in=1), api(tokens_in=2)),
            (BudgetPolicy(max_tokens_out=1), api(tokens_out=2)),
            (BudgetPolicy(max_elapsed_seconds=1), api(elapsed_seconds=2)),
            (BudgetPolicy(max_tokens_out=1), api()),
            (BudgetPolicy(max_attempts=0), api()),
            (BudgetPolicy(max_usd=1), BudgetLiability()),
        ]:
            with self.subTest(policy=policy):
                self.store.save_job(replace(self.job, budget_policy=policy))
                with self.assertRaises(BudgetAdmissionError):
                    self.store.reserve_dispatch(self.attempt, allowance)
        self.assertEqual(self.store.budget_snapshot(self.job.id)["reservations"], [])


class SQLiteBudgetTests(BudgetContract, unittest.TestCase):
    store_type = SQLiteSwarmStore

    def test_atomic_admission_independent_stores(self):
        def reserve(index):
            store = SQLiteSwarmStore(self.root)
            store.attach()
            try:
                store.reserve_dispatch(replace(self.attempt, attempt_id=str(index)), api(2))
                return True
            except BudgetAdmissionError:
                return False
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(reserve, range(12))), 1)
        self.assertEqual(self.store.budget_snapshot(self.job.id)["totals"]["marginal_usd"]["total"], 2)


if __name__ == "__main__":
    unittest.main()
