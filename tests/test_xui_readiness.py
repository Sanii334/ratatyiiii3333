import base64
import json
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp

from xui_client import XUIConfig, XUIError, XUIIdentity, XUIState
from xui_readiness import ReadinessConfigError, SubscriptionReadiness, _fetch_manifest


class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.identity = XUIIdentity.generate()
        self.expiry = int(time.time()) + 3600
        self.endpoints = {c: c.lower() + ".example.net:443" for c in ("DE", "CH", "NL", "US", "FI")}
        self.endpoints["FI"] = "[2606:4700:4700::1111]:8443"
        self.config = XUIConfig("https://panel.example.net/admin", "X" * 20,
                                "https://public.example.net/sub", (5, 2, 1, 3, 4), True)
        self.state = XUIState(self.expiry, 3, True, self.config.inbound_ids)
        self.url = self.config.subscription_base_url + "/" + self.identity.subscription_id
        self.client = SimpleNamespace(config=self.config, read=AsyncMock(return_value=self.state),
                                      subscription_url=lambda identity: self.url)
        self.lines = [f"vless://{self.identity.client_id}@{host}?security=tls&type=tcp#{c}"
                      for c, host in self.endpoints.items()]
        self.body = ("\r\n".join(self.lines) + "\r\n").encode()
        self.fetch = AsyncMock(return_value=self.body)
        self.verify = SubscriptionReadiness(self.endpoints, fetch_manifest=self.fetch)

    async def verify_active(self):
        return await self.verify(self.client, self.identity, self.expiry, 3, True)

    async def test_plain_base64_without_padding_and_line_wrapped(self):
        encoded = base64.b64encode(self.body)
        for content in (self.body, encoded, encoded.rstrip(b"="),
                        b"\r\n".join(encoded[i:i+12] for i in range(0, len(encoded), 12))):
            self.fetch.return_value = content
            self.assertTrue(await self.verify_active())
            self.fetch.assert_awaited_with(self.url)
            self.client.read.assert_awaited_with(self.identity)

    async def test_all_expected_only_and_every_uri_must_belong_to_identity(self):
        wrong = str(XUIIdentity.generate().client_id)
        for lines in (self.lines[:-1], self.lines + self.lines[:1], self.lines[:-1] + self.lines[:1],
                      [self.lines[0].replace("de.example.net", "other.example.net")] + self.lines[1:],
                      [self.lines[0].replace(self.identity.client_id, wrong)] + self.lines[1:],
                      [self.lines[0].replace("vless", "http")] + self.lines[1:],
                      [self.lines[0].replace("@", ":secret@")] + self.lines[1:],
                      [self.lines[0].replace("443?", "443/extra?")] + self.lines[1:],
                      ["garbage"] + self.lines[1:]):
            self.fetch.return_value = "\n".join(lines).encode()
            self.assertFalse(await self.verify_active())

    async def test_bad_encoding_and_large_body_return_false(self):
        for data in (b"bad!base64", b"\xff", b"X" * (65536 + 1), b"", b"<html>upstream error</html>"):
            self.fetch.return_value = data
            self.assertFalse(await self.verify_active())

    async def test_wrong_placement_state_or_expiry_never_fetches_public_link(self):
        for state in (None, XUIState(self.expiry, 3, True, (1, 2, 3, 4)),
                      XUIState(self.expiry, 5, True, self.config.inbound_ids),
                      XUIState(self.expiry, 3, False, self.config.inbound_ids),
                      XUIState(self.expiry + 1, 3, True, self.config.inbound_ids)):
            self.client.read.return_value = state
            self.assertFalse(await self.verify_active())
        self.assertFalse(await self.verify(self.client, self.identity, int(time.time()) - 1, 3, True))
        self.assertFalse(await self.verify(self.client, self.identity, self.expiry, 3, False))
        self.fetch.assert_not_awaited()

    async def test_authorized_origin_and_manifest_path_only(self):
        for url in ("https://other.example.net/sub/" + self.identity.subscription_id,
                    self.url + "?token=secret", self.url.replace("https://", "http://")):
            self.client.subscription_url = Mock(return_value=url)
            self.assertFalse(await self.verify_active())
        self.fetch.assert_not_awaited()

    async def test_remote_failures_not_disclosed(self):
        self.client.read.side_effect = XUIError(self.url)
        self.assertFalse(await self.verify_active())
        self.fetch.assert_not_awaited()
        self.client.read.side_effect = None
        for failure in (aiohttp.ClientConnectionError(self.url), TimeoutError(self.url)):
            self.fetch.side_effect = failure
            self.assertFalse(await self.verify_active())

    def test_configuration_rejects_unexpected_missing_duplicate_or_unsafe_endpoints(self):
        for item in ("https://de.example.net:443", "127.0.0.1:443", "localhost:443",
                     "host.local:443", "de.example.net:443/api", "user@de.example.net:443",
                     "de.example.net", "de.example.net:0", "de.example.net:65536",
                     "[fe80::1%eth0]:443", "224.0.0.1:443", "de.example.net:443#secret",
                     "DE.EXAMPLE.NET:0443", self.endpoints["CH"]):
            with self.assertRaises(ReadinessConfigError):
                SubscriptionReadiness({**self.endpoints, "DE": item})
        for endpoints in ({}, {**self.endpoints, "PL": "pl.example.net:443"}, [*self.endpoints]):
            with self.assertRaises(ReadinessConfigError):
                SubscriptionReadiness(endpoints)
        with patch.dict(os.environ, {"XUI_COUNTRY_ENDPOINTS": json.dumps(self.endpoints)}):
            self.assertIsInstance(SubscriptionReadiness.from_env(), SubscriptionReadiness)
        with patch.dict(os.environ, {"XUI_COUNTRY_ENDPOINTS": '{"DE":"unexpected","DE":"secret"}'}):
            with self.assertRaises(ReadinessConfigError) as error:
                SubscriptionReadiness.from_env()
            self.assertNotIn("secret", str(error.exception))


class _Context:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *args):
        return False


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, *, status=200, length=None, coding=None, chunks=(b"safe",)):
        async def reader(n):
            self.assertLessEqual(n, 8192)
            for chunk in chunks:
                yield chunk
        response = SimpleNamespace(status=status, content_length=length,
                                   headers={"Content-Encoding": coding} if coding else {},
                                   content=SimpleNamespace(iter_chunked=reader))
        get = Mock(return_value=_Context(response))
        with patch("xui_readiness.aiohttp.ClientSession",
                   return_value=_Context(SimpleNamespace(get=get))) as session:
            result = await _fetch_manifest("https://sub.example.net/sub/synthetic-token")
            kw = session.call_args.kwargs
            self.assertFalse(kw["trust_env"])
            self.assertFalse(kw["auto_decompress"])
            self.assertIsInstance(kw["cookie_jar"], aiohttp.DummyCookieJar)
            self.assertLessEqual(kw["timeout"].total, 10)
            self.assertNotIn("Authorization", kw["headers"])
            self.assertNotIn("Cookie", kw["headers"])
            self.assertIs(get.call_args.kwargs["allow_redirects"], False)
            return result

    async def test_http_200_isolated_cookie_free_session(self):
        self.assertEqual(await self.fetch(chunks=(b"a", b"b")), b"ab")

    async def test_redirects_http_errors_oversize_and_compression_fail_closed(self):
        for kwargs in ({"status": 302}, {"status": 404}, {"status": 500},
                       {"length": 65537}, {"chunks": (b"a" * 32768, b"b" * 32768, b"c")},
                       {"coding": "gzip"}):
            self.assertEqual(await self.fetch(**kwargs), b"")
