import json
import unittest
from unittest.mock import patch

from xui_client import XUIConfig
from xui_inventory import COUNTRY_ORDER, MAX_HEARTBEAT_AGE, available_countries

NOW = 2_000_000_000


class Response:
    def __init__(self, value, *, status=200, age=None, content_type="application/json"):
        self.status = status
        self.content_type = content_type
        self.headers = {} if age is None else {"Age": age}
        self.content = self
        self.value = value

    async def __aenter__(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self

    async def __aexit__(self, *_):
        return False

    async def iter_chunked(self, _):
        yield json.dumps(self.value).encode()


class Panel:
    prefix = "https://master.test/admin/panel/api"

    def __init__(self, case):
        self.case = case
        self.inbounds = [dict(id=i, protocol="vless", enable=True, expiryTime=0,
                              excludeFromSub=False,
                              originNodeGuid="master" if i == 1 else f"node-{i}")
                         for i in range(1, 6)]
        self.nodes = [dict(id=i+100, guid=f"node-{i}", parentGuid="master",
                           status="online", enable=True, lastHeartbeat=NOW-3,
                           configDirty=False, xrayState="running", xrayError="")
                      for i in range(2, 6)]
        for inbound in self.inbounds[1:]:
            inbound["nodeId"] = inbound["id"] + 100
        self.values = {"/server/status": {"panelGuid": "master", "xray": {"state": "running", "errorMsg": ""}},
                       "/nodes/list": self.nodes, "/inbounds/list/slim": self.inbounds}
        self.responses = {}
        self.paths = []

    def get(self, url, *, headers, timeout, allow_redirects, ssl):
        self.case.assertTrue(url.startswith(self.prefix))
        self.case.assertEqual(headers["Authorization"], "Bearer " + "x"*24)
        self.case.assertEqual(headers["Cache-Control"], "no-cache")
        self.case.assertIs(allow_redirects, False)
        self.case.assertIs(ssl, True)
        self.case.assertEqual(timeout.total, 4)
        path = url[len(self.prefix):]
        self.paths.append(path)
        return self.responses.get(path) or Response({"success": True, "obj": self.values[path]})


class InventoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.panel = Panel(self)
        self.config = XUIConfig("https://master.test/admin", "x"*24, "https://sub.test/s",
                                (1, 2, 3, 4, 5), True)
        self.mapping = dict(zip(COUNTRY_ORDER, self.config.inbound_ids))
        self.enterContext(patch("xui_inventory.time.time", return_value=NOW))

    async def get(self):
        return await available_countries(self.config, self.mapping, self.panel)

    async def test_verified_topology_respects_configured_codes_only(self):
        # Unapproved inbounds and operator-provided names never become country labels.
        self.panel.inbounds.append(dict(id=99, remark="PL"))
        self.panel.nodes[0]["name"] = "not a country"
        self.assertEqual(await self.get(), COUNTRY_ORDER)
        self.assertCountEqual(self.panel.paths, ["/server/status", "/nodes/list", "/inbounds/list/slim"])

    async def test_offline_stale_future_and_nonrunning_are_excluded(self):
        self.panel.nodes[0]["status"] = "offline"
        self.panel.nodes[1]["lastHeartbeat"] = NOW-MAX_HEARTBEAT_AGE-1
        self.panel.nodes[2]["lastHeartbeat"] = NOW+1
        self.panel.nodes[3]["xrayState"] = "error"
        self.assertEqual(await self.get(), ("DE",))
        self.panel.values["/server/status"]["xray"]["state"] = "stop"
        self.assertEqual(await self.get(), ())

    async def test_hidden_disabled_or_expired_inbounds_and_dirty_node(self):
        self.panel.inbounds[0]["enable"] = False
        self.panel.inbounds[1]["excludeFromSub"] = True
        self.panel.inbounds[2]["expiryTime"] = (NOW-1)*1000
        self.panel.nodes[2]["configDirty"] = True
        self.assertEqual(await self.get(), ("FI",))

    async def test_ambiguous_or_not_direct_node_placement_stays_hidden(self):
        self.panel.inbounds[2]["originNodeGuid"] = self.panel.nodes[0]["guid"]
        self.panel.nodes[2]["transitive"] = True
        self.panel.nodes.append(dict(self.panel.nodes[3]))
        self.assertEqual(await self.get(), ("DE",))

    async def test_bad_config_refuses_request(self):
        self.mapping["FI"] = 6
        self.assertEqual(await self.get(), ())
        self.assertEqual(self.panel.paths, [])
        self.mapping["PL"] = 5
        self.assertEqual(await self.get(), ())

    async def test_failed_unauthenticated_cached_or_malformed_snapshot_is_not_reused(self):
        self.assertEqual(await self.get(), COUNTRY_ORDER)
        for response in (Response({}, status=403), Response({}, status=302),
                         Response({}, content_type="text/html"), Response(TimeoutError()),
                         Response({"success": True, "obj": self.panel.nodes}, age="10"),
                         Response({"success": "true", "obj": self.panel.nodes}),
                         Response({"success": True, "obj": {}})):
            with self.subTest(response=response):
                self.panel.responses["/nodes/list"] = response
                self.assertEqual(await self.get(), ())
