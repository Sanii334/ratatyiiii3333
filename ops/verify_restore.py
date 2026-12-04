"""Verify a restored production database without printing customer records."""
import argparse
import sqlite3
from contextlib import closing
from pathlib import Path


def verify(path: Path) -> dict[str, int]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite failed integrity check")
        subscriptions = db.execute("SELECT count(*) FROM subscriptions").fetchone()[0]
        payments = db.execute("SELECT count(*) FROM payments").fetchone()[0]
        trial_claims = db.execute("SELECT count(*) FROM trial_claims").fetchone()[0]
        payment_issuance = db.execute("SELECT count(*) FROM payment_issuance").fetchone()[0]
        return dict(subscriptions=subscriptions, payments=payments,
                    trial_claims=trial_claims, payment_issuance=payment_issuance)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("restored", type=Path, nargs="?")
    args = parser.parse_args()
    try:
        counts = verify(args.source)
        if args.restored and verify(args.restored) != counts:
            raise ValueError("Source and restored row counts differ")
    except (sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"SQLite verification failed: {exc}\n")
    print("SQLite integrity verified.", counts)
