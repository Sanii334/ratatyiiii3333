"""Reconcile completed merchant payments against authenticated Platega status reads."""

from decimal import Decimal, InvalidOperation

import aiosqlite

from h1_client import H1APIError, get_client_replica, get_replica_nodes, update_client_expiry
from lte import one
from platega_client import PlategaAPIError
from tariffs import TARIFFS

SCHEMA = """
CREATE TABLE IF NOT EXISTS payment_refund_observations (
    transaction_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('full', 'partial', 'disputed')),
    amount_kopecks INTEGER NOT NULL,
    observed_at INTEGER NOT NULL DEFAULT (unixepoch()),
    admin_notified INTEGER NOT NULL DEFAULT 0,
    user_notified INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (transaction_id, status, amount_kopecks),
    FOREIGN KEY (transaction_id) REFERENCES payments(transaction_id)
);
CREATE TABLE IF NOT EXISTS payment_refund_poll (
    transaction_id TEXT PRIMARY KEY,
    checked_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS payment_refund_revocations (
    transaction_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    revoked_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS service_entitlements (
    user_id INTEGER PRIMARY KEY,
    profile_uuid TEXT NOT NULL,
    tariff TEXT NOT NULL,
    devices INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    granted_at INTEGER NOT NULL
);
"""


def kopecks(value):
    try:
        amount = Decimal(str(value)) * 100
        if amount.is_finite() and 0 <= amount <= 10**12 and amount == amount.to_integral_value():
            return int(amount)
    except (InvalidOperation, TypeError):
        pass
    raise PlategaAPIError("Некорректная сумма при сверке возврата")


def verified_observation(payment, transaction, merchant_id):
    status = transaction.get("status")
    if status not in ("CHARGEBACKED", "PARTIALLY_REFUNDED", "DISPUTED"):
        return None
    details = transaction.get("paymentDetails")
    if (str(transaction.get("id") or "") != payment["transaction_id"]
            or not merchant_id
            or str(transaction.get("merchantId") or transaction.get("mechantId") or "") != merchant_id
            or not isinstance(details, dict) or details.get("currency") != "RUB"
            or kopecks(details.get("amount")) != kopecks(payment["amount"])):
        raise PlategaAPIError("Ответ о возврате не соответствует сохранённому платежу")

    original = kopecks(payment["amount"])
    total = transaction.get("refundedAmount")
    if transaction.get("refundStatus") == "Declined" and status == "CHARGEBACKED":
        raise PlategaAPIError("Статус платежа противоречит результату возврата")
    if status == "CHARGEBACKED":
        if total is not None and kopecks(total) != original:
            raise PlategaAPIError("Полный возврат не совпадает с исходной суммой")
        return "full", original
    if status == "PARTIALLY_REFUNDED":
        if total is None:
            return "partial", -1
        amount = kopecks(total)
        if not 0 < amount < original:
            raise PlategaAPIError("Частичный возврат вне диапазона исходной суммы")
        return "partial", amount
    return "disputed", 0


async def due_payments(path, *, now, interval):
    async with aiosqlite.connect(path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT p.transaction_id, p.user_id, p.amount FROM payments p
            JOIN payment_issuance i ON i.payment_id = p.transaction_id AND i.user_id = p.user_id
            LEFT JOIN payment_refund_poll poll ON poll.transaction_id = p.transaction_id
            WHERE p.status = 'issued' AND i.status = 'completed'
              AND (poll.checked_at IS NULL OR poll.checked_at <= ?)
              AND NOT EXISTS (SELECT 1 FROM payment_refund_observations r
                              WHERE r.transaction_id = p.transaction_id AND r.status = 'full')
            ORDER BY COALESCE(poll.checked_at, 0), p.transaction_id LIMIT 25
        """, (now - interval,)) as cursor:
            return await cursor.fetchall()


async def record_observation(path, payment, observation, *, now):
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        if observation:
            await db.execute("""
                INSERT OR IGNORE INTO payment_refund_observations(transaction_id, status, amount_kopecks)
                SELECT transaction_id, ?, ? FROM payments WHERE transaction_id = ? AND user_id = ? AND amount = ?
                  AND status = 'issued'
            """, (*observation, payment["transaction_id"], payment["user_id"], payment["amount"]))
        await db.execute("""
            INSERT INTO payment_refund_poll VALUES (?, ?)
            ON CONFLICT(transaction_id) DO UPDATE SET checked_at = MAX(checked_at, excluded.checked_at)
        """, (payment["transaction_id"], now))
        await db.commit()


async def revoke_if_no_rights_remain(path, user_id, *, now):
    """Expire a verified bot-owned profile only if there is no surviving entitlement."""
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        payment = await one(db, """
            SELECT p.transaction_id FROM payments p JOIN payment_issuance i ON i.payment_id=p.transaction_id
            JOIN payment_refund_observations r ON r.transaction_id=p.transaction_id AND r.status='full'
            WHERE p.user_id=? AND p.kind='subscription' AND p.status='issued'
            ORDER BY i.updated_at DESC,p.transaction_id DESC LIMIT 1
        """, (user_id,))
        if not payment:
            return False
        transaction_id, = payment
        operation = f"refund:{transaction_id}"
        row = await one(db, """
            SELECT s.vpn_client_id, s.tariff FROM subscriptions s
            JOIN managed_vpn_profiles v ON v.user_id = s.user_id AND v.uuid = s.vpn_client_id
            WHERE s.user_id = ? AND s.status = 'active' AND v.state = 'live'
              AND NOT EXISTS (SELECT 1 FROM payment_refund_revocations x WHERE x.transaction_id=?)
              AND NOT EXISTS (SELECT 1 FROM service_entitlements e WHERE e.user_id=s.user_id
                              AND e.profile_uuid=s.vpn_client_id AND e.expires_at > ?)
              AND NOT EXISTS (
                    SELECT 1 FROM payments p WHERE p.user_id=s.user_id AND (
                        p.status IN ('pending','confirmed','processing') OR
                        (p.status='issued' AND NOT EXISTS (
                            SELECT 1 FROM payment_refund_observations r
                            WHERE r.transaction_id=p.transaction_id AND r.status='full'))))
              AND NOT EXISTS (SELECT 1 FROM trial_claims t WHERE t.user_id=s.user_id
                                  AND (t.status='processing' OR unixepoch(t.claimed_at) > ? - 259200))
              AND NOT EXISTS (SELECT 1 FROM trial_campaign_members m WHERE m.user_id=s.user_id AND m.target_expiry > ?)
              AND NOT EXISTS (SELECT 1 FROM referrals r WHERE r.inviter_id=s.user_id AND r.state IN ('pending','rewarded'))
              AND NOT EXISTS (SELECT 1 FROM subscription_expiry_targets t WHERE t.user_id=s.user_id
                              AND t.applied=0 AND t.operation_id!=?)
        """, (user_id, transaction_id, now, now, now, operation))
        if not row or row[1] not in {tariff["name"] for tariff in TARIFFS.values()}:
            return False
        uuid = row[0]
        await db.execute("INSERT OR IGNORE INTO subscription_expiry_targets VALUES (?, ?, ?, 0)",
                         (operation, user_id, now - 60))
        target, = await one(db, "SELECT expires_at FROM subscription_expiry_targets WHERE operation_id=?", (operation,))
        await db.commit()
    name = f"tg_{user_id}"
    nodes = await get_replica_nodes()
    if len(nodes) != 5:
        raise H1APIError("Федерация H1 не подтвердила полный список реплик")
    configs = [await get_client_replica(name, node, strict=True) for node in (None, *nodes)]
    if any(profile and profile.get("uuid") != uuid for profile in configs):
        raise H1APIError("Реплики H1 не подтвердили принадлежность профиля")
    if configs[0] and str(configs[0].get("expires_at")) != str(target):
        await update_client_expiry(name, target)
    for node in (None, *nodes):
        client = await get_client_replica(name, node, strict=True)
        if client and (client.get("uuid") != uuid or str(client.get("expires_at")) != str(target)):
            raise H1APIError("Реплика H1 ещё не подтвердила истечение срока")
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("UPDATE subscriptions SET status='revoked',expires_at=datetime(?, 'unixepoch') WHERE user_id=? AND vpn_client_id=?",
                         (target, user_id, uuid))
        await db.execute("INSERT OR IGNORE INTO payment_refund_revocations VALUES (?,?,?)", (transaction_id, user_id, now))
        await db.execute("UPDATE subscription_expiry_targets SET applied=1 WHERE operation_id=?", (operation,))
        await db.commit()
    return True


async def refund_users(path):
    async with aiosqlite.connect(path) as db:
        async with db.execute("""
            SELECT DISTINCT p.user_id FROM payment_refund_observations r JOIN payments p USING(transaction_id)
            JOIN subscriptions s ON s.user_id = p.user_id AND s.status = 'active'
            WHERE r.status='full'
        """) as cursor:
            return [user_id for (user_id,) in await cursor.fetchall()]


async def send_notifications(path, bot, admin):
    from aiogram.exceptions import TelegramForbiddenError

    async with aiosqlite.connect(path) as db:
        async with db.execute("""
            SELECT r.transaction_id, r.status, r.amount_kopecks, r.admin_notified, r.user_notified, p.user_id
            FROM payment_refund_observations r JOIN payments p USING(transaction_id)
            WHERE r.admin_notified = 0 OR (r.status = 'full' AND r.user_notified = 0)
            ORDER BY r.observed_at, r.rowid LIMIT 50
        """) as cursor:
            events = await cursor.fetchall()
        for payment_id, status, amount, admin_sent, user_sent, user in events:
            names = {"full": "полный возврат", "partial": "частичный возврат", "disputed": "платёж на проверке"}
            if not admin_sent:
                try:
                    await bot.send_message(admin, f"Platega подтвердил статус «{names[status]}». Проверьте права по платежу в кабинете.")
                except TelegramForbiddenError:
                    pass
                except Exception:
                    continue
                else:
                    await db.execute("""
                        UPDATE payment_refund_observations SET admin_notified=1
                        WHERE transaction_id=? AND status=? AND amount_kopecks=?
                    """, (payment_id, status, amount))
                    await db.commit()
            if status == "full" and not user_sent:
                try:
                    await bot.send_message(user, "Platega подтвердил полный возврат по оплате Воздух VPN.")
                except TelegramForbiddenError:
                    pass
                except Exception:
                    continue
                await db.execute("""
                    UPDATE payment_refund_observations SET user_notified=1
                    WHERE transaction_id=? AND status=? AND amount_kopecks=?
                """, (payment_id, status, amount))
                await db.commit()
