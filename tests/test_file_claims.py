"""Hermetic coverage for durable cooperative file claims."""
from __future__ import annotations

import os
import multiprocessing
from pathlib import Path
import subprocess
import tempfile
import unittest

from puppetmaster.file_claims import (
    FileClaimConflict,
    FileClaimRegistry,
)


class FileClaimRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "repo"
        self.root.mkdir()
        self._git(self.root, "init")
        self._git(self.root, "config", "user.email", "tests@example.invalid")
        self._git(self.root, "config", "user.name", "Tests")
        (self.root / "tracked.txt").write_text("base", encoding="utf-8")
        self._git(self.root, "add", "tracked.txt")
        self._git(self.root, "commit", "-m", "base")
        self.now = 1_700_000_000.0
        self.registry = FileClaimRegistry(Path(self.tempdir.name) / "claims.sqlite3", clock=lambda: self.now)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    @staticmethod
    def _git(directory: Path, *args: str) -> str:
        command = ["git", "-C", str(directory)]
        if args and args[0] == "init":
            command.extend(["-c", "init.defaultBranch=main"])
        command.extend(args)
        return subprocess.check_output(command, text=True, stderr=subprocess.DEVNULL).strip()

    def test_conflict_renew_and_expiry_use_last_renewal(self) -> None:
        claim = self.registry.acquire(self.root, "tracked.txt", "worker-a", 10)
        with self.assertRaises(FileClaimConflict):
            self.registry.acquire(self.root, "tracked.txt", "worker-b", 10)
        self.now += 9
        self.assertTrue(self.registry.renew(self.root, "tracked.txt", claim.claim_id))
        self.now += 9
        with self.assertRaises(FileClaimConflict):
            self.registry.acquire(self.root, "tracked.txt", "worker-b", 10)
        self.now += 2
        replacement = self.registry.acquire(self.root, "tracked.txt", "worker-b", 10)
        self.assertNotEqual(claim.claim_id, replacement.claim_id)
        self.assertFalse(self.registry.release(self.root, "tracked.txt", claim.claim_id))
        self.assertEqual(["acquired", "expired", "acquired"],
                         [record.event for record in self.registry.audit_records()])

    def test_directory_claims_overlap_only_at_path_boundaries(self) -> None:
        directory = self.registry.acquire(self.root, "src", "worker-a", 60)
        with self.assertRaises(FileClaimConflict):
            self.registry.acquire(self.root, "src/file", "worker-b", 60)
        with self.assertRaises(FileClaimConflict):
            self.registry.acquire(self.root, "src", "worker-b", 60)
        self.registry.acquire(self.root, "src2/file", "worker-b", 60)
        self.assertTrue(self.registry.release(self.root, "src", directory.claim_id))

    def test_force_steals_all_overlapping_claims_then_acquires_exact_paths(self) -> None:
        parent = self.registry.acquire(self.root, "src", "worker-a", 60)
        sibling = self.registry.acquire(self.root, "src2", "worker-c", 60)
        replacement = self.registry.acquire_many(
            self.root, ["src/file", "src2/file"], "worker-b", 60, force=True
        )
        self.assertEqual(["src/file", "src2/file"], [claim.path for claim in replacement])
        self.assertFalse(self.registry.renew(self.root, "src", parent.claim_id))
        self.assertFalse(self.registry.renew(self.root, "src2", sibling.claim_id))
        stolen = [record for record in self.registry.audit_records() if record.event == "stolen"]
        self.assertEqual({"worker-a", "worker-c"}, {record.old_owner for record in stolen})

    def test_symlink_escape_is_rejected(self) -> None:
        outside = Path(self.tempdir.name) / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        alias = self.root / "escape.txt"
        try:
            alias.symlink_to(outside)
        except (NotImplementedError, OSError):
            self.skipTest("symlinks unavailable")
        with self.assertRaisesRegex(ValueError, "escapes"):
            self.registry.acquire(self.root, "escape.txt", "worker-a", 60)


def _competing_claim(db_path: str, repo: str, owner: str, result: object) -> None:
    registry = FileClaimRegistry(db_path)
    try:
        registry.acquire(repo, "race.txt", owner, 60)
    except FileClaimConflict:
        result.put(False)
    else:
        result.put(True)


class FileClaimProcessTests(unittest.TestCase):
    def test_concurrent_processes_exactly_one_wins(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            subprocess.check_call(["git", "-C", str(root), "-c", "init.defaultBranch=main", "init"], stderr=subprocess.DEVNULL)
            db = str(Path(directory) / "claims.sqlite3")
            context = multiprocessing.get_context("spawn")
            results = context.Queue()
            workers = [context.Process(target=_competing_claim,
                                       args=(db, str(root), "worker-%d" % i, results)) for i in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(10)
            self.assertTrue(all(worker.exitcode == 0 for worker in workers))
            self.assertEqual([True], [value for value in (results.get(), results.get()) if value])


if __name__ == "__main__":
    unittest.main()


class ReusedOwnerPidTests(unittest.TestCase):
    """A managed claim whose owner died while its pid went to another process
    must not block edit admission or a review wait (it waited the full 900 s)."""

    def setUp(self) -> None:
        import sys

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.registry = FileClaimRegistry(Path(tmp.name) / "claims.sqlite3")
        self.other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(self.other.wait)
        self.addCleanup(self.other.kill)

    def claim(self, identity):
        return self.registry.acquire(self.repo, "a.py", "worker-dead", 600, managed=True,
                                     owner_pid=self.other.pid, owner_start_identity=identity)

    def test_a_reused_owner_pid_does_not_hold_the_claim(self) -> None:
        self.claim("an-earlier-process")
        self.assertEqual(self.registry.live_writers(self.repo, ["a.py"]), [])
        self.registry.acquire(self.repo, "a.py", "worker-new", 600)

    def test_the_recorded_owner_holds_the_claim(self) -> None:
        from puppetmaster.file_claims import process_start_identity

        identity = process_start_identity(self.other.pid)
        self.assertIsNotNone(identity)
        self.claim(identity)
        self.assertEqual([owner for _, owner in self.registry.live_writers(self.repo, ["a.py"])],
                         ["worker-dead"])
        with self.assertRaises(FileClaimConflict):
            self.registry.acquire(self.repo, "a.py", "worker-new", 600)


class DeadOwnerTests(unittest.TestCase):
    """A worker that dies without release (SIGKILL, crash, reboot) left a
    managed claim that blocked every later writer of the path forever."""

    def test_a_dead_owner_claim_is_released_and_audited(self) -> None:
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            registry = FileClaimRegistry(Path(tmp) / "claims.sqlite3")
            dead = subprocess.Popen([sys.executable, "-c", "pass"])
            dead.wait()
            registry.acquire_many(repo, ["."], "worker-dead", 2.0, managed=True, owner_pid=dead.pid)
            self.assertEqual(registry.live_writers(repo, ["a.py"]), [])
            claim = registry.acquire(repo, "a.py", "worker-next", 2.0, managed=True, owner_pid=os.getpid())
            self.assertEqual(claim.owner, "worker-next")
            events = [(r.event, r.old_owner) for r in registry.audit_records()]
            self.assertIn(("owner_dead", "worker-dead"), events)
