"""Normalized 3x-ui v3 Clients API (v3.11.0 contract) for ordinary VLESS subscriptions.

Configured management and public subscription URLs are distinct. Persist the
generated identity before making a panel write. Successful read-back verifies
panel state, not that the distributed Xray data plane is reachable.
"""
from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import aiohttp


class XUIError(RuntimeError):
    """Panel communication, ownership or state could not be confirmed."""


class _Rejected(XUIError):
    pass


def _https(value: str) -> str:
    if not isinstance(value, str) or any(not 32 < ord(c) < 127 for c in value):
        raise ValueError("Expected an explicit HTTPS URL")
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or "?" in value or "#" in value or "\\" in value
            or parts.port == 0 or any(
                not re.fullmatch(r"[a-zA-Z0-9_.-]+", segment) or segment in {".", ".."}
                for segment in parts.path.strip("/").split("/") if parts.path.strip("/")
            )):
        raise ValueError("Expected a safe configured HTTPS base URL")
    return value.rstrip("/")


@dataclass(frozen=True)
class XUIConfig:
    panel_url: str
    token: str = field(repr=False)
    subscription_base_url: str
    inbound_ids: tuple[int, ...]
    api_verified: bool = False

    def __post_init__(self) -> None:
        if self.api_verified is not True:
            raise ValueError("3x-ui v3 Clients API and VLESS inbounds must be verified first")
        panel = _https(self.panel_url)
        subscriptions = _https(self.subscription_base_url)
        if subscriptions == panel or subscriptions.startswith(panel + "/panel/api"):
            raise ValueError("The public subscription base must be configured separately")
        if not isinstance(self.token, str) or not re.fullmatch(r"[!-~]{16,512}", self.token):
            raise ValueError("An explicit 3x-ui Bearer API token is required")
        if (not isinstance(self.inbound_ids, tuple) or not self.inbound_ids
                or len(self.inbound_ids) > 64
                or any(type(item) is not int or item <= 0 for item in self.inbound_ids)
                or len(set(self.inbound_ids)) != len(self.inbound_ids)):
            raise ValueError("Provide distinct positive VLESS inbound IDs")
        object.__setattr__(self, "panel_url", panel)
        object.__setattr__(self, "subscription_base_url", subscriptions)
        object.__setattr__(self, "inbound_ids", tuple(sorted(self.inbound_ids)))


@dataclass(frozen=True)
class XUIIdentity:
    email: str = field(repr=False)
    client_id: str = field(repr=False)
    subscription_id: str = field(repr=False)

    def __post_init__(self) -> None:
        # 'email' is the panel's stable label, not a real email or Telegram ID.
        if (not re.fullmatch(r"vz-[a-f0-9]{32}", self.email)
                or str(UUID(self.client_id)) != self.client_id
                or not re.fullmatch(r"[a-zA-Z0-9_-]{24,64}", self.subscription_id)):
            raise ValueError("Invalid managed 3x-ui identity")

    @classmethod
    def generate(cls) -> XUIIdentity:
        return cls("vz-" + uuid4().hex, str(uuid4()), secrets.token_urlsafe(24))


@dataclass(frozen=True)
class XUIState:
    expires_at: int
    ip_limit: int
    enabled: bool
    inbound_ids: tuple[int, ...]


class XUIClient:
    _MAX_BYTES = 1_000_000
    _API = "/panel/api"

    def __init__(self, config: XUIConfig, session: aiohttp.ClientSession):
        self.config = config
        self._session = session

    def subscription_url(self, identity: XUIIdentity) -> str:
        """Construct the configured URL; caller must verify state before sharing it."""
        return self.config.subscription_base_url + "/" + identity.subscription_id

    async def _call(self, method, path, *, body=None, params=None, group="/clients"):
        kwargs = {"headers": {"Authorization": "Bearer " + self.config.token, "Accept": "application/json"},
                  "timeout": aiohttp.ClientTimeout(total=10), "allow_redirects": False}
        if params is not None:
            kwargs["params"] = params
        if body is not None:
            kwargs["json"] = body
        url = self.config.panel_url + self._API + group + path
        try:
            async with self._session.request(method, url, **kwargs) as response:
                if response.status != 200 or response.content_type != "application/json":
                    raise XUIError("Unexpected 3x-ui HTTP response")
                chunks = bytearray()
                async for chunk in response.content.iter_chunked(16_384):
                    chunks.extend(chunk)
                    if len(chunks) > self._MAX_BYTES:
                        raise XUIError("3x-ui response is too large")
                payload = json.loads(chunks)
        except (aiohttp.ClientError, TimeoutError, ValueError, UnicodeError):
            # Do not include URLs, authorization or raw response text in errors.
            raise XUIError("Could not confirm the 3x-ui response") from None
        if not isinstance(payload, dict) or type(payload.get("success")) is not bool:
            raise XUIError("Unrecognized 3x-ui protocol response")
        if payload["success"] is not True:
            raise _Rejected("3x-ui rejected the operation")
        return payload.get("obj")

    async def _lookup(self, identity: XUIIdentity, *, allow_partial=False):
        try:
            data = await self._call("GET", "/get/" + identity.email)
        except _Rejected:
            # 3x-ui returns a localized success=false envelope for missing
            # records and other application errors. Confirm absence using the
            # filtered inventory; do not trust textual errors or HTTP 404.
            page = await self._call("GET", "/list/paged",
                                    params={"page": 1, "pageSize": 1, "search": identity.email})
            if (isinstance(page, dict) and type(page.get("filtered")) is int
                    and page["filtered"] == 0 and page.get("items") == []):
                return None
            raise XUIError("Client absence could not be confirmed") from None
        if not isinstance(data, dict) or not isinstance(data.get("client"), dict):
            raise XUIError("Unrecognized 3x-ui client payload")
        record = data["client"]
        if (record.get("email") != identity.email or record.get("uuid") != identity.client_id
                or record.get("subId") != identity.subscription_id):
            raise XUIError("3x-ui client identity does not match")
        ids = data.get("inboundIds")
        expiry = record.get("expiryTime")
        limit = record.get("limitIp")
        enabled = record.get("enable")
        if not isinstance(ids, list) or not ids or any(type(item) is not int for item in ids):
            raise XUIError("Managed 3x-ui client has invalid memberships")
        memberships = tuple(sorted(set(ids)))
        if (len(memberships) != len(ids)
                or not (memberships == self.config.inbound_ids
                        or (allow_partial and set(memberships) < set(self.config.inbound_ids)))
                or type(expiry) is not int or expiry <= 0 or expiry % 1000
                or type(limit) is not int or limit <= 0 or type(enabled) is not bool
                or type(record.get("totalGB")) is not int or record["totalGB"] != 0):
            raise XUIError("Managed 3x-ui client has unexpected settings or memberships")
        return XUIState(expiry // 1000, limit, enabled, memberships), record

    async def read(self, identity: XUIIdentity) -> XUIState | None:
        result = await self._lookup(identity)
        return None if result is None else result[0]

    def _target(self, expires_at: int, ip_limit: int, enabled: bool) -> XUIState:
        if (type(expires_at) is not int or not 0 < expires_at <= 253_402_300_799
                or type(ip_limit) is not int or not 1 <= ip_limit <= 100
                or type(enabled) is not bool):
            raise ValueError("Expected UTC seconds, a positive IP limit, and an enabled flag")
        return XUIState(expires_at, ip_limit, enabled, self.config.inbound_ids)

    def _payload(self, identity, target, old=None):
        body = {"email": identity.email, "id": identity.client_id, "subId": identity.subscription_id,
                "expiryTime": target.expires_at * 1000, "limitIp": target.ip_limit,
                "enable": target.enabled, "totalGB": 0}
        if old is not None:
            # Keep traffic reset, client metadata and flow unchanged on update.
            # This module owns only VLESS records; refuse other protocol fields.
            if any(old.get(key) for key in ("password", "auth", "reverse", "privateKey", "publicKey", "allowedIPs", "preSharedKey")):
                raise XUIError("Will not change a nonstandard 3x-ui client")
            for key in ("security", "flow", "reset", "tgId", "comment", "group",
                        "limitHwid", "resetDay", "resetWeekday", "resetMax",
                        "trafficReset", "trafficResetDay", "clientHostRuleIds"):
                if key in old:
                    body[key] = old[key]
        return body

    async def _post_and_confirm(self, path, body, identity, target):
        try:
            result = await self._call("POST", path, body=body)
        except XUIError:
            # 3x-ui can commit partially before returning an error, and a
            # matching central record does not prove all nodes applied it.
            # Leave durable orchestration to reconcile the same identity.
            raise XUIError("3x-ui write is not confirmed") from None
        if (isinstance(result, dict)
                and (result.get("nodePending") is True or result.get("needRestart") is True)):
            raise XUIError("3x-ui reports pending node state; do not share access")
        if await self.read(identity) != target:
            raise XUIError("3x-ui write read-back does not match")
        return target

    async def _assert_attachable(self, missing: list[int]) -> None:
        # Avoid attaching the client to a number now assigned to a different
        # protocol, disabled inbound, or an inbound hidden from subscriptions.
        rows = await self._call("GET", "/list/slim", group="/inbounds")
        if not isinstance(rows, list):
            raise XUIError("Could not confirm intended 3x-ui inbound types")
        expected = set(missing)
        seen = set()
        now_ms = time.time() * 1000
        for row in rows:
            if not isinstance(row, dict):
                continue
            inbound_id = row.get("id")
            if type(inbound_id) is not int or inbound_id not in expected:
                continue
            expiry = row.get("expiryTime")
            if (inbound_id in seen or row.get("protocol") != "vless"
                    or row.get("enable") is not True or row.get("excludeFromSub") is not False
                    or type(expiry) is not int or (expiry != 0 and expiry <= now_ms)):
                raise XUIError("Intended 3x-ui inbound is no longer eligible")
            seen.add(inbound_id)
        if seen != expected:
            raise XUIError("Intended 3x-ui inbound could not be located")

    async def ensure(self, identity: XUIIdentity, expires_at: int, ip_limit: int) -> XUIState:
        """Reconcile a durable first-issuance operation; verify all locations separately."""
        target = self._target(expires_at, ip_limit, True)
        observed = await self._lookup(identity, allow_partial=True)
        if observed is None:
            body = {"client": self._payload(identity, target), "inboundIds": list(self.config.inbound_ids)}
            return await self._post_and_confirm("/add", body, identity, target)
        current, record = observed
        if current == target:
            return target
        if (current.expires_at, current.ip_limit, current.enabled) != (expires_at, ip_limit, True):
            raise XUIError("Client already exists with different scope; use an explicit update")
        missing = [inbound_id for inbound_id in target.inbound_ids if inbound_id not in current.inbound_ids]
        await self._assert_attachable(missing)

        # A new central lookup before a write avoids repeating work already
        # committed by an earlier ambiguous request. Never attach twice in
        # this call; even a successful response is followed by strict readback.
        rechecked = await self._lookup(identity, allow_partial=True)
        if rechecked and rechecked[0] == target:
            return target
        if rechecked != observed or expires_at <= time.time():
            raise XUIError("3x-ui repair scope changed or expired; do not write")
        if any(record.get(key) for key in ("password", "auth", "reverse", "privateKey",
                                          "publicKey", "allowedIPs", "preSharedKey", "secret")):
            raise XUIError("Will not expand a nonstandard 3x-ui client")
        return await self._post_and_confirm("/" + identity.email + "/attach",
                                            {"inboundIds": missing}, identity, target)

    async def update(self, identity: XUIIdentity, expires_at: int, ip_limit: int, enabled: bool = True) -> XUIState:
        return await self._change(identity, self._target(expires_at, ip_limit, enabled))

    async def _change(self, identity, target=None):
        result = await self._lookup(identity)
        if result is None:
            raise XUIError("Will not update an absent 3x-ui client")
        state, record = result
        if target is None:  # Revoke without changing expiry, IP limits or credentials.
            target = self._target(state.expires_at, state.ip_limit, False)
        if state == target:
            return target
        return await self._post_and_confirm("/update/" + identity.email,
                                            self._payload(identity, target, record), identity, target)

    async def revoke(self, identity: XUIIdentity) -> XUIState:
        """Disable the verified managed identity without deleting history."""
        return await self._change(identity)
