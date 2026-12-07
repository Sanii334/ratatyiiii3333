"""One-time trial campaign. A fixed cohort and pending activations survive restarts."""

import aiosqlite

from h1_client import H1APIError, get_client, get_lte_node_client, set_lte_limit, update_client_expiry
from lte import one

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
"""

TITLE = "Обновить пробный период"
CALLBACK = "trial_campaign:activate"
NOTICE = """☁️ Большое обновление Воздух VPN!

Мы обновили инфраструктуру и добавили новую LTE-локацию.

В честь обновления дарим вам:

🎁 3 дня бесплатного VPN
📶 100 МБ LTE-трафика
🌍 5 безлимитных локаций
📱 До 3 устройств

Нажмите кнопку ниже, чтобы активировать обновленный пробный период.

Предложение доступно один раз."""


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


async def claim(path, config, user_id, uuid, *, now):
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
        """, (user_id,))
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
        target = max(now, expiry or 0) + 3 * 86400
        await db.execute("INSERT INTO subscription_expiry_targets VALUES (?, ?, ?, 0)", (f"campaign:{user_id}", user_id, target))
        await db.execute("INSERT INTO lte_allocations VALUES (?, 'trial', ?)", (user_id, config.trial))
        await db.execute("INSERT INTO lte_usage(user_id, profile_uuid, expected_limit) VALUES (?, ?, ?)",
                         (user_id, uuid, config.trial))
        await db.execute("UPDATE trial_campaign_members SET target_expiry=? WHERE user_id=?", (target, user_id))
        await db.commit()
        return target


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
        row = await one(db, """
            UPDATE trial_campaign_members SET mail_claimed_at=?
            WHERE user_id=(SELECT MIN(user_id) FROM trial_campaign_members
                           WHERE mail_claimed_at IS NULL AND activated_at IS NULL)
            RETURNING user_id
        """, (now,))
        await db.commit()
        return row[0] if row else None
