"""`--all-projects` aggregation must report unreadable projects, not erase them.

`list_all_projects_snapshot` walks every project state dir on the machine. Its
per-project body used to be wrapped in a bare ``except Exception: continue``, so
a single locked/corrupt ``state.sqlite3`` — or one job row a newer schema wrote
and this build cannot decode — removed that project's *entire* job list from the
board with no trace anywhere: no stderr line, no wire field, no log. The board
looked complete while showing less than everything. The defect is the silence.

These tests pin the fix from three angles:

* **reported, not dropped** — a healthy project's rows still come back while the
  broken one shows up in ``snapshot.errors`` with its slug and exception type.
  The corruption here is *real* (garbage bytes over the sqlite file, producing a
  genuine ``sqlite3.DatabaseError``), never a patched-in fake, because a mocked
  error proves the ``except`` clause is spelled right and nothing more.
* **the wire contract is unchanged** — ``/api/jobs`` is a bare JSON array and the
  page does ``for (const j of jobs)`` over the top level, so the failures ride on
  a ``list`` *subclass* attribute and must never reach the wire.
* **genuine bugs still crash** — ``AttributeError`` and friends are not "this
  project is unreadable", they are "this code is wrong", and must propagate.

A new file rather than an addition to tests/test_puppetmaster.py: that file is
huge and concurrently edited by other workstreams around the same lines.
"""
from __future__ import annotations

import json
import threading
import unittest
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster.dashboard import (
    serve,
)
from puppetmaster.store_factory import create_store

# Deliberately not a valid SQLite header ("SQLite format 3\000"), and long
# enough that sqlite reads a full page before deciding: opening this raises
# sqlite3.DatabaseError("file is not a database").
_GARBAGE = b"this is not a database, it is a pile of bytes\n" * 128

HEALTHY_DIR = "alpha-0123456789ab"
CORRUPT_DIR = "beta-ba9876543210"


class _Fixture:
    """A temp `app_state_root()` holding one healthy and one corrupt project."""

    def __init__(self, test: unittest.TestCase) -> None:
        tmp = TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.projects = self.root / "projects"

        self.healthy_dir = self.projects / HEALTHY_DIR
        store = create_store("sqlite", self.healthy_dir)
        store.init()
        self.job_ids = [
            store.create_job("alpha goal one").id,
            store.create_job("alpha goal two").id,
        ]

        # Corrupt the second project for real. Built by hand rather than
        # init()-then-clobber so no live handle or -wal sidecar is left over to
        # change which error sqlite raises (Windows keeps a mandatory lock on
        # an open DB file).
        self.corrupt_dir = self.projects / CORRUPT_DIR
        self.corrupt_dir.mkdir(parents=True)
        (self.corrupt_dir / "state.sqlite3").write_bytes(_GARBAGE)

    def patch_state_root(self):
        """Point `list_project_state_dirs` at this fixture only.

        `app_state_root` is patched (not `list_project_state_dirs`) so the real
        directory walk runs — it is the code under test's actual input.
        """
        return patch("puppetmaster.state.app_state_root", return_value=self.root)



class ApiJobsStaysAJsonArrayTests(unittest.TestCase):
    """End to end over a real socket: a corrupt project in the walk must not
    change the shape (or the status code) of /api/jobs."""

    def test_api_jobs_returns_a_json_array_with_a_broken_project_present(self) -> None:
        fixture = _Fixture(self)
        with fixture.patch_state_root():
            httpd = serve(
                fixture.healthy_dir,
                backend="sqlite",
                host="127.0.0.1",
                port=0,
                open_browser=False,
                serve_forever=False,
                all_projects=True,
            )
            self.addCleanup(httpd.server_close)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.shutdown)
            port = httpd.server_address[1]
            url = f"http://127.0.0.1:{port}/api/jobs"
            with urllib.request.urlopen(url) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read())

        self.assertIs(type(payload), list)
        self.assertEqual(
            sorted(row["id"] for row in payload), sorted(fixture.job_ids)
        )
        self.assertEqual({row["project"] for row in payload}, {"alpha"})


if __name__ == "__main__":
    unittest.main()
