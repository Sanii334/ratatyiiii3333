"""Regression coverage for a refund before local issuance commits."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import database
import refunds
from platega_client import PlategaAPIError


class InterruptedRefundTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(directory) / "test.db")
        self.enterContext(patch.object(database, "DB_NAME", self.path))
        self.enterContext(patch.object(bot, "DB_NAME", self.path))
        self.enterContext(patch.object(bot, "MERCHANT_ID", "fixture-merchant"))
        self.enterContext(patch("aiohttp.ClientSession._request", side_effect=AssertionError("unexpected HTTP")))
        await database.init_db()
        await self.make_order("fixture-order")
        self.confirmed = {
            "id": "fixture-order", "merchantId": "fixture-merchant", "status": "CONFIRMED",
            "paymentDetails": {"amount": 149, "currency": "RUB"},
        }
        self.chargeback = {**self.confirmed, "status": "CHARGEBACKED", "refundedAmount": 149}

    async def make_order(self, order_id):
        await database.save_payment(
            transaction_id=order_id, user_id=42, username=None, tariff="Старт",
            devices=3, amount=149, days=30,
        )

    def rows(self, query):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(query).fetchall()

    async def test_interrupted_issuance_queues_confirmed_refund_without_mutating_access(self):
        with (
            patch.object(bot, "create_vpn_client", return_value={
                "uuid": "fixture-uuid", "subscription_url": "https://example.invalid/test",
            }) as issue,
            patch.object(bot, "get_transaction", side_effect=[self.confirmed, self.chargeback]) as observe,
        ):
            with patch.object(bot, "finish_payment_issuance", side_effect=OSError("simulated DB interruption")):
                with self.assertRaises(OSError):
                    await bot.process_payment("fixture-order", 42)
            before = await database.get_subscription(42)
            self.assertEqual(before["vpn_client_id"], "fixture-uuid")
            expected = {"status": "chargebacked", "issued_now": False}
            self.assertEqual(await bot.process_payment("fixture-order", 42), expected)
            self.assertEqual(await bot.process_payment("fixture-order", 42), expected)
            self.assertEqual(observe.await_count, 2)
            issue.assert_awaited_once()

        self.assertEqual(self.rows("SELECT status FROM payments"), [("chargebacked",)])
        self.assertEqual(self.rows("SELECT status FROM payment_issuance"), [("failed",)])
        self.assertEqual(self.rows("SELECT status,amount_kopecks FROM payment_refund_observations"), [("full", 14900)])
        self.assertEqual(self.rows("SELECT transaction_id,resolved_at FROM payment_refund_reconciliation"),
                         [("fixture-order", None)])
        self.assertEqual(await database.get_subscription(42), before)
        # The pending review is visible through the configured refund alert path.
        telegram = SimpleNamespace(send_message=AsyncMock())
        await refunds.send_notifications(self.path, telegram, 99)
        await refunds.send_notifications(self.path, telegram, 99)
        self.assertEqual(telegram.send_message.await_count, 2)  # admin and user, each once
        self.assertIn("прерванной выдачи", telegram.send_message.await_args_list[0].args[1])

    async def test_invalid_full_refund_does_not_terminalize_or_queue(self):
        await database.confirm_payment("fixture-order")
        self.assertTrue(await database.claim_payment_issuance("fixture-order", 42))
        for changed in (
            {"merchantId": None}, {"merchantId": "wrong"}, {"refundedAmount": 148},
            {"paymentDetails": {"amount": 149, "currency": "USD"}}, {"refundStatus": "Declined"},
        ):
            with self.subTest(changed=changed), patch.object(bot, "get_transaction", return_value={**self.chargeback, **changed}):
                with self.assertRaises(PlategaAPIError):
                    await bot.process_payment("fixture-order", 42)
        self.assertEqual(self.rows("SELECT status FROM payments"), [("confirmed",)])
        self.assertEqual(self.rows("SELECT * FROM payment_refund_observations"), [])
        self.assertEqual(self.rows("SELECT * FROM payment_refund_reconciliation"), [])

    async def test_verified_full_refund_without_issuance_records_no_ambiguous_write(self):
        with patch.object(bot, "get_transaction", return_value={
            **self.chargeback, "id": None, "transactionId": "fixture-order",
        }):
            result = await bot.process_payment("fixture-order", 42)
        self.assertEqual(result["status"], "chargebacked")
        self.assertEqual(self.rows("SELECT status,amount_kopecks FROM payment_refund_observations"), [("full", 14900)])
        self.assertEqual(self.rows("SELECT * FROM payment_refund_reconciliation"), [])

    async def test_status_and_observation_roll_back_if_reconciliation_fails(self):
        await database.confirm_payment("fixture-order")
        self.assertTrue(await database.claim_payment_issuance("fixture-order", 42))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TRIGGER simulated_queue_fault BEFORE INSERT ON payment_refund_reconciliation
                BEGIN SELECT RAISE(ABORT, 'simulated interrupted queue write'); END;
            """)
        with patch.object(bot, "get_transaction", return_value=self.chargeback):
            with self.assertRaises(sqlite3.IntegrityError):
                await bot.process_payment("fixture-order", 42)
        self.assertEqual(self.rows("SELECT status FROM payments"), [("confirmed",)])
        self.assertEqual(self.rows("SELECT * FROM payment_refund_observations"), [])

    async def test_pending_reconciliation_blocks_other_automatic_revocation(self):
        await database.save_subscription(
            user_id=42, username=None, tariff="Старт", devices=3, days=30,
            vpn_client_id="fixture-uuid", vpn_key="https://example.invalid/test", created_by_bot=True,
        )
        await database.confirm_payment("fixture-order")
        self.assertTrue(await database.claim_payment_issuance("fixture-order", 42))
        with patch.object(bot, "get_transaction", return_value=self.chargeback):
            await bot.process_payment("fixture-order", 42)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                INSERT INTO payments(transaction_id,user_id,tariff,devices,amount,status,created_at,updated_at)
                VALUES ('older-order',42,'Старт',3,149,'issued','now','now')
            """)
            db.execute("""
                INSERT INTO payment_issuance(payment_id,user_id,status,created_at,updated_at)
                VALUES ('older-order',42,'completed','now','now')
            """)
            db.execute("""
                INSERT INTO payment_refund_observations(transaction_id,status,amount_kopecks)
                VALUES ('older-order','full',14900)
            """)
        with patch.object(refunds, "get_replica_nodes", new_callable=AsyncMock) as inspect_panel:
            self.assertFalse(await refunds.revoke_if_no_rights_remain(self.path, 42, now=2_000_000_000))
            inspect_panel.assert_not_awaited()
