import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

from ops.cutover_inventory import _assess, inventory, parse_as_of

AS_OF = parse_as_of("2026-12-18T03:00:00Z")
SCHEMA = """
CREATE TABLE subscriptions(user_id INTEGER PRIMARY KEY, status TEXT NOT NULL, expires_at TEXT,
    vpn_client_id TEXT, vpn_key TEXT, devices INTEGER, tariff TEXT);
CREATE TABLE payments(transaction_id TEXT PRIMARY KEY,user_id INTEGER,status TEXT);
CREATE TABLE payment_issuance(user_id INTEGER,status TEXT);
CREATE TABLE subscription_expiry_targets(user_id INTEGER,applied INTEGER);
CREATE TABLE trial_claims(user_id INTEGER,status TEXT);
CREATE TABLE referrals(inviter_id INTEGER,state TEXT);
CREATE TABLE managed_vpn_profiles(user_id INTEGER PRIMARY KEY, uuid TEXT NOT NULL,state TEXT);
CREATE TABLE removed_vpn_profiles(uuid TEXT PRIMARY KEY);
CREATE TABLE service_entitlements(user_id INTEGER PRIMARY KEY);
CREATE TABLE payment_refund_observations(transaction_id TEXT,status TEXT);
CREATE TABLE payment_refund_revocations(transaction_id TEXT PRIMARY KEY);
"""
XUI_SCHEMA = """
CREATE TABLE xui_entitlement_bindings(user_id INTEGER PRIMARY KEY, client_id TEXT);
CREATE TABLE xui_entitlement_operations(user_id INTEGER, completed INTEGER);
"""


def add(db, user, *, status="active", expiry="2026-12-18T04:00:00Z", client=None,
        managed="live", key="https://private.example/key-DO-NOT-PRINT", devices=3):
    client = f"profile-{user}" if client is None else client
    db.execute("INSERT INTO subscriptions VALUES (?,?,?,?,?,?,?)",
               (user, status, expiry, client, key, devices, "Старт"))
    if managed:
        db.execute("INSERT INTO managed_vpn_profiles VALUES (?,?,?)", (user, client, managed))


class InMemoryInventoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)

    def test_legacy_eligibility_and_utc_cutoff(self):
        add(self.db, 1, expiry="2026-12-18T06:00:00.000001+03:00")
        add(self.db, 2, expiry="2026-12-18 03:00:00")
        add(self.db, 3, expiry="2026-12-18T06:00:00+03:00")
        add(self.db, 4, expiry=str(int(AS_OF.timestamp()) - 1))
        add(self.db, 5, expiry="2026-12-18T03:00:00+25:00")
        add(self.db, 6, expiry="2026-12-18")
        add(self.db, 7, status="revoked")
        add(self.db, 8, client=" ", managed=None)
        add(self.db, 9, managed=None)
        add(self.db, 10, key="")
        add(self.db, 11, managed="deleting")
        add(self.db, 12)
        self.db.execute("INSERT INTO removed_vpn_profiles VALUES ('profile-12')")
        add(self.db, 13, client="DUP")
        add(self.db, 14, client="dup")
        add(self.db, 15, devices=None)
        add(self.db, 16, expiry="2026-02-30 03:00:00")
        add(self.db, 17, expiry=str(int(AS_OF.timestamp()) + 1))
        c = _assess(self.db, AS_OF)
        expected = {
            "total_subscriptions": 17, "h1_active_candidates_for_provider_review": 2,
            "h1_expired": 3, "h1_unknown_expiry": 3, "h1_inactive_unexpired": 1,
            "subscriptions_without_profile": 1, "h1_active_unmanaged": 1,
            "h1_active_incomplete": 2, "h1_removal_in_progress": 1, "h1_removed": 1,
            "h1_identity_conflicts": 2, "pending_any_users": 0,
        }
        self.assertEqual({k: v for k, v in c.items() if v},
                         {k: v for k, v in expected.items() if v})
        self.assertTrue(all(type(v) is int for v in c.values()))

    def test_pending_users_deduplicated_and_special_entitlements_preserved(self):
        for user in range(1, 6):
            add(self.db, user)
        self.db.execute("INSERT INTO service_entitlements VALUES (5)")
        self.db.executescript("""
            INSERT INTO payments VALUES ('pending-1',1,'pending'),('pending-2',1,'confirmed'),
                                       ('closed',2,'issued'),('done',4,'issued');
            INSERT INTO payment_issuance VALUES (1,'processing'),(3,'processing');
            INSERT INTO subscription_expiry_targets VALUES (1,0);
            INSERT INTO trial_claims VALUES (1,'processing');
            INSERT INTO referrals VALUES (1,'pending');
            INSERT INTO payment_refund_observations VALUES ('closed','disputed'),('done','full');
            INSERT INTO payment_refund_revocations VALUES ('done');
        """)
        c = _assess(self.db, AS_OF)
        self.assertEqual(c["pending_any_users"], 3)
        self.assertEqual(c["h1_active_pending"], 3)
        self.assertEqual(c["h1_active_service_entitlement"], 1)
        self.assertEqual(c["h1_active_candidates_for_provider_review"], 1)
        self.assertEqual(c["pending_payment_users"], 1)
        self.assertEqual(c["pending_issuance_users"], 2)
        self.assertEqual(c["pending_refund_review_users"], 1)

    def test_xui_binding_cannot_be_confused_with_an_h1_candidate(self):
        add(self.db, 1, client="xui-client-1", managed=None)
        add(self.db, 2, client="legacy-client-2")
        add(self.db, 5, client="XUI-CLIENT-4")
        self.db.executescript(XUI_SCHEMA + """
            INSERT INTO xui_entitlement_bindings VALUES
                (1,'xui-client-1'),(2,'xui-client-2'),(4,'xui-client-4');
            INSERT INTO xui_entitlement_operations VALUES (2,0),(4,0),(9,1);
        """)
        c = _assess(self.db, AS_OF)
        self.assertEqual(c["xui_subscriptions"], 1)
        self.assertEqual(c["xui_binding_mismatches"], 1)
        self.assertEqual(c["xui_bindings_without_subscription"], 1)
        self.assertEqual(c["xui_operations_without_binding"], 1)
        self.assertEqual(c["pending_xui_users"], 2)
        self.assertEqual(c["h1_identity_conflicts"], 1)
        self.assertEqual(c["h1_active_candidates_for_provider_review"], 0)

    def test_partial_xui_schema_fails_closed(self):
        self.db.execute("CREATE TABLE xui_entitlement_bindings(user_id, client_id)")
        with self.assertRaisesRegex(ValueError, "Incomplete inventory schema"):
            _assess(self.db, AS_OF)


class SnapshotInventoryTests(unittest.TestCase):
    def test_cli_emits_counts_only_and_keeps_snapshot_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / "snapshot with space #.sqlite"
            with closing(sqlite3.connect(snapshot)) as db:
                db.executescript(SCHEMA)
                add(db, 978034285, client="fake-uuid-private")
                db.commit()
            before = snapshot.read_bytes()
            result = subprocess.run(
                [sys.executable, "-m", "ops.cutover_inventory", str(snapshot),
                 "--as-of", "2026-12-18T03:00:00Z"],
                capture_output=True, text=True, timeout=10, check=True,
            )
            self.assertFalse(result.stderr)
            self.assertEqual(json.loads(result.stdout)["h1_active_candidates_for_provider_review"], 1)
            self.assertNotIn("DO-NOT-PRINT", result.stdout)
            self.assertNotIn("978034285", result.stdout)
            self.assertNotIn("fake-uuid-private", result.stdout)
            self.assertEqual(snapshot.read_bytes(), before)
            self.assertEqual(list(snapshot.parent.iterdir()), [snapshot])

    def test_refuses_wal_sidecar_missing_database_and_naive_as_of(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "db.sqlite"
            with self.assertRaises(FileNotFoundError):
                inventory(path, AS_OF)
            self.assertFalse(path.exists())
            with closing(sqlite3.connect(path)) as db:
                db.executescript(SCHEMA)
            with self.assertRaisesRegex(ValueError, "timezone"):
                inventory(path, datetime(2026, 12, 18, 3))
            with self.assertRaisesRegex(ValueError, "standalone"):
                path.with_name(path.name + "-wal").touch()
                inventory(path, AS_OF)
