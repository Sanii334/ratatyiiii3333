"""Offline pilot acceptance: real startup, dispatcher, SQLite, provider and verifier.

Only the Telegram/panel/public-subscription transports and unrelated infinite
monitors are replaced. This exercises release wiring, not real VPN connectivity.
"""
import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import Update

import bot
import database


class Response:
    status = 200
    headers = {}

    def __init__(self, payload):
        is_json = isinstance(payload, dict)
        self.payload = json.dumps(payload).encode() if is_json else payload
        self.content_type = "application/json" if is_json else "text/plain"
        self.content_length = len(self.payload)
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def iter_chunked(self, _):
        yield self.payload


class PilotBotSmoke(unittest.IsolatedAsyncioTestCase):
    USER = 42
    TRIAL = "🎁 Пробный период"
    ACCOUNT = "📱 Моя подписка"
    SERVERS = "🌍 Серверы"
    PANEL = "https://admin.example.invalid/private"
    SUB = "https://links.example.invalid/sub"

    def setUp(self):
        self.now = int(time.time())
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "pilot.db"
        self.countries = {c: c.lower() + ".example.invalid:443" for c in ("DE", "CH", "NL", "US", "FI")}
        self.manifest_size = len(self.countries)
        self.offline_countries = set()
        self.record = None
        self.ids = []
        self.writes = self.fetches = 0
        self.replies = []
        self.enterContext(patch.dict(os.environ, {
            "VPN_PROVIDER": "xui", "XUI_ROLLOUT_APPROVED": "1", "XUI_PILOT_USER_IDS": str(self.USER),
            "XUI_COUNTRY_ENDPOINTS": json.dumps(self.countries),
            "XUI_COUNTRY_INBOUNDS": json.dumps(dict(zip(self.countries, range(1, 6)))),
            "XUI_PANEL_URL": self.PANEL, "XUI_SUBSCRIPTION_BASE_URL": self.SUB,
            "XUI_API_TOKEN": "offline-fixture-only", "LTE_MODE": "off",
        }, clear=True))
        for module in (bot, database):
            self.enterContext(patch.object(module, "DB_NAME", str(self.path)))
            self.enterContext(patch.object(module, "CONFIGURED_DB_PATH", ""))
        self.enterContext(patch.object(bot, "BOT_TOKEN", "123456789:offline-fixture-only"))
        self.enterContext(patch.object(bot, "TRIAL_CAMPAIGN_ENABLED", False))
        self.enterContext(patch.object(bot, "PROVIDER", None))
        self.clock = self.enterContext(patch.object(bot, "time", return_value=self.now))
        self.h1 = [self.enterContext(patch.object(bot, name, new_callable=AsyncMock))
                   for name in ("check_h1_on_startup", "get_inbounds", "get_client", "create_vpn_client")]
        for name in ("subscription_monitor", "payment_monitor"):
            self.enterContext(patch.object(bot, name, self.idle))

        async def telegram(_session, _bot, method, timeout=None):
            self.assertEqual(method.__api_method__, "sendMessage")
            self.replies.append(method.text)
            return True

        self.enterContext(patch.object(AiohttpSession, "make_request", telegram))
        self.enterContext(patch.object(aiohttp.ClientSession, "request", self.management))
        self.enterContext(patch.object(aiohttp.ClientSession, "get", self.manifest))
        self.unexpected = self.enterContext(patch.object(aiohttp.ClientSession, "_request",
                                                         side_effect=AssertionError("unexpected real HTTP")))

    def tearDown(self):
        self.unexpected.assert_not_called()
        for mock in self.h1:
            mock.assert_not_called()

    @staticmethod
    async def idle(*_):
        await asyncio.Event().wait()

    def management(self, method, url, **kw):
        base = self.PANEL + "/panel/api/clients"
        self.assertTrue(url.startswith(base + "/"))
        self.assertIs(kw["allow_redirects"], False)
        self.assertEqual(kw["headers"]["Authorization"], "Bearer offline-fixture-only")
        path = url[len(base):]
        if method == "GET" and path.startswith("/get/"):
            if self.record is None:
                return Response({"success": False})
            self.assertEqual(path, "/get/" + self.record["email"])
            return Response({"success": True, "obj": {"client": self.record, "inboundIds": self.ids}})
        if (method, path) == ("GET", "/list/paged"):
            self.assertIsNone(self.record)
            return Response({"success": True, "obj": {"filtered": 0, "items": []}})
        self.assertEqual((method, path), ("POST", "/add"))
        self.assertIsNone(self.record)
        self.writes += 1
        client = kw["json"]["client"]
        self.record = {**client, "id": 101, "uuid": client["id"]}
        self.ids = kw["json"]["inboundIds"]
        return Response({"success": True, "obj": {"nodePending": False}})

    def manifest(self, url, **kw):
        self.assertIs(kw["allow_redirects"], False)
        if url.startswith(self.PANEL + "/panel/api/"):
            self.assertEqual(kw["headers"]["Authorization"], "Bearer offline-fixture-only")
            path = url.removeprefix(self.PANEL + "/panel/api")
            master = {"panelGuid": "master", "xray": {"state": "running", "errorMsg": ""}}
            inbounds, nodes = [], []
            for index, country in enumerate(self.countries, start=1):
                local = country == "DE"
                origin = "master" if local else country
                inbounds.append(dict(id=index, originNodeGuid=origin, nodeId=None if local else index,
                                     protocol="vless", enable=True, expiryTime=0, excludeFromSub=False))
                if not local:
                    nodes.append(dict(id=index, guid=origin, parentGuid="master", enable=True,
                                      status="offline" if country in self.offline_countries else "online",
                                      xrayState="running", xrayError="", configDirty=False,
                                      lastHeartbeat=int(time.time())))
            return Response({"success": True, "obj": {
                "/server/status": master, "/nodes/list": nodes, "/inbounds/list/slim": inbounds,
            }[path]})
        self.assertEqual(url, self.SUB + "/" + self.record["subId"])
        self.fetches += 1
        profiles = [f"vless://{self.record['uuid']}@{ep}#{country}"
                    for country, ep in self.countries.items()]
        return Response("\n".join(profiles[:self.manifest_size]).encode())

    async def boot(self, *commands):
        start = len(self.replies)

        async def poll(client):
            for i, (user, text) in enumerate(commands, start=1):
                await bot.dp.feed_update(client, Update.model_validate({"update_id": i, "message": {
                    "message_id": i, "date": self.now, "chat": {"id": user, "type": "private"},
                    "from": {"id": user, "is_bot": False, "first_name": "QA"}, "text": text,
                }}))
        with patch.object(bot.dp, "start_polling", poll):
            await bot.main()
        return "\n".join(self.replies[start:])

    async def test_pilot_trial_from_dispatcher_and_restart(self):
        text = await self.boot((self.USER, self.SERVERS), (self.USER, self.TRIAL))
        for name in ("Германия", "Швейцария", "Нидерланды", "Финляндия", "США"):
            self.assertIn(name, text)
        link = self.SUB + "/" + self.record["subId"]
        self.assertIn(link, text)
        self.assertEqual(self.ids, [1, 2, 3, 4, 5])
        self.assertGreaterEqual(self.fetches, 1)
        self.assertEqual(self.record["expiryTime"], (self.now + 3 * 86400) * 1000)
        self.assertEqual((self.record["limitIp"], self.record["totalGB"]), (3, 0))
        self.clock.return_value = self.now + 500
        again = await self.boot((self.USER, self.TRIAL))
        self.assertNotIn(link, again)
        account = await self.boot((self.USER, self.ACCOUNT))
        self.assertIn(link, account)
        self.assertEqual(self.writes, 1)
        saved = await database.get_subscription(self.USER)
        self.assertEqual((saved["devices"], bot.expiry_seconds(saved)), (3, self.now + 3 * 86400))
        self.assertEqual(saved["vpn_client_id"], self.record["uuid"])
        for absent in ("LTE", "Польш", "Швеци"):
            self.assertNotIn(absent, text + again + account)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT status FROM trial_claims").fetchall(), [("claimed",)])
            self.assertEqual(db.execute("SELECT completed FROM xui_entitlement_operations").fetchall(), [(1,)])

    async def test_partial_manifest_then_retry_does_not_issue_early_or_extend_trial(self):
        outside = await self.boot((self.USER + 1, self.TRIAL))
        self.assertNotIn(self.SUB, outside)
        self.assertEqual(self.writes, 0)
        self.manifest_size = 4
        refused = await self.boot((self.USER, self.TRIAL))
        self.assertGreater(self.fetches, 0)
        self.assertNotIn(self.SUB, refused)
        self.assertIsNone(await database.get_subscription(self.USER))
        self.assertEqual(self.writes, 1)
        self.clock.return_value = self.now + 600
        self.manifest_size = 5
        issued = await self.boot((self.USER, self.TRIAL))
        self.assertIn(self.SUB + "/" + self.record["subId"], issued)
        self.assertEqual(self.writes, 1)
        self.assertEqual(bot.expiry_seconds(await database.get_subscription(self.USER)), self.now + 3 * 86400)

    async def test_server_menu_omits_a_node_reported_offline(self):
        self.offline_countries.add("CH")
        text = await self.boot((self.USER, self.SERVERS))
        for name in ("Германия", "Нидерланды", "Финляндия", "США"):
            self.assertIn(name, text)
        self.assertNotIn("Швейцария", text)
