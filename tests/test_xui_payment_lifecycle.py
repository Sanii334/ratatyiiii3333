"""Isolated confirmed-order handling, with synthetic Platega and 3x-ui transports.

These tests invoke process_payment directly with manually seeded orders. They
never enable commercial startup, expose Telegram checkout or use live funds.
"""
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from itertools import combinations
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp

import bot
import database
import platega_client
from tariffs import TARIFFS, upgrade_price
from vpn_provider import ProviderRouter
from xui_client import XUIConfig, XUIError
from xui_provisioning import ProvisioningUnavailable
from xui_readiness import SubscriptionReadiness
from xui_store import init_xui_store


class FixtureResponse:
    status = 200
    headers = {}

    def __init__(self, payload):
        self._payload = payload
        self._bytes = json.dumps(payload).encode() if isinstance(payload, dict) else payload
        self.content_type = "application/json" if isinstance(payload, dict) else "text/plain"
        self.content_length = len(self._bytes)
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def json(self, **_):
        return self._payload

    async def iter_chunked(self, _):
        yield self._bytes


class XuiPaymentLifecycle(unittest.IsolatedAsyncioTestCase):
    account = 42
    platega = "https://merchant.example.invalid"
    panel = "https://panel.example.invalid/control"
    sub = "https://links.example.invalid/sub"
    merchant = "fake-test-merchant"
    terminus = {"DE": "de.example.invalid:443", "CH": "ch.example.invalid:443",
                "NL": "nl.example.invalid:443", "US": "us.example.invalid:443",
                "FI": "fi.example.invalid:443"}

    async def asyncSetUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.sqlite"
        self.enterContext(patch.object(database, "DB_NAME", str(self.path)))
        self.enterContext(patch.object(bot, "DB_NAME", str(self.path)))
        self.enterContext(patch.object(database, "CONFIGURED_DB_PATH", ""))
        self.enterContext(patch.object(platega_client, "BASE_URL", self.platega))
        self.enterContext(patch.object(platega_client, "MERCHANT_ID", self.merchant))
        self.enterContext(patch.object(platega_client, "SECRET", "fake-test-secret"))
        self.enterContext(patch.object(bot, "MERCHANT_ID", self.merchant))
        self.now = int(time.time())
        self.clock = self.enterContext(patch.object(bot, "time", return_value=self.now))
        self.h1 = [self.enterContext(patch.object(bot, name, new_callable=AsyncMock,
                  side_effect=AssertionError("unexpected H1 interaction"))) for name in
                   ("create_vpn_client", "get_client", "update_client_expiry", "update_client_device_limit")]
        self.enterContext(patch.object(aiohttp.ClientSession, "request", self.request))
        self.enterContext(patch.object(aiohttp.ClientSession, "get", self.get_manifest))
        self.live_http = self.enterContext(patch.object(aiohttp.ClientSession, "_request",
                                                        side_effect=AssertionError("unexpected real HTTP")))
        await database.init_db()
        await init_xui_store(self.path)
        self.config = XUIConfig(self.panel, "offline-only-validated-token", self.sub,
                                tuple(range(1, 6)), api_verified=True)
        self.enterContext(patch.object(bot, "PROVIDER", self.router()))
        self.orders = {}
        self.merchant_reads = []
        self.record = None
        self.inbound_ids = []
        self.writes = []
        self.manifest_size = len(self.terminus)
        self.timeout_after_update = False

    def tearDown(self):
        for h1 in self.h1:
            h1.assert_not_called()
        self.live_http.assert_not_called()

    def router(self):
        return ProviderRouter(self.path, self.config, verifier=SubscriptionReadiness(self.terminus))

    def request(self, method, url, **kw):
        if url.startswith(self.platega + "/"):
            self.assertIs(kw["allow_redirects"], False)
            self.assertEqual(kw["headers"]["X-MerchantId"], self.merchant)
            path = url[len(self.platega):]
            if (method, path) == ("POST", "/v2/transaction/process"):
                tx = "simulated-" + str(len(self.orders) + 1)
                body = kw["json"]
                self.orders[tx] = {"status": "CONFIRMED", "id": tx, "merchantId": self.merchant,
                                   "payload": body["payload"], "paymentDetails": body["paymentDetails"]}
                return FixtureResponse({"transactionId": tx, "url": "https://pay.example.invalid/" + tx})
            tx = path.removeprefix("/transaction/")
            self.assertEqual((method, path), ("GET", "/transaction/" + tx))
            self.merchant_reads.append(tx)
            return FixtureResponse(self.orders[tx])

        base = self.panel + "/panel/api/clients"
        self.assertTrue(url.startswith(base + "/"))
        self.assertIs(kw["allow_redirects"], False)
        self.assertEqual(kw["headers"]["Authorization"], "Bearer " + self.config.token)
        path = url[len(base):]
        if method == "GET" and path.startswith("/get/"):
            if not self.record:
                return FixtureResponse({"success": False})
            self.assertEqual(path, "/get/" + self.record["email"])
            return FixtureResponse({"success": True, "obj": {
                "client": self.record, "inboundIds": self.inbound_ids}})
        if (method, path) == ("GET", "/list/paged"):
            self.assertIsNone(self.record)
            return FixtureResponse({"success": True, "obj": {"filtered": 0, "items": []}})

        self.assertEqual(method, "POST")
        if path == "/add":
            self.assertIsNone(self.record)
            details = kw["json"]["client"]
            self.inbound_ids = kw["json"]["inboundIds"]
        else:
            self.assertEqual(path, "/update/" + self.record["email"])
            details = kw["json"]
            self.assertEqual(details["id"], self.record["uuid"])
            self.assertEqual(details["subId"], self.record["subId"])
        self.record = {**details, "uuid": details["id"], "id": 101}
        self.writes.append((path, details["expiryTime"], details["limitIp"]))
        if self.timeout_after_update and path != "/add":
            self.timeout_after_update = False
            raise TimeoutError("simulated lost response after commit")
        return FixtureResponse({"success": True, "obj": {"nodePending": False}})

    def get_manifest(self, url, **kw):
        self.assertEqual(url, self.sub + "/" + self.record["subId"])
        self.assertIs(kw["allow_redirects"], False)
        lines = [f"vless://{self.record['uuid']}@{ep}#{country}" for country, ep in self.terminus.items()]
        return FixtureResponse("\n".join(lines[:self.manifest_size]).encode())

    async def seed_order(self, key="tariff_3", *, days=30, upgrade_amount=None):
        plan = TARIFFS[key]
        amount = plan["amount"] if upgrade_amount is None else upgrade_amount
        order = await platega_client.create_payment(user_id=self.account, username=None, amount=amount,
                                                    devices=plan["devices"], days=days)
        tx = order["transaction_id"]
        await database.save_payment(transaction_id=tx, user_id=self.account, username=None, tariff=plan["name"],
                                    devices=plan["devices"], amount=amount, days=days,
                                    kind="subscription" if upgrade_amount is None else "upgrade",
                                    target_devices=None if upgrade_amount is None else plan["devices"])
        return tx

    async def test_purchase_renewal_fixed_price_upgrade_and_duplicate_processing(self):
        purchase = await self.seed_order()
        first = await bot.process_payment(purchase, self.account)
        initial_expiry = self.now + 30 * 86400
        self.assertEqual(bot.expiry_seconds(await database.get_subscription(self.account)), initial_expiry)
        self.assertTrue(first["issued_now"])
        self.assertEqual(self.inbound_ids, [1, 2, 3, 4, 5])
        self.assertEqual(self.record["totalGB"], 0)
        self.assertFalse((await bot.process_payment(purchase, self.account))["issued_now"])

        self.clock.return_value = self.now + 11 * 86400
        renewal = await self.seed_order()
        second = await bot.process_payment(renewal, self.account)
        self.assertEqual(first["subscription_url"], second["subscription_url"])
        expiry = initial_expiry + 30 * 86400
        self.assertEqual(bot.expiry_seconds(await database.get_subscription(self.account)), expiry)

        start, target = TARIFFS["tariff_3"], TARIFFS["tariff_5"]
        amount = target["amount"] - start["amount"]
        stale_math = await self.seed_order("tariff_5", days=19, upgrade_amount=amount - 1)
        with self.assertRaisesRegex(bot.H1APIError, "Заказ апгрейда устарел"):
            await bot.process_payment(stale_math, self.account)
        self.assertEqual(len(self.writes), 2)

        upgrade = await self.seed_order("tariff_5", days=19, upgrade_amount=amount)
        done = await bot.process_payment(upgrade, self.account)
        self.assertEqual((done["kind"], done["devices"], done["new_tariff"]), ("upgrade", 5, target["name"]))
        self.assertFalse((await bot.process_payment(upgrade, self.account))["issued_now"])
        active = await database.get_subscription(self.account)
        self.assertEqual((active["vpn_client_id"], active["vpn_key"], bot.expiry_seconds(active)),
                         (self.record["uuid"], first["subscription_url"], expiry))
        self.assertEqual([(write[1] // 1000, write[2]) for write in self.writes],
                         [(initial_expiry, 3), (expiry, 3), (expiry, 5)])
        self.assertEqual(self.merchant_reads, [purchase, renewal, stale_math, upgrade])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM xui_entitlement_operations WHERE completed=1").fetchone(),
                             (3,))
            self.assertEqual(db.execute("SELECT count(*) FROM subscription_expiry_targets WHERE applied=0").fetchone(),
                             (0,))

    async def test_all_tariffs_and_upgrade_paths(self):
        for offset, (source, target) in enumerate(combinations(TARIFFS, 2), start=1):
            with self.subTest(source=source, target=target):
                self.account = 100 + offset
                self.record = None
                self.writes.clear()
                start, end = TARIFFS[source], TARIFFS[target]
                initial = await self.seed_order(source)
                purchase = await bot.process_payment(initial, self.account)
                expiry = self.now + 30 * 86400
                self.assertEqual(self.writes[-1][1:], (expiry * 1000, start["devices"]))
                self.assertEqual(self.inbound_ids, [1, 2, 3, 4, 5])
                self.assertEqual(self.record["totalGB"], 0)

                upgrade = await self.seed_order(target, upgrade_amount=upgrade_price(start, end))
                await bot.process_payment(upgrade, self.account)
                self.assertEqual(self.writes[-1][1:], (expiry * 1000, end["devices"]))
                renewal = await self.seed_order(target)
                result = await bot.process_payment(renewal, self.account)
                self.assertEqual(result["subscription_url"], purchase["subscription_url"])
                self.assertEqual(self.writes[-1][1:], ((expiry + 30 * 86400) * 1000, end["devices"]))
                self.assertEqual((await database.get_payment(renewal))["amount"], end["amount"])

        # Maximum is also sold directly, and Start is renewable before an upgrade.
        for offset, key in enumerate(("tariff_10", "tariff_3"), start=1):
            with self.subTest(key=key):
                self.account = 200 + offset
                self.record = None
                self.writes.clear()
                plan = TARIFFS[key]
                for months in (1, 2):
                    transaction = await self.seed_order(key)
                    await bot.process_payment(transaction, self.account)
                    self.assertEqual(self.writes[-1][1:],
                                     ((self.now + months * 30 * 86400) * 1000, plan["devices"]))
                    self.assertEqual((await database.get_payment(transaction))["amount"], plan["amount"])

    async def test_all_tariff_chargebacks_before_issuance(self):
        for key in TARIFFS:
            with self.subTest(key=key):
                transaction = await self.seed_order(key)
                self.orders[transaction]["status"] = "CHARGEBACKED"
                result = await bot.process_payment(transaction, self.account)
                self.assertEqual(result["status"], "chargebacked")
                self.assertEqual((await database.get_payment(transaction))["status"], "chargebacked")
                self.assertIsNone(await database.get_subscription(self.account))
        self.assertEqual(self.writes, [])

    async def test_paid_retry_requires_complete_manifest_then_reuses_saved_identity_and_expiry(self):
        purchase = await self.seed_order()
        self.manifest_size = 4
        with self.assertRaises(ProvisioningUnavailable):
            await bot.process_payment(purchase, self.account)
        self.assertIsNone(await database.get_subscription(self.account))
        self.assertEqual((await database.get_payment(purchase))["status"], "confirmed")
        uuid = self.record["uuid"]
        self.assertEqual(len(self.writes), 1)
        self.clock.return_value = self.now + 3600
        self.manifest_size = 5
        with patch.object(bot, "PROVIDER", self.router()):
            finished = await bot.process_payment(purchase, self.account)
        self.assertTrue(finished["issued_now"])
        active = await database.get_subscription(self.account)
        self.assertEqual((active["vpn_client_id"], bot.expiry_seconds(active)), (uuid, self.now + 30 * 86400))
        self.assertEqual(len(self.writes), 1)

    async def test_retry_after_committed_renewal_timeout_does_not_extend_twice(self):
        purchase = await self.seed_order()
        await bot.process_payment(purchase, self.account)
        anchor = self.now + 30 * 86400
        self.timeout_after_update = True
        renewal = await self.seed_order()
        with self.assertRaises(XUIError):
            await bot.process_payment(renewal, self.account)
        self.assertEqual(bot.expiry_seconds(await database.get_subscription(self.account)), anchor)
        self.clock.return_value = anchor + 1
        with patch.object(bot, "PROVIDER", self.router()):
            result = await bot.process_payment(renewal, self.account)
        self.assertTrue(result["issued_now"])
        self.assertEqual(bot.expiry_seconds(await database.get_subscription(self.account)), anchor + 30 * 86400)
        self.assertEqual(len(self.writes), 2)

    async def test_wrong_account_or_wrong_amount_never_touches_panel(self):
        purchase = await self.seed_order()
        result = await bot.process_payment(purchase, self.account + 1)
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(self.merchant_reads, [])
        self.orders[purchase]["paymentDetails"]["amount"] += 1
        with self.assertRaisesRegex(bot.PlategaAPIError, "Сумма или валюта"):
            await bot.process_payment(purchase, self.account)
        self.assertEqual((await database.get_payment(purchase))["status"], "pending")
        self.assertEqual(self.writes, [])

    async def test_expired_upgrade_retry_only_finalizes_already_applied_state(self):
        purchase = await self.seed_order("tariff_7")
        await bot.process_payment(purchase, self.account)
        before = await database.get_subscription(self.account)
        expires = bot.expiry_seconds(before)
        self.timeout_after_update = True
        upgrade = await self.seed_order("tariff_10", days=19, upgrade_amount=50)
        with self.assertRaises(XUIError):
            await bot.process_payment(upgrade, self.account)
        self.assertEqual(self.record["limitIp"], 10)
        writes = self.writes[:]
        self.clock.return_value = expires + 1
        with patch.object(bot, "PROVIDER", self.router()):
            self.assertTrue((await bot.process_payment(upgrade, self.account))["issued_now"])
            self.assertFalse((await bot.process_payment(upgrade, self.account))["issued_now"])
        self.assertEqual(self.writes, writes)
        after = await database.get_subscription(self.account)
        self.assertEqual((after["tariff"], after["devices"], bot.expiry_seconds(after),
                          after["vpn_client_id"], after["vpn_key"]),
                         ("Максимум", 10, expires, before["vpn_client_id"], before["vpn_key"]))
