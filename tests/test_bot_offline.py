import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import bot
import database
import platega_client
from tariffs import TARIFFS, upgrade_price
from ops.sqlite_backup import backup
from ops.cleanup_audit import classify
from ops import profile_cleanup
from ops.verify_restore import verify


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

    async def test_platega_accepts_family_purchase_and_upgrade(self):
        family = TARIFFS["tariff_10"]
        with patch.object(platega_client, "_request", return_value={
            "transactionId": "test-family", "url": "https://example.invalid/pay",
        }) as request:
            for amount in (family["amount"], upgrade_price(TARIFFS["tariff_7"], family)):
                with self.subTest(amount=amount):
                    result = await platega_client.create_payment(
                        user_id=42, username=None, amount=amount, devices=family["devices"], days=30,
                    )
                    self.assertEqual(result["transaction_id"], "test-family")
                    self.assertEqual(request.await_args.args[2]["paymentDetails"]["amount"], amount)

    async def test_production_requires_restored_database(self):
        missing = Path(database.DB_NAME).with_name("missing.db")
        with patch.object(database, "CONFIGURED_DB_PATH", str(missing)):
            with patch.object(database, "DB_NAME", str(missing)):
                with self.assertRaises(database.aiosqlite.OperationalError):
                    await database.init_db()
            self.assertFalse(missing.exists())
        with patch.object(database, "CONFIGURED_DB_PATH", database.DB_NAME):
            await database.init_db()
            self.assertIsNotNone(await database.get_payment("test-payment"))

    async def test_restore_preserves_history_counts(self):
        await self.save_plan(42, 20)
        self.assertTrue(await database.claim_trial(42))
        self.assertTrue(await database.claim_payment_issuance("test-payment", 42))
        source = Path(database.DB_NAME)
        restored = source.with_name("restored.db")
        backup(source, restored)
        self.assertEqual(verify(source), verify(restored))
        self.assertEqual(verify(restored), {
            "subscriptions": 1, "payments": 1, "trial_claims": 1, "payment_issuance": 1,
        })

    async def save_plan(self, user_id, days, tariff="Старт"):
        expiry = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        await database.save_subscription(
            user_id=user_id, username=None, tariff=tariff, devices=3, days=30,
            vpn_client_id="existing-uuid", vpn_key="https://example.invalid/existing", expires_at=expiry,
        )
        return bot.expiry_seconds({"expires_at": expiry})

    async def test_renewal_retries_same_absolute_deadline(self):
        previous = await self.save_plan(42, 20)
        with patch.object(bot, "update_client_expiry", side_effect=[bot.H1APIError("timeout"), {}]) as update:
            with self.assertRaises(bot.H1APIError):
                await bot.process_payment("test-payment", 42)
            self.assertTrue((await bot.process_payment("test-payment", 42))["issued_now"])
        target = previous + 30 * 86400
        self.assertEqual([call.args for call in update.await_args_list], [("tg_42", target, 3)] * 2)
        self.assertEqual(bot.expiry_seconds(await database.get_subscription(42)), target)
        self.h1.assert_not_awaited()

    async def test_expired_renewal_starts_now(self):
        await self.save_plan(42, -3)
        before = int(datetime.now(timezone.utc).timestamp()) + 30 * 86400
        with patch.object(bot, "update_client_expiry", return_value={
            "uuid": "existing-uuid", "subscription_url": "https://example.invalid/existing",
        }) as update:
            await bot.process_payment("test-payment", 42)
        self.assertGreaterEqual(update.await_args.args[1], before)
        self.assertLessEqual(update.await_args.args[1], before + 2)

    async def test_expired_legacy_client_is_reissued_once_on_current_panel(self):
        await self.save_plan(42, -3)
        current = {"uuid": "new-uuid", "subscription_url": "https://example.invalid/reissued"}
        self.h1.return_value = current
        with patch.object(bot, "update_client_expiry", side_effect=[
            bot.H1NotFound("missing client"), bot.H1APIError("timeout"), current,
        ]) as update:
            with self.assertRaises(bot.H1APIError):
                await bot.process_payment("test-payment", 42)
            result = await bot.process_payment("test-payment", 42)
        self.h1.assert_awaited_once_with(user_id=42, days=30, device_limit=3)
        target = update.await_args.args[1]
        self.assertEqual([call.args for call in update.await_args_list], [("tg_42", target, 3)] * 3)
        saved = await database.get_subscription(42)
        self.assertEqual(saved["vpn_client_id"], current["uuid"])
        self.assertEqual(saved["vpn_key"], result["subscription_url"])
        self.assertEqual(bot.expiry_seconds(saved), target)

    async def test_missing_active_client_is_not_replaced(self):
        await self.save_plan(42, 3)
        with patch.object(bot, "update_client_expiry", side_effect=bot.H1NotFound("missing client")):
            with self.assertRaises(bot.H1NotFound):
                await bot.process_payment("test-payment", 42)
        self.h1.assert_not_awaited()
        self.assertEqual((await database.get_subscription(42))["vpn_client_id"], "existing-uuid")

    async def test_known_removed_trial_can_purchase_before_old_expiry(self):
        await self.save_plan(42, 3)
        async with database.aiosqlite.connect(database.DB_NAME) as db:
            await db.execute("INSERT INTO removed_vpn_profiles VALUES ('existing-uuid',42,'old','removed')")
            await db.commit()
        replacement = {"uuid": "new-uuid", "subscription_url": "https://example.invalid/reissued"}
        missing = bot.H1NotFound("missing client")
        missing.client_missing = True
        self.h1.return_value = replacement
        with patch.object(bot, "update_client_expiry", side_effect=[missing, replacement]):
            result = await bot.process_payment("test-payment", 42)
        self.h1.assert_awaited_once_with(user_id=42, days=30, device_limit=3)
        self.assertEqual(result["subscription_url"], replacement["subscription_url"])
        self.assertEqual((await database.get_subscription(42))["vpn_client_id"], replacement["uuid"])

    async def test_trial_retries_if_telegram_progress_message_fails(self):
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=42, username=None),
            answer=AsyncMock(side_effect=[RuntimeError("temporary Telegram failure"), None]),
        )
        await bot.trial_period(message)
        self.h1.assert_not_awaited()
        self.assertIsNone(await database.get_subscription(42))

        message.answer.side_effect = None
        await bot.trial_period(message)
        self.h1.assert_awaited_once_with(user_id=42, days=3, device_limit=3)
        trial = await database.get_subscription(42)
        self.assertEqual(trial["tariff"], bot.TRIAL_TARIFF)

    async def test_trial_is_created_once_and_paid_purchase_reuses_client(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=42, username=None), answer=AsyncMock())
        await bot.trial_period(message)
        await bot.trial_period(message)
        self.h1.assert_awaited_once_with(user_id=42, days=3, device_limit=3)
        trial = await database.get_subscription(42)
        self.assertEqual(trial["tariff"], bot.TRIAL_TARIFF)
        with patch.object(bot, "update_client_expiry") as update:
            await bot.process_payment("test-payment", 42)
        update.assert_awaited_once()
        paid = await database.get_subscription(42)
        self.assertEqual(paid["vpn_client_id"], trial["vpn_client_id"])
        self.assertEqual(paid["vpn_key"], trial["vpn_key"])

    async def test_referral_reward_is_applied_once_after_payment(self):
        previous = await self.save_plan(90, 20)
        await database.register_referral(42, 42)
        await database.register_referral(42, 90)
        await database.register_referral(42, 91)
        self.assertEqual(tuple(await database.referral_counts(90)), (1, 0, 0))
        await bot.process_payment("test-payment", 42)
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "update_client_expiry") as update:
            await bot.process_referrals(telegram)
            await bot.process_referrals(telegram)
        update.assert_awaited_once_with("tg_90", previous + 7 * 86400)
        telegram.send_message.assert_awaited_once()
        self.assertEqual(tuple(await database.referral_counts(90)), (1, 1, 1))

    async def test_referral_retries_same_deadline_after_failed_patch(self):
        previous = await self.save_plan(90, 20)
        await database.register_referral(42, 90)
        await bot.process_payment("test-payment", 42)
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "update_client_expiry", side_effect=[bot.H1APIError("timeout"), {}]) as update:
            await bot.process_referrals(telegram)
            self.assertEqual(bot.expiry_seconds(await database.get_subscription(90)), previous)
            await bot.process_referrals(telegram)
        target = previous + 7 * 86400
        self.assertEqual([call.args for call in update.await_args_list], [("tg_90", target)] * 2)
        self.assertEqual(bot.expiry_seconds(await database.get_subscription(90)), target)

    async def test_ineligible_inviter_does_not_earn_reward(self):
        await self.save_plan(90, 2)
        await database.register_referral(42, 90)
        await self.save_plan(90, -1)
        await bot.process_payment("test-payment", 42)
        self.assertEqual(await database.pending_referrals(), [])
        self.assertEqual(tuple(await database.referral_counts(90)), (1, 1, 0))

    async def test_opaque_and_legacy_refs_do_not_replace_binding(self):
        await self.save_plan(90, 2)
        await self.save_plan(91, 2)
        code = await database.referral_code(90)
        self.assertEqual(await database.referral_code(90), code)
        self.assertNotEqual(await database.referral_code(91), code)
        self.assertNotIn("ref_90", code)
        message = SimpleNamespace(from_user=SimpleNamespace(id=42), answer=AsyncMock())
        await bot.start(message, SimpleNamespace(args=f"r_{code}"))
        await bot.start(message, SimpleNamespace(args="ref_91"))
        await database.register_referral(91, 91)
        self.assertEqual(tuple(await database.referral_counts(90)), (1, 0, 0))
        self.assertEqual(tuple(await database.referral_counts(91)), (0, 0, 0))

    async def test_referral_eligibility_survives_a_provisioning_error(self):
        await self.save_plan(90, 2)
        await database.register_referral(42, 90)
        self.h1.side_effect = bot.H1APIError("temporary failure")
        with self.assertRaises(bot.H1APIError):
            await bot.process_payment("test-payment", 42)
        await self.save_plan(90, -1)
        self.h1.side_effect = None
        await bot.process_payment("test-payment", 42)
        self.assertEqual(await database.pending_referrals(), [(42, 90)])

    async def test_cleanup_audit_does_not_touch_profiles(self):
        await self.save_plan(90, 2)
        await self.save_plan(91, -2.5)
        await self.save_plan(92, -4)
        await self.save_plan(42, -4)
        counts = await asyncio.to_thread(classify, Path(database.DB_NAME))
        self.assertEqual(counts, {
            "active": 1, "expired_48_to_72h": 1, "pending_payment": 1,
            "requires_h1_ownership_and_replica_verification": 1,
        })
        self.assertEqual((await database.get_subscription(92))["vpn_client_id"], "existing-uuid")

    async def test_cleanup_removes_only_owned_expired_profile_and_allows_purchase(self):
        profile_id = str(uuid4())
        now = datetime.now(timezone.utc)
        expired = now - timedelta(days=4)
        path = Path(database.DB_NAME)
        nodes = tuple(str(n) for n in range(1, 6))
        telegram = SimpleNamespace(send_message=AsyncMock())
        await database.save_subscription(user_id=42, username=None, tariff="Старт", devices=3, days=30,
            vpn_client_id=profile_id, vpn_key="https://example.invalid/old", expires_at=expired.isoformat(),
            created_by_bot=True)
        await self.save_plan(43, 10)
        await self.save_plan(44, -4)
        replicas = {node: {"uuid": profile_id, "expires_at": int(expired.timestamp())} for node in (None, *nodes)}

        async def find(_name, node, *, strict):
            self.assertTrue(strict)
            return replicas.get(node)

        failed_once = False
        async def delete(name, node):
            nonlocal failed_once
            self.assertEqual(name, "tg_42")
            if node == "3" and not failed_once:
                failed_once = True
                raise bot.H1APIError("replica timeout")
            replicas.pop(node)

        with patch.object(profile_cleanup, "get_client_replica", side_effect=find), \
                patch.object(profile_cleanup, "remove_client_replica", side_effect=delete) as remove:
            self.assertEqual(await profile_cleanup.eligible_profiles(path, now), [])
            await database.update_payment_status("test-payment", "expired")
            await profile_cleanup.reconcile_profile(telegram, path, 42, nodes, now)
            telegram.send_message.assert_awaited_once()
            await profile_cleanup.reconcile_profile(telegram, path, 42, nodes, now + timedelta(hours=23))
            remove.assert_not_awaited()
            resume_at = now + timedelta(hours=24, seconds=1)
            await database.update_payment_status("test-payment", "confirmed")
            await profile_cleanup.reconcile_profile(telegram, path, 42, nodes, resume_at)
            remove.assert_not_awaited()
            await database.update_payment_status("test-payment", "expired")
            with self.assertRaises(bot.H1APIError):
                await profile_cleanup.reconcile_profile(telegram, path, 42, nodes[:-1], resume_at)
            replicas[nodes[-1]]["uuid"] = str(uuid4())
            with self.assertRaises(bot.H1APIError):
                await profile_cleanup.reconcile_profile(telegram, path, 42, nodes, resume_at)
            remove.assert_not_awaited()
            replicas[nodes[-1]]["uuid"] = profile_id
            with self.assertRaises(bot.H1APIError):
                await profile_cleanup.reconcile_profile(telegram, path, 42, nodes, resume_at)
            self.assertTrue(await profile_cleanup.cleanup_incomplete(path, 42))
            await profile_cleanup.reconcile_profile(telegram, path, 42, nodes, resume_at)
            self.assertEqual(remove.await_count, 7)
            self.assertFalse(await profile_cleanup.cleanup_incomplete(path, 42))
        self.assertEqual((await database.get_subscription(42))["vpn_client_id"], profile_id)
        new_id = str(uuid4())
        current = {"uuid": new_id, "subscription_url": "https://example.invalid/new"}
        self.h1.return_value = current
        with patch.object(bot, "update_client_expiry", side_effect=[bot.H1NotFound("absent"), current]):
            await database.update_payment_status("test-payment", "pending")
            self.assertTrue((await bot.process_payment("test-payment", 42))["issued_now"])
        self.assertEqual((await database.get_subscription(42))["vpn_client_id"], new_id)

    async def test_rejects_foreign_payment_payload_and_callback_owner(self):
        self.assertEqual((await bot.process_payment("test-payment", 43))["status"], "not_found")
        self.platega.assert_not_awaited()
        self.transaction["payload"] = "vozduh:999:3:30"
        with self.assertRaises(bot.PlategaAPIError):
            await bot.process_payment("test-payment", 42)
        self.h1.assert_not_awaited()

    async def test_notices_are_deduplicated_and_follow_new_expiry(self):
        await self.save_plan(42, 2)
        telegram = SimpleNamespace(send_message=AsyncMock())
        await bot.send_subscription_notices(telegram)
        await bot.send_subscription_notices(telegram)
        self.assertEqual(telegram.send_message.await_count, 1)
        await self.save_plan(42, 31)
        await bot.send_subscription_notices(telegram)
        self.assertEqual(telegram.send_message.await_count, 1)
        await self.save_plan(42, -1)
        await bot.send_subscription_notices(telegram)
        self.assertEqual(telegram.send_message.await_count, 2)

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
