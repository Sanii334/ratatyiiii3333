"""Explicit routing for subscriptions bound to the 3x-ui deployment."""

import asyncio
import json
import os
from pathlib import Path
from time import monotonic

import aiohttp
import aiosqlite

from xui_client import XUIClient, XUIConfig, XUIIdentity
from xui_inventory import available_countries
from xui_provisioning import ProvisioningUnavailable, deployment_id, provision_subscription
from xui_store import finish_operation, prepare_operation


class ProviderRouter:
    def __init__(self, path: Path, config: XUIConfig | None, verifier=None, pilot_ids=frozenset(),
                 country_inbounds=None):
        self.path = path
        self.config = config
        self.verify = verifier
        self.pilot_ids = pilot_ids
        self._country_inbounds = dict(country_inbounds or {})
        self._inventory_lock = asyncio.Lock()
        self._inventory = ()
        self._inventory_until = 0.0

    @classmethod
    def from_env(cls, path: Path, *, verifier=None):
        mode = os.getenv("VPN_PROVIDER", "h1")
        if mode == "h1":
            return cls(path, None)
        if mode != "xui" or os.getenv("XUI_ROLLOUT_APPROVED") != "1" or verifier is None:
            raise ProvisioningUnavailable("3x-ui requires approved rollout and live readiness verification")
        if os.getenv("XUI_COMMERCE_READY") == "1":
            raise ProvisioningUnavailable("Commercial 3x-ui is not supported by this pilot build")
        if os.getenv("VPN_POLAND_AVAILABLE") == "1" or os.getenv("LTE_MODE") in {"production", "staging"}:
            raise ProvisioningUnavailable("3x-ui rollout does not include Poland/LTE")
        if (os.getenv("VPN_CLEANUP_MODE") == "enabled"
                or os.getenv("PLATEGA_REFUND_REVOKE") == "1"
                or os.getenv("TRIAL_CAMPAIGN_MAIL_APPROVED") == "1"):
            raise ProvisioningUnavailable("Disable legacy automation before a 3x-ui pilot")
        pilot_ids = frozenset(
            int(item) for item in os.getenv("XUI_PILOT_USER_IDS", "").split(",")
            if item.isascii() and item.isdecimal() and 0 < int(item) < 2**63
        )
        if not pilot_ids:
            raise ProvisioningUnavailable("An isolated pilot account is required")
        mapping = json.loads(os.environ["XUI_COUNTRY_INBOUNDS"])
        if not isinstance(mapping, dict) or set(mapping) != {"DE", "CH", "NL", "US", "FI"}:
            raise ProvisioningUnavailable("Exactly the five approved country inbounds are required")
        return cls(path, XUIConfig(
            os.environ["XUI_PANEL_URL"], os.environ["XUI_API_TOKEN"],
            os.environ["XUI_SUBSCRIPTION_BASE_URL"], tuple(mapping.values()), api_verified=True,
        ), verifier, pilot_ids, country_inbounds=mapping)

    async def server_countries(self):
        """Menu-only status; supersede both successes and failures after five seconds."""
        if not self.config:
            return ()
        async with self._inventory_lock:
            if monotonic() >= self._inventory_until:
                async with aiohttp.ClientSession(trust_env=False) as session:
                    self._inventory = await available_countries(self.config, self._country_inbounds, session)
                self._inventory_until = monotonic() + 5
            return self._inventory

    async def has_xui_bindings(self):
        async with aiosqlite.connect(self.path) as db:
            async with db.execute("SELECT 1 FROM xui_entitlement_bindings LIMIT 1") as cursor:
                return await cursor.fetchone() is not None

    def trial_enabled(self, user_id: int) -> bool:
        return self.config is None or user_id in self.pilot_ids

    async def binding(self, user_id: int):
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT email,client_id,subscription_id,deployment_id FROM xui_entitlement_bindings WHERE user_id=?",
                (user_id,),
            ) as cursor:
                return await cursor.fetchone()

    async def is_first_operation(self, user_id, operation_id):
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT 1 FROM xui_entitlement_operations WHERE user_id=? AND operation_id=? AND action='ensure'",
                (user_id, operation_id),
            ) as cursor:
                return await cursor.fetchone() is not None

    def _deployment(self):
        if not self.config or self.verify is None:
            raise ProvisioningUnavailable("3x-ui changes are disabled")
        return deployment_id(self.config)

    async def check_live(self):
        """A read-only check using an existing, deliberately isolated pilot profile."""
        if not self.config:
            return False
        for user_id in self.pilot_ids:
            binding = await self.binding(user_id)
            if not binding or binding[3] != self._deployment():
                continue
            identity = XUIIdentity(*binding[:3])
            async with aiohttp.ClientSession() as session:
                client = XUIClient(self.config, session)
                state = await client.read(identity)
                if state and state.enabled and await self.verify(
                    client, identity, state.expires_at, state.ip_limit, True,
                ):
                    return True
        return False

    async def first(self, user_id, operation_id, expires_at, devices):
        deployment = self._deployment()
        async with aiohttp.ClientSession() as session:
            client = XUIClient(self.config, session)
            async def readiness(identity, state):
                return await self.verify(client, identity, state.expires_at, state.ip_limit, state.enabled)

            link = await provision_subscription(
                self.path, client, user_id=user_id, operation_id=operation_id,
                expires_at=expires_at, ip_limit=devices, readiness=readiness,
            )
            binding = await self.binding(user_id)
            if not binding or binding[3] != deployment:
                raise ProvisioningUnavailable("Cannot confirm 3x-ui ownership")
            identity = XUIIdentity(*binding[:3])
            return identity.client_id, link

    async def update(self, user_id, subscription, operation_id, expires_at, devices, *, already_applied_only=False):
        deployment = self._deployment()
        binding = await self.binding(user_id)
        if not binding or binding[1] != subscription.get("vpn_client_id") or binding[3] != deployment:
            raise ProvisioningUnavailable("Cannot confirm 3x-ui ownership")
        identity = XUIIdentity(*binding[:3])
        op = await prepare_operation(self.path, user_id, operation_id, lambda: identity,
                                     expires_at=expires_at, ip_limit=devices,
                                     deployment_id=deployment, action="update", existing_only=already_applied_only)
        if op is None or (already_applied_only and (op.expires_at, op.ip_limit) != (expires_at, devices)):
            raise ProvisioningUnavailable("Cannot confirm a previously attempted 3x-ui update")
        async with aiohttp.ClientSession() as session:
            client = XUIClient(self.config, session)
            state = await (client.read(identity) if op.completed or already_applied_only else
                           client.update(identity, op.expires_at, op.ip_limit))
            if state is None or not state.enabled or (state.expires_at, state.ip_limit) != (op.expires_at, op.ip_limit):
                raise ProvisioningUnavailable("Cannot confirm 3x-ui state")
            if not await self.verify(client, identity, op.expires_at, op.ip_limit, True):
                raise ProvisioningUnavailable("Required nodes have not confirmed the change")
            if not op.completed:
                await finish_operation(self.path, op)
            return op.expires_at
