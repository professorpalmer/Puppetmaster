"""Win32 calls go through one typed kernel32 binding."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

PACKAGE = Path(__file__).resolve().parent.parent / "puppetmaster"


class Win32BindingTests(unittest.TestCase):

    @unittest.skipUnless(os.name == "nt", "Win32 liveness probe")
    def test_pid_alive_windows(self):
        from puppetmaster.win_process import pid_alive_windows
        self.assertTrue(pid_alive_windows(os.getpid()))
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.assertFalse(pid_alive_windows(child.pid))


if __name__ == "__main__":
    unittest.main()
