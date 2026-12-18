"""Offline-only contract tests: no processor or Telegram connections."""
import json
import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import platega_client
from aiohttp.test_utils import TestClient, TestServer

from platega_callback import (
    CallbackInbox, InvalidSnapshot, MAX_BODY_BYTES, ReconcilePending,
    accept_callback, callback_application, reconcile_one,
)

ORDER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
MERCHANT = "synthetic-merchant"
SECRET = "synthetic-callback-only"
HEADERS = [("content-TYPE", "application/json; charset=utf-8"),
           ("X-MerchantId", MERCHANT), ("X-Secret", SECRET)]
EVENT = {"id": ORDER, "status": "CONFIRMED", "amount": 149,
         "currency": "RUB", "paymentMethod": 2, "payload": "fixture:order"}
SNAPSHOT = {"id": ORDER, "status": "CONFIRMED", "mechantId": MERCHANT,
            "paymentDetails": {"amount": 149, "currency": "RUB"}, "payload": "fixture:order"}


class CallbackSimulationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline test")))
        self.db = await self.enterAsyncContext(aiosqlite.connect(":memory:"))
        await self.db.execute("CREATE TABLE payments(transaction_id TEXT PRIMARY KEY, amount INTEGER NOT NULL)")
        await self.db.execute("INSERT INTO payments VALUES (?,149)", (ORDER,))
        await self.db.commit()
        self.inbox = CallbackInbox(self.db)
        await self.inbox.initialize()
        self.lookup = AsyncMock(return_value={"transaction_id": ORDER, "amount": 149})
        self.get_status = AsyncMock(return_value=deepcopy(SNAPSHOT))
        self.apply = AsyncMock()

    async def send(self, *, event=EVENT, headers=HEADERS, body=None, method="POST", secret=SECRET):
        return await accept_callback(
            method=method, headers=headers,
            body=json.dumps(event).encode() if body is None else body,
            merchant_id=MERCHANT, secret=secret, inbox=self.inbox,
        )

    async def reconcile(self, work):
        return await reconcile_one(
            self.inbox, work, lookup=self.lookup, get_status=self.get_status,
            apply_verified=self.apply, merchant_id=MERCHANT, expected_payload=lambda _: "fixture:order",
        )

    async def test_authentication_and_ambiguous_headers_fail_closed(self):
        self.assertEqual(await self.send(headers=HEADERS[:-1]), 401)
        self.assertEqual(await self.send(headers=HEADERS[:-1] + [("X-Secret", "wrong")]), 401)
        self.assertEqual(await self.send(headers=HEADERS + [("x-secret", SECRET)]), 400)
        self.assertEqual(await self.send(secret=""), 503)
        self.assertEqual(await self.inbox.pending(), [])
        self.get_status.assert_not_awaited()

    async def test_http_callback_authenticates_bounds_body_and_queues_before_ack(self):
        app = callback_application(merchant_id=MERCHANT, secret=SECRET, inbox=self.inbox)
        server = TestServer(app)
        async with TestClient(server) as client:
            path = "/platega/callback"
            async with client.post(path, data=b"{}", headers=HEADERS[:-1]) as response:
                self.assertEqual(response.status, 401)
            async with client.post(path, data=b"{}", headers=HEADERS + [("x-secret", SECRET)]) as response:
                self.assertEqual(response.status, 400)
            async with client.post(path, data=b"{}", headers=HEADERS + [("Content-Encoding", "gzip")]) as response:
                self.assertEqual(response.status, 415)

            async def oversized():
                yield b" " * MAX_BODY_BYTES
                yield b" "

            async with client.post(path, data=oversized(), headers=HEADERS) as response:
                self.assertEqual(response.status, 413)
            self.assertEqual(await self.inbox.pending(), [])
            for status in ("CHARGEBACKED", "CONFIRMED"):
                event = json.dumps({**EVENT, "status": status, "amount": 99}).encode()
                async with client.post(path, data=event, headers=HEADERS) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(await response.read(), b"")

        self.get_status.assert_not_awaited()
        work, = await CallbackInbox(self.db).pending()
        self.assertTrue(await self.reconcile(work))
        self.apply.assert_awaited_once_with(self.lookup.return_value, self.get_status.return_value, "CONFIRMED")
        self.assertEqual(await self.inbox.pending(), [])

    async def test_invalid_transport_never_creates_work(self):
        self.assertEqual(await self.send(method="GET"), 405)
        self.assertEqual(await self.send(headers=HEADERS + [("Content-Encoding", "gzip")]), 415)
        self.assertEqual(await self.send(headers=HEADERS[1:]), 415)
        self.assertEqual(await self.send(body=b" " * (MAX_BODY_BYTES + 1)), 413)
        self.assertEqual(await self.send(body=b"\xff"), 400)
        self.assertEqual(await self.send(body=b'{"id":"one","id":"two"}'), 400)
        self.assertEqual(await self.send(body=b'{"amount":NaN}'), 400)
        self.assertEqual(await self.send(event={**EVENT, "paymentMethod": True}), 400)
        self.assertEqual(await self.send(event={**EVENT, "id": "not-a-uuid"}), 400)
        self.assertEqual(await self.send(event={**EVENT, "status": "PENDING"}), 400)
        self.assertEqual(await self.inbox.pending(), [])

    async def test_unknown_and_recurring_orders_do_not_trigger_get(self):
        self.assertEqual(await self.send(event={**EVENT, "id": OTHER}), 200)
        self.assertEqual(await self.send(event={**EVENT, "subscriptionId": OTHER}), 200)
        self.assertEqual(await self.inbox.pending(), [])
        self.get_status.assert_not_awaited()

    async def test_200_only_after_durable_enqueue_for_known_orders(self):
        self.assertEqual(await self.send(), 200)
        self.assertEqual(await CallbackInbox(self.db).pending(), [(ORDER, 1)])
        await self.db.execute("""
            CREATE TRIGGER test_write_fault BEFORE UPDATE ON platega_callback_inbox
            BEGIN SELECT RAISE(ABORT,'synthetic'); END
        """)
        self.assertEqual(await self.send(), 503)
        self.assertEqual(await self.inbox.pending(), [(ORDER, 1)])

    async def test_duplicate_out_of_order_claims_coalesce_use_only_get(self):
        # Last event claims confirmed. Real snapshot is a full refund.
        self.assertEqual(await self.send(event={**EVENT, "status": "CHARGEBACKED"}), 200)
        self.assertEqual(await self.send(event={**EVENT, "amount": 777, "payload": "ignored"}), 200)
        self.assertEqual(await self.send(), 200)
        self.get_status.return_value = {**SNAPSHOT, "status": "CHARGEBACKED", "refundedAmount": 149}
        work, = await self.inbox.pending()
        self.assertEqual(work, (ORDER, 3))
        self.assertTrue(await self.reconcile(work))
        self.get_status.assert_awaited_once_with(ORDER)
        self.apply.assert_awaited_once_with(self.lookup.return_value, self.get_status.return_value, "CHARGEBACKED")
        self.assertEqual(await self.inbox.pending(), [])

    async def test_each_documented_status_is_accepted_but_not_used_as_authority(self):
        for status in ("CONFIRMED", "CANCELED", "CHARGEBACKED", "PARTIALLY_REFUNDED", "DISPUTED"):
            with self.subTest(status=status):
                self.assertEqual(await self.send(event={**EVENT, "status": status, "refundId": OTHER}), 200)
        self.get_status.return_value = {**SNAPSHOT, "status": "DISPUTED"}
        work, = await self.inbox.pending()
        self.assertTrue(await self.reconcile(work))
        self.apply.assert_awaited_once_with(self.lookup.return_value, self.get_status.return_value, "DISPUTED")

    async def test_canonical_get_rejects_mismatch_then_retries(self):
        await self.send()
        work, = await self.inbox.pending()
        for change in (
            {"id": OTHER}, {"transactionId": OTHER}, {"merchantId": "wrong"},
            {"mechantId": None}, {"payload": "wrong"}, {"status": "unknown"},
            {"paymentDetails": {"amount": 149, "currency": "USD"}},
            {"paymentDetails": {"amount": 140, "currency": "RUB"}},
        ):
            with self.subTest(change=change):
                self.get_status.return_value = {**SNAPSHOT, **change}
                with self.assertRaises(InvalidSnapshot):
                    await self.reconcile(work)
        self.apply.assert_not_awaited()
        self.assertEqual(await self.inbox.pending(), [work])
        self.get_status.return_value = SNAPSHOT
        self.assertTrue(await self.reconcile(work))
        self.assertEqual(await self.inbox.pending(), [])

    async def test_timeout_and_pending_get_do_not_acknowledge(self):
        await self.send()
        work, = await self.inbox.pending()
        self.get_status.side_effect = [TimeoutError(), {**SNAPSHOT, "status": "PENDING"}, SNAPSHOT]
        with self.assertRaises(TimeoutError):
            await self.reconcile(work)
        with self.assertRaises(ReconcilePending):
            await self.reconcile(work)
        self.apply.assert_not_awaited()
        self.assertEqual(await self.inbox.pending(), [work])
        self.assertTrue(await self.reconcile(work))

    async def test_new_delivery_while_applying_is_not_lost(self):
        await self.send()
        work, = await self.inbox.pending()

        async def interleave(*_):
            self.assertEqual(await self.send(), 200)

        self.apply.side_effect = interleave
        self.assertFalse(await self.reconcile(work))
        newer, = await self.inbox.pending()
        self.assertEqual(newer, (ORDER, 2))
        self.apply.side_effect = None
        self.assertTrue(await self.reconcile(newer))
        self.assertEqual(await self.inbox.pending(), [])

    async def test_application_failure_is_retryable(self):
        await self.send()
        work, = await self.inbox.pending()
        self.apply.side_effect = [OSError("synthetic state write failure"), None]
        with self.assertRaises(OSError):
            await self.reconcile(work)
        self.assertEqual(await self.inbox.pending(), [work])
        self.assertTrue(await self.reconcile(work))
        self.assertEqual(self.apply.await_count, 2)


class ExistingTransportSimulationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = MagicMock()
        self.session.__aenter__.return_value = self.session
        self.response = self.session.request.return_value.__aenter__.return_value
        self.response.status = 200
        self.response.json = AsyncMock()
        self.enterContext(patch.object(platega_client, "MERCHANT_ID", MERCHANT))
        self.enterContext(patch.object(platega_client, "SECRET", SECRET))
        self.enterContext(patch.object(platega_client.aiohttp, "ClientSession", return_value=self.session))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline test")))

    async def test_get_status_request_is_read_only_and_does_not_follow_redirects(self):
        self.response.json.return_value = SNAPSHOT
        self.assertEqual(await platega_client.get_transaction(ORDER), SNAPSHOT)
        args, kwargs = self.session.request.call_args
        self.assertEqual(args, ("GET", f"{platega_client.BASE_URL}/transaction/{ORDER}"))
        self.assertTrue(kwargs["ssl"])
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["headers"]["X-MerchantId"], MERCHANT)
        self.assertEqual(kwargs["headers"]["X-Secret"], SECRET)

    async def test_checkout_creation_shape_with_mock_http_only(self):
        self.response.json.return_value = {"transactionId": ORDER, "redirect": "https://example.invalid/checkout"}
        result = await platega_client.create_payment(user_id=42, username=None, amount=149, devices=3, days=30)
        self.assertEqual(result["transaction_id"], ORDER)
        args, kwargs = self.session.request.call_args
        self.assertEqual(args, ("POST", f"{platega_client.BASE_URL}/v2/transaction/process"))
        self.assertEqual(kwargs["json"]["paymentDetails"], {"amount": 149, "currency": "RUB"})
        self.assertEqual(kwargs["json"]["payload"], "vozduh:42:3:30")
        self.assertFalse(kwargs["allow_redirects"])
