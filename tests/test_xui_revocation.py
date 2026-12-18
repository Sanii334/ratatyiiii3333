from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

import aiosqlite

from xui_client import XUIConfig, XUIError, XUIIdentity, XUIState
from xui_provisioning import ProvisioningUnavailable, deployment_id
from xui_revocation import NodeRevocationEvidence, PilotRevocationGrant, revoke_pilot_subscription
from xui_store import finish_operation, init_xui_store, prepare_operation


class FixturePanel:
    def __init__(self, identity, expires_at, ip_limit):
        self.config = XUIConfig("https://panel.example.net/admin", "T" * 24,
                                "https://public.example.net/sub", (5, 1, 2, 4, 3), True)
        self.identity = identity
        self.state = XUIState(expires_at, ip_limit, True, self.config.inbound_ids)
        self.disabled_nodes = set()
        self.write_count = 0
        self.partial = False

    async def read(self, identity):
        if identity != self.identity:
            raise AssertionError("Unexpected identity")
        return self.state

    async def revoke(self, identity):
        if identity != self.identity:
            raise AssertionError("Unexpected identity")
        self.write_count += 1
        self.state = replace(self.state, enabled=False)
        if self.partial:
            self.disabled_nodes.update(self.config.inbound_ids[:-1])
            raise XUIError("secret subscription URL")
        self.disabled_nodes.update(self.config.inbound_ids)
        return self.state

    async def verify_node(self, node_id, identity, target):
        if identity != self.identity or target.enabled is not False:
            raise AssertionError("Expected exact disabled target")
        # The fixture reads a node-local set. The evidence is not produced
        # from the panel mutation or from its central state/manifest.
        return NodeRevocationEvidence(deployment_id(self.config), node_id, self.identity.client_id,
                                      target.expires_at, target.ip_limit, node_id in self.disabled_nodes)


class RevocationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "isolated.sqlite"
        self.id = XUIIdentity.generate()
        self.grant = PilotRevocationGrant(42, "fixture:revoke:42", self.id.client_id, 1_798_000_000, 5)
        self.client = FixturePanel(self.id, self.grant.expires_at, self.grant.ip_limit)
        await init_xui_store(self.path)
        async with aiosqlite.connect(self.path) as db:
            await db.execute("CREATE TABLE subscriptions(user_id PRIMARY KEY, vpn_client_id, status, expires_at)")
            await db.execute("INSERT INTO subscriptions VALUES (42, NULL, 'active', 'original-expiry')")
            await db.commit()
        original = await prepare_operation(
            self.path, 42, "fixture:first:42", lambda: self.id, expires_at=self.grant.expires_at,
            ip_limit=self.grant.ip_limit, deployment_id=deployment_id(self.client.config),
        )
        await finish_operation(self.path, original)
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE subscriptions SET vpn_client_id=? WHERE user_id=42", (self.id.client_id,))
            await db.commit()

    async def revoke(self, *, grant=None, pilot_user_ids=frozenset({42}), verifier="fixture"):
        if verifier == "fixture":
            verifier = self.client.verify_node
        return await revoke_pilot_subscription(
            self.path, self.client, grant=grant or self.grant,
            pilot_user_ids=pilot_user_ids, verify_node=verifier,
        )

    async def query(self, statement, args=()):
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(statement, args) as cur:
                return await cur.fetchall()

    async def revoke_record(self):
        return await self.query("SELECT user_id, expires_at, ip_limit, action, completed FROM "
                                "xui_entitlement_operations WHERE operation_id=?", (self.grant.operation_id,))

    async def test_happy_path_and_idempotent_replay_leave_issue_subscription_and_binding_unchanged(self):
        expected = replace(self.client.state, enabled=False)
        for _ in range(2):
            self.assertEqual(await self.revoke(), expected)
        self.assertEqual(self.client.write_count, 1)
        self.assertEqual(await self.revoke_record(), [(42, self.grant.expires_at, 5, "revoke", 1)])
        self.assertEqual(await self.query("SELECT user_id, vpn_client_id, status, expires_at FROM subscriptions"),
                         [(42, self.id.client_id, "active", "original-expiry")])
        self.assertEqual(await self.query("SELECT completed FROM xui_entitlement_operations WHERE action='ensure'"),
                         [(1,)])
        self.assertEqual(await self.query("SELECT email, client_id, subscription_id FROM xui_entitlement_bindings"),
                         [(self.id.email, self.id.client_id, self.id.subscription_id)])

    async def test_wrong_identity_missing_grant_verifier_or_pilot_never_writes(self):
        for kw in ({"grant": replace(self.grant, client_id=XUIIdentity.generate().client_id)},
                   {"grant": replace(self.grant, user_id=21), "pilot_user_ids": frozenset({21})},
                   {"grant": replace(self.grant, operation_id="")},
                   {"grant": replace(self.grant, expires_at=self.grant.expires_at - 1)},
                   {"verifier": None}, {"pilot_user_ids": frozenset()}):
            with self.assertRaises(ProvisioningUnavailable):
                await self.revoke(**kw)
        self.assertEqual(self.client.write_count, 0)
        self.assertEqual(await self.revoke_record(), [])

    async def test_wrong_deployment_cannot_disable_existing_client(self):
        self.client.config = replace(self.client.config, subscription_base_url="https://other.example.net/sub")
        with self.assertRaises(ProvisioningUnavailable):
            await self.revoke()
        self.assertEqual(self.client.write_count, 0)
        self.assertEqual(await self.revoke_record(), [])

    async def test_uncertain_write_remains_pending_and_reuses_identity_and_original_target(self):
        self.client.partial = True
        with self.assertRaises(ProvisioningUnavailable) as error:
            await self.revoke()
        self.assertNotIn("secret", str(error.exception))
        self.assertEqual(await self.revoke_record(), [(42, self.grant.expires_at, 5, "revoke", 0)])
        self.assertFalse(self.client.state.enabled)
        with self.assertRaises(ProvisioningUnavailable):
            await self.revoke()  # Central record disabled, one node still active.
        self.assertEqual(await self.revoke_record(), [(42, self.grant.expires_at, 5, "revoke", 0)])
        self.client.disabled_nodes.add(self.client.config.inbound_ids[-1])
        with self.assertRaises(ProvisioningUnavailable):
            await self.revoke(grant=replace(self.grant, ip_limit=7))
        await self.revoke()
        self.assertEqual(await self.revoke_record(), [(42, self.grant.expires_at, 5, "revoke", 1)])
        self.assertEqual(self.client.write_count, 1)

    async def test_boolean_central_record_or_wrong_node_proof_is_rejected(self):
        for result in (True, self.client.state,
                       NodeRevocationEvidence("other", 1, self.id.client_id, self.grant.expires_at, 5, True),
                       NodeRevocationEvidence(deployment_id(self.client.config), 1, self.id.client_id,
                                              self.grant.expires_at, 5, True)):
            verifier = AsyncMock(return_value=result)
            with self.assertRaises(ProvisioningUnavailable):
                await self.revoke(verifier=verifier)
            self.assertEqual({c.args[0] for c in verifier.await_args_list}, set(self.client.config.inbound_ids))
            self.assertEqual((await self.revoke_record())[0][-1], 0)
        self.assertEqual(self.client.write_count, 1)

    async def test_one_node_timeout_or_failure_remains_pending(self):
        async def never_returns(inbound, identity, expected):
            if inbound == 1:
                import asyncio
                await asyncio.sleep(1)
            return await self.client.verify_node(inbound, identity, expected)

        with patch("xui_revocation._PER_NODE_TIMEOUT", 0.01):
            with self.assertRaises(ProvisioningUnavailable):
                await self.revoke(verifier=never_returns)
        with self.assertRaises(ProvisioningUnavailable) as error:
            await self.revoke(verifier=AsyncMock(side_effect=RuntimeError(self.id.subscription_id)))
        self.assertNotIn(self.id.subscription_id, str(error.exception))
        self.assertEqual((await self.revoke_record())[0][-1], 0)
        self.assertEqual(self.client.write_count, 1)

    async def test_replay_never_disables_reenabled_client(self):
        await self.revoke()
        self.client.state = replace(self.client.state, enabled=True)
        with self.assertRaises(ProvisioningUnavailable):
            await self.revoke()
        self.assertEqual(self.client.write_count, 1)
        self.assertTrue(self.client.state.enabled)

    async def test_does_not_cross_pending_renewal(self):
        await prepare_operation(
            self.path, 42, "fixture:renewal:42", lambda: self.id, expires_at=self.grant.expires_at + 100,
            ip_limit=5, deployment_id=deployment_id(self.client.config), action="update",
        )
        with self.assertRaises(ProvisioningUnavailable):
            await self.revoke()
        self.assertEqual(self.client.write_count, 0)
        self.assertEqual(await self.revoke_record(), [])

    async def test_recheck_of_central_state_after_all_node_proofs(self):
        async def verify_node(inbound_id, identity, expected):
            self.client.state = replace(self.client.state, enabled=True)
            return await self.client.verify_node(inbound_id, identity, expected)

        with self.assertRaises(ProvisioningUnavailable):
            await self.revoke(verifier=verify_node)
        self.assertEqual((await self.revoke_record())[0][-1], 0)
