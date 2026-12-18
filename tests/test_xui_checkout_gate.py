import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite

import bot
import database
from vpn_provider import ProviderRouter
from xui_client import XUIConfig, XUIIdentity
from xui_store import finish_operation, init_xui_store, prepare_operation


class CheckoutGate(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "orders.sqlite"
        self.enterContext(patch.object(database, "CONFIGURED_DB_PATH", ""))
        self.enterContext(patch.object(database, "DB_NAME", str(self.path)))
        self.enterContext(patch.dict(os.environ, {"VPN_PROVIDER": "xui", "XUI_COMMERCE_READY": "1"}))
        self.enterContext(patch("aiohttp.ClientSession._request", side_effect=AssertionError("Unexpected HTTP")))
        await database.init_db()
        await init_xui_store(self.path)
        config = XUIConfig("https://panel.invalid/base", "a" * 32, "https://subs.invalid/sub",
                           (1, 2, 3, 4, 5), True)
        self.router = ProviderRouter(self.path, config, verifier=AsyncMock())
        self.enterContext(patch.object(bot, "PROVIDER", self.router))
        self.enterContext(patch.object(bot, "platega_is_configured", return_value=True))
        self.pay = self.enterContext(patch.object(bot, "create_payment", new=AsyncMock(
            return_value={"transaction_id": "fixture-order", "payment_url": "https://pay.invalid/order"}
        )))
        self.user = SimpleNamespace(id=42, username=None)

    def callback(self, code):
        return SimpleNamespace(from_user=self.user, data=code, answer=AsyncMock(),
                               message=SimpleNamespace(answer=AsyncMock()))

    async def exercise(self, *, upgrade=False):
        call = self.callback("upg:5" if upgrade else "tariff_3")
        await (bot.handle_upgrade_click(call) if upgrade else bot.choose_tariff(call))
        return call

    async def assert_closed(self, *, upgrade=False):
        call = await self.exercise(upgrade=upgrade)
        self.pay.assert_not_awaited()
        self.assertTrue(call.answer.await_args.kwargs.get("show_alert"))
        self.assertIsNone(await database.get_payment("fixture-order"))

    async def existing(self, *, managed):
        ident = XUIIdentity.generate()
        if managed:
            op = await prepare_operation(self.path, 42, "first", lambda: ident, expires_at=1900000000,
                                         ip_limit=3, deployment_id=self.router._deployment())
            await finish_operation(self.path, op)
        await database.save_subscription(user_id=42, username=None, tariff="Старт", devices=3, days=30,
                                         vpn_client_id=ident.client_id,
                                         vpn_key=f"https://subs.invalid/sub/{ident.subscription_id}",
                                         expires_at=(database.utcnow() + timedelta(days=20)).isoformat())

    async def test_both_callbacks_refuse_without_explicit_open_flag(self):
        os.environ.pop("XUI_COMMERCE_READY")
        for upgrade in (False, True):
            await self.assert_closed(upgrade=upgrade)

    async def test_legacy_entitlement_cannot_buy_or_upgrade(self):
        await self.existing(managed=False)
        for upgrade in (False, True):
            await self.assert_closed(upgrade=upgrade)

    async def test_missing_store_is_not_created_and_cannot_charge(self):
        self.router.path = self.path.with_suffix(".absent")
        await self.assert_closed()
        self.assertFalse(self.router.path.exists())

    async def test_pending_binding_rejects_new_checkout(self):
        await prepare_operation(self.path, 42, "trial", XUIIdentity.generate, expires_at=1900000000,
                                ip_limit=3, deployment_id=self.router._deployment())
        await self.assert_closed()

    async def test_open_payment_prevents_second_checkout(self):
        await self.exercise()
        self.pay.assert_awaited_once()
        self.pay.reset_mock()
        call = await self.exercise()
        self.pay.assert_not_awaited()
        self.assertTrue(call.answer.await_args.kwargs["show_alert"])

    async def test_foreign_deployment_or_wrong_link_cannot_charge(self):
        await self.existing(managed=True)
        with patch.object(self.router, "_deployment", return_value="other"):
            await self.assert_closed()
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE subscriptions SET vpn_key='https://wrong.invalid/sub'")
            await db.commit()
        await self.assert_closed(upgrade=True)

    async def test_matched_profile_can_buy_verified_upgrade(self):
        await self.existing(managed=True)
        await self.exercise(upgrade=True)
        self.pay.assert_awaited_once()
        row = await database.get_payment("fixture-order")
        self.assertEqual((row["kind"], row["target_devices"]), ("upgrade", 5))

    async def test_inflight_trial_blocks_purchase_but_used_trial_does_not(self):
        await self.existing(managed=True)
        await database.claim_trial(42)
        await self.assert_closed()
        await database.finish_trial_claim(42)
        await self.exercise()
        self.pay.assert_awaited_once()

    async def test_legacy_mode_keeps_existing_checkout_behavior(self):
        with patch.dict(os.environ, {"VPN_PROVIDER": "h1", "XUI_COMMERCE_READY": "0"}), patch.object(
            bot, "PROVIDER", ProviderRouter(self.path, None)
        ):
            await self.existing(managed=False)
            await self.exercise(upgrade=True)
            self.pay.assert_awaited_once()
