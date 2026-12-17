import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path

from ops.sqlite_backup import backup, backup_daily
from ops.verify_restore import restore_drill, verify


class SQLiteBackupTests(unittest.TestCase):
    def test_snapshot_includes_committed_wal_and_preserves_existing_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "live.db"
            destination = Path(directory) / "backup.db"
            with closing(sqlite3.connect(source)) as live:
                live.execute("PRAGMA journal_mode=WAL")
                live.execute("CREATE TABLE sample (value INTEGER)")
                live.execute("INSERT INTO sample VALUES (42)")
                live.commit()
                backup(source, destination)
                with self.assertRaises(FileExistsError):
                    backup(source, destination)
            with closing(sqlite3.connect(destination)) as restored:
                self.assertEqual(restored.execute("SELECT value FROM sample").fetchall(), [(42,)])

    def test_missing_source_does_not_create_database(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "missing.db"
            destination = Path(directory) / "backup.db"
            with self.assertRaises(sqlite3.OperationalError):
                backup(source, destination)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_daily_backup_does_not_replace_existing_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "live.db"
            day = date(2026, 12, 6)
            with closing(sqlite3.connect(source)) as live:
                live.execute("CREATE TABLE sample (value INTEGER)")
                live.execute("INSERT INTO sample VALUES (1)")
                live.commit()
                self.assertTrue(backup_daily(source, day))
                live.execute("INSERT INTO sample VALUES (2)")
                live.commit()
                self.assertFalse(backup_daily(source, day))
            with closing(sqlite3.connect(source.parent / "backups" / "2026-12-06.db")) as snapshot:
                self.assertEqual(snapshot.execute("SELECT value FROM sample").fetchall(), [(1,)])



class SQLiteRestoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.source = Path(self.directory.name) / "backup.db"
        with closing(sqlite3.connect(self.source)) as db:
            for table in ("subscriptions", "payments", "trial_claims", "payment_issuance"):
                db.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY, value TEXT)')
                db.execute(f'INSERT INTO "{table}" VALUES (?, ?)', (1, "sample\x00value"))
            # Include operational tables outside the reported count summary.
            db.execute("CREATE TABLE other (value BLOB)")
            db.execute("INSERT INTO other VALUES (?)", (b"test\x00blob",))
            db.commit()

    def test_drill_restores_frozen_snapshot_without_changing_source(self):
        before = self.source.read_bytes()
        self.assertEqual(restore_drill(self.source),
                         dict(subscriptions=1, payments=1, trial_claims=1, payment_issuance=1))
        self.assertEqual(self.source.read_bytes(), before)

    def test_equal_counts_do_not_hide_changed_values_after_a_nul(self):
        restored = self.source.with_name("restored.db")
        backup(self.source, restored)
        with closing(sqlite3.connect(restored)) as db:
            db.execute("UPDATE payments SET value=?", ("sample\x00changed",))
            db.commit()
        with self.assertRaisesRegex(ValueError, "databases differ"):
            verify(self.source, restored)

    def test_drill_rejects_corrupt_snapshot(self):
        self.source.write_bytes(b"not a database")
        with self.assertRaises(sqlite3.DatabaseError):
            restore_drill(self.source)

    def test_drill_rejects_missing_snapshot_without_creating_it(self):
        snapshot = self.source.with_name("missing.db")
        with self.assertRaises(sqlite3.OperationalError):
            restore_drill(snapshot)
        self.assertFalse(snapshot.exists())

    def test_comparison_rejects_using_one_path_as_both_inputs(self):
        with self.assertRaisesRegex(ValueError, "different files"):
            verify(self.source, self.source)
