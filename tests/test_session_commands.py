"""Durable session command ledger — evaluate + mark-before-execute."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

import unittest
from dataclasses import replace
from tempfile import TemporaryDirectory

from puppetmaster.session_commands import (
    CommandBasedOn,
    CommandDisposition,
    EvaluationContext,
    JobCommandLedger,
    SessionCommandKind,
    SessionCommandStatus,
    evaluate_command,
)


class EvaluateCommandTests(unittest.TestCase):
    def _entry(self, **kwargs):
        from puppetmaster.session_commands import SessionCommandEntry

        defaults = dict(
            id="cmd_1",
            kind=SessionCommandKind.STEER,
            issued_by="device-a",
            issued_at_ms=1000,
            status=SessionCommandStatus.PENDING,
            payload={"prompt": "nudge"},
        )
        defaults.update(kwargs)
        return SessionCommandEntry(**defaults)

    def test_steer_for_another_task_or_a_broadcast_record_does_not_supersede(self) -> None:
        older = self._entry(id="cmd_a", issued_at_ms=1000, payload={"text": "x", "task_id": "task_a"})
        other_task = self._entry(id="cmd_b", issued_at_ms=2000, payload={"text": "x", "task_id": "task_b"})
        record = self._entry(
            id="cmd_rec", issued_at_ms=3000, payload={"text": "x", "record_only": True}
        )
        same_task = self._entry(id="cmd_a2", issued_at_ms=4000, payload={"text": "y", "task_id": "task_a"})
        cx = EvaluationContext(
            is_processed=lambda _cid: False,
            now_ms=4500,
            entries=(older, other_task, record),
        )
        self.assertEqual(evaluate_command(older, cx), CommandDisposition.EXECUTE)
        self.assertEqual(evaluate_command(other_task, cx), CommandDisposition.EXECUTE)
        cx = replace(cx, entries=(older, other_task, record, same_task))
        self.assertEqual(evaluate_command(older, cx), CommandDisposition.SUPERSEDED)
        self.assertEqual(evaluate_command(other_task, cx), CommandDisposition.EXECUTE)


class JobCommandLedgerTests(unittest.TestCase):
    def test_mark_before_execute_then_replay_skips(self) -> None:
        with TemporaryDirectory() as tmp:
            ledger = JobCommandLedger(tmp, "job_demo")
            run = ledger.append(
                SessionCommandKind.RUN,
                issued_by="pilot",
                payload={"goal": "ship it", "message_id": "m1"},
            )
            interrupt = ledger.append(
                SessionCommandKind.INTERRUPT,
                issued_by="pilot",
                based_on=CommandBasedOn(turn_id="turn_9"),
            )
            pending = ledger.evaluate_pending(now_ms=run.issued_at_ms + 10)
            self.assertEqual(len(pending), 2)
            for entry, disposition in pending:
                self.assertEqual(disposition, CommandDisposition.EXECUTE)
                ledger.apply_disposition(entry, disposition)
            self.assertIn(run.id, ledger.processed_ids())
            self.assertIn(interrupt.id, ledger.processed_ids())
            # Replay is Skip after mark-processed.
            again = ledger.evaluate_pending(now_ms=run.issued_at_ms + 20)
            kinds = {disposition for _entry, disposition in again}
            self.assertEqual(kinds, {CommandDisposition.SKIP})


if __name__ == "__main__":
    unittest.main()
