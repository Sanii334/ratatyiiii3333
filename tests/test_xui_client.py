import json
import unittest

from xui_client import XUIClient, XUIConfig, XUIError, XUIIdentity


class FakeResponse:
    content_type = "application/json"

    def __init__(self, envelope, status=200):
        self.status = status
        self.content = self
        self.envelope = envelope

    async def __aenter__(self):
        if isinstance(self.envelope, Exception):
            raise self.envelope
        return self

    async def __aexit__(self, *args):
        return None

    async def iter_chunked(self, size):
        payload = json.dumps(self.envelope).encode()
        for start in range(0, len(payload), size):
            yield payload[start:start + size]


class PanelSession:
    root = "https://panel.example.invalid/private/panel/api/clients"

    def __init__(self):
        self.record = None
        self.attachments = None
        self.writes = []
        self.pending_create = False
        self.timeout_after_create = False
        self.fail_lookup = False
        self.fail_absence = False

    def request(self, method, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        assert kwargs["headers"]["Authorization"].startswith("Bearer ")
        assert url.startswith(self.root + "/")
        path = url[len(self.root):]
        if method == "GET" and path.startswith("/get/"):
            if self.fail_lookup:
                return FakeResponse({"success": False}, status=302)
            if self.record is None:
                return FakeResponse({"success": False, "msg": "localized error"})
            return FakeResponse({"success": True, "obj": {"client": self.record, "inboundIds": self.attachments}})
        if method == "GET" and path == "/list/paged":
            assert kwargs["params"]["pageSize"] == 1
            assert kwargs["params"]["search"].startswith("vz-")
            return FakeResponse({"success": True, "obj": {"filtered": 1 if self.fail_absence else 0, "items": []}})
        body = kwargs["json"]
        self.writes.append((path, body))
        if method != "POST":
            raise AssertionError("Unexpected method")
        if path == "/add":
            self.attachments = body["inboundIds"]
            self.record = self._record(body["client"])
            if self.timeout_after_create:
                return FakeResponse(TimeoutError())
            return FakeResponse({"success": True, "obj": {"nodePending": self.pending_create}})
        if path.startswith("/update/"):
            self.record = self._record(body)
            return FakeResponse({"success": True, "obj": None})
        raise AssertionError("Unexpected path")

    @staticmethod
    def _record(body):
        return {**body, "id": 100, "uuid": body["id"]}


class XUIClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.values = dict(panel_url="https://panel.example.invalid/private/",
                           token="f" * 24, subscription_base_url="https://sub.example.invalid/sub/",
                           inbound_ids=(5, 2, 4, 1, 3), api_verified=True)
        self.config = XUIConfig(**self.values)
        self.session = PanelSession()
        self.client = XUIClient(self.config, self.session)
        self.identity = XUIIdentity.generate()
        self.expiry = 1798000000

    async def test_create_renew_revoke_keep_identity_expiry_policy_and_no_quota(self):
        self.assertIsNone(await self.client.read(self.identity))
        first = await self.client.ensure(self.identity, self.expiry, 3)
        self.assertEqual(first.inbound_ids, (1, 2, 3, 4, 5))
        self.assertEqual(first.expires_at, self.expiry)
        self.assertEqual(first.ip_limit, 3)
        self.assertTrue(first.enabled)
        url = self.client.subscription_url(self.identity)
        self.assertEqual(url, "https://sub.example.invalid/sub/" + self.identity.subscription_id)
        self.assertEqual(first, await self.client.ensure(self.identity, self.expiry, 3))
        self.assertEqual(len(self.session.writes), 1)
        update = await self.client.update(self.identity, self.expiry + 100, 5)
        self.assertEqual(update.expires_at, self.expiry + 100)
        self.assertEqual(update.ip_limit, 5)
        self.assertEqual(self.client.subscription_url(self.identity), url)
        revoke = await self.client.revoke(self.identity)
        self.assertFalse(revoke.enabled)
        self.assertEqual(revoke.expires_at, update.expires_at)
        self.assertEqual(len(self.session.writes), 3)
        self.assertEqual(self.session.writes[0][1]["client"]["expiryTime"], self.expiry * 1000)
        self.assertEqual(self.session.writes[0][1]["client"]["totalGB"], 0)

    async def test_timeout_committed_write_recovers_same_identity_without_repeat(self):
        self.session.timeout_after_create = True
        with self.assertRaisesRegex(XUIError, "write is not confirmed"):
            await self.client.ensure(self.identity, self.expiry, 3)
        # Subsequent reconciliation may inspect central state without reissuing.
        state = await self.client.read(self.identity)
        self.assertEqual(state, await self.client.ensure(self.identity, self.expiry, 3))
        self.assertEqual(len(self.session.writes), 1)

    async def test_v311_updates_preserve_existing_extra_controls(self):
        await self.client.ensure(self.identity, self.expiry, 3)
        existing = {"limitHwid": 2, "resetDay": 22, "resetWeekday": 3,
                    "resetMax": 4, "trafficReset": "monthly",
                    "trafficResetDay": 12, "clientHostRuleIds": [8]}
        self.session.record.update(existing)
        await self.client.update(self.identity, self.expiry + 1, 5)
        payload = self.session.writes[-1][1]
        self.assertEqual({key: payload[key] for key in existing}, existing)

    async def test_auth_failure_redirect_or_indeterminate_absence_cannot_create(self):
        self.session.fail_lookup = True
        with self.assertRaises(XUIError):
            await self.client.ensure(self.identity, self.expiry, 3)
        self.session.fail_lookup = False
        self.session.fail_absence = True
        with self.assertRaises(XUIError):
            await self.client.ensure(self.identity, self.expiry, 3)
        self.assertEqual(self.session.writes, [])

    async def test_wrong_inbounds_or_identity_refuse_to_mutate(self):
        await self.client.ensure(self.identity, self.expiry, 3)
        self.session.attachments = [1, 2, 3, 4]
        with self.assertRaises(XUIError):
            await self.client.revoke(self.identity)
        self.session.attachments = [1, 2, 3, 4, 5]
        self.session.record["uuid"] = XUIIdentity.generate().client_id
        with self.assertRaises(XUIError):
            await self.client.update(self.identity, self.expiry, 5)
        self.assertEqual(len(self.session.writes), 1)

    async def test_reported_pending_node_write_not_accepted(self):
        self.session.pending_create = True
        with self.assertRaises(XUIError):
            await self.client.ensure(self.identity, self.expiry, 3)

    def test_unverified_and_unsafe_config_rejected_and_credentials_not_rendered(self):
        for alteration in ({"api_verified": False}, {"panel_url": "http://panel.example.invalid"},
                           {"subscription_base_url": "https://sub.example.invalid/sub?secret=bad"},
                           {"inbound_ids": (True,)}, {"inbound_ids": (1, 1)}):
            with self.subTest(alteration=alteration), self.assertRaises(ValueError):
                XUIConfig(**{**self.values, **alteration})
        self.assertNotIn(self.config.token, repr(self.config))
        self.assertNotIn(self.identity.subscription_id, repr(self.identity))
