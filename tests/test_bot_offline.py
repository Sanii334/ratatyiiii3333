import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import database
from tariffs import TARIFFS, upgrade_price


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

    async def test_each_paid_upgrade_preserves_subscription(self):
        plans = list(TARIFFS.values())
        expiry = (datetime.now(timezone.utc) + timedelta(days=20)).isoformat()
        url = "https://example.invalid/existing"
        user_id = 100
        with patch.object(bot, "update_client_device_limit") as update:
            for index, current in enumerate(plans):
                for target in plans[index + 1:]:
                    user_id += 1
                    with self.subTest(source=current["name"], target=target["name"]):
                        transaction_id = f"upgrade-{user_id}"
                        price = upgrade_price(current, target)
                        await database.save_subscription(
                            user_id=user_id, username=None, tariff=current["name"],
                            devices=current["devices"], days=20, vpn_client_id="existing-uuid",
                            vpn_key=url, expires_at=expiry,
                        )
                        await database.save_payment(
                            transaction_id=transaction_id, user_id=user_id, username=None,
                            tariff=target["name"], devices=target["devices"], amount=price,
                            days=20, kind="upgrade", target_devices=target["devices"],
                        )
                        self.platega.return_value = {
                            "id": transaction_id, "status": "CONFIRMED",
                            "paymentDetails": {"amount": price, "currency": "RUB"},
                        }
                        self.assertTrue((await bot.process_payment(transaction_id, user_id))["issued_now"])
                        self.assertFalse((await bot.process_payment(transaction_id, user_id))["issued_now"])
                        update.assert_awaited_with(f"tg_{user_id}", target["devices"])
                        subscription = await database.get_subscription(user_id)
                        self.assertEqual(subscription["devices"], target["devices"])
                        self.assertEqual(subscription["tariff"], target["name"])
                        self.assertEqual(subscription["vpn_client_id"], "existing-uuid")
                        self.assertEqual(subscription["vpn_key"], url)
                        self.assertEqual(subscription["expires_at"], expiry)
            self.assertEqual(update.await_count, 6)
        self.h1.assert_not_awaited()
