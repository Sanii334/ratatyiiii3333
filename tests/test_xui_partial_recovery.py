import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_xui_client import FakeResponse, PanelSession
from xui_client import XUIClient, XUIConfig, XUIError, XUIIdentity
from xui_provisioning import ProvisioningUnavailable, provision_subscription


class PartialPanel(PanelSession):
    def __init__(self):
        super().__init__()
        self.create_count = 4
        self.attach_count = None
        self.attach_result = True
        self.apply_during_inventory = False
        self.inventory = [dict(id=i, protocol="vless", enable=True,
                               excludeFromSub=False, expiryTime=0) for i in range(1, 6)]

    def request(self, method, url, **kwargs):
        if method == "GET" and url == self.root.removesuffix("/clients") + "/inbounds/list/slim":
            if self.apply_during_inventory:
                self.attachments = [1, 2, 3, 4, 5]
            return FakeResponse({"success": True, "obj": self.inventory})
        if method == "POST" and url == self.root + "/add":
            body = kwargs["json"]
            self.writes.append(("/add", body))
            self.record = self._record(body["client"])
            self.attachments = body["inboundIds"][:self.create_count]
            return FakeResponse({"success": self.create_count == len(body["inboundIds"]), "obj": None})
        if method == "POST" and url.endswith("/attach"):
            body = kwargs["json"]
            assert url == self.root + "/" + self.record["email"] + "/attach"
            assert set(body) == {"inboundIds"} and not (set(body["inboundIds"]) & set(self.attachments))
            self.writes.append(("/attach", body))
            self.attachments += body["inboundIds"][:self.attach_count]
            if self.attach_result == "timeout":
                return FakeResponse(TimeoutError())
            if self.attach_result == "pending":
                return FakeResponse({"success": True, "obj": {"nodePending": True}})
            return FakeResponse({"success": self.attach_result, "obj": None})
        return super().request(method, url, **kwargs)


class PartialRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.panel = PartialPanel()
        self.config = XUIConfig("https://panel.example.invalid/private", "f"*24,
                                "https://sub.example.invalid/sub", (1, 2, 3, 4, 5), True)
        self.client = XUIClient(self.config, self.panel)
        self.identity = XUIIdentity.generate()
        self.expiry = 2_000_000_000
        self.enterContext(patch("xui_client.time.time", return_value=self.expiry-1))

    async def ensure(self):
        return await self.client.ensure(self.identity, self.expiry, 3)

    async def start_with_partial(self):
        with self.assertRaisesRegex(XUIError, "write is not confirmed"):
            await self.ensure()
        self.assertEqual([path for path, _ in self.panel.writes], ["/add"])

    async def test_strict_read_and_lifecycle_reject_partial_before_pending_ensure_repairs_only_missing(self):
        await self.start_with_partial()
        with self.assertRaises(XUIError):
            await self.client.read(self.identity)
        with self.assertRaises(XUIError):
            await self.client.update(self.identity, self.expiry + 10, 5)
        with self.assertRaises(XUIError):
            await self.client.revoke(self.identity)
        original = dict(self.panel.record)
        state = await self.ensure()
        self.assertEqual(state.inbound_ids, (1, 2, 3, 4, 5))
        self.assertEqual(self.panel.writes[-1], ("/attach", {"inboundIds": [5]}))
        self.assertEqual(self.panel.record, original)
        await self.ensure()
        self.assertEqual(len(self.panel.writes), 2)

    async def test_no_second_attempt_in_same_call_and_new_read_does_not_resend_committed_timeout(self):
        await self.start_with_partial()
        self.panel.attach_result = "timeout"
        with self.assertRaisesRegex(XUIError, "write is not confirmed"):
            await self.ensure()
        self.assertEqual(len(self.panel.writes), 2)
        await self.ensure()
        self.assertEqual(len(self.panel.writes), 2)

    async def test_second_partial_failure_retries_only_remaining_confirmed_gap(self):
        self.panel.create_count = 3
        await self.start_with_partial()
        self.panel.attach_count = 1
        self.panel.attach_result = False
        with self.assertRaisesRegex(XUIError, "write is not confirmed"):
            await self.ensure()
        self.assertEqual(self.panel.writes[-1], ("/attach", {"inboundIds": [4, 5]}))
        self.panel.attach_result = True
        await self.ensure()
        self.assertEqual(self.panel.writes[-1], ("/attach", {"inboundIds": [5]}))

    async def test_inbound_already_applied_during_preflight_is_not_sent_again(self):
        await self.start_with_partial()
        self.panel.apply_during_inventory = True
        await self.ensure()
        self.assertEqual(len(self.panel.writes), 1)

    async def test_extra_duplicate_empty_and_wrong_identity_scope_or_type_never_write(self):
        await self.start_with_partial()
        original = dict(self.panel.record)
        bad_ids = ([1, 2, 3, 99], [1, 2, 3, 3], [], [1, 2, 3, True])
        for ids in bad_ids:
            with self.subTest(ids=ids), self.assertRaises(XUIError):
                self.panel.attachments = ids
                await self.ensure()
        self.panel.attachments = [1, 2, 3, 4]
        for change in ({"uuid": XUIIdentity.generate().client_id}, {"subId": "different"},
                       {"email": "different"}, {"enable": False}, {"limitIp": 7},
                       {"expiryTime": (self.expiry-1)*1000}, {"totalGB": 1}, {"password": "unexpected"}):
            with self.subTest(field=tuple(change)), self.assertRaises(XUIError):
                self.panel.record = {**original, **change}
                await self.ensure()
        self.panel.record = original
        self.panel.inventory[4]["protocol"] = "trojan"
        with self.assertRaisesRegex(XUIError, "no longer eligible"):
            await self.ensure()
        self.assertEqual(len(self.panel.writes), 1)

    async def test_successful_attach_and_central_readback_do_not_complete_without_readiness(self):
        op = SimpleNamespace(
            email=self.identity.email, client_id=self.identity.client_id,
            subscription_id=self.identity.subscription_id, completed=False,
            expires_at=self.expiry, ip_limit=3,
        )
        readiness = AsyncMock(return_value=False)
        prepare = AsyncMock(return_value=op)
        finish = AsyncMock()

        async def provision():
            return await provision_subscription(
                "fixture-db", self.client, user_id=42, operation_id="fixture-trial",
                expires_at=self.expiry, ip_limit=3, readiness=readiness,
            )
        with patch("xui_provisioning.prepare_operation", prepare), patch("xui_provisioning.finish_operation", finish):
            with self.assertRaisesRegex(XUIError, "write is not confirmed"):
                await provision()
            readiness.assert_not_awaited()
            self.panel.attach_result = "pending"
            with self.assertRaisesRegex(XUIError, "pending node"):
                await provision()
            readiness.assert_not_awaited()
            with self.assertRaises(ProvisioningUnavailable):
                await provision()
            self.assertEqual(len(self.panel.writes), 2)
            finish.assert_not_awaited()
            readiness.return_value = True
            self.assertEqual(await provision(), self.client.subscription_url(self.identity))
            self.assertEqual(len(self.panel.writes), 2)
            finish.assert_awaited_once_with("fixture-db", op)
