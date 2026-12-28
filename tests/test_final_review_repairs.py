"""Final review regressions for metadata contention, effect dispatch, and wire types."""
import sqlite3
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
import test_store_contracts
from puppetmaster.attempts import ExecutionAttempt
from puppetmaster.contracts import ContractConflict, EffectReceipt, immutable_digest
from puppetmaster.store_contracts import task_binding


class FinalReviewRepairTests(unittest.TestCase):
    stores = test_store_contracts.StoreContractTests.stores

    def test_metadata_lock_codes_and_other_errors(self):
        for store, job, task, run, ref in self.stores():
            queries = (store.list_job_summaries, store.read_job_summary_changes,
                       lambda: store.list_task_refs(ref), lambda: store.list_artifact_refs(ref))
            errors = [sqlite3.OperationalError(message) for message in
                      ("database is locked", "database table is locked", "database schema is locked",
                       "database table is locked: projection_current", "database schema is locked: main")]
            for code in (5, 6, 5 | (2 << 8), 6 | (1 << 8)):
                error = sqlite3.OperationalError("extended lock")
                error.sqlite_errorcode = code
                errors.append(error)
            for query in queries:
                for error in errors:
                    with patch("puppetmaster.projections.connection", side_effect=error):
                        self.assertEqual(query().outcome, "unavailable")
                for error in (sqlite3.DatabaseError("database disk image is malformed"),
                              sqlite3.OperationalError("no such column: invalid"),
                              sqlite3.OperationalError("near SELECT: syntax error")):
                    with patch("puppetmaster.projections.connection", side_effect=error):
                        with self.assertRaises(type(error)):
                            query()

    def test_manual_effect_dispatch_checks_cancellation_but_allows_observations(self):
        for store, job, task, run, ref in self.stores():
            attempt = ExecutionAttempt.from_run(run, adapter="local")
            store.record_attempt(attempt)
            binding = task_binding(task)
            intent = EffectReceipt(ref, "blocked", immutable_digest({}), binding, run.id,
                                   attempt.attempt_id, 1, "not_dispatched", "safe")
            store.record_effect(intent)
            for outcome in ("succeeded", "failed_no_effect", "unknown"):
                flying = replace(intent, effect_id=outcome)
                store.record_effect(flying)
                store.advance_effect(ref, outcome, expected_revision=1, outcome="in_flight",
                                     evidence_refs=("dispatch",))
            store.request_cancellation(ref, "cancel", [binding])
            with self.assertRaisesRegex(ContractConflict, "scoped cancellation"):
                store.advance_effect(ref, "blocked", expected_revision=1, outcome="in_flight",
                                     evidence_refs=("dispatch",))
            self.assertEqual(store.get_effect_receipt(ref, "blocked"), intent)
            for outcome in ("succeeded", "failed_no_effect", "unknown"):
                replay = store.advance_effect(ref, outcome, expected_revision=1,
                                              outcome="in_flight", evidence_refs=("dispatch",))
                self.assertEqual(replay.revision, 2)
                result = store.advance_effect(ref, outcome, expected_revision=2,
                                              outcome=outcome, evidence_refs=("observed",))
                self.assertEqual(result.outcome, outcome)
            result = store.advance_effect(ref, "unknown", expected_revision=3,
                                          outcome="succeeded", evidence_refs=("reconciled",))
            self.assertEqual(result.revision, 4)
            store.advance_effect(ref, "blocked", expected_revision=1,
                                 outcome="failed_no_effect", evidence_refs=("cancelled before dispatch",))
