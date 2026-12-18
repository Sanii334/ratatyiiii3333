"""An offline-testable pilot revocation operation, deliberately not wired to the bot.

No production node verifier is provided. A central panel response, published
subscription disappearance, or a failed connection is not proof that every
node stopped accepting a client. This module never deletes a profile, resets
traffic, changes SQLite subscriptions, or grants payment/business authorization.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import aiosqlite

from xui_client import XUIClient, XUIError, XUIIdentity, XUIState
from xui_provisioning import ProvisioningUnavailable, deployment_id
from xui_store import ProvisioningConflict, finish_operation, prepare_operation

_PER_NODE_TIMEOUT = 5


@dataclass(frozen=True)
class PilotRevocationGrant:
    """Trusted caller's authorization for one already-known pilot entitlement.

    Never construct this from a chat command or an unverified payment webhook.
    Assign a stable operation ID before starting and reuse it for any retry.
    """

    user_id: int = field(repr=False)
    operation_id: str = field(repr=False)
    client_id: str = field(repr=False)
    expires_at: int
    ip_limit: int


@dataclass(frozen=True)
class NodeRevocationEvidence:
    """Normalized proof of applied disablement from an individual managed node.

    A verifier must read node-local enforcement for this exact identity and
    verify the node applied the configuration, not echo the expected values
    or translate the central database or public manifest into this type.
    """

    deployment_id: str = field(repr=False)
    inbound_id: int
    client_id: str = field(repr=False)
    expires_at: int
    ip_limit: int
    disabled: bool


def _matches(state, target: XUIState) -> bool:
    return (type(state) is XUIState
            and type(state.expires_at) is int and state.expires_at == target.expires_at
            and type(state.ip_limit) is int and state.ip_limit == target.ip_limit
            and state.enabled is target.enabled
            and type(state.inbound_ids) is tuple
            and all(type(item) is int for item in state.inbound_ids)
            and state.inbound_ids == target.inbound_ids)


async def _bound_identity(path, grant, deployment):
    async with aiosqlite.connect(path) as db:
        async with db.execute(
            "SELECT email, client_id, subscription_id, deployment_id "
            "FROM xui_entitlement_bindings WHERE user_id=?",
            (grant.user_id,),
        ) as cursor:
            binding = await cursor.fetchone()
    if not binding or binding[1] != grant.client_id or binding[3] != deployment:
        raise ProvisioningUnavailable("No matching managed 3x-ui pilot binding")
    return XUIIdentity(*binding[:3])


async def _node_confirms(verify_node, inbound_id, identity, target, deployment):
    try:
        evidence = await asyncio.wait_for(
            verify_node(inbound_id, identity, target), timeout=_PER_NODE_TIMEOUT,
        )
    except Exception:
        # The verifier may include private identifiers in its error.
        return False
    return (type(evidence) is NodeRevocationEvidence
            and evidence.deployment_id == deployment
            and type(evidence.inbound_id) is int and evidence.inbound_id == inbound_id
            and evidence.client_id == identity.client_id
            and type(evidence.expires_at) is int and evidence.expires_at == target.expires_at
            and type(evidence.ip_limit) is int and evidence.ip_limit == target.ip_limit
            and evidence.disabled is True)


async def revoke_pilot_subscription(
    path: str | Path, client: XUIClient, *, grant: PilotRevocationGrant,
    pilot_user_ids: frozenset[int], verify_node,
) -> XUIState:
    """Disable the existing identity and record completion only with every node's proof.

    This is an isolated, single-worker pilot operation. The caller must
    serialize all changes for this entitlement, including repeated calls to
    this function, and use a real, independent verifier before any live use.
    Do not use it as an expiry/refund/payment handler. Once a write may have
    applied, failures leave the operation pending for reconciliation rather
    than re-enabling the identity, deleting it, or marking a refund handled.
    """

    if (type(grant) is not PilotRevocationGrant
            or type(grant.user_id) is not int or not 0 < grant.user_id < 2**63
            or not isinstance(pilot_user_ids, frozenset) or grant.user_id not in pilot_user_ids
            or not callable(verify_node)
            or type(grant.operation_id) is not str or not 0 < len(grant.operation_id) <= 160
            or type(grant.client_id) is not str or type(grant.expires_at) is not int
            or not 0 < grant.expires_at <= 253_402_300_799
            or type(grant.ip_limit) is not int or grant.ip_limit not in (3, 5, 7, 10)):
        raise ProvisioningUnavailable("Explicit authorization and independent node verification are required")
    try:
        if str(UUID(grant.client_id)) != grant.client_id:
            raise ValueError
        required = tuple(client.config.inbound_ids)
        if (len(required) != 5 or len(set(required)) != 5
                or any(type(item) is not int or item <= 0 for item in required)):
            raise ProvisioningUnavailable("Five distinct pilot inbounds are required")
        deployment = deployment_id(client.config)
        identity = await _bound_identity(path, grant, deployment)
        enabled = XUIState(grant.expires_at, grant.ip_limit, True, required)
        disabled = XUIState(grant.expires_at, grant.ip_limit, False, required)
        preflight = await client.read(identity)
        if not _matches(preflight, enabled) and not _matches(preflight, disabled):
            raise ProvisioningUnavailable("The authorized pilot entitlement has changed")
        op = await prepare_operation(
            path, grant.user_id, grant.operation_id, lambda: identity,
            expires_at=grant.expires_at, ip_limit=grant.ip_limit,
            deployment_id=deployment, action="revoke",
        )
        if ((op.email, op.client_id, op.subscription_id) !=
                (identity.email, identity.client_id, identity.subscription_id)
                or (op.expires_at, op.ip_limit) != (grant.expires_at, grant.ip_limit)):
            raise ProvisioningUnavailable("Retry does not match the stored revocation request")
        current = await client.read(identity)
        if not op.completed and _matches(current, enabled):
            # Use revoke, not update with caller-supplied expiry/IP: the client
            # keeps these fields from the existing record and never deletes it.
            if not _matches(await client.revoke(identity), disabled):
                raise ProvisioningUnavailable("The central 3x-ui disablement was not confirmed")
        elif not _matches(current, disabled):
            # A completed request must never disable a later re-enablement.
            raise ProvisioningUnavailable("The authorized pilot entitlement has changed")
        if not _matches(await client.read(identity), disabled):
            raise ProvisioningUnavailable("The central 3x-ui disablement was not confirmed")
        proofs = await asyncio.gather(*(
            _node_confirms(verify_node, inbound_id, identity, disabled, deployment)
            for inbound_id in required
        ))
        if not all(proofs):
            raise ProvisioningUnavailable("Disablement has not been confirmed at every required node")
        if not _matches(await client.read(identity), disabled):
            raise ProvisioningUnavailable("The central 3x-ui disablement was not confirmed")
        if not op.completed:
            await finish_operation(path, op)
        return disabled
    except (XUIError, ProvisioningConflict, aiosqlite.Error, TimeoutError, OSError, ValueError):
        # Unknown or partial writes are never treated as completed. Leave the
        # operation and entitlement history alone, and surface no credentials.
        raise ProvisioningUnavailable("Cannot safely confirm 3x-ui pilot revocation") from None
