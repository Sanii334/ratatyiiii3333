"""Persistent LTE quota accounting. H1 writes are restricted to explicitly selected test accounts."""
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from time import time

import aiosqlite

from h1_client import H1APIError, get_client, get_client_replica, set_lte_limit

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
CREATE VIEW IF NOT EXISTS lte_eligible_subscriptions AS
    SELECT s.user_id, s.vpn_client_id,
           CASE WHEN EXISTS (
               SELECT 1 FROM payments p JOIN payment_issuance i ON i.payment_id = p.transaction_id
               WHERE p.user_id = s.user_id AND p.kind = 'subscription' AND p.status = 'issued'
                 AND i.user_id = s.user_id AND i.status = 'completed'
           ) THEN 'paid'
           WHEN EXISTS (
               SELECT 1 FROM trial_claims t WHERE t.user_id = s.user_id AND t.status = 'claimed'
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

    def __post_init__(self):
        if (
            not self.node or not self.users or len(set(self.users)) != len(self.users)
            or any(user <= 0 or user == self.admin for user in self.users)
            or not 0 <= self.available <= PACKAGE_BYTES
            or min(self.balance_checked_at, self.buffer, self.admin, self.h1_unit,
                   self.trial, self.paid, self.low, self.balance_max_age) <= 0
            or self.interval < 15 or not (self.trial < self.paid <= self.paid_pool)
            or self.trial > self.trial_pool or self.reserve < 0
            or self.paid_pool + self.trial_pool + self.reserve > PACKAGE_BYTES
        ):
            raise ValueError("Некорректная конфигурация LTE")

    @classmethod
    def from_env(cls):
        if os.getenv("LTE_MODE") != "staging":
            return None
        if os.getenv("LTE_STAGING_VERIFIED") != "1":
            raise ValueError("Стенд LTE не подтверждён")
        if os.getenv("LTE_PROVIDER_BALANCE_KIND", "exact") != "exact":
            raise ValueError("Для начислений на стенде нужен точный остаток")
        return cls(
            node=os.environ["LTE_H1_NODE_ID"],
            users=tuple(int(value) for value in os.environ["LTE_TEST_USER_IDS"].split(",")),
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
        )


async def one(db, sql, args=()):
    async with db.execute(sql, args) as cursor:
        return await cursor.fetchone()


async def reserve_quota(path, config, user_id, tier, profile_uuid, *, now):
    """Commit a lifetime reservation before attempting to change H1."""
    if user_id not in config.users or tier not in ("trial", "paid") or not profile_uuid:
        raise ValueError("Не выбран тестовый профиль LTE")
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await one(db, "SELECT profile_uuid FROM lte_usage WHERE user_id = ?", (user_id,))
        suspended, = await one(db, "SELECT admission_suspended FROM lte_control")
        if suspended or (row and row[0] != profile_uuid):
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
        headroom = config.available - config.buffer - config.reserve - trial - paid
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


async def sample_and_plan(path, user_id, profile_uuid, raw, limit, blocked, *, now, admin):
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
        if raw < previous or limit not in (expected, applied) or raw > limit or (limit == 0 and blocked):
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
        used, applied = await one(db, "SELECT COALESCE(SUM(used_bytes), 0), COALESCE(SUM(applied_quota), 0) FROM lte_usage")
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
            headroom = 0 if frozen or freshness else max(0, balance - config.reserve - config.buffer - reserved)
            report.extend([
                f"Резерв: {config.reserve:,} байт. Буфер: {config.buffer:,} байт",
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
    for user_id in config.users:
        try:
            await reconcile(path, config, user_id, now=now)
        except (H1APIError, aiosqlite.Error) as exc:
            logger.warning("Не удалось сверить LTE: %s", type(exc).__name__)
    async with aiosqlite.connect(path) as db:
        reserved, = await one(db, "SELECT COALESCE(SUM(bytes), 0) FROM lte_allocations")
        if config.available - config.buffer - config.reserve - reserved <= config.low:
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
