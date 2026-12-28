"""Regressions for the v1.24 candidate review blockers."""
import os
import subprocess
import sys
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
import test_store_contracts
from puppetmaster.cancellation import request_cancel, check_cancellation, JobCancelled
from puppetmaster.invocation import execution_scope
from puppetmaster.win_process import popen_owned, cleanup_owned_process, close_owned_process


class CandidateRepairTests(unittest.TestCase):
    stores = test_store_contracts.StoreContractTests.stores

    def test_legacy_cancel_inside_execution_scope(self):
        for store, job, task, run, ref in self.stores():
            with execution_scope(store, run, task):
                request_cancel(job.id)
                with self.assertRaises(JobCancelled):
                    check_cancellation()
            successor = replace(task, generation=task.generation + 1, lease_id="next")
            with execution_scope(store, run, successor):
                check_cancellation()

    def test_windows_assigns_before_resume_and_never_uses_pid_cleanup(self):
        process = MagicMock()
        process.poll.return_value = 0
        with patch("puppetmaster.win_process.os.name", "nt"), \
             patch("puppetmaster.win_process.WindowsJob") as job_type, \
             patch("puppetmaster.win_process.subprocess.Popen", return_value=process) as launch, \
             patch("puppetmaster.win_process._toolhelp_kill_process_tree", side_effect=AssertionError("unsafe")), \
             patch("puppetmaster.win_process._taskkill_process_tree", side_effect=AssertionError("unsafe")):
            self.assertIs(popen_owned(["test"]), process)
            self.assertTrue(launch.call_args.kwargs["creationflags"] & 4)
            job_type.return_value.assign_and_resume.assert_called_once_with(process)
            cleanup_owned_process(process, "nonce", time.monotonic() + 1)
            job_type.return_value.terminate.assert_called_once()
            close_owned_process(process)
            job_type.return_value.close.assert_called_once()

    def test_windows_native_api_order_and_handle_width(self):
        import ctypes
        from puppetmaster.win_process import WindowsJob
        api, native = MagicMock(), MagicMock()
        api.CreateJobObjectW.return_value = 2 ** 40
        api.AssignProcessToJobObject.return_value = 1
        native.NtResumeProcess.return_value = 0
        sequence = MagicMock()
        sequence.attach_mock(api.AssignProcessToJobObject, "assign")
        sequence.attach_mock(native.NtResumeProcess, "resume")
        with patch.object(ctypes, "WinDLL", create=True, side_effect=[api, native]):
            job = WindowsJob()
            process = MagicMock(_handle=2 ** 41)
            job.assign_and_resume(process)
            self.assertEqual([c[0] for c in sequence.mock_calls], ["assign", "resume"])
            api.AssignProcessToJobObject.assert_called_once_with(2 ** 40, 2 ** 41)
            self.assertIs(api.CreateJobObjectW.restype, ctypes.c_void_p)
            api.SetInformationJobObject.assert_called_once()
            job.terminate()
            job.close()
            job.close()
            api.CloseHandle.assert_called_once_with(2 ** 40)

    def test_windows_assignment_failure_kills_suspended_handle(self):
        process = MagicMock()
        with patch("puppetmaster.win_process.os.name", "nt"), \
             patch("puppetmaster.win_process.WindowsJob") as job_type, \
             patch("puppetmaster.win_process.subprocess.Popen", return_value=process):
            job_type.return_value.assign_and_resume.side_effect = OSError("denied")
            with self.assertRaises(OSError):
                popen_owned(["test"])
            process.kill.assert_called_once()
            job_type.return_value.close.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "native Windows required")
    def test_native_windows_descendant_dies_after_leader_exit(self):
        child = "import time; time.sleep(60)"
        parent = "import subprocess,sys; subprocess.Popen([sys.executable,'-c'," + repr(child) + "]); print('ready',flush=True)"
        process = popen_owned([sys.executable, "-c", parent], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), "ready")
            process.wait(timeout=10)
            cleanup_owned_process(process, "nonce", time.monotonic() + 3)
            import threading
            output = []
            reader = threading.Thread(target=lambda: output.append(process.stdout.read()), daemon=True)
            reader.start()
            reader.join(timeout=5)
            self.assertFalse(reader.is_alive(), "descendant still holds inherited stdout")
            self.assertEqual(output, [""])
        finally:
            close_owned_process(process)
            process.stdout.close()
