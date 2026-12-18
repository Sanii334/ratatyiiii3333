"""Reconcile completed merchant payments against authenticated Platega status reads."""

from decimal import Decimal, InvalidOperation

import aiosqlite

from h1_client import H1APIError, get_client_replica, get_replica_nodes, update_client_expiry
from lte import one
from platega_client import PlategaAPIError
from tariffs import TARIFFS, matches_upgrade_order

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
CREATE TABLE IF NOT EXISTS payment_refund_reconciliation (
    transaction_id TEXT PRIMARY KEY REFERENCES payments(transaction_id),
    opened_at INTEGER NOT NULL,
    resolved_at INTEGER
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
    status = str(transaction.get("status", "")).upper()
    if status not in ("CHARGEBACKED", "PARTIALLY_REFUNDED", "DISPUTED"):
        return None
    details = transaction.get("paymentDetails")
    if (str(transaction.get("id") or transaction.get("transactionId") or "") != payment["transaction_id"]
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


async def record_chargeback_before_issuance(path, payment, transaction, merchant_id, *, now):
    """Keep terminal status, the verified refund and any uncertain write atomic."""
    observation = verified_observation(payment, transaction, merchant_id)
    if observation is None or observation[0] != "full":
        raise PlategaAPIError("Platega не подтвердил полный возврат")

    transaction_id = payment["transaction_id"]
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await one(db, """
            SELECT status FROM payments WHERE transaction_id=? AND user_id=? AND amount=?
        """, (transaction_id, payment["user_id"], payment["amount"]))
        if row is None:
            raise PlategaAPIError("Сохранённые данные заказа изменились")
        await db.execute("""
            INSERT OR IGNORE INTO payment_refund_observations(transaction_id,status,amount_kopecks,observed_at)
            VALUES (?,?,?,?)
        """, (transaction_id, *observation, now))
        if row[0] != "issued":
            # A lease is created before any possible panel mutation. A failed
            # lease does not prove that the remote mutation was rolled back.
            await db.execute("""
                INSERT OR IGNORE INTO payment_refund_reconciliation(transaction_id,opened_at)
                SELECT payment_id,? FROM payment_issuance WHERE payment_id=? AND user_id=?
            """, (now, transaction_id, payment["user_id"]))
            await db.execute("""
                UPDATE payments SET status='chargebacked',updated_at=datetime(?, 'unixepoch')
                WHERE transaction_id=? AND status<>'chargebacked'
            """, (now, transaction_id))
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
              AND NOT EXISTS (
                    SELECT 1 FROM payment_refund_reconciliation q JOIN payments qp USING(transaction_id)
                    WHERE qp.user_id=s.user_id AND q.resolved_at IS NULL
              )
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


async def adjust_latest_refunded_change(path, user_id, *, now):
    """Undo a final renewal or upgrade when the surviving paid state is provable."""
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        current = await one(db, """
            SELECT s.vpn_client_id,s.tariff,s.devices,
                   COALESCE(unixepoch(s.expires_at), CAST(s.expires_at AS INTEGER))
            FROM subscriptions s JOIN managed_vpn_profiles v USING(user_id)
            WHERE s.user_id=? AND s.status='active' AND s.vpn_client_id=v.uuid AND v.state='live'
              AND NOT EXISTS (
                    SELECT 1 FROM payment_refund_reconciliation q JOIN payments qp USING(transaction_id)
                    WHERE qp.user_id=s.user_id AND q.resolved_at IS NULL
              )
              AND NOT EXISTS (SELECT 1 FROM service_entitlements e WHERE e.user_id=s.user_id)
              AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.user_id=s.user_id
                              AND p.status IN ('pending','confirmed','processing'))
              AND NOT EXISTS (SELECT 1 FROM referrals r WHERE r.inviter_id=s.user_id
                              AND r.state IN ('pending','rewarded'))
        """, (user_id,))
        if not current:
            return False
        async with db.execute("""
            SELECT p.transaction_id,p.kind,p.tariff,p.devices,p.days,p.amount,i.updated_at,
                   EXISTS(SELECT 1 FROM payment_refund_observations f
                          WHERE f.transaction_id=p.transaction_id AND f.status='full')
            FROM payments p JOIN payment_issuance i ON i.payment_id=p.transaction_id AND i.user_id=p.user_id
            WHERE p.user_id=? AND p.status='issued' AND i.status='completed'
            ORDER BY i.updated_at DESC,p.transaction_id DESC
        """, (user_id,)) as cursor:
            history = await cursor.fetchall()
        if (len(history) < 2 or not history[0][-1] or any(p[-1] for p in history[1:])
                or history[0][6] <= history[1][6] or not any(p[1] == "subscription" for p in history[1:])):
            return False
        payment_id, kind, tariff, devices, days, amount, _, _ = history[0]
        last_id, last_kind, last_tariff, last_devices, *_ = history[1]
        uuid, current_tariff, current_devices, current_expiry = current
        if (tariff, devices) != (current_tariff, current_devices) or current_expiry <= now:
            return False
        operation = f"refund:{payment_id}"
        if await one(db, """
            SELECT 1 FROM subscription_expiry_targets WHERE user_id=? AND applied=0 AND operation_id!=?
        """, (user_id, operation)) or await one(db, """
            SELECT 1 FROM payment_refund_revocations WHERE transaction_id=?
        """, (payment_id,)):
            return False
        target = current_expiry
        if kind == "upgrade":
            plans = {plan["name"]: plan for plan in TARIFFS.values()}
            if not (last_tariff in plans and tariff in plans
                    and last_devices == plans[last_tariff]["devices"]
                    and devices == plans[tariff]["devices"]
                    and matches_upgrade_order(plans[last_tariff], plans[tariff], amount)):
                return False
        elif kind == last_kind == "subscription" and last_tariff == tariff and last_devices == devices:
            before = await one(db, """
                SELECT expires_at FROM subscription_expiry_targets WHERE operation_id=? AND applied=1
            """, (f"payment:{last_id}",))
            after = await one(db, """
                SELECT expires_at FROM subscription_expiry_targets WHERE operation_id=? AND applied=1
            """, (f"payment:{payment_id}",))
            if not before or after != (current_expiry,) or current_expiry - before[0] != days * 86400:
                return False
            target = before[0]
        else:
            return False
        await db.execute("INSERT OR IGNORE INTO subscription_expiry_targets VALUES (?,?,?,0)",
                         (operation, user_id, target))
        if await one(db, "SELECT expires_at FROM subscription_expiry_targets WHERE operation_id=?", (operation,)) != (target,):
            return False
        await db.commit()

    nodes = await get_replica_nodes()
    if len(nodes) != 5:
        raise H1APIError("Федерация H1 не подтвердила полный список реплик")
    name = f"tg_{user_id}"
    profiles = [await get_client_replica(name, node, strict=True) for node in (None, *nodes)]
    if any(not p or p.get("uuid") != uuid for p in profiles):
        raise H1APIError("Реплики H1 не подтвердили принадлежность профиля для перерасчёта")
    if str(profiles[0].get("expires_at")) != str(target) or str(profiles[0].get("device_limit")) != str(last_devices):
        await update_client_expiry(name, target, last_devices)
    for node in (None, *nodes):
        profile = await get_client_replica(name, node, strict=True)
        if (not profile or profile.get("uuid") != uuid or str(profile.get("expires_at")) != str(target)
                or str(profile.get("device_limit")) != str(last_devices)):
            raise H1APIError("Реплика H1 ещё не подтвердила перерасчёт")
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await db.execute("""
            UPDATE subscriptions SET tariff=?,devices=?,expires_at=datetime(?, 'unixepoch')
            WHERE user_id=? AND vpn_client_id=? AND tariff=? AND devices=?
                AND COALESCE(unixepoch(expires_at), CAST(expires_at AS INTEGER))=?
        """, (last_tariff, last_devices, target, user_id, uuid, tariff, devices, current_expiry))
        if not row.rowcount:
            raise H1APIError("Подписка изменилась во время перерасчёта")
        await db.execute("INSERT OR IGNORE INTO payment_refund_revocations VALUES (?,?,?)", (payment_id, user_id, now))
        await db.execute("UPDATE subscription_expiry_targets SET applied=1 WHERE operation_id=?", (operation,))
        await db.commit()
    return True


async def send_notifications(path, bot, admin):
    from aiogram.exceptions import TelegramForbiddenError

    async with aiosqlite.connect(path) as db:
        async with db.execute("""
            SELECT r.transaction_id, r.status, r.amount_kopecks, r.admin_notified, r.user_notified, p.user_id,
                   q.transaction_id IS NOT NULL AND q.resolved_at IS NULL
            FROM payment_refund_observations r JOIN payments p USING(transaction_id)
            LEFT JOIN payment_refund_reconciliation q USING(transaction_id)
            WHERE r.admin_notified = 0 OR (r.status = 'full' AND r.user_notified = 0)
            ORDER BY r.observed_at, r.rowid LIMIT 50
        """) as cursor:
            events = await cursor.fetchall()
        for payment_id, status, amount, admin_sent, user_sent, user, review_pending in events:
            names = {"full": "полный возврат", "partial": "частичный возврат", "disputed": "платёж на проверке"}
            if not admin_sent:
                try:
                    text = ("Platega подтвердил возврат после прерванной выдачи. "
                            "Проверьте незакрытые записи payment_refund_reconciliation и доступ в панели."
                            if review_pending else
                            f"Platega подтвердил статус «{names[status]}». Проверьте права по платежу в кабинете.")
                    await bot.send_message(admin, text)
                except TelegramForbiddenError:
                    # Terminal delivery outcome, as for blocked user notifications.
                    # Leaving it pending would starve newer entries in the bounded queue.
                    pass
                except Exception:
                    continue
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
