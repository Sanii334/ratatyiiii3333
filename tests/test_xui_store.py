from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import aiosqlite

from xui_store import ProvisioningConflict, finish_operation, init_xui_store, prepare_operation


@dataclass
class Identity:
    email: str = "synthetic"
    client_id: str = "uuid-test"
    subscription_id: str = "opaque-test"


class XuiStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite"
        async with aiosqlite.connect(self.path) as db:
            await db.execute("CREATE TABLE subscriptions (user_id INTEGER PRIMARY KEY, vpn_client_id TEXT)")
            await db.execute("INSERT INTO subscriptions VALUES (2, 'legacy-h1')")
            await db.commit()
        await init_xui_store(self.path)

    async def test_retry_uses_first_identity_and_expiry(self):
        first = await prepare_operation(self.path, 1, "trial:one", Identity, deployment_id="test-primary", expires_at=100, ip_limit=3)
        retry = await prepare_operation(self.path, 1, "trial:one", self.fail, deployment_id="test-primary", expires_at=999, ip_limit=7)
        self.assertEqual(first, retry)
        await finish_operation(self.path, first)
        retry = await prepare_operation(self.path, 1, "trial:one", self.fail, deployment_id="test-primary", expires_at=999, ip_limit=7)
        self.assertEqual(retry, replace(first, completed=True))

    async def test_legacy_profile_not_adopted(self):
        with self.assertRaises(ProvisioningConflict):
            await prepare_operation(self.path, 2, "trial:two", Identity, deployment_id="test-primary", expires_at=100, ip_limit=3)

    async def test_second_operation_cannot_race_first(self):
        op = await prepare_operation(self.path, 1, "paid:one", Identity, deployment_id="test-primary", expires_at=100, ip_limit=3)
        with self.assertRaises(ProvisioningConflict):
            await prepare_operation(self.path, 1, "paid:two", self.fail, deployment_id="test-primary", expires_at=200, ip_limit=5)
        await finish_operation(self.path, op)
        with self.assertRaises(ProvisioningConflict):
            await prepare_operation(self.path, 1, "different:first", self.fail, deployment_id="test-primary", expires_at=200, ip_limit=5)
        renewal = await prepare_operation(self.path, 1, "paid:two", self.fail, deployment_id="test-primary", expires_at=200, ip_limit=5,
                                          action="update")
        self.assertEqual(renewal.client_id, op.client_id)
        self.assertEqual(renewal.expires_at, 200)

    async def test_confirm_wrong_identity_or_target_fails(self):
        op = await prepare_operation(self.path, 1, "paid:one", Identity, deployment_id="test-primary", expires_at=100, ip_limit=3)
        for mutated in (replace(op, expires_at=999), replace(op, client_id="not-owned")):
            with self.assertRaises(ProvisioningConflict):
                await finish_operation(self.path, mutated)
        with self.assertRaises(ProvisioningConflict):
            await prepare_operation(self.path, 2, "paid:one", self.fail, deployment_id="test-primary", expires_at=100, ip_limit=3)
        with self.assertRaises(ProvisioningConflict):
            await prepare_operation(self.path, 1, "paid:one", self.fail, deployment_id="test-primary", expires_at=100, ip_limit=3,
                                    action="revoke")

    async def test_retry_cannot_retarget_panel_deployment(self):
        await prepare_operation(self.path, 1, "paid:one", Identity,
                                deployment_id="original", expires_at=100, ip_limit=3)
        with self.assertRaises(ProvisioningConflict):
            await prepare_operation(self.path, 1, "paid:one", self.fail,
                                    deployment_id="replacement", expires_at=100, ip_limit=3)
