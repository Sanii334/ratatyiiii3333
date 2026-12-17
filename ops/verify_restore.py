"""Verify a SQLite restore without displaying private database contents."""
import argparse
import hashlib
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from ops.sqlite_backup import backup

_COUNT_TABLES = ("subscriptions", "payments", "trial_claims", "payment_issuance")


@contextmanager
def _open_verified(path: Path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite failed integrity check")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("SQLite failed foreign-key check")
        yield db


def _counts(db: sqlite3.Connection) -> dict[str, int]:
    queries = ("SELECT count(*) FROM subscriptions", "SELECT count(*) FROM payments",
               "SELECT count(*) FROM trial_claims", "SELECT count(*) FROM payment_issuance")
    return {name: db.execute(query).fetchone()[0] for name, query in zip(_COUNT_TABLES, queries)}


def _fingerprint(db: sqlite3.Connection) -> bytes:
    digest = hashlib.sha256()
    for pragma in ("PRAGMA user_version", "PRAGMA application_id"):
        digest.update(repr(db.execute(pragma).fetchone()).encode("utf-8"))
    schema = db.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema"
                        " ORDER BY type, name COLLATE BINARY").fetchall()
    digest.update(repr(schema).encode("utf-8"))
    for object_type, name, _, _ in schema:
        if object_type != "table":
            continue
        quoted = name.replace('"', '""')
        digest.update(repr(name).encode("utf-8"))
        # Hash types and values, including blobs, NULLs and embedded NULs.
        # Sort fixed-size hashes to compare row multisets rather than scan order.
        statement = f'SELECT * FROM "{quoted}"'  # nosec B608: escaped SQLite identifier
        rows = sorted(hashlib.sha256(repr(row).encode("utf-8")).digest()
                      for row in db.execute(statement))
        digest.update(len(rows).to_bytes(8, "big"))
        for row in rows:
            digest.update(row)
    return digest.digest()


def verify(path: Path, restored: Path | None = None) -> dict[str, int]:
    with _open_verified(path) as source:
        counts = _counts(source)
        if restored is not None:
            if path.samefile(restored):
                raise ValueError("Source and restored database must be different files")
            with _open_verified(restored) as copy:
                if _counts(copy) != counts or _fingerprint(source) != _fingerprint(copy):
                    raise ValueError("Source and restored databases differ")
        return counts


def restore_drill(snapshot: Path) -> dict[str, int]:
    """Exercise restoring to a new, disposable database without starting the bot."""
    with tempfile.TemporaryDirectory(prefix="vozduh-restore-") as directory:
        restored = Path(directory) / "restored.db"
        backup(snapshot, restored)
        return verify(snapshot, restored)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("restored", type=Path, nargs="?")
    parser.add_argument("--drill", action="store_true",
                        help="Restore a frozen snapshot to a private temporary database and compare it")
    args = parser.parse_args()
    if args.drill and args.restored is not None:
        parser.error("--drill and a restored path are mutually exclusive")
    try:
        counts = restore_drill(args.source) if args.drill else verify(args.source, args.restored)
    except (sqlite3.Error, OSError, ValueError):
        parser.exit(1, "SQLite verification failed (unreadable, inconsistent or different databases)\n")
    print("SQLite restore verified." if args.drill or args.restored else "SQLite integrity verified.",
          counts)
