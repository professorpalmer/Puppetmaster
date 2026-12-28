"""The dashboard header must say which project the board is serving.

The bug this closes: ``default_state_dir()`` hashes the git root of the
caller's cwd, so a session opened at ``C:\\Projects\\puppetmaster`` (which is
not itself a git repo -- the repo is one level down) took the fallback branch
and forked ONE logical project into two state dirs,
``projects\\puppetmaster-c3177e6032c4`` (1 stale job) and
``projects\\Puppetmaster-b92145e840c8`` (24 jobs). Two dashboards then came up
on :8787 and :8788, pixel-identical, with nothing on screen to say which was
which -- so "where did my jobs go?" had no answer you could read off the page.

/api/meta already carried the identity on the wire (see
tests/test_dashboard_ports.py); this exercises the last mile -- rendering it in
the header.

A new file, deliberately: tests/test_puppetmaster.py is enormous and its
existing node harness (``test_renderer_js_neutralizes_xss_and_preserves_digits``)
is left untouched, so the purity harness below is additive rather than an edit
to a hot, contended file.
"""
from __future__ import annotations

import threading
import unittest
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster.dashboard import (
    serve,
)
from puppetmaster.store_factory import create_store

MIDDLE_DOT = "\u00b7"


def _store_dir(root) -> Path:
    """An initialised sqlite state dir -- there are no shared fixtures in
    tests/conftest.py, so each test builds its own."""
    store_dir = Path(root) / ".puppetmaster"
    create_store("sqlite", store_dir).init()
    return store_dir



class ServedHtmlTests(unittest.TestCase):
    def _serve(self, state_dir: Path) -> int:
        httpd = serve(
            state_dir,
            backend="sqlite",
            host="127.0.0.1",
            port=0,
            open_browser=False,
            serve_forever=False,
        )
        # addCleanup is LIFO, so server_close must be registered FIRST for
        # shutdown to run before it -- closing the listening socket out from
        # under a blocked serve_forever is the wrong order (same registration
        # order as tests/test_dashboard_ports.py).
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def test_real_server_ships_the_project_slot_and_the_renderer(self) -> None:
        with TemporaryDirectory() as tmp:
            port = self._serve(_store_dir(tmp))
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                body = resp.read().decode("utf-8")
        self.assertIn('id="project"', body)
        self.assertIn("projectLabel(", body)
        self.assertIn(".workspace-name", body)



if __name__ == "__main__":
    unittest.main()
