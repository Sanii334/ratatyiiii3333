"""One-time trial campaign. A fixed cohort and pending activations survive restarts."""

import aiosqlite

from h1_client import (
    H1APIError, create_vpn_client, get_client, get_client_replica, get_lte_node_client,
    get_replica_nodes, set_lte_limit, update_client_expiry,
)
from lte import one
from ops.profile_cleanup import EXPECTED_REPLICAS

SCHEMA = """
CREATE TABLE IF NOT EXISTS trial_campaign (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    frozen_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS trial_campaign_members (
    user_id INTEGER PRIMARY KEY,
    target_expiry INTEGER,
    activated_at INTEGER,
    mail_claimed_at INTEGER
);
CREATE TABLE IF NOT EXISTS trial_campaign_replacements (
    user_id INTEGER PRIMARY KEY,
    new_uuid TEXT
);
CREATE TABLE IF NOT EXISTS restart_mail_audience (
    user_id INTEGER PRIMARY KEY,
    attempted_at INTEGER
);
"""

TITLE = "Попробовать бесплатно"
CALLBACK = "trial_campaign:activate"
NOTICE = """☁️ <b>Большое обновление Воздух VPN!</b>

Мы обновили инфраструктуру и клиентскую базу. Старые ссылки подключения больше не действуют.

В честь обновления каждому пользователю снова доступен бесплатный пробный период!

🎁 3 дня бесплатного VPN
📶 100 МБ LTE-трафика
🌍 5 безлимитных локаций
📱 До 3 устройств

Нажмите кнопку ниже, чтобы получить новую подписку.

Предложение доступно один раз."""


async def stats(path):
    async with aiosqlite.connect(path) as db:
        return await one(db, """
            SELECT COUNT(*), COUNT(m.activated_at),
                   COUNT(CASE WHEN m.activated_at IS NOT NULL AND EXISTS (
                       SELECT 1 FROM payments p JOIN payment_issuance i
                           ON i.payment_id = p.transaction_id AND i.user_id = p.user_id
                       WHERE p.user_id = m.user_id AND p.kind = 'subscription'
                         AND p.status = 'issued' AND i.status = 'completed'
                         AND unixepoch(p.created_at) >= m.activated_at
                         AND NOT EXISTS (SELECT 1 FROM payment_refund_observations f
                                         WHERE f.transaction_id=p.transaction_id AND f.status='full')
                   ) THEN 1 END)
            FROM trial_campaign_members m
        """)


async def freeze_cohort(path, *, now):
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await db.execute("INSERT OR IGNORE INTO trial_campaign VALUES (1, ?)", (now,))
        if row.rowcount:
            await db.execute("""
                INSERT INTO trial_campaign_members(user_id)
                SELECT t.user_id FROM trial_claims t JOIN subscriptions s USING(user_id)
                WHERE t.status = 'claimed'
                  AND NOT EXISTS (SELECT 1 FROM payment_issuance i WHERE i.user_id = t.user_id)
                  AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.user_id = t.user_id
                                  AND p.status NOT IN ('canceled','expired','failed','pending'))
            """)
        count, = await one(db, "SELECT COUNT(*) FROM trial_campaign_members")
        await db.commit()
        return count


async def is_available(path, user_id):
    async with aiosqlite.connect(path) as db:
        return bool(await one(db, """
            SELECT 1 FROM trial_campaign_members WHERE user_id = ? AND activated_at IS NULL
        """, (user_id,)))


async def freeze_restart_audience(path):
    """Freeze the full known Telegram audience once, independently of trial eligibility."""
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("""
            INSERT INTO restart_mail_audience(user_id)
            SELECT user_id FROM (
                SELECT user_id FROM subscriptions UNION SELECT user_id FROM trial_claims
                UNION SELECT user_id FROM payments UNION SELECT user_id FROM payment_issuance
                UNION SELECT user_id FROM referral_codes UNION SELECT inviter_id FROM referrals
                UNION SELECT friend_id FROM referrals UNION SELECT user_id FROM trial_campaign_members
            )
            WHERE user_id > 0 AND NOT EXISTS (SELECT 1 FROM restart_mail_audience)
        """)
        count, = await one(db, "SELECT COUNT(*) FROM restart_mail_audience")
        await db.commit()
        return count


async def claim(path, config, user_id, uuid, *, now, replacement=False):
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await one(db, """
            SELECT m.target_expiry, s.vpn_client_id,
                   CASE WHEN s.expires_at NOT GLOB '*[^0-9]*' THEN CAST(s.expires_at AS INTEGER)
                        ELSE unixepoch(s.expires_at) END
            FROM trial_campaign_members m JOIN subscriptions s USING(user_id)
            WHERE m.user_id = ? AND m.activated_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM payment_issuance i WHERE i.user_id = m.user_id)
              AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.user_id = m.user_id
                              AND p.status IN ('confirmed','processing','issued','chargebacked'))
              AND NOT EXISTS (SELECT 1 FROM service_entitlements e WHERE e.user_id=m.user_id AND e.expires_at > ?)
        """, (user_id, now))
        if not row or row[1] != uuid or not 0 <= now - config.balance_checked_at <= config.balance_max_age:
            return
        previous, _, expiry = row
        frozen, = await one(db, "SELECT admission_suspended FROM lte_control")
        if frozen:
            return
        if previous:
            return previous
        if await one(db, "SELECT 1 FROM lte_allocations WHERE user_id = ?", (user_id,)):
            return
        total, trial, count = await one(db, """
            SELECT COALESCE(SUM(bytes),0), COALESCE(SUM(CASE WHEN tier='trial' THEN bytes END),0),
                   (SELECT COUNT(*) FROM lte_usage) FROM lte_allocations
        """)
        if (trial + config.trial > config.trial_pool or
                total + config.trial + config.reserve + config.buffer + (count + 1) * config.overshoot > config.available):
            return
        if await one(db, "SELECT 1 FROM subscription_expiry_targets WHERE user_id = ? AND applied = 0", (user_id,)):
            return
        target = (now if replacement else max(now, expiry or 0)) + 3 * 86400
        await db.execute("INSERT INTO subscription_expiry_targets VALUES (?, ?, ?, 0)", (f"campaign:{user_id}", user_id, target))
        await db.execute("INSERT INTO lte_allocations VALUES (?, 'trial', ?)", (user_id, config.trial))
        await db.execute("INSERT INTO lte_usage(user_id, profile_uuid, expected_limit) VALUES (?, ?, ?)",
                         (user_id, uuid, config.trial))
        await db.execute("UPDATE trial_campaign_members SET target_expiry=? WHERE user_id=?", (target, user_id))
        await db.commit()
        return target


async def issue_replacement(path, config, user_id, sub, *, now):
    if not config.replica or not sub or not sub.get("vpn_client_id") or not await is_available(path, user_id):
        return False
    old_uuid = sub["vpn_client_id"]
    name = f"tg_{user_id}"
    nodes = await get_replica_nodes()
    if len(nodes) != EXPECTED_REPLICAS:
        return False
    async with aiosqlite.connect(path) as db:
        attempt = await one(db, "SELECT new_uuid FROM trial_campaign_replacements WHERE user_id=?", (user_id,))
        eligible_source = await one(db, """
            SELECT 1 FROM subscriptions s JOIN trial_claims t USING(user_id)
            WHERE s.user_id=? AND s.vpn_client_id=? AND t.status='claimed'
              AND (EXISTS (SELECT 1 FROM removed_vpn_profiles r WHERE r.user_id=s.user_id AND r.uuid=s.vpn_client_id)
                   OR (CASE WHEN s.expires_at NOT GLOB '*[^0-9]*' THEN CAST(s.expires_at AS INTEGER)
                            ELSE unixepoch(s.expires_at) END) <= ?)
        """, (user_id, old_uuid, now))
    if not eligible_source:
        return False
    central = await get_client_replica(name, strict=True)
    if not attempt:
        for node in nodes:
            if await get_client_replica(name, node, strict=True) is not None:
                return False
        if central is not None:
            return False
    target = await claim(path, config, user_id, old_uuid, now=now, replacement=True)
    if not target or target <= now:
        return False

    if not attempt:
        async with aiosqlite.connect(path) as db:
            inserted = await db.execute("INSERT OR IGNORE INTO trial_campaign_replacements VALUES (?,NULL)", (user_id,))
            await db.commit()
            if inserted.rowcount != 1:
                return False
        central = await create_vpn_client(user_id, 3, 3)

    # A failed create can have succeeded remotely. Never send a second create for this reservation.
    new_uuid = central.get("uuid") if central else None
    if not new_uuid or new_uuid == old_uuid or (attempt and attempt[0] not in (None, new_uuid)):
        return False
    async with aiosqlite.connect(path) as db:
        await db.execute("UPDATE trial_campaign_replacements SET new_uuid=? WHERE user_id=? AND new_uuid IS NULL",
                         (new_uuid, user_id))
        recorded = await one(db, "SELECT new_uuid FROM trial_campaign_replacements WHERE user_id=?", (user_id,))
        await db.commit()
    if recorded[0] != new_uuid:
        return False

    for panel in (None, config.replica):
        await set_lte_limit(name, config.trial, config.h1_unit, panel=panel)
    local = await get_lte_node_client(name, config.replica)
    if (local.get("uuid") != new_uuid or local.get("bs_limit_bytes") != config.trial
            or local.get("traffic_limit_bytes") != 0 or local.get("banned") or local.get("frozen")
            or not isinstance(local.get("bs_used_local_bytes"), int)
            or not 0 <= local["bs_used_local_bytes"] < config.trial):
        return False
    updated = await update_client_expiry(name, target, 3)
    if updated.get("uuid") != new_uuid:
        return False
    for node in (None, *nodes):
        profile = await get_client_replica(name, node, strict=True)
        if (not profile or profile.get("uuid") != new_uuid or profile.get("traffic_limit_bytes") != 0
                or str(profile.get("expires_at")) != str(target) or profile.get("banned") or profile.get("frozen")):
            return False
        if node is None:
            if str(profile.get("device_limit")) != "3" or profile.get("bs_limit_bytes") != config.trial:
                return False
            link = profile.get("subscription_url") or profile.get("sub_url")
    if not isinstance(link, str) or not link.startswith("https://"):
        return False

    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        member = await db.execute("""
            UPDATE trial_campaign_members SET activated_at=?
            WHERE user_id=? AND activated_at IS NULL AND target_expiry=?
              AND NOT EXISTS (SELECT 1 FROM payment_issuance i WHERE i.user_id=trial_campaign_members.user_id)
              AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.user_id=trial_campaign_members.user_id
                              AND p.status IN ('confirmed','processing','issued','chargebacked'))
              AND NOT EXISTS (SELECT 1 FROM service_entitlements e WHERE e.user_id=trial_campaign_members.user_id
                              AND e.expires_at > ?)
        """, (now, user_id, target, now))
        subscription = await db.execute("""
            UPDATE subscriptions SET status='active', expires_at=datetime(?, 'unixepoch'), devices=3,
                vpn_client_id=?, vpn_key=? WHERE user_id=? AND vpn_client_id=?
        """, (target, new_uuid, link, user_id, old_uuid))
        if member.rowcount != 1 or subscription.rowcount != 1:
            return False
        await db.execute("""
            INSERT INTO managed_vpn_profiles(user_id, uuid) VALUES (?,?)
            ON CONFLICT(user_id) DO UPDATE SET uuid=excluded.uuid, warned_at=NULL, warned_expiry=NULL, state='live'
        """, (user_id, new_uuid))
        await db.execute("UPDATE subscription_expiry_targets SET applied=1 WHERE operation_id=?", (f"campaign:{user_id}",))
        await db.execute("""
            UPDATE lte_usage SET profile_uuid=?, applied_quota=?, native_bytes=?, used_bytes=?, sampled_at=?
            WHERE user_id=? AND profile_uuid=?
        """, (new_uuid, config.trial, local["bs_used_local_bytes"], local["bs_used_local_bytes"], now, user_id, old_uuid))
        await db.commit()
    return True


async def activate(path, config, user_id, sub, *, now):
    if not config.replica or not sub or not sub.get("vpn_key") or not sub["vpn_key"].startswith("https://"):
        return False
    uuid, name = sub.get("vpn_client_id"), f"tg_{user_id}"
    central = await get_client(name)
    local = await get_lte_node_client(name, config.replica)
    if not uuid or not central or not local or any(
        p.get("uuid") != uuid or p.get("traffic_limit_bytes") != 0 or p.get("banned") or p.get("frozen")
        or p.get("bs_limit_bytes") not in (0, config.trial)
        for p in (central, local)
    ) or not isinstance(local.get("bs_used_local_bytes"), int) or local["bs_used_local_bytes"] >= config.trial:
        return False
    target = await claim(path, config, user_id, uuid, now=now)
    if not target:
        return False
    for panel, remote in ((None, central), (config.replica, local)):
        if remote["bs_limit_bytes"] != config.trial:
            await set_lte_limit(name, config.trial, config.h1_unit, panel=panel)
    confirmed = await get_lte_node_client(name, config.replica)
    if confirmed.get("uuid") != uuid or confirmed.get("bs_limit_bytes") != config.trial:
        raise H1APIError("Польская реплика не подтвердила кампанию LTE")
    central = await update_client_expiry(name, target, 3)
    if central.get("uuid") != uuid:
        raise H1APIError("H1 не подтвердил сохранение профиля")
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("UPDATE subscriptions SET status='active', expires_at=datetime(?, 'unixepoch'), devices=3 WHERE user_id=?",
                         (target, user_id))
        await db.execute("UPDATE subscription_expiry_targets SET applied=1 WHERE operation_id=?", (f"campaign:{user_id}",))
        await db.execute("UPDATE trial_campaign_members SET activated_at=? WHERE user_id=?", (now, user_id))
        await db.execute("""
            UPDATE lte_usage SET applied_quota=?, native_bytes=?, used_bytes=?, sampled_at=? WHERE user_id=?
        """, (config.trial, confirmed["bs_used_local_bytes"], confirmed["bs_used_local_bytes"], now, user_id))
        await db.commit()
    return True


async def claim_mail(path, *, now):
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        if await one(db, "SELECT 1 FROM restart_mail_audience LIMIT 1"):
            row = await one(db, """
                UPDATE restart_mail_audience SET attempted_at=?
                WHERE user_id=(SELECT MIN(user_id) FROM restart_mail_audience WHERE attempted_at IS NULL)
                RETURNING user_id
            """, (now,))
        else:
            row = await one(db, """
                UPDATE trial_campaign_members SET mail_claimed_at=?
                WHERE user_id=(SELECT MIN(user_id) FROM trial_campaign_members
                               WHERE mail_claimed_at IS NULL AND activated_at IS NULL)
                RETURNING user_id
            """, (now,))
        await db.commit()
        return row[0] if row else None
