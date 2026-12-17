import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ops.backfill_trial_cohort import backfill, run_configured


class TrialCohortBackfill(unittest.TestCase):
    def test_fixed_cutoff_and_protections_preserve_existing_members(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data.db"
            cutoff = 1760000000
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("""
                    CREATE TABLE trial_campaign(singleton INTEGER PRIMARY KEY);
                    INSERT INTO trial_campaign VALUES(1);
                    CREATE TABLE trial_campaign_members(user_id INTEGER PRIMARY KEY,
                        target_expiry INTEGER, activated_at INTEGER, mail_claimed_at INTEGER);
                    CREATE TABLE trial_claims(user_id INTEGER PRIMARY KEY, status TEXT, claimed_at TEXT);
                    CREATE TABLE subscriptions(user_id INTEGER PRIMARY KEY, expires_at TEXT, vpn_client_id TEXT);
                    CREATE TABLE payments(user_id INTEGER, status TEXT);
                    CREATE TABLE payment_issuance(user_id INTEGER);
                    CREATE TABLE service_entitlements(user_id INTEGER, expires_at INTEGER);
                """)
                for user in range(1, 12):
                    db.execute("INSERT INTO trial_claims VALUES(?, 'claimed', datetime(?, 'unixepoch'))",
                               (user, cutoff + 1 if user == 3 else cutoff - 100))
                    db.execute("INSERT INTO subscriptions VALUES(?, ?, 'fixture')",
                               (user, str(cutoff + 1 if user == 6 else cutoff - 10)))
                db.execute("INSERT INTO trial_campaign_members VALUES(2, 5, 6, 7)")
                db.execute("INSERT INTO payments VALUES(4, 'confirmed')")
                db.execute("INSERT INTO payment_issuance VALUES(5)")
                db.execute("INSERT INTO service_entitlements VALUES(7, ?)", (cutoff + 120,))
                db.execute("UPDATE subscriptions SET expires_at='not-a-date' WHERE user_id=9")
                db.execute("UPDATE subscriptions SET expires_at='' WHERE user_id=10")
                db.execute("UPDATE trial_claims SET claimed_at='' WHERE user_id=11")
                db.execute("UPDATE trial_claims SET claimed_at=? WHERE user_id=1", (str(cutoff - 100),))

            options = dict(owner=8, cutoff=cutoff, now=cutoff + 60)
            self.assertEqual(backfill(path, **options), 1)
            with self.assertRaises(ValueError):
                backfill(path, expected=2, **options)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT * FROM trial_campaign_members").fetchall(), [(2, 5, 6, 7)])
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(run_configured(path, now=cutoff + 60), 0)
            env = {"TRIAL_COHORT_RELAUNCH_CUTOFF": str(cutoff),
                   "TRIAL_COHORT_RELAUNCH_EXPECTED": "1", "LTE_ADMIN_CHAT_ID": "8"}
            with patch.dict(os.environ, env, clear=True):
                with patch("ops.backfill_trial_cohort.backup", side_effect=OSError("backup failed")):
                    with self.assertRaises(OSError):
                        run_configured(path, now=cutoff + 60)
                self.assertEqual(backfill(path, **options), 1)
                self.assertEqual(run_configured(path, now=cutoff + 60), 1)
                self.assertEqual(run_configured(path, now=cutoff + 60), 0)
            snapshots = list((path.parent / "backups").glob("trial-cohort-*.db"))
            self.assertEqual(len(snapshots), 1)
            with closing(sqlite3.connect(snapshots[0])) as saved:
                self.assertEqual(saved.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(saved.execute("SELECT * FROM trial_campaign_members").fetchall(), [(2, 5, 6, 7)])

            self.assertEqual(backfill(path, **options), 0)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT * FROM trial_campaign_members ORDER BY user_id").fetchall(),
                                 [(1, None, None, None), (2, 5, 6, 7)])
