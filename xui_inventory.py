"""Read-only 3x-ui v3.11.0 inventory for the ordinary-country menu."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from collections.abc import Mapping

import aiohttp

from xui_client import XUIConfig

COUNTRY_ORDER = ("DE", "CH", "NL", "US", "FI")
MAX_HEARTBEAT_AGE = 45  # seconds
_MAX_RESPONSE_BYTES = 2_000_000
_PATHS = ("/server/status", "/nodes/list", "/inbounds/list/slim")


async def _get(config: XUIConfig, session: aiohttp.ClientSession, path: str):
    headers = {"Authorization": "Bearer " + config.token, "Accept": "application/json",
               "Cache-Control": "no-cache"}
    try:
        async with session.get(config.panel_url + "/panel/api" + path, headers=headers,
                               timeout=aiohttp.ClientTimeout(total=4),
                               allow_redirects=False, ssl=True) as response:
            if (response.status != 200 or response.content_type != "application/json"
                    or response.headers.get("Age", "0") != "0"):
                return None
            data = bytearray()
            async for chunk in response.content.iter_chunked(16_384):
                if len(data) + len(chunk) > _MAX_RESPONSE_BYTES:
                    return None
                data.extend(chunk)
            payload = json.loads(data)
    except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
        return None
    if isinstance(payload, dict) and payload.get("success") is True:
        return payload.get("obj")
    return None


def _index(rows: list) -> dict[int, dict]:
    """Drop ambiguous IDs rather than trusting response order."""
    typed = [row for row in rows if isinstance(row, dict) and type(row.get("id")) is int
             and row["id"] > 0]
    count = Counter(row["id"] for row in typed)
    return {row["id"]: row for row in typed if count[row["id"]] == 1}


def _guid(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 128 and value.isascii()
            and value.replace("-", "").replace("_", "").isalnum())


async def available_countries(
    config: XUIConfig,
    country_inbounds: Mapping[str, int],
    session: aiohttp.ClientSession,
) -> tuple[str, ...]:
    """Return panel-reported healthy ordinary country codes, or () if unverified.

    This inventory must not be used as a provisioning or data-plane check.
    It does not discover or attach locations. Caller owns the session.
    """
    if not isinstance(country_inbounds, Mapping):
        return ()
    mapping = dict(country_inbounds)
    if (set(mapping) != set(COUNTRY_ORDER) or any(type(v) is not int or v <= 0 for v in mapping.values())
            or tuple(sorted(mapping.values())) != config.inbound_ids):
        return ()
    master, nodes, inbounds = await asyncio.gather(*(_get(config, session, path) for path in _PATHS))
    if (not isinstance(master, dict) or not _guid(master.get("panelGuid"))
            or not isinstance(master.get("xray"), dict)
            or not isinstance(nodes, list) or not isinstance(inbounds, list)):
        return ()

    master_guid = master["panelGuid"]
    inbound_by_id = _index(inbounds)
    node_by_id = _index(nodes)
    node_guids = Counter(n["guid"] for n in nodes if isinstance(n, dict) and _guid(n.get("guid")))
    configured_origins = Counter(
        i["originNodeGuid"] for inbound_id in mapping.values()
        if (i := inbound_by_id.get(inbound_id)) and _guid(i.get("originNodeGuid"))
    )
    now = time.time()
    available = []
    for country in COUNTRY_ORDER:
        inbound = inbound_by_id.get(mapping[country], {})
        origin = inbound.get("originNodeGuid")
        expiry = inbound.get("expiryTime")
        if (inbound.get("protocol") != "vless" or inbound.get("enable") is not True
                or inbound.get("excludeFromSub") is not False or not _guid(origin)
                or configured_origins[origin] != 1 or type(expiry) is not int
                or (expiry != 0 and expiry <= now * 1000)):
            continue
        node_id = inbound.get("nodeId")
        if country == "DE":
            local = master["xray"]
            healthy = (node_id is None and origin == master_guid and node_guids[origin] == 0
                       and local.get("state") == "running" and local.get("errorMsg") == "")
        else:
            node = node_by_id.get(node_id, {}) if type(node_id) is int else {}
            hb = node.get("lastHeartbeat")
            healthy = (
                origin != master_guid and node.get("guid") == origin and node_guids[origin] == 1
                and node.get("parentGuid") == master_guid and node.get("transitive", False) is False
                and node.get("enable") is True and node.get("status") == "online"
                and node.get("xrayState") == "running" and node.get("xrayError") == ""
                and node.get("configDirty") is False
                and type(hb) is int and hb > 0 and 0 <= now - hb <= MAX_HEARTBEAT_AGE
            )
        if healthy:
            available.append(country)
    return tuple(available)
