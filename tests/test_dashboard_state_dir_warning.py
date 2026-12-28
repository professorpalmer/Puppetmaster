"""Surface the wrong-state-dir warning where a human or agent will see it.

``default_state_dir()`` hashes the git root of the caller's cwd, so a session
opened at a non-git *wrapper* directory forked one logical project into two
state dirs: ``puppetmaster-c3177e6032c4`` (1 stale job, what the dashboard
showed) and ``Puppetmaster-b92145e840c8`` (24 jobs, where the real work went).

The detector for that split already exists (``puppetmaster.state_health``, see
tests/test_state_dir_identity.py) and doctor already reports it. The deeper
defect these tests close is that the *dashboard* stayed silent:
``dashboard_serves()`` only proves "the server on this port serves the state
dir I computed", never "that state dir is where this workspace's jobs go", so
``run_dashboard`` reported ``started=true`` with a cheerful "Started a new
dashboard for this project." while serving an empty store.

Three surfaces, three groups below: the MCP tool body an agent reads, the
stderr line a shell user reads, and the in-page banner a browser user reads.

A new file for the same reason as tests/test_dashboard_project_identity.py:
tests/test_puppetmaster.py is enormous and contended, so this workstream's
node harness is additive rather than an edit to a hot file.
"""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

import contextlib
import io
import json
import threading
import unittest
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import puppetmaster.dashboard as dash
from puppetmaster import state
from puppetmaster.dashboard import make_handler, serve

# The exact note run_dashboard has always produced on the spawn path (the
# other is "Reused this project's own dashboard, already running."). Pinned as
# a constant so the "appended to, not replaced" contract is asserted against
# the literal text an agent has learned to read, not a paraphrase.
NOTE_STARTED = "Started a new dashboard for this project."

_JOB_EPOCH = 1_700_000_000.0


def _make_jobs(state_dir: Path, count: int, *, offset: float = 0.0) -> None:
    """Fake job history: ``<state_dir>/jobs/<id>`` dirs with fixed mtimes.

    The detector counts job *directories* rather than opening the store (it
    has to stay SQLite-free), so directories are the whole fixture.
    """
    jobs = state_dir / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        job = jobs / f"job_{state_dir.name[:8]}_{index:03d}"
        job.mkdir(exist_ok=True)
        stamp = _JOB_EPOCH + offset + index
        os.utime(job, (stamp, stamp))


@contextlib.contextmanager
def _chdir(target: Path):
    """Run the block with ``target`` as the process cwd.

    Not incidental: ``serve()`` and ``make_handler()`` diagnose against
    ``Path.cwd()``, because the dashboard process's cwd *is* the workspace
    whose jobs the user expects to see. Reproducing the incident therefore
    means actually standing in the wrapper directory — this repo's own root is
    a git checkout, so without the chdir the detector's "cwd is a git root"
    guard fires and every assertion below would pass vacuously.
    """
    previous = os.getcwd()
    os.chdir(target)
    try:
        yield
    finally:
        os.chdir(previous)


@contextlib.contextmanager
def _fork_fixture(tmp: str, *, active_jobs: int, child_jobs: int):
    """The reported incident, as a filesystem: wrapper folder above a checkout.

    ``<tmp>/puppetmaster`` is not a git repo; ``<tmp>/puppetmaster/Puppetmaster``
    is. Yields ``(wrapper, child, active_dir, child_dir)`` with the app state
    root still patched, so callers can keep deriving paths inside the block —
    ``projects_root``/``project_state_dir_for``/``default_state_dir`` all
    resolve that root at *call* time, and a value derived after the block exits
    is silently computed against the real AppData root instead.

    ``_git_root`` is pinned to None rather than trusting the temp dir to sit
    outside a checkout: "this folder is not in a git repo" is the precondition
    of the whole incident, so it belongs in the fixture — and pinning it keeps
    the suite off a ``git`` subprocess. The base is ``resolve()``d so the
    detector's cwd-derivation check compares equal after ``_chdir``.
    """
    base = Path(tmp).resolve()
    with patch.object(
        state, "app_state_root", return_value=base / "app-state"
    ), patch.object(state, "_git_root", return_value=None):
        wrapper = base / "puppetmaster"
        child = wrapper / "Puppetmaster"
        child.mkdir(parents=True)
        (child / ".git").mkdir()
        active_dir = state.project_state_dir_for(wrapper)
        child_dir = state.project_state_dir_for(child)
        _make_jobs(active_dir, active_jobs)
        _make_jobs(child_dir, child_jobs, offset=100.0)
        yield wrapper, child, active_dir, child_dir


@contextlib.contextmanager
def _mocked_dashboard_lifecycle():
    """Spawn path, fully mocked — no real server, no real process.

    Mirrors tests/test_dashboard_background_identity.py's MCP cases: the
    own-runfile pre-check finds nothing tracked, the literal-port probe says
    "not ours" (``dashboard_serves`` False), the spawn is faked, and the
    child's runfile appears on the poll loop's read. Result: ``started=true``
    on port 8787 — the exact shape the reporting user saw.
    """
    spawned = MagicMock()
    spawned.pid = 7070
    spawned.poll.return_value = None
    child_runfile = {
        "pid": 7070,
        "host": "127.0.0.1",
        "port": 8787,
        "url": "http://127.0.0.1:8787/",
    }
    import puppetmaster.mcp_server as mcp

    with patch.object(
        dash, "read_dashboard_runfile", side_effect=[None, child_runfile]
    ), patch.object(
        dash, "dashboard_serves", side_effect=[False, True]
    ), patch.object(
        dash, "dashboard_identity", return_value=None
    ), patch(
        "subprocess.Popen", return_value=spawned
    ), patch.object(
        mcp, "_spawn_dashboard_server", return_value=spawned
    ):
        yield


def _run_dashboard(args: dict) -> dict:
    """``run_dashboard``'s parsed body, plus the raw result for ``isError``.

    Calls the handler directly rather than ``call_tool``: ``call_tool`` folds
    version-staleness nudges into the payload, and these tests assert on the
    exact contents of ``note``.
    """
    import puppetmaster.mcp_server as mcp

    result = mcp.run_dashboard(args)
    return {"result": result, "body": json.loads(result["content"][0]["text"])}


class McpDashboardWarningTests(unittest.TestCase):
    """The agent-facing surface: a structured warning plus an appended note."""

    def test_suspect_state_dir_warns_without_failing_the_start(self) -> None:
        with TemporaryDirectory() as tmp:
            with _fork_fixture(tmp, active_jobs=1, child_jobs=5) as (
                wrapper,
                _child,
                active_dir,
                child_dir,
            ):
                active_name, child_name = active_dir.name, child_dir.name
                with _mocked_dashboard_lifecycle():
                    run = _run_dashboard({"cwd": str(wrapper)})

        result, body = run["result"], run["body"]
        # The dashboard *did* start. This is advisory, not a failure: flipping
        # it to isError would make a working board look broken.
        self.assertFalse(result.get("isError"))
        self.assertTrue(body["started"])

        warnings = body["warnings"]
        self.assertEqual(warnings[0]["kind"], "state_dir_may_be_wrong")
        self.assertEqual(warnings[0]["state_dir_name"], active_name)
        self.assertEqual(warnings[0]["active_jobs"], 1)
        self.assertEqual(warnings[0]["candidate"], child_name)
        self.assertEqual(warnings[0]["candidate_jobs"], 5)

        # Appended, not replaced: the caller must still be able to tell a
        # fresh start from a reuse.
        self.assertIn(NOTE_STARTED, body["note"])
        # ...and the remedy has to name every escape hatch, because which one
        # applies depends on what the caller was actually trying to do.
        for needle in (
            "git root",
            "cwd",
            "state_dir",
            "all_projects=true",
            "python -m puppetmaster projects",
        ):
            self.assertIn(needle, body["note"], needle)


class DiagnosticsEndpointTests(unittest.TestCase):
    """The browser surface, server side: a separate, cached, gated endpoint.

    Deliberately NOT on /api/meta: ``dashboard_identity`` reads at most 65536
    bytes under a one-second socket timeout and ``json.loads`` the result, so
    an oversized or slow body silently becomes None — which reads as "not my
    dashboard" and makes the CLI and MCP spawn duplicate servers. A filesystem
    walk behind that endpoint would risk the very bug it exists to prevent.
    """

    def _serve(self, state_dir: Path) -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            httpd = serve(
                state_dir,
                backend="sqlite",
                host="127.0.0.1",
                port=0,
                open_browser=False,
                serve_forever=False,
            )
        # addCleanup is LIFO, so server_close must be registered FIRST for
        # shutdown to run before it (same order as tests/test_dashboard_ports.py).
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    @staticmethod
    def _get(port: int, path: str) -> dict:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}") as resp:
            return {"code": resp.status, "body": json.loads(resp.read().decode())}

    def _call(self, handler, peer: str) -> str:
        """Drive one request without a socket, so the peer address is ours to
        choose (same shape as tests/test_dashboard_project_aggregate.py)."""
        sent: list = []
        instance = handler.__new__(handler)
        instance.path = "/api/diagnostics"
        instance.client_address = (peer, 0)
        instance._send = lambda code, body, content_type: sent.append((code, body))
        instance.do_GET()
        self.assertEqual([code for code, _ in sent], [200])
        return sent[0][1].decode("utf-8")

    def test_non_loopback_peer_gets_a_boolean_and_nothing_else(self) -> None:
        """--mobile makes this endpoint reachable off-loopback, so it is gated
        exactly like /api/meta: a remote peer learns *that* something looks
        wrong, never a project basename and never a job count."""
        with TemporaryDirectory() as tmp:
            with _fork_fixture(tmp, active_jobs=1, child_jobs=5) as (
                wrapper,
                _child,
                active_dir,
                child_dir,
            ):
                handler = make_handler(lambda: None, state_dir=active_dir)
                with _chdir(wrapper):
                    remote = self._call(handler, "100.64.0.7")
                    local = self._call(handler, "127.0.0.1")
                secrets = (
                    active_dir.name,
                    child_dir.name,
                    str(active_dir),
                    str(wrapper),
                )
                active_name = active_dir.name

        payload = json.loads(remote)
        # Not vacuous: there really was something to withhold.
        self.assertTrue(payload["suspect"])
        self.assertIsNone(payload["diagnosis"])
        for secret in secrets:
            self.assertNotIn(secret, remote, secret)
        self.assertNotIn(os.sep, remote)
        # ...and the loopback caller on the SAME handler does get the detail,
        # which proves the gate withheld it rather than an inert diagnosis.
        self.assertIn(active_name, local)


if __name__ == "__main__":
    unittest.main()
