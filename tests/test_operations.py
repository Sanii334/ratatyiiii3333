import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from ops.sqlite_backup import backup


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
