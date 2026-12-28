"""Exact adversarial inputs from the final v1.25 review."""
import base64
import hmac
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
from puppetmaster.attempts import ExecutionAttempt, UsageObservation
from puppetmaster.contracts import CursorCodec
from puppetmaster.models import AgentRun
from puppetmaster.projections import connection
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore

DEEP = '[' * 1100 + '0' + ']' * 1100
BAD_NUMBERS = ('1' + '0' * 400, '1e308', '1e999', 'NaN', 'Infinity', '-Infinity', 'true')



class FinalBoundaryRepairs(unittest.TestCase):
    def stores(self):
        for cls in (SwarmStore, SQLiteSwarmStore):
            with TemporaryDirectory() as tmp:
                store = cls(Path(tmp) / 'state')
                job = store.create_job('boundary')
                ref = store.job_ref(job.id)
                for i in range(2):
                    store.record_attempt(ExecutionAttempt(job.id, 'task', 'run'+str(i), 'a'+str(i), 'now', 'codex'))
                    store.record_usage_observation(UsageObservation(job.id, 'a'+str(i), 'o', 'process', 'now', returncode=0))
                    store.save_run(AgentRun(job.id, 'task', 'explore', 'worker', id='run'+str(i)))
                yield store, job, ref

    def test_numeric_ledger_rejects_before_float_conversion(self):
        for field in ('cost_usd', 'tokens_in', 'returncode'):
            for value in (10**400, 1e308, float('inf'), float('nan'), True):
                args = dict(job_id='j', attempt_id='a', observation_id='o', source='s', observed_at='now')
                args[field] = value
                with self.subTest(field=field, value=type(value).__name__), self.assertRaises(ValueError):
                    UsageObservation(**args)

    def test_resolved_attempt_depth_is_unavailable(self):
        for store, job, ref in self.stores():
            for read in (store.list_usage_observation_refs, store.list_process_outcome_refs):
                first = read(ref, limit=1)
                with connection(store) as c:
                    original = c.execute("SELECT facts FROM historical_refs WHERE kind='attempt' AND id='a1'").fetchone()[0]
                    c.execute("UPDATE historical_refs SET facts=? WHERE kind='attempt' AND id='a1'", (DEEP,))
                for cursor in (None, first.next_cursor):
                    page = read(ref, cursor=cursor)
                    self.assertEqual(page.outcome, 'unavailable')
                    self.assertEqual(page.next_cursor, cursor)
                with connection(store) as c:
                    c.execute("UPDATE historical_refs SET facts=? WHERE kind='attempt' AND id='a1'", (original,))

    def test_cursor_inspection_and_authentication(self):
        codec = CursorCodec(b'secret')
        for body in (DEEP, '{"v":1,"scope":"s","nested":'+DEEP+'}') + tuple('{"v":1,"scope":"s","count":'+n+'}' for n in BAD_NUMBERS[:-1]):
            raw = body.encode()
            for signature in (b'x'*32, hmac.digest(codec.secret, raw, 'sha256')):
                token = base64.urlsafe_b64encode(signature+raw).decode()
                for operation in (CursorCodec.inspect, lambda t: codec.decode(t, 's')):
                    with self.assertRaises(ValueError):
                        operation(token)


if __name__ == '__main__':
    unittest.main()
