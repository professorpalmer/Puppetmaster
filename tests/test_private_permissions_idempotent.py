"""Permission enforcement must not invalidate an unchanged readonly source."""
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

from puppetmaster import fs_permissions


class PrivatePermissionsTests(unittest.TestCase):

    @unittest.skipUnless(fs_permissions.supports_posix_modes(), 'POSIX permissions')
    def test_incorrect_modes_are_still_restricted(self):
        with TemporaryDirectory() as root:
            directory = Path(root)
            path = directory / 'file'
            path.touch()
            directory.chmod(0o755)
            path.chmod(0o644)
            fs_permissions.chmod_private_dir(directory)
            fs_permissions.chmod_private_file(path)
            self.assertEqual(directory.stat().st_mode & 0o7777, 0o700)
            self.assertEqual(path.stat().st_mode & 0o7777, 0o600)
