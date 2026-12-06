"""Create and verify an SQLite snapshot without stopping the writer."""
import argparse
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import date
from pathlib import Path


def backup(source: Path, destination: Path) -> None:
    if source.resolve() == destination.resolve():
        raise ValueError("Source and destination must differ")
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as file:
        temporary = Path(file.name)
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as live:
            with closing(sqlite3.connect(temporary)) as snapshot:
                live.backup(snapshot)
                if snapshot.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("Snapshot failed integrity check")
        os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def backup_daily(source: Path, day: date) -> bool:
    directory = source.parent / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    destination = directory / f"{day.isoformat()}.db"
    if destination.exists():
        return False
    try:
        backup(source, destination)
    except FileExistsError:
        return False
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    arguments = parser.parse_args()
    backup(arguments.source, arguments.destination)
    print("SQLite snapshot verified and saved")
