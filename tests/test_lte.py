import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import database
import bot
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

    async def test_production_resumes_partial_write_and_keeps_existing_usage(self):
        panel = ("https://replica.example.test/api", "fixture")
        config = replace(self.config, users=(), replica=panel, overshoot=2_000_000, h1_unit=2**30)
        primary = {"uuid": "uuid1", "bs_used_bytes": 0, "bs_limit_bytes": 0, "bs_blocked": False}
        replica = {"uuid": "uuid1", "bs_used_local_bytes": 20_000_000, "bs_limit_bytes": 0, "bs_blocked": False}
        fail = True

        async def apply(name, target, unit, *, panel=None):
            if panel:
                if fail:
                    raise h1_client.H1APIError("temporary replica outage")
                replica["bs_limit_bytes"] = target
            else:
                primary["bs_limit_bytes"] = target

        with (
            patch.object(lte, "get_client", new_callable=AsyncMock, return_value=primary),
            patch.object(lte, "get_lte_node_client", new_callable=AsyncMock, return_value=replica),
            patch.object(lte, "set_lte_limit", new_callable=AsyncMock, side_effect=apply) as write,
        ):
            with self.assertRaises(h1_client.H1APIError):
                await lte.reconcile(self.path, config, 11, now=self.now)
            self.assertEqual(self.fetch("SELECT applied_quota FROM lte_usage"), [(0,)])
            fail = False
            await lte.reconcile(self.path, config, 11, now=self.now + 1)
            self.assertEqual(write.await_count, 3)

            self.purchase("purchase", "subscription")
            await lte.reconcile(self.path, config, 11, now=self.now + 2)
            self.purchase("upgrade", "upgrade")
            await lte.reconcile(self.path, config, 11, now=self.now + 3)
            self.assertEqual(write.await_count, 5)
        self.assertEqual(self.fetch("SELECT applied_quota,used_bytes FROM lte_usage"),
                         [(2_000_000_000, 20_000_000)])
        self.assertEqual(self.fetch("SELECT COUNT(*) FROM lte_allocations"), [(2,)])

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

    def test_aggregate_metadata_does_not_invent_directions(self):
        self.assertEqual(lte.subscription_traffic_headers(used=80_000_000, total=100_000_000, expire=self.now),
                         {"announce": "LTE: 80 MB used of 100 MB"})
        with self.assertRaises(ValueError):
            lte.subscription_traffic_headers(used=80, total=100, expire=self.now, directions=(20, 40))
        headers = lte.subscription_traffic_headers(used=80, total=100, expire=self.now, directions=(20, 60))
        self.assertEqual(headers["subscription-userinfo"], f"upload=20; download=60; total=100; expire={self.now}")

    def test_primary_only_limit_does_not_pass_verification(self):
        primary = {"uuid": "uuid1", "bs_used_bytes": 0, "bs_limit_bytes": 100_000_000, "bs_blocked": False}
        replica = {"uuid": "uuid1", "bs_used_local_bytes": 0, "bs_limit_bytes": 0, "bs_blocked": False}
        with self.assertRaises(h1_client.H1APIError):
            lte.panel_sample(primary, replica, "uuid1")
        self.assertEqual(lte.panel_sample(primary, dict(replica, bs_limit_bytes=100_000_000), "uuid1"),
                         (0, 100_000_000, False))

    async def test_exact_package_boundary_with_reserve_and_buffer(self):
        config = replace(self.config, available=lte.PACKAGE_BYTES)
        with self.assertRaises(ValueError):
            replace(config, available=lte.PACKAGE_BYTES + 1)
        with self.assertRaises(ValueError):
            replace(config, paid_pool=config.paid_pool + 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany("INSERT INTO lte_allocations VALUES (?, ?, ?)", [
                (101, "trial", 9_000_000_000), (102, "paid", 79_900_000_000),
            ])
        await asyncio.gather(*(lte.reserve_quota(self.path, config, uid, "trial", f"uuid{uid}", now=self.now)
                               for uid in (11, 12)))
        reserved, = self.fetch("SELECT SUM(bytes) FROM lte_allocations")[0]
        self.assertEqual(reserved + config.reserve + config.buffer, lte.PACKAGE_BYTES)

    async def test_admin_summary_distinguishes_reserved_consumed_and_provider_balance(self):
        await lte.reserve_quota(self.path, self.config, 11, "trial", "uuid1", now=self.now)
        await lte.sample_and_plan(self.path, 11, "uuid1", 0, 0, False, now=self.now, admin=100)
        await lte.sample_and_plan(self.path, 11, "uuid1", 50_000_000, 100_000_000, False, now=self.now, admin=100)
        report = await lte.admin_report(self.path, now=self.now, config=self.config)
        for value in ("50,000,000", "100,000,000", "99,000,000,000", "1,000,000,000"):
            self.assertIn(value, report)
        self.assertIn("пробные 1/1, платные 0/0", report)
        self.purchase("sale", "subscription")
        self.assertIn("пробные 0/0, платные 0/1",
                      await lte.admin_report(self.path, now=self.now, config=self.config))
        self.assertIn("данные устарели", await lte.admin_report(self.path, now=self.now + 86401, config=self.config))
        with patch.dict("os.environ", {"LTE_PROVIDER_AVAILABLE_BYTES": ""}):
            self.assertIn("неизвестны", await lte.admin_report(self.path, now=self.now, config=None))
        with patch.dict("os.environ", {
            "LTE_PROVIDER_AVAILABLE_BYTES": "97000000000", "LTE_BALANCE_CHECKED_AT": str(self.now),
            "LTE_PROVIDER_BALANCE_KIND": "lower-bound",
        }):
            lower_bound = await lte.admin_report(self.path, now=self.now, config=None)
            self.assertIn("нижняя граница остатка: 97,000,000,000", lower_bound)
            self.assertNotIn("Израсходовано из пакета", lower_bound)

    async def test_admin_report_requires_same_user_and_private_chat(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=100), chat=SimpleNamespace(id=-1), answer=AsyncMock())
        with patch.dict("os.environ", {"LTE_ADMIN_CHAT_ID": "100"}), patch.object(
            bot, "lte_admin_report", new_callable=AsyncMock, return_value="report"
        ) as report:
            await bot.show_lte_admin_report(message)
            report.assert_not_awaited()
            message.chat.id = 100
            await bot.show_lte_admin_report(message)
            message.answer.assert_awaited_once_with("report")
