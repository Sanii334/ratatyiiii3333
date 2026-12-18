"""Unwired Platega callback inbox and canonical status validation.

This module does not open a socket, use merchant credentials from the
environment, call Platega, contact users or issue subscriptions. The caller
supplies an authenticated read-only status reader and idempotent applier.
"""
import asyncio
import json
import re
from collections.abc import Mapping
from decimal import Decimal, DecimalException
from hmac import compare_digest
from uuid import UUID

from aiohttp import web

CALLBACK_STATUSES = frozenset({
    "CONFIRMED", "CANCELED", "CHARGEBACKED", "PARTIALLY_REFUNDED", "DISPUTED",
})
SUBSCRIPTION_STATUSES = frozenset({
    "SUBSCRIPTION_ACTIVATED", "SUBSCRIPTION_PAST_DUE",
    "SUBSCRIPTION_CANCELLED", "SUBSCRIPTION_FAILED",
})
CANONICAL_STATUSES = CALLBACK_STATUSES | {"PENDING", "EXPIRED", "FAILED"}
MAX_BODY_BYTES = 8192
BODY_TIMEOUT_SECONDS = 5


class InvalidSnapshot(ValueError):
    """The canonical status read did not match a locally recorded order."""


class ReconcilePending(RuntimeError):
    """Do not discard work before the provider status is observable."""


def _credential(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[!-~]{1,512}", value))


def _equals(left, right):
    return _credential(left) and compare_digest(left, right)


def _authenticated(fields, merchant_id, secret):
    merchant_ok = _equals(fields.get("x-merchantid"), merchant_id)
    secret_ok = _equals(fields.get("x-secret"), secret)
    return merchant_ok and secret_ok


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _bad_number(_):
    raise ValueError("Non-finite JSON number")


def _canonical_uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError("Invalid transaction ID")
    canonical = str(UUID(value))
    if canonical != value.lower():
        raise ValueError("Noncanonical transaction ID")
    return canonical


def _money(value):
    if type(value) not in (int, float, Decimal):
        raise ValueError("Invalid amount")
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or not 0 < amount <= 10**10:
            raise ValueError("Invalid amount")
        _, digits, exponent = amount.as_tuple()
        if exponent < -2 and any(digits[max(0, len(digits) + exponent + 2):]):
            raise ValueError("Invalid precision")
        return amount * 100
    except DecimalException:
        raise ValueError("Invalid amount") from None


def _fields(headers):
    result = {}
    wanted = {"x-merchantid", "x-secret", "content-type", "content-encoding"}
    for name, value in headers:
        key = name.lower()
        if key not in wanted:
            continue
        if key in result:
            raise ValueError("Ambiguous critical header")
        result[key] = value
    return result


async def accept_callback(*, method, headers, body, merchant_id, secret, inbox):
    """Return an HTTP code; caller must also cap bytes/time at the TLS edge.

    'headers' must preserve duplicates. 'inbox' must be a CallbackInbox on
    the merchant's payment DB. Return 200 only after a known payment is
    queued durably (or the event was intentionally ignored).
    """
    if method != "POST":
        return 405
    if not _credential(merchant_id) or not _credential(secret):
        return 503
    try:
        fields = _fields(headers)
    except (AttributeError, TypeError, ValueError):
        return 400
    if not _authenticated(fields, merchant_id, secret):
        return 401
    encoding = fields.get("content-encoding", "identity")
    content_type = fields.get("content-type", "")
    if (not isinstance(encoding, str) or not isinstance(content_type, str)
            or encoding.lower() != "identity" or not re.fullmatch(
        r"application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|\"utf-8\"))?",
        content_type.lower(),
    )):
        return 415
    if not isinstance(body, bytes):
        return 400
    if len(body) > MAX_BODY_BYTES:
        return 413
    try:
        envelope = json.loads(
            body.decode("utf-8"), object_pairs_hook=_json_object,
            parse_float=Decimal, parse_constant=_bad_number,
        )
        if not isinstance(envelope, dict):
            return 400
        status = envelope.get("status")
        if not isinstance(status, str):
            return 400
        if status in SUBSCRIPTION_STATUSES or "subscriptionId" in envelope:
            return 200  # ordinary one-time purchases only
        if status not in CALLBACK_STATUSES or envelope.get("currency") != "RUB":
            return 400
        transaction_id = _canonical_uuid(envelope.get("id"))
        _money(envelope.get("amount"))
        method_code = envelope.get("paymentMethod")
        if type(method_code) is not int or method_code < 0:
            return 400
        if "payload" in envelope and not isinstance(envelope["payload"], str):
            return 400
    except (ValueError, UnicodeError, RecursionError, DecimalException):
        return 400
    # Don't pass claimed amount, status, credentials, or raw body downstream.
    # Unknown orders are ignored; existing polling covers the creation race.
    try:
        await inbox.enqueue_known(transaction_id)
    except Exception:
        return 503
    return 200


def callback_application(*, merchant_id, secret, inbox):
    """Build the isolated HTTP adapter without starting a listener."""
    if not _credential(merchant_id) or not _credential(secret):
        raise ValueError("Callback credentials are required")

    async def receive(request):
        try:
            headers = tuple(request.headers.items())
            fields = _fields(headers)
        except ValueError:
            return web.Response(status=400)
        if not _authenticated(fields, merchant_id, secret):
            return web.Response(status=401)
        if fields.get("content-encoding", "identity").lower() != "identity":
            return web.Response(status=415)
        if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
            return web.Response(status=413)
        try:
            body = await asyncio.wait_for(request.read(), timeout=BODY_TIMEOUT_SECONDS)
        except TimeoutError:
            return web.Response(status=408)
        except web.HTTPRequestEntityTooLarge:
            return web.Response(status=413)
        status = await accept_callback(
            method=request.method, headers=headers, body=body, merchant_id=merchant_id,
            secret=secret, inbox=inbox,
        )
        return web.Response(status=status, headers={"Cache-Control": "no-store"})

    app = web.Application(client_max_size=MAX_BODY_BYTES + 1, handler_args={"auto_decompress": False})
    app.router.add_post("/platega/callback", receive)
    return app


class CallbackInbox:
    """One host and one worker. Use a dedicated aiosqlite connection.

    Do not share this connection with other write paths. The database should
    use its normal durable settings; in-memory connections are for tests only.
    """
    def __init__(self, connection):
        self._db = connection
        self._lock = asyncio.Lock()

    async def initialize(self):
        async with self._lock:
            await self._db.execute("""
                CREATE TABLE IF NOT EXISTS platega_callback_inbox (
                    transaction_id TEXT PRIMARY KEY REFERENCES payments(transaction_id),
                    revision INTEGER NOT NULL,
                    acknowledged INTEGER NOT NULL
                )
            """)
            await self._db.commit()

    async def enqueue_known(self, transaction_id):
        async with self._lock:
            try:
                await self._db.execute("""
                    INSERT INTO platega_callback_inbox(transaction_id,revision,acknowledged)
                    SELECT transaction_id,1,0 FROM payments WHERE transaction_id=?
                    ON CONFLICT(transaction_id) DO UPDATE SET revision=revision+1
                """, (transaction_id,))
                await self._db.commit()
            except BaseException:
                await self._db.rollback()
                raise

    async def pending(self, *, limit=25):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid inbox batch size")
        async with self._lock:
            async with self._db.execute("""
                SELECT transaction_id,revision FROM platega_callback_inbox
                WHERE acknowledged < revision ORDER BY rowid LIMIT ?
            """, (limit,)) as cursor:
                return await cursor.fetchall()

    async def acknowledge(self, transaction_id, revision):
        async with self._lock:
            try:
                async with self._db.execute("""
                    UPDATE platega_callback_inbox SET acknowledged=?
                    WHERE transaction_id=? AND revision=? AND acknowledged<?
                """, (revision, transaction_id, revision, revision)) as cursor:
                    acknowledged = cursor.rowcount == 1
                await self._db.commit()
                return acknowledged
            except BaseException:
                await self._db.rollback()
                raise


def verify_snapshot(payment, snapshot, *, merchant_id, expected_payload=None):
    """Check source data from authenticated GET, not the callback claim."""
    if not _credential(merchant_id) or not isinstance(snapshot, Mapping):
        raise InvalidSnapshot("Invalid provider response")
    try:
        ids = [snapshot[key] for key in ("id", "transactionId") if key in snapshot]
        merchants = [snapshot[key] for key in ("merchantId", "mechantId") if key in snapshot]
        details = snapshot["paymentDetails"]
        status = snapshot["status"]
        if (not ids or any(_canonical_uuid(i) != payment["transaction_id"] for i in ids)
                or not merchants or any(m != merchant_id for m in merchants)
                or details["currency"] != "RUB"
                or _money(details["amount"]) != _money(payment["amount"])
                or status not in CANONICAL_STATUSES
                or (expected_payload is not None and snapshot.get("payload") != expected_payload)):
            raise ValueError("Order mismatch")
    except (KeyError, TypeError, ValueError, DecimalException):
        raise InvalidSnapshot("Provider response does not match the recorded order") from None
    return status


async def reconcile_one(inbox, work, *, lookup, get_status, apply_verified, merchant_id, expected_payload=None):
    """Use only canonical data; retry failures, including write-before-ack.

    The worker does not implement entitlement/business policy. Its applier
    must use the same order/refund idempotency and per-order locking as
    polling, preserve surviving rights and record observations durably.
    """
    transaction_id, revision = work
    payment = await lookup(transaction_id)
    if not payment or payment.get("transaction_id") != transaction_id:
        raise InvalidSnapshot("Queued order no longer matches this store")
    snapshot = await get_status(transaction_id)
    payload = expected_payload(payment) if expected_payload is not None else None
    status = verify_snapshot(payment, snapshot, merchant_id=merchant_id, expected_payload=payload)
    if status == "PENDING":
        raise ReconcilePending("Status update is not yet observable")
    await apply_verified(payment, snapshot, status)
    return await inbox.acknowledge(transaction_id, revision)
