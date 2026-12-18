"""Lifecycle tests against a fake panel. No Telegram, payments, or network."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from xui_provisioning import ProvisioningUnavailable, provision_subscription
from xui_store import ProvisioningConflict, init_xui_store


class FirstIssuanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "new-xui.sqlite3"
        self.expiry = 1_900_000_000
        self.inbounds = (3, 5, 8, 13, 21)
        self.target = SimpleNamespace(
            expires_at=self.expiry, ip_limit=3, enabled=True, inbound_ids=self.inbounds,
        )
        self.panel = SimpleNamespace(
            config=SimpleNamespace(inbound_ids=self.inbounds, panel_url="https://panel.test",
                                   subscription_base_url="https://subs.example.invalid/s"),
            ensure=AsyncMock(),
            read=AsyncMock(return_value=self.target),
            subscription_url=lambda identity: "https://subs.example.invalid/s/" + identity.subscription_id,
        )
        self.readiness = AsyncMock(return_value=True)

    async def asyncSetUp(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE subscriptions(user_id INTEGER PRIMARY KEY, vpn_client_id TEXT)")
        await init_xui_store(self.path)

    async def issue(self, *, operation_id="trial:42", expires_at=None, ip_limit=3):
        return await provision_subscription(
            self.path, self.panel, user_id=42, operation_id=operation_id,
            expires_at=self.expiry if expires_at is None else expires_at, ip_limit=ip_limit,
            readiness=self.readiness,
        )

    async def test_central_readback_alone_cannot_complete_issuance(self):
        self.readiness.return_value = False
        with self.assertRaises(ProvisioningUnavailable):
            await self.issue()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT completed FROM xui_entitlement_operations").fetchone(), (0,))
        self.readiness.return_value = True
        await self.issue()
        self.assertEqual(self.panel.ensure.await_args_list[0], self.panel.ensure.await_args_list[1])

    async def test_ambiguous_write_retries_with_same_durable_identity_and_absolute_expiry(self):
        self.panel.ensure.side_effect = [TimeoutError(), None]
        with self.assertRaises(TimeoutError):
            await self.issue()
        self.panel.read.assert_not_awaited()
        url = await self.issue(expires_at=self.expiry + 600)
        first, second = self.panel.ensure.await_args_list
        self.assertEqual(first, second)
        self.assertEqual(first.kwargs, {"expires_at": self.expiry, "ip_limit": 3})
        self.assertEqual(url, await self.issue())
        self.assertEqual(self.panel.ensure.await_count, 2)  # completion persists between requests

    async def test_missing_inbound_keeps_operation_recoverable_without_issuing_url(self):
        self.panel.read.return_value = SimpleNamespace(
            expires_at=self.expiry, ip_limit=3, enabled=True, inbound_ids=self.inbounds[:-1],
        )
        with self.assertRaises(ProvisioningUnavailable):
            await self.issue()
        self.panel.read.return_value = self.target
        await self.issue()
        self.assertEqual(self.panel.ensure.await_count, 2)
        self.assertEqual(self.panel.ensure.await_args_list[0], self.panel.ensure.await_args_list[1])

    async def test_completed_replay_does_not_change_revoked_or_updated_panel_state(self):
        await self.issue()
        self.panel.read.return_value = SimpleNamespace(
            expires_at=self.expiry, ip_limit=3, enabled=False, inbound_ids=self.inbounds,
        )
        with self.assertRaises(ProvisioningUnavailable):
            await self.issue()
        self.panel.ensure.assert_awaited_once()

    async def test_bad_target_and_url_cannot_complete(self):
        self.panel.read.return_value = SimpleNamespace(
            expires_at=self.expiry + 1, ip_limit=3, enabled=True, inbound_ids=self.inbounds,
        )
        with self.assertRaises(ProvisioningUnavailable):
            await self.issue()
        self.panel.read.return_value = self.target
        self.panel.subscription_url = lambda _: "http://subs.example.invalid/unsafe"
        with self.assertRaises(ProvisioningUnavailable):
            await self.issue()
        self.panel.subscription_url = lambda _: "https://subs.example.invalid/test"
        await self.issue()
        self.assertEqual(self.panel.ensure.await_count, 3)

    async def test_legacy_remote_profile_is_never_adopted_or_mutated(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO subscriptions VALUES (42, 'old-h1-uuid')")
        with self.assertRaises(ProvisioningConflict):
            await self.issue()
        self.panel.ensure.assert_not_awaited()
        self.panel.read.assert_not_awaited()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT vpn_client_id FROM subscriptions").fetchone(), ("old-h1-uuid",))
            self.assertEqual(db.execute("SELECT count(*) FROM xui_entitlement_bindings").fetchone(), (0,))
