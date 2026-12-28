"""Wave 3 + Slice 10: durable SQLite PRAGMAs, quick_check, and safe backup."""

from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from puppetmaster.diagnostics import run_doctor
from puppetmaster.sqlite_store import (
    SQLiteSwarmStore,
    SqliteBackupError,
)


class SqliteIntegrityAndBackupTests(unittest.TestCase):

    def test_integrity_status_warns_on_corrupt_db(self) -> None:
        with TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / ".puppetmaster"
            state_dir.mkdir()
            db_path = state_dir / "state.sqlite3"
            db_path.write_bytes(b"this is not a sqlite database at all")
            store = SQLiteSwarmStore(state_dir)
            report = store.integrity_status()
            self.assertIn(report["integrity_status"], {"warn", "unavailable"})
            self.assertNotEqual(report["quick_check"].lower(), "ok")

            checks = {
                check.name: check
                for check in run_doctor(Path(tmp), state_dir)
            }
            sqlite_check = checks["sqlite-state"]
            self.assertEqual(sqlite_check.status, "warn")
            self.assertIn("quick_check=", sqlite_check.detail)

    def test_integrity_status_unavailable_when_missing(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
            report = store.integrity_status()
            self.assertEqual(report["integrity_status"], "unavailable")
            self.assertEqual(report["quick_check"], "missing")

    def test_integrity_status_unavailable_when_locked(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            with mock.patch.object(
                store,
                "_connect_readonly",
                side_effect=sqlite3.OperationalError("database is locked"),
            ):
                report = store.integrity_status()
            self.assertEqual(report["integrity_status"], "unavailable")
            self.assertIn("locked", report["quick_check"].lower())

            locked = {
                "integrity_status": "unavailable",
                "quick_check": "locked: database is locked",
                "check_kind": "quick_check",
            }
            with mock.patch.object(
                SQLiteSwarmStore, "integrity_status", return_value=locked
            ):
                checks = {
                    check.name: check
                    for check in run_doctor(Path(tmp), store.root)
                }
            self.assertEqual(checks["sqlite-state"].status, "warn")
            self.assertIn("unavailable", checks["sqlite-state"].detail)

    def test_backup_refuses_existing_destination(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SQLiteSwarmStore(Path(tmp) / ".puppetmaster")
            store.init()
            first = store.backup_to("once.sqlite3")
            with self.assertRaises(SqliteBackupError) as ctx:
                store.backup_to(first)
            self.assertIn("already exists", str(ctx.exception).lower())

    def test_backup_refuses_path_outside_confine(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SQLiteSwarmStore(root / ".puppetmaster")
            store.init()
            outside = root / "escape.sqlite3"
            with self.assertRaises(SqliteBackupError) as ctx:
                store.backup_to(outside)
            self.assertIn("escapes confine", str(ctx.exception).lower())

if __name__ == "__main__":
    unittest.main()
