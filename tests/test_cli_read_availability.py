"""Transient reads at child binding and CLI polling boundaries."""
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from puppetmaster import readonly
from puppetmaster.cli import commands_jobs
from puppetmaster.identity import StoreIdentityError


class PollAvailabilityTests(unittest.TestCase):
    def test_transient_state_and_event_reads_retry_under_one_deadline(self):
        now = [0.0]
        observed = []
        timer = SimpleNamespace(monotonic=lambda: now[0],
            sleep=lambda delay: now.__setitem__(0, now[0] + delay))
        pending = dict(status='running', terminal=False, timed_out=False)
        complete = dict(status='complete', terminal=True, timed_out=False)
        responses = iter([readonly.ReadUnavailable('active reader'),
                          readonly.ReadTimeout('reader timed out'), pending, complete])
        def state(*args, **kwargs):
            observed.append(readonly._read_deadline.get())
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result
        store = SimpleNamespace(wait_for_events=lambda *args, **kwargs: (_ for _ in ()).throw(
            readonly.ReadUnavailable('active reader')))
        with patch.object(commands_jobs, 'time', timer), \
                patch.object(commands_jobs, 'read_job_state', state):
            result = commands_jobs.await_job_state(store, 'job', timeout_seconds=1,
                                                  poll_interval_seconds=.1)
        self.assertEqual(result, complete)
        self.assertEqual(observed, [1.0] * 4)
        self.assertAlmostEqual(now[0], .3)
        self.assertIsNone(readonly._read_deadline.get())

    def test_transient_timeout_returns_timed_out_and_identity_is_not_retried(self):
        now = [0.0]
        timer = SimpleNamespace(monotonic=lambda: now[0],
            sleep=lambda delay: now.__setitem__(0, now[0] + delay))
        with patch.object(commands_jobs, 'time', timer), \
                patch.object(commands_jobs, 'read_job_state', side_effect=readonly.ReadUnavailable('active reader')):
            state = commands_jobs.await_job_state(object(), 'job', timeout_seconds=.12,
                                                 poll_interval_seconds=.1)
        self.assertTrue(state['timed_out'])
        self.assertEqual(now[0], .12)
        for error in (StoreIdentityError('replaced'), sqlite3.DatabaseError('malformed')):
            with patch.object(commands_jobs, 'read_job_state', side_effect=error) as read:
                with self.assertRaises(type(error)):
                    commands_jobs.await_job_state(object(), 'job', timeout_seconds=1)
                read.assert_called_once()
