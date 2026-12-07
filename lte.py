"""Persistent quota accounting and confirmation from the serving LTE panel."""
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import time
from urllib.parse import urlsplit

import aiosqlite

from h1_client import H1APIError, H1_PANEL_API_URL, get_client, get_client_replica, get_lte_node_client, set_lte_limit

logger = logging.getLogger(__name__)
PACKAGE_BYTES = 100_000_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS lte_allocations (
    user_id INTEGER NOT NULL, tier TEXT NOT NULL CHECK(tier IN ('trial', 'paid')),
    bytes INTEGER NOT NULL CHECK(bytes > 0), PRIMARY KEY (user_id, tier)
);
CREATE TABLE IF NOT EXISTS lte_usage (
    user_id INTEGER PRIMARY KEY, profile_uuid TEXT NOT NULL,
    native_bytes INTEGER NOT NULL DEFAULT 0, used_bytes INTEGER NOT NULL DEFAULT 0,
    expected_limit INTEGER NOT NULL DEFAULT 0,
    applied_quota INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0,
    sampled_at INTEGER NOT NULL DEFAULT 0, suspended INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS lte_notices (
    user_id INTEGER NOT NULL, event TEXT NOT NULL, sent_at INTEGER,
    PRIMARY KEY (user_id, event)
);
CREATE TABLE IF NOT EXISTS lte_control (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    admission_suspended INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO lte_control(singleton) VALUES(1);
DROP VIEW IF EXISTS lte_eligible_subscriptions;
CREATE VIEW lte_eligible_subscriptions AS
    SELECT s.user_id, s.vpn_client_id,
           CASE WHEN EXISTS (
               SELECT 1 FROM service_entitlements e WHERE e.user_id=s.user_id
                 AND e.profile_uuid=s.vpn_client_id AND e.expires_at > unixepoch()
           ) OR EXISTS (
               SELECT 1 FROM payments p JOIN payment_issuance i ON i.payment_id = p.transaction_id
               WHERE p.user_id = s.user_id AND p.kind = 'subscription' AND p.status = 'issued'
                 AND i.user_id = s.user_id AND i.status = 'completed'
                 AND NOT EXISTS (SELECT 1 FROM payment_refund_observations f
                                 WHERE f.transaction_id=p.transaction_id AND f.status='full')
           ) THEN 'paid'
           WHEN EXISTS (
               SELECT 1 FROM trial_claims t WHERE t.user_id = s.user_id AND t.status = 'claimed'
           ) AND NOT EXISTS (
               SELECT 1 FROM payments p JOIN payment_issuance i ON i.payment_id=p.transaction_id
               WHERE p.user_id=s.user_id AND p.kind='subscription' AND i.status='completed'
           ) THEN 'trial' END AS tier
    FROM subscriptions s WHERE s.status = 'active' AND COALESCE(s.vpn_client_id, '') != ''
      AND CASE WHEN s.expires_at NOT GLOB '*[^0-9]*' THEN CAST(s.expires_at AS INTEGER)
               ELSE unixepoch(s.expires_at) END > unixepoch();
"""


@dataclass(frozen=True)
class Config:
    node: str
    users: tuple[int, ...]
    available: int
    balance_checked_at: int
    buffer: int
    admin: int
    h1_unit: int
    reserve: int = 10_000_000_000
    paid_pool: int = 80_000_000_000
    trial_pool: int = 10_000_000_000
    paid: int = 2_000_000_000
    trial: int = 100_000_000
    low: int = 5_000_000_000
    balance_max_age: int = 86400
    interval: int = 60
    replica: tuple[str, str] | None = field(default=None, repr=False)
    overshoot: int = 0

    def __post_init__(self):
        if (
            not self.node or (not self.users and not self.replica) or len(set(self.users)) != len(self.users)
            or any(user <= 0 or user == self.admin for user in self.users)
            or not 0 <= self.available <= PACKAGE_BYTES
            or min(self.balance_checked_at, self.buffer, self.admin, self.h1_unit,
                   self.trial, self.paid, self.low, self.balance_max_age) <= 0
            or self.interval < 15 or not (self.trial < self.paid <= self.paid_pool)
            or self.trial > self.trial_pool or self.reserve < 0
            or self.paid_pool + self.trial_pool + self.reserve > PACKAGE_BYTES
            or self.overshoot < 0
        ):
            raise ValueError("Некорректная конфигурация LTE")
        if self.replica:
            url, token = self.replica
            address = urlsplit(url)
            if (self.overshoot <= 0 or not token or address.scheme != "https" or not address.hostname
                    or address.hostname == urlsplit(H1_PANEL_API_URL).hostname
                    or address.username or address.query or address.fragment):
                raise ValueError("Нужны отдельная панель Польши и подтверждённая граница задержки отсечки")

    def includes(self, user_id):
        return user_id > 0 and (bool(self.replica) or user_id in self.users)

    @classmethod
    def from_env(cls):
        mode = os.getenv("LTE_MODE")
        if mode not in ("staging", "production"):
            return None
        production = mode == "production"
        if not production and os.getenv("LTE_STAGING_VERIFIED") != "1":
            raise ValueError("Стенд LTE не подтверждён")
        if production and os.getenv("LTE_PRODUCTION_VERIFIED") != "1":
            raise ValueError("Бюджет и отсечка production LTE не подтверждены")
        if os.getenv("LTE_PROVIDER_BALANCE_KIND", "exact") != "exact":
            raise ValueError("Для начислений на стенде нужен точный остаток")
        return cls(
            node=os.environ["LTE_H1_NODE_ID"],
            users=() if production else tuple(int(value) for value in os.environ["LTE_TEST_USER_IDS"].split(",")),
            available=int(os.environ["LTE_PROVIDER_AVAILABLE_BYTES"]),
            balance_checked_at=int(os.environ["LTE_BALANCE_CHECKED_AT"]),
            buffer=int(os.environ["LTE_SAFETY_BUFFER_BYTES"]),
            admin=int(os.environ["LTE_ADMIN_CHAT_ID"]),
            h1_unit=int(os.environ["LTE_H1_BYTES_PER_GB"]),
            reserve=int(os.getenv("LTE_RESERVE_BYTES", "10000000000")),
            paid_pool=int(os.getenv("LTE_PAID_POOL_BYTES", "80000000000")),
            trial_pool=int(os.getenv("LTE_TRIAL_POOL_BYTES", "10000000000")),
            paid=int(os.getenv("LTE_PAID_BYTES", "2000000000")),
            trial=int(os.getenv("LTE_TRIAL_BYTES", "100000000")),
            low=int(os.getenv("LTE_LOW_BALANCE_BYTES", "5000000000")),
            interval=int(os.getenv("LTE_POLL_SECONDS", "60")),
            balance_max_age=int(os.getenv("LTE_BALANCE_MAX_AGE_SECONDS", "86400")),
            replica=(os.environ["LTE_REPLICA_API_URL"], os.environ["LTE_REPLICA_API_TOKEN"]) if production else None,
            overshoot=int(os.environ["LTE_MAX_OVERSHOOT_BYTES_PER_PROFILE"]) if production else 0,
        )


async def one(db, sql, args=()):
    async with db.execute(sql, args) as cursor:
        return await cursor.fetchone()


async def reserve_quota(path, config, user_id, tier, profile_uuid, *, now):
    """Commit a lifetime reservation before attempting to change H1."""
    if not config.includes(user_id) or tier not in ("trial", "paid") or not profile_uuid:
        raise ValueError("Профиль LTE не допускает начисление")
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await one(db, "SELECT profile_uuid FROM lte_usage WHERE user_id = ?", (user_id,))
        suspended, = await one(db, "SELECT admission_suspended FROM lte_control")
        if suspended or (row and row[0] != profile_uuid):
            return
        if config.replica and await one(db, """
            SELECT vpn_client_id, tier FROM lte_eligible_subscriptions WHERE user_id = ?
        """, (user_id,)) != (profile_uuid, tier):
            return
        trial, paid = await one(db, """
            SELECT COALESCE(SUM(CASE WHEN tier = 'trial' THEN bytes END), 0),
                   COALESCE(SUM(CASE WHEN tier = 'paid' THEN bytes END), 0)
            FROM lte_allocations
        """)
        existing, = await one(db, """
            SELECT COALESCE(SUM(bytes), 0) FROM lte_allocations WHERE user_id = ?
        """, (user_id,))
        target = config.paid if tier == "paid" else config.trial
        amount = target - existing
        if amount <= 0 or await one(db, """
            SELECT 1 FROM lte_allocations WHERE user_id = ? AND (tier = ? OR tier = 'paid')
        """, (user_id, tier)):
            return
        profiles, = await one(db, "SELECT COUNT(*) FROM lte_usage")
        headroom = config.available - config.buffer - config.reserve - trial - paid
        headroom -= (profiles + (row is None)) * config.overshoot
        if headroom - amount <= config.low:
            await db.execute("""
                INSERT OR IGNORE INTO lte_notices(user_id, event) VALUES (?, 'low')
            """, (config.admin,))
        if (0 <= now - config.balance_checked_at <= config.balance_max_age
                and amount <= headroom
                and (trial + amount <= config.trial_pool if tier == "trial" else paid + amount <= config.paid_pool)):
            await db.execute("INSERT INTO lte_allocations VALUES (?, ?, ?)", (user_id, tier, amount))
            await db.execute("""
                INSERT OR IGNORE INTO lte_usage(user_id, profile_uuid) VALUES (?, ?)
            """, (user_id, profile_uuid))
        await db.commit()


async def eligible_profile(path, user_id):
    async with aiosqlite.connect(path) as db:
        return await one(db, """
            SELECT vpn_client_id, tier FROM lte_eligible_subscriptions WHERE user_id = ?
        """, (user_id,))


def panel_sample(primary, local, profile_uuid):
    if not primary or not local or any(data.get("uuid") != profile_uuid for data in (primary, local)):
        raise H1APIError("H1 не подтвердил владельца LTE-профиля")
    aggregate = primary.get("bs_used_bytes")
    used = local.get("bs_used_local_bytes")
    limit = primary.get("bs_limit_bytes")
    blocked = primary.get("bs_blocked")
    if (any(type(value) is not int or value < 0 for value in (aggregate, used, limit))
            or type(blocked) is not bool or used != aggregate):
        raise H1APIError("H1 не подтвердил раздельный счётчик польского LTE")
    local_limit = local.get("bs_limit_bytes")
    if type(local_limit) is not int or local_limit != limit or local.get("bs_blocked") is not blocked:
        raise H1APIError("Реплика LTE не подтвердила применение лимита и статус отсечки")
    return used, limit, blocked


async def sample_and_plan(path, user_id, profile_uuid, raw, limit, blocked, *, now, admin, overshoot=0):
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        state = await one(db, """
            SELECT native_bytes, used_bytes, expected_limit, applied_quota, suspended
            FROM lte_usage WHERE user_id = ? AND profile_uuid = ?
        """, (user_id, profile_uuid))
        if not state or state[-1]:
            return
        previous, used, expected, applied, _ = state
        quota, = await one(db, "SELECT SUM(bytes) FROM lte_allocations WHERE user_id = ?", (user_id,))
        used += raw - previous if raw >= previous else raw
        exceeded = raw > limit + overshoot if limit else raw > 0 and (not overshoot or raw >= quota)
        if raw < previous or limit not in (expected, applied) or exceeded or (limit == 0 and blocked):
            # Traffic before admission, reset or drift invalidates the safety model.
            await db.execute("""
                UPDATE lte_usage SET native_bytes = ?, used_bytes = ?, sampled_at = ?, suspended = 1
                WHERE user_id = ?
            """, (raw, used, now, user_id))
            await db.execute("UPDATE lte_control SET admission_suspended = 1")
            await db.execute("INSERT OR IGNORE INTO lte_notices(user_id, event) VALUES (?, 'suspended')", (admin,))
            await db.commit()
            return
        if limit == expected or limit == quota:
            applied = limit
        await db.execute("""
            UPDATE lte_usage SET native_bytes = ?, used_bytes = ?, expected_limit = ?,
                applied_quota = ?, blocked = ?, sampled_at = ? WHERE user_id = ?
        """, (raw, used, quota, applied, blocked, now, user_id))
        if applied:
            for threshold in (80, 95, 100):
                if used * 100 >= threshold * applied:
                    await db.execute("""
                        INSERT OR IGNORE INTO lte_notices(user_id, event) VALUES (?, ?)
                    """, (user_id, f"{applied}:{threshold}"))
        frozen, = await one(db, "SELECT admission_suspended FROM lte_control")
        await db.commit()
        if not frozen and limit != quota:
            return quota


async def reconcile(path, config, user_id, *, now):
    profile = await eligible_profile(path, user_id)
    if not profile or not all(profile):
        return
    profile_uuid, tier = profile
    name = f"tg_{user_id}"
    if config.replica:
        return await reconcile_production(path, config, user_id, tier, profile_uuid, name, now=now)

    async def read_panel():
        return panel_sample(await get_client(name), await get_client_replica(name, config.node, strict=True), profile_uuid)

    raw, limit, blocked = await read_panel()
    if (raw == limit == 0 and not blocked) or limit > 0:
        await reserve_quota(path, config, user_id, tier, profile_uuid, now=now)
    target = await sample_and_plan(path, user_id, profile_uuid, raw, limit, blocked, now=now, admin=config.admin)
    if target:
        async with aiosqlite.connect(path) as db:
            booked, = await one(db, "SELECT SUM(bytes) FROM lte_allocations")
        if (not 0 <= now - config.balance_checked_at <= config.balance_max_age
                or booked + config.reserve + config.buffer > config.available):
            return
        await set_lte_limit(name, target, config.h1_unit)
        raw, limit, blocked = await read_panel()
        if limit != target:
            raise H1APIError("Изменение LTE пока не подтверждено")
        await sample_and_plan(path, user_id, profile_uuid, raw, limit, blocked, now=now, admin=config.admin)


async def reconcile_production(path, config, user_id, tier, profile_uuid, name, *, now):
    primary = await get_client(name)
    replica = await get_lte_node_client(name, config.replica)
    if not primary or not replica or any(
        node.get("uuid") != profile_uuid or node.get("banned") or node.get("disabled") or node.get("frozen")
        for node in (primary, replica)
    ):
        raise H1APIError("Панели не подтвердили один и тот же активный профиль")
    aggregate = primary.get("bs_used_bytes")
    raw = replica.get("bs_used_local_bytes")
    main_limit = primary.get("bs_limit_bytes")
    local_limit = replica.get("bs_limit_bytes")
    blocked = replica.get("bs_blocked")
    if (any(type(value) is not int or value < 0 for value in (aggregate, raw, main_limit, local_limit))
            or type(blocked) is not bool or aggregate > raw):
        raise H1APIError("Польская панель не подтвердила изолированный счётчик LTE")
    async with aiosqlite.connect(path) as db:
        state = await one(db, """
            SELECT expected_limit, applied_quota FROM lte_usage WHERE user_id = ? AND profile_uuid = ?
        """, (user_id, profile_uuid))
    # Accept an interrupted two-panel write only when both limits belong to the durable operation.
    if (not state and (main_limit or local_limit or blocked)) or (
        state and (main_limit not in state or local_limit not in state)
    ):
        raise H1APIError("Найден неучтённый лимит LTE, требуется сверка")
    if not state and raw >= (config.trial if tier == "trial" else config.paid):
        raise H1APIError("Расход существующего профиля уже достиг целевой квоты")
    await reserve_quota(path, config, user_id, tier, profile_uuid, now=now)
    if state and main_limit < local_limit:
        # The serving node has the pending cap already. Keep confirmation pending until the main panel agrees.
        target = local_limit
    else:
        target = await sample_and_plan(path, user_id, profile_uuid, raw, local_limit, blocked, now=now,
                                       admin=config.admin, overshoot=config.overshoot)
    if not target:
        return
    async with aiosqlite.connect(path) as db:
        booked, count = await one(db, "SELECT COALESCE(SUM(bytes), 0), (SELECT COUNT(*) FROM lte_usage) FROM lte_allocations")
        frozen, = await one(db, "SELECT admission_suspended FROM lte_control")
        active = await one(db, """
            SELECT vpn_client_id, tier FROM lte_eligible_subscriptions WHERE user_id = ?
        """, (user_id,))
    if (frozen or active != (profile_uuid, tier) or not 0 <= now - config.balance_checked_at <= config.balance_max_age
            or booked + config.reserve + config.buffer + count * config.overshoot > config.available):
        return
    if main_limit != target:
        await set_lte_limit(name, target, config.h1_unit)
    if local_limit != target:
        await set_lte_limit(name, target, config.h1_unit, panel=config.replica)
    confirmed_primary = await get_client(name) or {}
    if confirmed_primary.get("uuid") != profile_uuid or confirmed_primary.get("bs_limit_bytes") != target:
        raise H1APIError("Основная панель пока не подтвердила новый лимит LTE")
    confirmed = await get_lte_node_client(name, config.replica)
    if (confirmed.get("uuid") != profile_uuid or confirmed.get("bs_limit_bytes") != target
            or type(confirmed.get("bs_used_local_bytes")) is not int or type(confirmed.get("bs_blocked")) is not bool):
        raise H1APIError("Польская панель пока не подтвердила новый лимит LTE")
    await sample_and_plan(path, user_id, profile_uuid, confirmed["bs_used_local_bytes"], target, confirmed["bs_blocked"],
                          now=now, admin=config.admin, overshoot=config.overshoot)


async def subscription_lines(path, config, user_id, *, now):
    async with aiosqlite.connect(path) as db:
        row = await one(db, """
            SELECT applied_quota, used_bytes, blocked, sampled_at, suspended
            FROM lte_usage WHERE user_id = ?
        """, (user_id,))
    details = ["", "Обычные серверы: безлимитный трафик"]
    if not row or not row[0]:
        return [*details, "LTE: квота не подтверждена"]
    quota, used, blocked, sampled, suspended = row
    if suspended or not 0 <= now - sampled <= config.interval * 3:
        status = "данные требуют проверки"
    else:
        status = "лимит исчерпан" if blocked or used >= quota else "доступен"
    return [*details, f"Лимит LTE: {quota / 1_000_000:g} МБ", f"Использовано: {used / 1_000_000:.3f} МБ",
            f"Остаток: {max(0, quota - used) / 1_000_000:.3f} МБ", f"LTE: {status}"]


def subscription_userinfo(*, upload, download, total, expire):
    if any(type(value) is not int or value < 0 for value in (upload, download, total, expire)) or not total or not expire:
        raise ValueError("Нужны проверенные счётчики LTE, квота и срок подписки")
    return f"upload={upload}; download={download}; total={total}; expire={expire}"


def subscription_traffic_headers(*, used, total, expire, directions=None):
    """Render LTE metadata for an existing subscription response with trusted counters."""
    if any(type(value) is not int for value in (used, total, expire)) or used < 0 or min(total, expire) <= 0:
        raise ValueError("Нужны подтверждённые данные об LTE")
    headers = {"announce": f"LTE: {used / 1_000_000:g} MB used of {total / 1_000_000:g} MB"}
    if directions is not None:
        upload, download = directions
        info = subscription_userinfo(upload=upload, download=download, total=total, expire=expire)
        if upload + download != used:
            raise ValueError("Сумма направлений не совпадает с общим счётчиком LTE")
        headers["subscription-userinfo"] = info
    return headers


async def admin_report(path, *, now, config):
    async with aiosqlite.connect(path) as db:
        async with db.execute("""
            SELECT tier, COUNT(*), SUM(bytes) FROM lte_allocations GROUP BY tier
        """) as cursor:
            allocations = {tier: (count, amount) for tier, count, amount in await cursor.fetchall()}
        used, applied, profiles = await one(db, """
            SELECT COALESCE(SUM(used_bytes), 0), COALESCE(SUM(applied_quota), 0), COUNT(*) FROM lte_usage
        """)
        frozen, = await one(db, "SELECT admission_suspended FROM lte_control")
        trial_quota = config.trial if config else 100_000_000
        paid_quota = config.paid if config else 2_000_000_000
        async with db.execute("""
            SELECT e.tier, COUNT(*),
                   SUM(CASE WHEN COALESCE(u.applied_quota, 0) >=
                       CASE e.tier WHEN 'trial' THEN ? ELSE ? END
                       AND u.suspended = 0 THEN 1 ELSE 0 END)
            FROM lte_eligible_subscriptions e
            LEFT JOIN lte_usage u ON u.user_id = e.user_id AND u.profile_uuid = e.vpn_client_id
            WHERE e.tier IS NOT NULL
            GROUP BY e.tier
        """, (trial_quota, paid_quota)) as cursor:
            eligible = {tier: (count, confirmed) for tier, count, confirmed in await cursor.fetchall()}
    trial_count, trial = allocations.get("trial", (0, 0))
    paid_count, paid = allocations.get("paid", (0, 0))
    trial_eligible, trial_confirmed = eligible.get("trial", (0, 0))
    paid_eligible, paid_confirmed = eligible.get("paid", (0, 0))
    reserved = trial + paid
    report = [
        "Сводка LTE",
        f"Размер пакета: {PACKAGE_BYTES:,} байт",
        f"Учтённый расход профилей: {used:,} байт",
        f"Зарезервировано: {reserved:,} байт (пробные {trial_count} / {trial:,}, платные {paid_count} / {paid:,})",
        f"Подтверждено лимитами H1: {applied:,} байт",
        f"Активные подписки с подтверждённой квотой: пробные {trial_confirmed}/{trial_eligible}, "
        f"платные {paid_confirmed}/{paid_eligible}",
    ]
    try:
        balance = config.available if config else int(os.environ["LTE_PROVIDER_AVAILABLE_BYTES"])
        checked = config.balance_checked_at if config else int(os.environ["LTE_BALANCE_CHECKED_AT"])
        max_age = config.balance_max_age if config else int(os.getenv("LTE_BALANCE_MAX_AGE_SECONDS", "86400"))
        if not 0 <= balance <= PACKAGE_BYTES or not 0 < checked <= now or max_age <= 0:
            raise ValueError("Недопустимый снимок остатка LTE")
    except (KeyError, ValueError):
        report.append("Точный остаток и расход у провайдера: неизвестны")
    else:
        timestamp = datetime.fromtimestamp(checked, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        freshness = " · данные устарели" if now - checked > max_age else ""
        if not config and os.getenv("LTE_PROVIDER_BALANCE_KIND") == "lower-bound":
            report.append(f"Подтверждённая нижняя граница остатка: {balance:,} байт ({timestamp}{freshness})")
        else:
            report.extend([
                f"Остаток у провайдера: {balance:,} байт ({timestamp}{freshness})",
                f"Израсходовано из пакета: {PACKAGE_BYTES - balance:,} байт ({timestamp}{freshness})",
            ])
        if config:
            cutoff_buffer = config.buffer + profiles * config.overshoot
            headroom = 0 if frozen or freshness else max(0, balance - config.reserve - cutoff_buffer - reserved)
            report.extend([
                f"Резерв: {config.reserve:,} байт. Буфер: {cutoff_buffer:,} байт",
                f"Свободно для новых квот до проверки отдельных пулов: {headroom:,} байт",
            ])
    if frozen:
        report.append("Начисления приостановлены до сверки H1.")
    elif config is None:
        report.append("Автоматическое начисление выключено.")
    return "\n".join(report)


async def monitor_once(path, config, bot):
    from aiogram.exceptions import TelegramForbiddenError

    now = int(time())
    users = config.users
    if config.replica:
        async with aiosqlite.connect(path) as db:
            async with db.execute("SELECT user_id FROM lte_eligible_subscriptions WHERE tier IS NOT NULL ORDER BY user_id") as cursor:
                users = [row[0] for row in await cursor.fetchall()]
    for user_id in users:
        try:
            await reconcile(path, config, user_id, now=now)
        except (H1APIError, aiosqlite.Error) as exc:
            logger.warning("Не удалось сверить LTE: %s", type(exc).__name__)
    async with aiosqlite.connect(path) as db:
        reserved, profiles = await one(db, """
            SELECT COALESCE(SUM(bytes), 0), (SELECT COUNT(*) FROM lte_usage) FROM lte_allocations
        """)
        if config.available - config.buffer - config.reserve - reserved - profiles * config.overshoot <= config.low:
            await db.execute("INSERT OR IGNORE INTO lte_notices(user_id, event) VALUES (?, 'low')", (config.admin,))
            await db.commit()
        async with db.execute("SELECT user_id, event FROM lte_notices WHERE sent_at IS NULL ORDER BY rowid") as cursor:
            pending = await cursor.fetchall()
        for user_id, event in pending:
            if event == "low":
                message = "Доступный остаток LTE приблизился к порогу резерва."
            elif event == "suspended":
                message = "Новые квоты LTE приостановлены. Требуется сверка счётчиков и лимитов H1."
            else:
                message = f"Порог использования {event.split(':')[1]}% квоты LTE достигнут."
            try:
                await bot.send_message(user_id, message)
            except TelegramForbiddenError:
                pass
            except Exception as exc:
                logger.warning("Не удалось отправить уведомление LTE: %s", type(exc).__name__)
                continue
            await db.execute("UPDATE lte_notices SET sent_at = ? WHERE user_id = ? AND event = ?",
                             (now, user_id, event))
            await db.commit()
