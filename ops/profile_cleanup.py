"""Clean up only expired, bot-provisioned profiles after checking every replica."""

import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

import aiosqlite
from aiogram.exceptions import TelegramForbiddenError

from h1_client import H1APIError, get_client_replica, get_replica_nodes, remove_client_replica

LOG = logging.getLogger(__name__)
EXPECTED_REPLICAS = 5  # The primary is checked separately.

ELIGIBLE = """
    SELECT s.user_id, p.uuid, s.expires_at, p.warned_at, p.warned_expiry
    FROM subscriptions s JOIN managed_vpn_profiles p ON p.user_id = s.user_id
    WHERE s.status = 'active' AND s.vpn_client_id = p.uuid AND p.state != 'removed'
    AND julianday(s.expires_at) <= julianday(?, '-2 days')
    AND NOT EXISTS (SELECT 1 FROM service_entitlements e WHERE e.user_id = s.user_id)
    AND NOT EXISTS (SELECT 1 FROM payments WHERE user_id = s.user_id
        AND status IN ('pending', 'confirmed', 'processing'))
    AND NOT EXISTS (SELECT 1 FROM payment_issuance WHERE user_id = s.user_id AND status = 'processing')
    AND NOT EXISTS (SELECT 1 FROM subscription_expiry_targets WHERE user_id = s.user_id AND applied = 0)
    AND NOT EXISTS (SELECT 1 FROM trial_claims WHERE user_id = s.user_id AND status = 'processing')
    AND NOT EXISTS (SELECT 1 FROM referrals WHERE inviter_id = s.user_id AND state = 'pending')
    AND (? IS NULL OR s.user_id = ?)
"""


async def cleanup_incomplete(path, user_id):
    async with aiosqlite.connect(path) as db:
        async with db.execute(
            "SELECT 1 FROM managed_vpn_profiles WHERE user_id = ? AND state = 'deleting'", (user_id,),
        ) as cursor:
            return await cursor.fetchone() is not None


async def eligible_profiles(path, now):
    async with aiosqlite.connect(path) as db:
        async with db.execute(ELIGIBLE, (now.isoformat(), None, None)) as cursor:
            return await cursor.fetchall()


async def current_profile(path, user_id, now, *, expected=None):
    async with aiosqlite.connect(path) as db:
        if expected is not None:
            await db.execute("BEGIN IMMEDIATE")
        async with db.execute(ELIGIBLE, (now.isoformat(), user_id, user_id)) as cursor:
            row = await cursor.fetchone()
        if expected is not None:
            if row != expected:
                return None
            await db.execute("UPDATE managed_vpn_profiles SET state = 'deleting' WHERE user_id = ?", (user_id,))
            await db.commit()
        return row


def deadline(value):
    expires = datetime.fromisoformat(value)
    return expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)


def can_remove(row, now):
    return bool(row and row[3] and row[4] == row[2]
                and deadline(row[2]) <= now - timedelta(hours=72)
                and deadline(row[3]) <= now - timedelta(hours=24))


def verify_remote(client, profile_id, now):
    if client is None:
        return
    expires = client.get("expires_at")
    if str(client.get("uuid", "")).lower() != profile_id or not str(expires).isdigit():
        raise H1APIError("Не удалось подтвердить принадлежность VPN-профиля")
    if not 0 < int(expires) <= int((now - timedelta(hours=72)).timestamp()):
        raise H1APIError("Реплика не подтвердила срок VPN-профиля")


async def send_warning(bot, path, user_id, profile_id, expires, now):
    try:
        await bot.send_message(user_id, "Подписка истекла. Если её не продлить, VPN-профиль будет удалён не раньше чем через 24 часа.")
    except TelegramForbiddenError:
        pass
    async with aiosqlite.connect(path) as db:
        await db.execute("""
            UPDATE managed_vpn_profiles SET warned_at = ?, warned_expiry = ?
            WHERE user_id = ? AND uuid = ?
        """, (now.isoformat(), expires, user_id, profile_id))
        await db.commit()


async def reconcile_profile(bot, path, user_id, nodes, now):
    row = await current_profile(path, user_id, now)
    if row is None:
        return
    _, profile_id, expires, warned_at, warned_expiry = row
    canonical_id = str(UUID(profile_id))
    if warned_at is None or warned_expiry != expires:
        await send_warning(bot, path, user_id, profile_id, expires, now)
        return
    if not can_remove(row, now):
        return
    if len(nodes) != EXPECTED_REPLICAS:
        raise H1APIError("Не подтверждены все пять ведомых VPN-узлов")

    name = f"tg_{user_id}"
    locations = (None, *nodes)
    for node in locations:
        verify_remote(await get_client_replica(name, node, strict=True), canonical_id, now)
    # Order creation, payment issuance, trials, and referral credits take the same user lock.
    if await current_profile(path, user_id, now, expected=row) is None:
        return

    for node in locations:
        client = await get_client_replica(name, node, strict=True)
        verify_remote(client, canonical_id, now)
        if client is not None:
            await remove_client_replica(name, node)

    for node in locations:
        if await get_client_replica(name, node, strict=True) is not None:
            raise H1APIError("Удаление VPN-профиля ещё не подтверждено на всех узлах")
    async with aiosqlite.connect(path) as db:
        await db.execute("""
            INSERT OR IGNORE INTO removed_vpn_profiles(uuid, user_id, expires_at, removed_at)
            VALUES (?, ?, ?, ?)
        """, (profile_id, user_id, expires, now.isoformat()))
        await db.execute("UPDATE managed_vpn_profiles SET state = 'removed' WHERE user_id = ? AND uuid = ?", (user_id, profile_id))
        await db.commit()
    LOG.info("Удаление одного истёкшего управляемого профиля проверено на всех узлах")


async def cleanup_expired_profiles(bot, path, locks):
    now = datetime.now(timezone.utc)
    candidates = await eligible_profiles(path, now)
    if not candidates:
        return
    nodes = await get_replica_nodes()
    if len(nodes) != EXPECTED_REPLICAS:
        raise H1APIError("Не подтверждены все пять ведомых VPN-узлов")
    for user_id, *_ in candidates:
        async with locks[user_id % len(locks)]:
            try:
                await reconcile_profile(bot, path, user_id, nodes, now)
            except Exception as exc:
                LOG.warning("Очистка профиля будет повторена: %s", type(exc).__name__)
