"""Read the public 3x-ui manifest before releasing a new or changed entitlement.

Successful verification means the central record and the *published configuration*
match. It does not establish that the five independent Xray services passed
traffic, that an IP limit counts physical devices, or that old access was revoked.
Verify those properties separately before enabling a deployment.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import time
from collections.abc import Mapping
from urllib.parse import urlsplit

import aiohttp

from xui_client import XUIError, XUIState

_COUNTRIES = frozenset({"DE", "CH", "NL", "FI", "US"})
_MAX_BYTES = 65_536
_DNS_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)", re.ASCII)


class ReadinessConfigError(ValueError):
    """Closed, credential-free setup error."""


def _endpoint(authority: str) -> tuple[str, int]:
    # Authorities from the manifest are compared locally, never followed.
    if (not isinstance(authority, str) or not authority or not authority.isascii()
            or any(not 32 < ord(c) < 127 or c in "/?#@%\\" for c in authority)):
        raise ValueError
    parts = urlsplit("//" + authority)
    host, port = parts.hostname, parts.port
    if not host or not port:
        raise ValueError
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if (not host or len(host) > 253 or "." not in host
                or host.endswith((".localhost", ".local", ".internal"))
                or any(not _DNS_LABEL.fullmatch(label) for label in host.split("."))
                or not any(c.isalpha() for c in host.rsplit(".", 1)[1])):
            raise ValueError from None
        canonical = host.lower()
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError
        canonical = str(address)
    # Reject inputs parseable by urlsplit but not a simple host:port authority.
    expected = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    if authority.lower() != expected:
        raise ValueError
    return canonical, port


def _mapping(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _matches_manifest(raw: bytes, expected: frozenset, uuid: str) -> bool:
    if not isinstance(raw, bytes) or not 0 < len(raw) <= _MAX_BYTES:
        return False
    try:
        data = raw.strip(b"\r\n")
        if not data.startswith(b"vless://"):
            encoded = b"".join(data.splitlines())  # support line-wrapped subscriptions
            data = base64.b64decode(encoded + b"=" * (-len(encoded) % 4),
                                    altchars=b"-_", validate=True)
        text = data.decode("utf-8").strip("\r\n")
        lines = text.split("\n")
        if len(lines) != len(expected):
            return False
        found = set()
        for line in lines:
            line = line.removesuffix("\r")
            if (not line.startswith("vless://") or not line or "\\" in line
                    or any(ord(c) < 32 or ord(c) == 127 for c in line)):
                return False
            parsed = urlsplit(line)
            user, sep, authority = parsed.netloc.partition("@")
            if (not sep or user != uuid or parsed.password is not None
                    or parsed.path not in {"", "/"}):
                return False
            found.add(_endpoint(authority))
        return found == expected
    except (ValueError, UnicodeError):
        return False


async def _fetch_manifest(url: str) -> bytes:
    # Never reuse the authenticated panel session or accept redirects. The
    # configured URL contains a private subscription ID even without auth headers.
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, auto_decompress=False,
        timeout=aiohttp.ClientTimeout(total=8, connect=3, sock_read=4),
        headers={"Accept": "text/plain, application/octet-stream", "Accept-Encoding": "identity"},
    ) as session:
        async with session.get(url, allow_redirects=False) as response:
            if (response.status != 200
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or (response.content_length is not None and response.content_length > _MAX_BYTES)):
                return b""
            body = bytearray()
            async for chunk in response.content.iter_chunked(8192):
                if len(chunk) > _MAX_BYTES - len(body):
                    return b""
                body.extend(chunk)
            return bytes(body)


class SubscriptionReadiness:
    def __init__(self, endpoints: Mapping[str, str], *, fetch_manifest=_fetch_manifest):
        try:
            if not isinstance(endpoints, Mapping) or set(endpoints) != _COUNTRIES:
                raise ValueError
            self._endpoints = frozenset(_endpoint(value) for value in endpoints.values())
            if len(self._endpoints) != len(_COUNTRIES):
                raise ValueError
        except (TypeError, ValueError):
            raise ReadinessConfigError("Configure five distinct public host:port endpoints for DE, CH, NL, FI and US") from None
        self._fetch = fetch_manifest

    @classmethod
    def from_env(cls):
        try:
            endpoints = json.loads(os.environ.get("XUI_COUNTRY_ENDPOINTS", ""), object_pairs_hook=_mapping)
        except (ValueError, RecursionError):
            raise ReadinessConfigError("XUI_COUNTRY_ENDPOINTS must be a five-country JSON object") from None
        return cls(endpoints)

    async def __call__(self, client, identity, expires_at: int, ip_limit: int, enabled: bool) -> bool:
        # A missing/empty subscription file never proves revocation on a remote node.
        if (enabled is not True or type(expires_at) is not int or expires_at <= time.time()
                or type(ip_limit) is not int or ip_limit <= 0):
            return False
        try:
            ids = tuple(client.config.inbound_ids)
            if len(ids) != len(_COUNTRIES) or len(set(ids)) != len(ids):
                return False
            if await client.read(identity) != XUIState(expires_at, ip_limit, True, ids):
                return False
            url = client.subscription_url(identity)
            if (url != client.config.subscription_base_url + "/" + identity.subscription_id
                    or urlsplit(url).scheme != "https"):
                return False
            return _matches_manifest(await self._fetch(url), self._endpoints, identity.client_id)
        except (XUIError, aiohttp.ClientError, TimeoutError, OSError, ValueError):
            # Do not log or chain sensitive client URLs, credentials, or response contents.
            return False
