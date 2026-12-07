import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from time import time
from unittest.mock import AsyncMock, patch

import database
import h1_client
import lte


class LTEAccounting(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.db"
        self.now = int(time())
        self.config = lte.Config("pl-test", (11, 12), 99_000_000_000, self.now, 1_000_000_000, 100, 10**9)
        with patch.object(database, "DB_NAME", str(self.path)), patch.object(database, "CONFIGURED_DB_PATH", ""):
            await database.init_db()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany(
                "INSERT INTO subscriptions(user_id,status,expires_at,vpn_client_id) VALUES (?, 'active', ?, ?)",
                [(11, str(self.now + 3600), "uuid1"), (12, str(self.now + 3600), "uuid2")],
            )
            db.execute("INSERT INTO trial_claims(user_id,claimed_at) VALUES (11, 'now')")

    def purchase(self, payment_id, kind):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                INSERT INTO payments(transaction_id,user_id,tariff,devices,amount,status,created_at,updated_at,kind)
                VALUES (?,11,'test',3,10,'issued','now','now',?)
            """, (payment_id, kind))
            db.execute("""
                INSERT INTO payment_issuance(payment_id,user_id,status,created_at,updated_at)
                VALUES (?,11,'completed','now','now')
            """, (payment_id,))

    def fetch(self, sql):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql).fetchall()

    async def test_cumulative_trial_and_first_purchase_with_payment_evidence(self):
        self.assertEqual(await lte.eligible_profile(self.path, 11), ("uuid1", "trial"))
        self.purchase("upgrade", "upgrade")
        self.assertEqual(await lte.eligible_profile(self.path, 11), ("uuid1", "trial"))
        await lte.reserve_quota(self.path, self.config, 11, "trial", "uuid1", now=self.now)
        self.purchase("sale", "subscription")
        self.assertEqual(await lte.eligible_profile(self.path, 11), ("uuid1", "paid"))
        await lte.reserve_quota(self.path, self.config, 11, "paid", "uuid1", now=self.now)
        self.purchase("renewal", "subscription")
        await lte.reserve_quota(self.path, self.config, 11, "paid", "uuid1", now=self.now)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE subscriptions SET expires_at = ? WHERE user_id = 11", (str(self.now + 7200),))
        await lte.reserve_quota(self.path, self.config, 11, "paid", "uuid1", now=self.now)
        self.assertEqual(self.fetch("SELECT tier,bytes FROM lte_allocations ORDER BY tier"),
                         [("paid", 1_900_000_000), ("trial", 100_000_000)])
        self.assertEqual(await lte.eligible_profile(self.path, 12), ("uuid2", None))

    async def test_concurrent_reservations_observe_balance_and_staleness(self):
        config = replace(self.config, available=13_500_000_000)
        await lte.reserve_quota(self.path, config, 11, "paid", "uuid1", now=self.now + 86401)
        self.assertEqual(self.fetch("SELECT * FROM lte_allocations"), [])
        await asyncio.gather(
            lte.reserve_quota(self.path, config, 11, "paid", "uuid1", now=self.now),
            lte.reserve_quota(self.path, config, 12, "paid", "uuid2", now=self.now),
        )
        self.assertEqual(self.fetch("SELECT bytes FROM lte_allocations"), [(2_000_000_000,)])
        self.assertEqual(self.fetch("SELECT user_id,event FROM lte_notices"), [(100, "low")])

    async def test_counter_reset_preserves_usage_and_freezes_new_reservations(self):
        await lte.reserve_quota(self.path, self.config, 11, "trial", "uuid1", now=self.now)
        sample = lte.sample_and_plan
        self.assertEqual(await sample(self.path, 11, "uuid1", 0, 0, False, now=self.now, admin=100), 100_000_000)
        await sample(self.path, 11, "uuid1", 100_000_000, 100_000_000, True, now=self.now, admin=100)
        await sample(self.path, 11, "uuid1", 100_000_000, 100_000_000, True, now=self.now + 30, admin=100)
        self.assertIn("LTE: лимит исчерпан",
                      await lte.subscription_lines(self.path, self.config, 11, now=self.now + 30))
        await sample(self.path, 11, "uuid1", 3, 100_000_000, False, now=self.now + 60, admin=100)
        self.assertEqual(self.fetch("SELECT used_bytes,suspended FROM lte_usage"), [(100_000_003, 1)])
        self.assertEqual(self.fetch("SELECT event FROM lte_notices ORDER BY rowid"),
                         [("100000000:80",), ("100000000:95",), ("100000000:100",), ("suspended",)])
        await lte.reserve_quota(self.path, self.config, 12, "trial", "uuid2", now=self.now + 60)
        self.assertEqual(self.fetch("SELECT COUNT(*) FROM lte_allocations"), [(1,)])

    async def test_timeout_after_h1_write_reconciles_without_regrant(self):
        remote = {"uuid": "uuid1", "bs_used_bytes": 0, "bs_used_local_bytes": 0,
                  "bs_blocked": False, "bs_limit_bytes": 0}

        async def apply_limit(name, amount, unit):
            remote["bs_limit_bytes"] = amount
            raise h1_client.H1APIError("simulated timeout")

        with (
            patch.object(lte, "get_client", new_callable=AsyncMock, return_value=remote),
            patch.object(lte, "get_client_replica", new_callable=AsyncMock, return_value=remote) as replica,
            patch.object(lte, "set_lte_limit", new_callable=AsyncMock, side_effect=apply_limit) as write,
        ):
            with self.assertRaises(h1_client.H1APIError):
                await lte.reconcile(self.path, self.config, 11, now=self.now)
            await lte.reconcile(self.path, self.config, 11, now=self.now + 60)
            write.assert_awaited_once_with("tg_11", 100_000_000, 10**9)
            replica.assert_awaited_with("tg_11", "pl-test", strict=True)
        self.assertEqual(self.fetch("SELECT applied_quota FROM lte_usage"), [(100_000_000,)])
        self.assertEqual(self.fetch("SELECT COUNT(*) FROM lte_allocations"), [(1,)])

    async def test_native_write_uses_only_bs_limit(self):
        with patch.object(h1_client, "_request", new_callable=AsyncMock) as request:
            await h1_client.set_lte_limit("tg_11", 100_000_000, 10**9)
            request.assert_awaited_once_with("POST", "/clients/tg_11/h1cli", json_body={"bs_limit_gb": 0.1})
            with self.assertRaises(ValueError):
                await h1_client.set_lte_limit("tg_11", 0, 10**9)

    async def test_low_balance_notice_persists_and_is_retried(self):
        bot = AsyncMock()
        bot.send_message.side_effect = [TimeoutError(), None]
        with patch.object(lte, "reconcile", new_callable=AsyncMock):
            for _ in range(3):
                await lte.monitor_once(self.path, replace(self.config, available=0), bot)
        self.assertEqual(bot.send_message.await_count, 2)
        self.assertEqual(self.fetch("SELECT user_id,event,sent_at IS NOT NULL FROM lte_notices"),
                         [(100, "low", 1)])

    async def test_trial_to_paid_after_unconfirmed_trial_write(self):
        sample = lte.sample_and_plan
        await lte.reserve_quota(self.path, self.config, 11, "trial", "uuid1", now=self.now)
        self.assertEqual(await sample(self.path, 11, "uuid1", 0, 0, False, now=self.now, admin=100), 100_000_000)
        await lte.reserve_quota(self.path, self.config, 11, "paid", "uuid1", now=self.now + 1)
        for now in (self.now + 1, self.now + 2):
            self.assertEqual(await sample(self.path, 11, "uuid1", 80_000_000, 100_000_000, False,
                                          now=now, admin=100), 2_000_000_000)
        self.assertIsNone(await sample(self.path, 11, "uuid1", 80_000_000, 2_000_000_000, False,
                                       now=self.now + 3, admin=100))
        self.assertEqual(self.fetch("SELECT applied_quota, used_bytes FROM lte_usage"), [(2_000_000_000, 80_000_000)])

    def test_header_requires_measured_values_and_panel_scope_must_match(self):
        self.assertEqual(lte.subscription_userinfo(upload=120, download=300, total=2000, expire=self.now),
                         f"upload=120; download=300; total=2000; expire={self.now}")
        with self.assertRaises(ValueError):
            lte.subscription_userinfo(upload=None, download=420, total=2000, expire=self.now)
        with self.assertRaises(h1_client.H1APIError):
            lte.panel_sample({"uuid": "uuid1", "bs_used_bytes": 10, "bs_limit_bytes": 20, "bs_blocked": False},
                             {"uuid": "uuid1", "bs_used_local_bytes": 8}, "uuid1")
