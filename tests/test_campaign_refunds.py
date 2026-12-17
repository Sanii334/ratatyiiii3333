import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from time import time
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

import database
import lte
import refunds
import trial_campaign
from ops import preserve_owner_access
from platega_client import PlategaAPIError


class CampaignAndRefunds(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "trial.db"
        self.now = int(time())
        self.config = lte.Config("pl", (), 99_000_000_000, self.now, 1_000_000_000, 100, 2**30,
                                 replica=("https://panel.example.test/api", "fixture"), overshoot=20_000_000)
        with patch.object(database, "DB_NAME", self.path), patch.object(database, "CONFIGURED_DB_PATH", ""):
            await database.init_db()

    def add_trial(self, user_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                INSERT INTO subscriptions(user_id,status,devices,expires_at,vpn_client_id,vpn_key)
                VALUES (?, 'active', 3, ?, 'test-uuid', 'https://subscription.example.test')
            """, (user_id, str(self.now - 30)))
            db.execute("INSERT INTO trial_claims(user_id,claimed_at) VALUES (?, '2020-01-01')", (user_id,))

    def add_paid(self, user_id=11):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                INSERT INTO payments(transaction_id,user_id,tariff,devices,amount,status,created_at,updated_at)
                VALUES ('txn',?,'Старт',3,81,'issued','now','now')
            """, (user_id,))
            db.execute("""
                INSERT INTO payment_issuance(payment_id,user_id,status,created_at,updated_at)
                VALUES ('txn',?,'completed','now','now')
            """, (user_id,))

    def refund(self, status, **data):
        response = {"id": "txn", "mechantId": "merchant", "status": status,
                    "paymentDetails": {"amount": 81, "currency": "RUB"}, **data}
        return refunds.verified_observation({"transaction_id": "txn", "amount": 81}, response, "merchant")

    async def test_frozen_cohort_and_fixed_target_under_retry(self):
        self.add_trial(11)
        self.assertEqual(await trial_campaign.freeze_cohort(self.path, now=self.now), 1)
        self.add_trial(12)
        self.assertEqual(await trial_campaign.freeze_cohort(self.path, now=self.now + 1), 1)
        self.assertFalse(await trial_campaign.is_available(self.path, 12))
        first, second = await asyncio.gather(
            trial_campaign.claim(self.path, self.config, 11, "test-uuid", now=self.now),
            trial_campaign.claim(self.path, self.config, 11, "test-uuid", now=self.now + 10),
        )
        self.assertEqual(first, second)
        self.assertIsNone(await trial_campaign.claim_mail(self.path, now=self.now))
        await trial_campaign.opt_in(self.path, 11, now=self.now)
        self.assertEqual(await trial_campaign.claim_mail(self.path, now=self.now), 11)
        self.assertIsNone(await trial_campaign.claim_mail(self.path, now=self.now))

    async def test_restart_audience_includes_paid_and_referral_users_and_never_resends(self):
        self.add_trial(11)
        self.add_paid(12)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO referrals(friend_id,inviter_id) VALUES (13,14)")
        self.assertEqual(await trial_campaign.freeze_restart_audience(self.path), 4)
        self.add_trial(15)
        self.assertEqual(await trial_campaign.freeze_restart_audience(self.path), 4)
        for user in (11, 12, 13):
            await trial_campaign.opt_in(self.path, user, now=self.now)
        await trial_campaign.opt_out(self.path, 13)
        results = await asyncio.gather(*(trial_campaign.claim_mail(self.path, now=self.now) for _ in range(2)))
        self.assertCountEqual(results, [11, 12])
        self.assertIsNone(await trial_campaign.claim_mail(self.path, now=self.now))

    async def test_activation_reuses_profile_and_cannot_repeat(self):
        self.add_trial(11)
        await trial_campaign.freeze_cohort(self.path, now=self.now)
        output = {"uuid": "test-uuid", "traffic_limit_bytes": 0, "bs_limit_bytes": 0, "bs_used_local_bytes": 0}
        confirmed = {**output, "bs_limit_bytes": 100_000_000}
        subscription = {"vpn_client_id": "test-uuid", "vpn_key": "https://subscription.example.test"}
        with (
            patch.object(trial_campaign, "get_client", new_callable=AsyncMock, return_value=output),
            patch.object(trial_campaign, "get_lte_node_client", new_callable=AsyncMock,
                         side_effect=[output, confirmed, confirmed]),
            patch.object(trial_campaign, "set_lte_limit", new_callable=AsyncMock) as cap,
            patch.object(trial_campaign, "update_client_expiry", new_callable=AsyncMock, return_value=output) as expiry,
        ):
            self.assertTrue(await trial_campaign.activate(self.path, self.config, 11, subscription, now=self.now))
            self.assertFalse(await trial_campaign.activate(self.path, self.config, 11, subscription, now=self.now))
        self.assertEqual(cap.await_count, 2)
        expiry.assert_awaited_once_with("tg_11", self.now + 259200, 3)

    async def test_replacement_requires_absence_and_recovers_lost_response(self):
        self.add_trial(11)
        await trial_campaign.freeze_cohort(self.path, now=self.now)
        subscription = {"vpn_client_id": "test-uuid"}
        nodes = tuple("abcde")
        profile = {"uuid": "new-uuid", "traffic_limit_bytes": 0, "bs_limit_bytes": 100_000_000,
                   "bs_used_local_bytes": 0, "expires_at": self.now + 259200, "device_limit": 3,
                   "subscription_url": "https://subscription.example.test/new"}
        with (
            patch.object(trial_campaign, "get_replica_nodes", new_callable=AsyncMock, return_value=nodes),
            patch.object(trial_campaign, "get_client_replica", new_callable=AsyncMock,
                         side_effect=[{"uuid": "test-uuid"}] + [None] * 5 + [None] * 6 + [profile] * 7),
            patch.object(trial_campaign, "create_vpn_client", new_callable=AsyncMock, side_effect=TimeoutError) as create,
            patch.object(trial_campaign, "get_lte_node_client", new_callable=AsyncMock, return_value=profile),
            patch.object(trial_campaign, "set_lte_limit", new_callable=AsyncMock),
            patch.object(trial_campaign, "update_client_expiry", new_callable=AsyncMock, return_value=profile),
        ):
            self.assertFalse(await trial_campaign.issue_replacement(self.path, self.config, 11, subscription, now=self.now))
            create.assert_not_awaited()
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("INSERT INTO removed_vpn_profiles VALUES ('test-uuid',11,'old','old')")
            with self.assertRaises(TimeoutError):
                await trial_campaign.issue_replacement(self.path, self.config, 11, subscription, now=self.now)
            self.assertTrue(await trial_campaign.issue_replacement(self.path, self.config, 11, subscription, now=self.now + 1))
            self.assertFalse(await trial_campaign.issue_replacement(self.path, self.config, 11, subscription, now=self.now + 2))
            create.assert_awaited_once_with(11, 3, 3, lte_limit_bytes=self.config.trial,
                                            lte_bytes_per_gb=self.config.h1_unit)
        self.assertEqual(await trial_campaign.stats(self.path), (1, 1, 0))
        self.add_paid()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE payments SET created_at=datetime(?, 'unixepoch')", (self.now + 2,))
        self.assertEqual(await trial_campaign.stats(self.path), (1, 1, 1))

    async def test_refunds_validate_and_deduplicate_authenticated_status(self):
        self.add_paid()
        pending, = await refunds.due_payments(self.path, now=self.now, interval=60)
        observations = (self.refund("PARTIALLY_REFUNDED", refundedAmount=25),
                        self.refund("DISPUTED"), self.refund("CHARGEBACKED", refundedAmount=81))
        for observation in observations * 2:
            await refunds.record_observation(self.path, pending, observation, now=self.now)
        with self.assertRaises(PlategaAPIError):
            self.refund("CHARGEBACKED", mechantId="other")
        with self.assertRaises(PlategaAPIError):
            self.refund("CHARGEBACKED", refundedAmount=25)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM payment_refund_observations").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT status FROM payments").fetchone(), ("issued",))
        self.assertEqual(await refunds.due_payments(self.path, now=self.now + 70, interval=60), [])

    async def test_blocked_refund_admin_notification_is_not_retried(self):
        self.add_paid()
        pending, = await refunds.due_payments(self.path, now=self.now, interval=60)
        await refunds.record_observation(self.path, pending, self.refund("CHARGEBACKED"), now=self.now)
        bot = Mock()
        bot.send_message = AsyncMock(side_effect=[
            TelegramForbiddenError(method=SendMessage(chat_id=99, text="fixture"), message="blocked"),
            None,
        ])
        await refunds.send_notifications(self.path, bot, 99)
        await refunds.send_notifications(self.path, bot, 99)
        self.assertEqual([call.args[0] for call in bot.send_message.await_args_list], [99, 11])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute(
                "SELECT admin_notified, user_notified FROM payment_refund_observations"
            ).fetchone(), (1, 1))

    async def test_transient_refund_admin_notification_is_retried(self):
        self.add_paid()
        pending, = await refunds.due_payments(self.path, now=self.now, interval=60)
        await refunds.record_observation(self.path, pending, self.refund("CHARGEBACKED"), now=self.now)
        bot = Mock()
        bot.send_message = AsyncMock(side_effect=[TimeoutError(), None, None])
        await refunds.send_notifications(self.path, bot, 99)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute(
                "SELECT admin_notified, user_notified FROM payment_refund_observations"
            ).fetchone(), (0, 0))
        await refunds.send_notifications(self.path, bot, 99)
        await refunds.send_notifications(self.path, bot, 99)
        self.assertEqual([call.args[0] for call in bot.send_message.await_args_list], [99, 99, 11])

    async def test_full_refund_expires_only_verified_profile_and_keeps_history(self):
        self.add_trial(11)
        self.add_paid()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE subscriptions SET tariff='Старт' WHERE user_id=11")
            db.execute("INSERT INTO managed_vpn_profiles(user_id,uuid) VALUES (11,'test-uuid')")
        pending, = await refunds.due_payments(self.path, now=self.now, interval=60)
        await refunds.record_observation(self.path, pending, self.refund("CHARGEBACKED"), now=self.now)
        future = {"uuid": "test-uuid", "expires_at": self.now + 1}
        ended = {"uuid": "test-uuid", "expires_at": self.now - 60}
        with (
            patch.object(refunds, "get_replica_nodes", new_callable=AsyncMock, return_value=list("abcde")),
            patch.object(refunds, "get_client_replica", new_callable=AsyncMock, side_effect=[future] * 6 + [ended] * 6),
            patch.object(refunds, "update_client_expiry", new_callable=AsyncMock) as update,
        ):
            self.assertTrue(await refunds.revoke_if_no_rights_remain(self.path, 11, now=self.now))
            self.assertFalse(await refunds.revoke_if_no_rights_remain(self.path, 11, now=self.now))
        update.assert_awaited_once_with("tg_11", self.now - 60)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT status FROM subscriptions").fetchone(), ("revoked",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM trial_claims").fetchone(), (1,))

    async def test_refund_of_latest_upgrade_restores_paid_tier_and_keeps_expiry(self):
        self.add_trial(11)
        self.add_paid()
        expiry = self.now + 86400
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE subscriptions SET tariff='Комфорт',devices=5,expires_at=? WHERE user_id=11", (str(expiry),))
            db.execute("INSERT INTO managed_vpn_profiles(user_id,uuid) VALUES (11,'test-uuid')")
            db.execute("UPDATE payment_issuance SET updated_at='2026-01-01' WHERE payment_id='txn'")
            db.execute("""
                INSERT INTO payments(transaction_id,user_id,tariff,devices,amount,status,created_at,updated_at,kind)
                VALUES ('upgrade',11,'Комфорт',5,50,'issued','2026-01-02','2026-01-02','upgrade')
            """)
            db.execute("""
                INSERT INTO payment_issuance(payment_id,user_id,status,created_at,updated_at)
                VALUES ('upgrade',11,'completed','2026-01-02','2026-01-02')
            """)
            db.execute("INSERT INTO payment_refund_observations(transaction_id,status,amount_kopecks) VALUES ('upgrade','full',5000)")
        original = {"uuid": "test-uuid", "expires_at": expiry, "device_limit": 5}
        restored = {**original, "device_limit": 3}
        with (
            patch.object(refunds, "get_replica_nodes", new_callable=AsyncMock, return_value=list("abcde")),
            patch.object(refunds, "get_client_replica", new_callable=AsyncMock, side_effect=[original] * 6 + [restored] * 6),
            patch.object(refunds, "update_client_expiry", new_callable=AsyncMock) as update,
        ):
            self.assertTrue(await refunds.adjust_latest_refunded_change(self.path, 11, now=self.now))
            self.assertFalse(await refunds.adjust_latest_refunded_change(self.path, 11, now=self.now))
        update.assert_awaited_once_with("tg_11", expiry, 3)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT tariff,devices,unixepoch(expires_at) FROM subscriptions").fetchone(),
                             ("Старт", 3, expiry))

    async def test_owner_right_and_refund_are_atomic_and_independent(self):
        self.add_trial(11)
        self.add_paid()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE subscriptions SET tariff='Старт', expires_at=? WHERE user_id=11", (str(self.now + 3600),))
            db.execute("INSERT INTO managed_vpn_profiles(user_id,uuid) VALUES (11,'test-uuid')")
        transaction = {"id": "txn", "mechantId": "merchant", "status": "CHARGEBACKED",
                       "paymentDetails": {"amount": 81, "currency": "RUB"}}
        with (
            patch.object(preserve_owner_access, "MERCHANT_ID", "merchant"),
            patch.object(preserve_owner_access, "get_client", new_callable=AsyncMock, return_value={"uuid": "test-uuid"}),
            patch.object(preserve_owner_access, "get_transaction", new_callable=AsyncMock, return_value=transaction),
        ):
            with self.assertRaises(RuntimeError):
                await preserve_owner_access.preserve(self.path, 11, 4, now=self.now)
            for _ in range(2):
                self.assertEqual(await preserve_owner_access.preserve(self.path, 11, 1, now=self.now), 1)
        with patch.object(refunds, "get_replica_nodes", new_callable=AsyncMock) as read_nodes:
            self.assertFalse(await refunds.revoke_if_no_rights_remain(self.path, 11, now=self.now))
            read_nodes.assert_not_awaited()
        self.assertEqual(await lte.eligible_profile(self.path, 11), ("test-uuid", "paid"))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT status FROM payments").fetchone(), ("issued",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM payment_refund_observations").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT expires_at FROM service_entitlements").fetchone(), (self.now + 3600,))
