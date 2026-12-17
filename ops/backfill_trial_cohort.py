"""Add missed, expired historical trial holders to the existing one-time campaign."""
import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time, time_ns

from ops.sqlite_backup import backup


CANDIDATES = """
SELECT t.user_id
FROM trial_claims t JOIN subscriptions s USING(user_id)
WHERE t.user_id > 0 AND t.user_id != :owner AND t.status = 'claimed'
  AND CASE WHEN t.claimed_at <> '' AND t.claimed_at NOT GLOB '*[^0-9]*'
           THEN CAST(t.claimed_at AS INTEGER) ELSE unixepoch(t.claimed_at) END
      BETWEEN 1 AND :cutoff
  AND NULLIF(TRIM(s.vpn_client_id), '') IS NOT NULL
  AND CASE WHEN s.expires_at <> '' AND s.expires_at NOT GLOB '*[^0-9]*'
           THEN CAST(s.expires_at AS INTEGER) ELSE unixepoch(s.expires_at) END
      BETWEEN 1 AND :cutoff
  AND NOT EXISTS (SELECT 1 FROM trial_campaign_members m WHERE m.user_id = t.user_id)
  AND NOT EXISTS (SELECT 1 FROM payment_issuance i WHERE i.user_id = t.user_id)
  AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.user_id = t.user_id
                  AND p.status IN ('confirmed','processing','issued','chargebacked'))
  AND NOT EXISTS (SELECT 1 FROM service_entitlements e WHERE e.user_id = t.user_id
                  AND e.expires_at > :now)
"""


def backfill(path: Path, *, owner: int, cutoff: int, now: int, expected: int | None = None) -> int:
    """Count without writes, or apply an explicitly approved count in one transaction."""
    if not 0 < cutoff <= now or owner <= 0 or (expected is not None and expected < 0):
        raise ValueError("Invalid owner, cutoff or expected count")
    mode = "ro" if expected is None else "rw"
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=5)) as db, db:
        db.execute("BEGIN" if expected is None else "BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM trial_campaign WHERE singleton=1").fetchone() is None:
            raise ValueError("No existing frozen campaign")
        params = {"owner": owner, "cutoff": cutoff, "now": now}
        count, = db.execute(f"SELECT COUNT(*) FROM ({CANDIDATES})", params).fetchone()
        if expected is not None:
            if count != expected:
                raise ValueError(f"Expected {expected} candidates, found {count}; no changes")
            inserted = db.execute("INSERT INTO trial_campaign_members(user_id) " + CANDIDATES, params)
            if inserted.rowcount != count:
                raise RuntimeError("Campaign insertion count changed")
        return count


def run_configured(path: Path, *, now: int) -> int:
    """Optional startup operation. Back up before changing campaign membership."""
    cutoff_text = os.getenv("TRIAL_COHORT_RELAUNCH_CUTOFF", "").strip()
    if not cutoff_text:
        return 0
    cutoff = int(cutoff_text)
    owner = int(os.getenv("LTE_ADMIN_CHAT_ID", ""))
    expected = int(os.getenv("TRIAL_COHORT_RELAUNCH_EXPECTED", ""))
    if expected <= 0:
        raise ValueError("Expected a positive explicitly approved count")
    current = backfill(path, owner=owner, cutoff=cutoff, now=now)
    if not current:
        return 0
    if current != expected:
        raise ValueError("Campaign backlog no longer matches the approved count")
    folder = path.resolve().parent / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    backup(path, folder / f"trial-cohort-{cutoff}-{time_ns()}.db")
    return backfill(path, owner=owner, cutoff=cutoff, now=now, expected=expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--cutoff", type=int, required=True, help="Fixed UTC Unix timestamp of the relaunch")
    parser.add_argument("--owner-id", type=int, default=os.getenv("LTE_ADMIN_CHAT_ID"))
    parser.add_argument("--apply-expected-count", type=int, help="Apply only if the current count matches")
    options = parser.parse_args()
    try:
        count = backfill(options.database, owner=options.owner_id or 0, cutoff=options.cutoff,
                         now=int(time()), expected=options.apply_expected_count)
    except (ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
    print(("Dry run; eligible omitted members" if options.apply_expected_count is None
           else "Inserted campaign members") + f": {count}")


if __name__ == "__main__":
    main()
