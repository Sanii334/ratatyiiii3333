import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import database


class OfflineBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(database, "DB_NAME", str(Path(directory) / "test.db")))
        self.enterContext(patch("aiohttp.ClientSession._request", side_effect=AssertionError("Unexpected HTTP request")))
        await database.init_db()
        await database.save_payment(
            transaction_id="test-payment", user_id=42, username="fixture",
            tariff="Test", devices=3, amount=100, days=30,
        )
        self.transaction = {
            "id": "test-payment", "status": "CONFIRMED",
            "paymentDetails": {"amount": 100, "currency": "RUB"},
        }
        self.platega = self.enterContext(patch.object(bot, "get_transaction", return_value=self.transaction))
        self.h1 = self.enterContext(patch.object(bot, "create_vpn_client", return_value={
            "uuid": "test-client", "subscription_url": "https://example.invalid/test"
        }))

    async def test_confirmed_payment_issues_once(self):
        first = await bot.process_payment("test-payment", 42)
        second = await bot.process_payment("test-payment", 42)
        self.assertTrue(first["issued_now"])
        self.assertFalse(second["issued_now"])
        self.assertEqual((await database.get_subscription(42))["vpn_client_id"], "test-client")
        self.h1.assert_awaited_once()
        self.platega.assert_awaited_once()

    async def test_rejects_wrong_amount(self):
        self.transaction["paymentDetails"]["amount"] = 99
        with self.assertRaises(bot.PlategaAPIError):
            await bot.process_payment("test-payment", 42)
        self.assertIsNone(await database.get_subscription(42))
        self.h1.assert_not_awaited()

    async def test_retry_after_h1_failure(self):
        self.h1.side_effect = bot.H1APIError("simulated outage")
        with self.assertRaises(bot.H1APIError):
            await bot.process_payment("test-payment", 42)
        self.h1.side_effect = None
        self.assertTrue((await bot.process_payment("test-payment", 42))["issued_now"])

    async def test_start_replies_through_mock_telegram(self):
        message = SimpleNamespace(answer=AsyncMock())
        await bot.start(message)
        message.answer.assert_awaited_once()
        self.assertIs(message.answer.await_args.kwargs["reply_markup"], bot.main_keyboard)
