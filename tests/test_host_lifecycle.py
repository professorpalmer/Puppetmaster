"""Host lifecycle classification, boot record, and lifecycle-default event query."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster.host_lifecycle import (
    HOST_BOOT_FILENAME,
    HOST_EVENT_RECOVERED,
    HOST_EVENT_STARTED,
    NOISY_TURN_EVENTS,
    classify_host_start,
    filter_events,
    mark_clean_shutdown,
    read_lifecycle_events,
    record_host_start,
    reset_host_start_guard,
)
from puppetmaster.models import JobStatus
from puppetmaster.store import SwarmStore


def _forget_host_start(_store: SwarmStore) -> None:
    reset_host_start_guard()


def _boot_path(store: SwarmStore) -> Path:
    return Path(store.root) / HOST_BOOT_FILENAME


def _event_names(store: SwarmStore, job_id: str) -> list[str]:
    return [str(item.get("event")) for item in store.read_events(job_id)]



class FilterEventsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.events = [
            {"event": HOST_EVENT_STARTED},
            {"event": HOST_EVENT_RECOVERED},
            {"event": "job.stalled"},
            {"event": "task.lease_renewed"},
            {"event": "run.heartbeat"},
            {"event": "task.saved"},
            {"event": "job.status"},
        ]

    def test_lifecycle_keeps_host_and_stalled(self) -> None:
        names = [item["event"] for item in filter_events(self.events)]
        self.assertEqual(
            names,
            [HOST_EVENT_STARTED, HOST_EVENT_RECOVERED, "job.stalled"],
        )

    def test_quiet_drops_noisy_turn_events(self) -> None:
        names = [item["event"] for item in filter_events(self.events, include="quiet")]
        for noisy in NOISY_TURN_EVENTS:
            self.assertNotIn(noisy, names)
        self.assertIn("job.status", names)
        self.assertIn(HOST_EVENT_STARTED, names)


class HostStartRecordTests(unittest.TestCase):

    def test_crash_fanout_to_live_jobs_not_complete(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            running = store.create_job("keep running")
            stitching = store.create_job("keep stitching")
            complete = store.create_job("already done")
            store.update_job_status(running.id, JobStatus.RUNNING)
            store.update_job_status(stitching.id, JobStatus.STITCHING)
            store.update_job_status(complete.id, JobStatus.COMPLETE)

            _forget_host_start(store)
            record = record_host_start(store)
            self.assertIsNotNone(record)
            assert record is not None
            self.assertEqual(record.kind, HOST_EVENT_RECOVERED)
            self.assertEqual(record.reason, "crash")
            self.assertEqual(record.fanned_out, 2)
            self.assertEqual(record.skipped, 0)
            self.assertFalse(record.idempotent)

            self.assertIn(HOST_EVENT_RECOVERED, _event_names(store, running.id))
            self.assertIn(HOST_EVENT_RECOVERED, _event_names(store, stitching.id))
            self.assertNotIn(HOST_EVENT_RECOVERED, _event_names(store, complete.id))

    def test_mark_clean_shutdown_classifies_reboot(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            first = record_host_start(store)
            self.assertIsNotNone(first)
            marked = mark_clean_shutdown(store)
            self.assertIsNotNone(marked)
            assert marked is not None
            self.assertTrue(marked["clean_shutdown"])
            boot = json.loads(_boot_path(store).read_text(encoding="utf-8"))
            self.assertTrue(boot["clean_shutdown"])
            self.assertEqual(
                classify_host_start(boot),
                (HOST_EVENT_STARTED, "reboot"),
            )


class ReadLifecycleEventsTests(unittest.TestCase):
    def test_default_include_is_lifecycle(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("query events")
            store.emit(job.id, HOST_EVENT_STARTED, {"reason": "first"})
            store.emit(job.id, "run.heartbeat", {"n": 1})
            store.emit(job.id, "task.lease_renewed", {"task_id": "t1"})
            store.emit(job.id, "task.saved", {"task_id": "t1"})
            store.emit(job.id, "job.stalled", {"reason": "dead"})
            store.emit(job.id, "job.status", {"status": "running"})

            names = [
                str(item.get("event"))
                for item in read_lifecycle_events(store, job.id)
            ]
            self.assertEqual(names, [HOST_EVENT_STARTED, "job.stalled"])
            self.assertEqual(
                [item["event"] for item in read_lifecycle_events(store, job.id)],
                [
                    item["event"]
                    for item in read_lifecycle_events(
                        store, job.id, include="lifecycle"
                    )
                ],
            )
            raw = [str(item.get("event")) for item in store.read_events(job.id)]
            self.assertIn("run.heartbeat", raw)


if __name__ == "__main__":
    unittest.main()
