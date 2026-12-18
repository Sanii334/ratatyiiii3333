"""Offline-ready orchestration for first issuance on one verified 3x-ui panel.

A panel's inbound readback is not a probe of independent country nodes. This
module must not be wired to the live bot before deployment topology and the
entitlement migration rules have been verified.
"""

from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import urlsplit

from xui_client import XUIClient, XUIIdentity
from xui_store import finish_operation, prepare_operation


class ProvisioningUnavailable(RuntimeError):
    """The caller should not expose a link or mark a paid order issued."""


def deployment_id(config) -> str:
    return sha256(json.dumps(
        [config.panel_url, config.subscription_base_url, sorted(config.inbound_ids)],
        separators=(",", ":"),
    ).encode()).hexdigest()


def _checked_url(link: str) -> str:
    if not isinstance(link, str) or not link or any(
        char.isspace() or ord(char) < 32 or char == "\\" for char in link
    ):
        raise ProvisioningUnavailable("Invalid subscription URL")
    try:
        parsed = urlsplit(link)
        if parsed.scheme != "https" or not parsed.hostname or not parsed.path or (
            parsed.username is not None or parsed.password is not None or parsed.fragment
        ):
            raise ProvisioningUnavailable("Invalid subscription URL")
        _ = parsed.port
    except ValueError:
        raise ProvisioningUnavailable("Invalid subscription URL") from None
    return link


async def provision_subscription(
    path: Path, client: XUIClient, *, user_id: int, operation_id: str,
    expires_at: int, ip_limit: int, readiness,
) -> str:
    """Return the link only after durable completion and exact panel readback.

    Only pass first-issuance requests, with stable unique operation IDs and
    absolute expiry, from a trusted caller that already checked eligibility.
    This function does not import/migrate or change an existing H1 entitlement.
    """
    if type(expires_at) is not int or expires_at <= 0 or type(ip_limit) is not int or ip_limit not in (3, 5, 7, 10):
        raise ValueError("Invalid first-issuance expiry or device limit")
    required = tuple(client.config.inbound_ids)
    if not required or len(set(required)) != len(required):
        raise ProvisioningUnavailable("Required panel inbounds are not configured")
    if not callable(readiness):
        raise ProvisioningUnavailable("A subscription verifier is required")
    op = await prepare_operation(
        path, user_id, operation_id, XUIIdentity.generate, expires_at=expires_at, ip_limit=ip_limit,
        deployment_id=deployment_id(client.config),
    )
    identity = XUIIdentity(email=op.email, client_id=op.client_id, subscription_id=op.subscription_id)
    if not op.completed:
        await client.ensure(identity, expires_at=op.expires_at, ip_limit=op.ip_limit)
    # Even an already-completed retry must not re-activate or return stale access.
    state = await client.read(identity)
    if (
        state is None or state.enabled is not True
        or type(state.expires_at) is not int or state.expires_at != op.expires_at
        or type(state.ip_limit) is not int or state.ip_limit != op.ip_limit
        or sorted(state.inbound_ids) != sorted(required)
    ):
        raise ProvisioningUnavailable("Panel has not confirmed the requested entitlement")
    link = _checked_url(client.subscription_url(identity))
    if not await readiness(identity, state):
        raise ProvisioningUnavailable("The subscription payload has not been verified")
    if not op.completed:
        await finish_operation(path, op)
    return link
