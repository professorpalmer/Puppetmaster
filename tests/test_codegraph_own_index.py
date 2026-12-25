"""A repository uses its own CodeGraph index only, and no search outlives its owner."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from puppetmaster import codegraph, codegraph_index_runner, codegraph_warm, mcp_server
from puppetmaster.owned_command import start_tied
from tests.test_codegraph_process_group import SHIM, _alive
from tests.test_codegraph_warm import FAKE_TOOLS, NODE, _fake_install

ROOT = Path(__file__).resolve().parents[1]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


def _index(folder: Path, *, database: bool = True) -> None:
    (folder / ".codegraph").mkdir(parents=True, exist_ok=True)
    (folder / ".codegraph" / "config.json").write_text("{}")
    if database:
        (folder / ".codegraph" / "codegraph.db").write_text("db")


class OwnIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.projects = Path(tmp.name).resolve() / "projects"
        self.repo = self.projects / "repo"
        self.repo.mkdir(parents=True)
        _git(self.repo, "init", "-q")
        _index(self.repo, database=False)

    def test_an_index_above_the_repository_is_not_used(self) -> None:
        _index(self.projects)
        self.assertEqual(codegraph.foreign_index_root(self.repo), self.projects)
        self.assertFalse(codegraph.codegraph_initialized(self.repo))
        self.assertEqual(codegraph.codegraph_freshness(self.repo).state, "uninitialized")
        with mock.patch.object(codegraph, "_run_cli") as run, \
                mock.patch.object(codegraph_warm, "explore") as explore, \
                mock.patch.object(codegraph_warm, "prewarm") as prewarm, \
                mock.patch.object(codegraph, "codegraph_available", return_value=True), \
                mock.patch.object(codegraph, "ensure_codegraph_provisioned", return_value=True):
            self.assertIsNone(codegraph.codegraph_context("find it", self.repo))
            self.assertFalse(codegraph.prewarm_codegraph_context(self.repo))
            for result in (codegraph.codegraph_query("x", self.repo), codegraph.codegraph_status_command(self.repo),
                           codegraph.run_codegraph_cli(["index"], self.repo)):
                self.assertEqual((result["ok"], result["error"]), (False, codegraph.CODEGRAPH_NOT_INITIALIZED_HINT))
        for call in (run, explore, prewarm):
            call.assert_not_called()

    def test_the_index_verb_does_not_index_the_folder_above(self) -> None:
        _index(self.projects)
        with mock.patch.object(codegraph_index_runner.subprocess, "run") as run:
            self.assertEqual(codegraph_index_runner.main([str(self.repo), str(self.projects / "lock")]), 2)
        run.assert_not_called()
        with mock.patch.object(mcp_server, "codegraph_available", return_value=True), \
                mock.patch.object(mcp_server, "_spawn_codegraph_indexer") as spawn:
            self.assertTrue(mcp_server.run_codegraph_index({"cwd": str(self.repo)})["isError"])
        spawn.assert_not_called()

    def test_the_index_at_the_git_root_is_valid_for_a_folder_below(self) -> None:
        _index(self.projects)
        _index(self.repo)
        _index(self.repo / "sub", database=False)
        self.assertTrue(codegraph.codegraph_initialized(self.repo))
        self.assertTrue(codegraph.codegraph_initialized(self.repo / "sub"))

    def test_an_index_in_a_folder_below_the_git_root_is_fresh_until_that_folder_changes(self) -> None:
        inside, outside = self.repo / "pkg" / "a.py", self.repo / "top.py"
        for path in (inside, outside):
            path.parent.mkdir(exist_ok=True)
            path.write_text("x")
            os.utime(path, (1_000_000_000, 1_000_000_000))
        _index(self.repo / "pkg")
        self.assertEqual(codegraph.codegraph_freshness(self.repo / "pkg").state, "fresh")
        later = time.time() + 1000
        os.utime(outside, (later, later))
        self.assertEqual(codegraph.codegraph_freshness(self.repo / "pkg").state, "fresh")
        os.utime(inside, (later, later))
        self.assertEqual(codegraph.codegraph_freshness(self.repo / "pkg").changed_sample, ["pkg/a.py"])

    def test_a_repaired_old_install_gets_the_spelling_that_it_knows(self) -> None:
        _index(self.repo)
        abi = {"ok": False, "stderr": "better_sqlite3.node was compiled against a different Node.js version "
                                      "using NODE_MODULE_VERSION 127"}
        replies = [{"ok": False, "stderr": "error: unknown command 'query'"}, abi, {"ok": True}]
        with mock.patch.object(codegraph, "ensure_codegraph_provisioned", return_value=True), \
                mock.patch.object(codegraph, "_attempt_codegraph_autoheal", return_value={"ok": True}), \
                mock.patch.object(codegraph, "_run_codegraph_once", side_effect=replies) as once:
            self.assertTrue(codegraph.run_codegraph_cli(["search", "x"], self.repo)["ok"])
        self.assertEqual([call.args[0][0] for call in once.call_args_list], ["query", "search", "search"])

    def test_a_folder_outside_git_uses_the_index_above(self) -> None:
        _index(self.projects)
        _index(self.projects / "plain", database=False)
        self.assertTrue(codegraph.codegraph_initialized(self.projects / "plain"))

    def test_a_repository_with_no_index_above_it_is_not_changed(self) -> None:
        self.assertTrue(codegraph.codegraph_initialized(self.repo))

    def test_a_linked_worktree_in_the_main_checkout_uses_the_index_of_its_repository(self) -> None:
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "x")
        linked = self.repo / "trees" / "one"
        _git(self.repo, "worktree", "add", "-q", str(linked))
        _index(self.repo)
        self.assertTrue(codegraph.codegraph_initialized(linked))
        _index(self.repo / "trees")
        self.assertEqual(codegraph.foreign_index_root(linked), self.repo / "trees")


@unittest.skipIf(os.name == "nt", "on Windows the job object of the worker ends its commands")
class TiedCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _gone(self, pid: int) -> bool:
        deadline = time.monotonic() + 10
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        if not _alive(pid):
            return True
        os.kill(pid, signal.SIGKILL)  # The test fails, and leaves nothing.
        return False

    def _pid_after_the_owner_is_killed(self, code: str, *args: str) -> int:
        """Run ``code``, which starts a command that writes its pid, and kill it there."""
        pid_file = self.tmp / "pid"
        owner = subprocess.Popen([sys.executable, "-c", code, str(pid_file), *args], cwd=ROOT)
        try:
            deadline = time.monotonic() + 30
            while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < deadline:
                time.sleep(0.05)
            pid = int(pid_file.read_text())
            self.assertTrue(_alive(pid))
        finally:
            owner.send_signal(signal.SIGKILL)
            owner.wait()
        return pid

    def test_a_killed_owner_leaves_no_command(self) -> None:
        pid = self._pid_after_the_owner_is_killed(
            "import sys; from puppetmaster import codegraph\n"
            f"codegraph._run_cli([sys.executable, '-c', {SHIM!r}, sys.argv[1]], capture_output=True, timeout=100)")
        self.assertTrue(self._gone(pid), "the child of the shim outlived the killed owner")

    @unittest.skipUnless(NODE, "requires node")
    def test_a_warm_search_that_blocks_node_ends_with_its_owner_and_at_its_timeout(self) -> None:
        invocation = _fake_install(self.tmp)
        tools = next(self.tmp.rglob("tools.js"))
        tools.write_text(FAKE_TOOLS.replace(
            "async execute(name, args) {",
            "async execute(name, args) { require('fs').writeFileSync(args.query, `${process.pid}`); for (;;) {}"))
        _index(self.tmp / "repo")
        call = "import sys; from puppetmaster import codegraph_warm\n" \
               "codegraph_warm.explore(sys.argv[2:4], sys.argv[4], sys.argv[1], 5, 100)"
        pid = self._pid_after_the_owner_is_killed(call, *invocation, str(self.tmp / "repo"))
        self.assertTrue(self._gone(pid), "the search outlived the killed owner")

        (self.tmp / "pid").unlink()
        with self.assertRaises(codegraph_warm.Unavailable):
            codegraph_warm.explore(invocation, str(self.tmp / "repo"), str(self.tmp / "pid"), 5, 1)
        self.assertTrue(self._gone(int((self.tmp / "pid").read_text())), "the search outlived its timeout")

    def test_a_tied_command_behaves_as_a_plain_one(self) -> None:
        code = "import sys; print(sys.stdin.read().upper(), sys.argv[1:]); sys.exit(7)"
        process = start_tied([sys.executable, "-c", code, "a b", "$HOME", ""],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(process.communicate("in", timeout=30), ("IN ['a b', '$HOME', '']\n", ""))
        self.assertEqual(process.returncode, 7)
        script = next(arg for arg in process.args if "/dev/fd/" in arg)
        no_pipe = subprocess.run(["/bin/sh", "-c", script, "sh", "99", sys.executable, "-c", code, "x"],
                                 input="in", capture_output=True, text=True, timeout=30)
        self.assertEqual((no_pipe.stdout, no_pipe.returncode), ("IN ['x']\n", 7))
        with self.assertRaises(FileNotFoundError):
            start_tied(["no-such-command-here"])
        for signum in (signal.SIGKILL, signal.SIGTERM):
            self.assertEqual(start_tied(["/bin/sh", "-c", f"kill -{int(signum)} $$"]).wait(30), -signum)
        local = self.tmp / "local.sh"
        local.write_text("#!/bin/sh\nexit 4\n")
        local.chmod(0o755)
        self.assertEqual(start_tied(["./local.sh"], cwd=str(self.tmp)).wait(30), 4)

    def test_the_guard_adds_nothing_to_the_stderr_of_a_command_that_a_signal_ends(self) -> None:
        script = next(arg for arg in start_tied(["true"]).args if "/dev/fd/" in arg)
        renumber = "import os, sys; os.dup2(int(sys.argv[1]), int(sys.argv[2])); os.execv(sys.argv[3], sys.argv[3:])"
        for shell in filter(os.path.exists, ("/bin/sh", "/bin/bash", "/bin/dash")):
            for signum in (signal.SIGKILL, signal.SIGTERM, signal.SIGSEGV):
                for number in (3, 9, 20):  # The guard itself uses 3, and the pipe can have that number.
                    with self.subTest(shell=shell, signum=signum, number=number):
                        read_end, write_end = os.pipe()
                        self.addCleanup(os.close, write_end)
                        self.addCleanup(os.close, read_end)
                        done = subprocess.run(
                            [sys.executable, "-c", renumber, str(read_end), str(number),
                             shell, "-c", script, "sh", str(number),
                             "/bin/sh", "-c", f"echo one >&2; echo two >&2; kill -{int(signum)} $$"],
                            pass_fds=(read_end,), start_new_session=True, capture_output=True, text=True, timeout=30)
                        self.assertEqual((done.stderr, done.returncode), ("one\ntwo\n", -signum))

    def test_a_tied_command_runs_with_a_closed_stderr(self) -> None:
        code = "import os, sys; os.close(2); from puppetmaster.owned_command import start_tied\n" \
               "sys.exit(start_tied(['/bin/sh', '-c', 'exit 5']).wait(30))"
        self.assertEqual(subprocess.run([sys.executable, "-c", code], cwd=ROOT, timeout=60).returncode, 5)

    def test_a_normal_end_leaves_a_background_process_of_the_command_alone(self) -> None:
        done = codegraph._run_cli(["/bin/sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"],
                                  capture_output=True, text=True, timeout=30)
        pid = int(done.stdout)
        try:
            time.sleep(0.3)
            self.assertTrue(_alive(pid))
        finally:
            os.kill(pid, signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
