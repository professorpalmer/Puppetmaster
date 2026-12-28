"""The end of a command at its time limit: issues 343 and 344."""

import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import owned_command, setup_verification, win_process
from puppetmaster.adapters._streaming import run_streamed_subprocess
from puppetmaster.models import Task
from puppetmaster.owned_command import run_owned_command

_LINUX = sys.platform.startswith("linux")


def _paused_wait(seconds: float):
    """``Popen.wait`` whose first call ends as after a pause: too late, and with a timeout."""
    wait = subprocess.Popen.wait
    paused = []

    def replacement(process, timeout=None):
        if paused:
            return wait(process, timeout)
        paused.append(True)
        time.sleep(seconds)
        raise subprocess.TimeoutExpired(process.args, timeout)

    return patch.object(subprocess.Popen, "wait", replacement)


class EndedDuringAPauseTests(unittest.TestCase):
    def test_a_command_that_ended_keeps_its_exit_code(self) -> None:
        with TemporaryDirectory() as tmp, _paused_wait(3):
            code, out, _err, interrupted = run_owned_command(
                [sys.executable, "-c", "print('done'); raise SystemExit(3)"],
                cwd=tmp, env=os.environ, owner="process_ended", timeout=2,
            )
        self.assertEqual((code, out.strip(), interrupted), (3, "done", None))

    def test_a_command_that_still_runs_is_a_timeout(self) -> None:
        with TemporaryDirectory() as tmp, _paused_wait(1.5):
            _code, _out, _err, interrupted = run_owned_command(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                cwd=tmp, env=os.environ, owner="process_runs", timeout=1,
            )
        self.assertEqual(interrupted, "timeout")

    def test_an_agent_program_that_ended_keeps_its_answer(self) -> None:
        task = Task(job_id="job_1", role="explore", instruction="x")
        with TemporaryDirectory() as tmp, _paused_wait(3):
            result = run_streamed_subprocess(
                command=[sys.executable, "-c", "print('answer')"], env=None, task=task,
                sidecar_name="agent", timeout_seconds=2, cwd=tmp,
            )
        self.assertFalse(result.timed_out)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "answer"))


@unittest.skipIf(os.name == "nt", "Windows ends the job object of the command")
class DetachedChildTests(unittest.TestCase):
    _CHILD = "import sys, time\nwhile True:\n open(sys.argv[1], 'a').write('x'); time.sleep(0.05)"
    _COMMAND = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], start_new_session=True)\n"
        "time.sleep(60)"
    )

    def test_a_child_in_its_own_session_ends_with_the_time_limit(self) -> None:
        with TemporaryDirectory() as tmp:
            written = Path(tmp) / "written"
            *_, interrupted = run_owned_command(
                [sys.executable, "-c", self._COMMAND, self._CHILD, str(written)],
                cwd=tmp, env=os.environ, owner="process_detached", timeout=2,
            )
            self.assertEqual(interrupted, "timeout")
            size = written.stat().st_size
            self.assertGreater(size, 0)
            time.sleep(0.5)
            self.assertEqual(written.stat().st_size, size, "the child still writes")

    @unittest.skipUnless(_LINUX, "only Linux has /proc")
    def test_linux_needs_no_ps(self) -> None:
        env = {**os.environ, "PUPPETMASTER_PROCESS_OWNER": "process_no_ps"}
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env=env)
        try:
            with patch.object(subprocess, "run", side_effect=FileNotFoundError("ps")):
                end = time.monotonic() + 5
                while not win_process._owned_posix_pids("process_no_ps", 5) and time.monotonic() < end:
                    time.sleep(0.05)  # Between fork and exec, the child has our environment.
                self.assertEqual(win_process._owned_posix_pids("process_no_ps", 5), [process.pid])
                self.assertEqual(win_process._owned_posix_pids("process_no", 5), [])
                self.assertIn(process.pid, owned_command.descendants(os.getpid()))
            with self.assertRaises(subprocess.TimeoutExpired):
                win_process._owned_posix_pids("process_no_ps", 0)
        finally:
            process.kill()
            process.wait()

    def test_the_first_run_check_reports_a_ps_that_fails(self) -> None:
        refused = subprocess.CalledProcessError(1, "ps")
        with patch.object(setup_verification, "_owned_posix_pids", side_effect=refused):
            result = setup_verification.verify_first_run(
                setup_verification.FirstRunRequest(model="codex/gpt-5-6-sol")
            )
        self.assertFalse(result.passed)
        self.assertIn("CalledProcessError", result.reason)


@unittest.skipUnless(sys.platform == "darwin", "macOS hides the environment of its own programs")
class SystemProgramOnMacTests(unittest.TestCase):
    """The comment of 2026-12-27 on issue 343: /bin/sleep in its own session went on."""

    START = ("import subprocess,sys,time; p = subprocess.Popen(['/bin/sleep', '30'], start_new_session=True); "
             "open('pid', 'w').write(str(p.pid)); time.sleep(float(sys.argv[1]))")

    def _child_after_the_limit(self, command) -> bool:
        with TemporaryDirectory() as folder:
            result = run_owned_command(command, cwd=folder, env=dict(os.environ), owner="mac-test", timeout=2)
            pid = int((Path(folder) / "pid").read_text())
        self.assertEqual(result[3], "timeout")
        time.sleep(0.1)
        listed = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
        alive = listed.strip() == "/bin/sleep 30"
        if alive:
            os.kill(pid, 9)
        return alive

    def test_a_child_whose_parent_lives(self):
        self.assertFalse(self._child_after_the_limit([sys.executable, "-c", self.START, "30"]))

    def test_a_child_whose_parent_ended(self):
        for seconds in ("0", "0.5"):
            with self.subTest(parent_lives=seconds):
                line = f'"{sys.executable}" -c "$0" {seconds}; sleep 30'
                self.assertFalse(self._child_after_the_limit(["/bin/sh", "-c", line, self.START]))

    def test_other_processes_are_not_members(self):
        other = subprocess.Popen(["/bin/sleep", "30"])
        process = win_process.popen_owned(["/bin/sleep", "30"], start_new_session=True)
        try:
            members = process._puppetmaster_tree.members()
            self.assertEqual(list(members), [process.pid])
            win_process.cleanup_owned_process(process, "", time.monotonic() + 3)
            self.assertIsNotNone(process.poll())
            self.assertIsNone(other.poll())
        finally:
            win_process.close_owned_process(process)
            for item in (other, process):
                item.kill()
                item.wait(5)

    def test_the_watch_ends(self):
        before = {thread.name for thread in threading.enumerate()}
        run_owned_command(["/usr/bin/true"], cwd=None, env=dict(os.environ), owner="mac-test", timeout=5)
        deadline = time.monotonic() + 5
        while {t.name for t in threading.enumerate()} - before and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual({t.name for t in threading.enumerate()} - before, set())


if __name__ == "__main__":
    unittest.main()
