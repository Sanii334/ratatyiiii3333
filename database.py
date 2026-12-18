
import os
import secrets
import aiosqlite
from datetime import datetime, timedelta, timezone
from pathlib import Path
from lte import SCHEMA as LTE_SCHEMA
from refunds import SCHEMA as REFUND_SCHEMA
from trial_campaign import SCHEMA as CAMPAIGN_SCHEMA

CONFIGURED_DB_PATH = os.getenv("VOZDUH_DB_PATH", "").strip()
DB_NAME = CONFIGURED_DB_PATH or os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "vozduh.db"
)

ISSUANCE_LEASE_MINUTES = 10


def utcnow():
    return datetime.now(timezone.utc)


async def init_db():
    database = Path(DB_NAME).resolve().as_uri() + "?mode=rw" if CONFIGURED_DB_PATH else DB_NAME
    async with aiosqlite.connect(database, uri=bool(CONFIGURED_DB_PATH)) as db:
        if CONFIGURED_DB_PATH:
            async with db.execute("PRAGMA quick_check") as cursor:
                if await cursor.fetchall() != [("ok",)]:
                    raise RuntimeError("SQLite не прошла проверку целостности")
            async with db.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cursor:
                names = {row[0] for row in await cursor.fetchall()}
            required = {"subscriptions", "payments", "trial_claims", "payment_issuance"}
            if not required.issubset(names):
                raise RuntimeError("В перенесённой SQLite отсутствуют обязательные таблицы")

        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA busy_timeout=5000")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                status TEXT NOT NULL DEFAULT 'inactive',
                tariff TEXT,
                devices INTEGER,
                expires_at TEXT,
                vpn_client_id TEXT,
                vpn_key TEXT
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS payment_issuance (
                payment_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'processing',
                error_type TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                transaction_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                username TEXT,
                tariff TEXT NOT NULL,
                devices INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                days INTEGER NOT NULL DEFAULT 30,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'subscription',
                target_devices INTEGER
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS trial_claims (
                user_id INTEGER PRIMARY KEY,
                claimed_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'claimed'
            )
        """)

        cur = await db.execute("PRAGMA table_info(payments)")
        payment_columns = {
            row[1] for row in await cur.fetchall()
        }

        if "kind" not in payment_columns:
            await db.execute("""
                ALTER TABLE payments
                ADD COLUMN kind TEXT NOT NULL DEFAULT 'subscription'
            """)

        if "target_devices" not in payment_columns:
            await db.execute("""
                ALTER TABLE payments
                ADD COLUMN target_devices INTEGER
            """)

        cur = await db.execute("PRAGMA table_info(trial_claims)")
        trial_columns = {
            row[1] for row in await cur.fetchall()
        }

        if "status" not in trial_columns:
            await db.execute("""
                ALTER TABLE trial_claims
                ADD COLUMN status TEXT NOT NULL DEFAULT 'claimed'
            """)

        await db.executescript("""
            CREATE TABLE IF NOT EXISTS subscription_expiry_targets (
                operation_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                applied INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_pending_expiry
                ON subscription_expiry_targets(user_id) WHERE applied = 0;
            CREATE TABLE IF NOT EXISTS referrals (
                friend_id INTEGER PRIMARY KEY,
                inviter_id INTEGER NOT NULL CHECK(inviter_id != friend_id),
                state TEXT NOT NULL DEFAULT 'invited'
            );
            CREATE TABLE IF NOT EXISTS referral_codes (
                user_id INTEGER PRIMARY KEY,
                code TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS referral_payment_checks (
                friend_id INTEGER PRIMARY KEY,
                payment_id TEXT NOT NULL UNIQUE,
                eligible INTEGER NOT NULL CHECK(eligible IN (0, 1))
            );
            CREATE TABLE IF NOT EXISTS subscription_notices (
                user_id INTEGER NOT NULL,
                expires_at TEXT NOT NULL,
                kind TEXT NOT NULL,
                PRIMARY KEY(user_id, expires_at, kind)
            );
            CREATE TABLE IF NOT EXISTS managed_vpn_profiles (
                user_id INTEGER PRIMARY KEY,
                uuid TEXT NOT NULL,
                warned_at TEXT,
                warned_expiry TEXT,
                state TEXT NOT NULL DEFAULT 'live' CHECK(state IN ('live', 'deleting', 'removed'))
            );
            CREATE TABLE IF NOT EXISTS removed_vpn_profiles (
                uuid TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at TEXT NOT NULL,
                removed_at TEXT NOT NULL
            );
        """)
        await db.executescript(REFUND_SCHEMA)
        await db.executescript(CAMPAIGN_SCHEMA)
        await db.executescript("BEGIN IMMEDIATE;\n" + LTE_SCHEMA + "\nCOMMIT;")
        await db.commit()


async def profile_was_removed(user_id, profile_uuid):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            "SELECT 1 FROM removed_vpn_profiles WHERE user_id=? AND uuid=?", (user_id, profile_uuid)
        ) as cursor:
            return await cursor.fetchone() is not None


async def get_subscription(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row

        cur = await db.execute(
            "SELECT * FROM subscriptions WHERE user_id = ?",
            (user_id,)
        )

        row = await cur.fetchone()

        return dict(row) if row else None


async def expiry_target(operation_id, user_id, candidate):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT expires_at FROM subscription_expiry_targets WHERE operation_id = ? AND user_id = ?",
            (operation_id, user_id),
        )
        row = await cursor.fetchone()
        if row:
            return row[0]
        await db.execute(
            "INSERT INTO subscription_expiry_targets(operation_id, user_id, expires_at) VALUES (?, ?, ?)",
            (operation_id, user_id, candidate),
        )
        await db.commit()
        return candidate


async def register_referral(friend_id, inviter_id):
    if friend_id == inviter_id or inviter_id <= 0:
        return
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            INSERT OR IGNORE INTO referrals(friend_id, inviter_id)
            SELECT ?, ? WHERE EXISTS (
                SELECT 1 FROM subscriptions WHERE user_id = ? AND status = 'active'
                AND julianday(expires_at) > julianday('now')
                AND tariff IN ('Старт', 'Комфорт', 'Премиум', 'Максимум', 'Семейный')
            ) AND NOT EXISTS (
                SELECT 1 FROM payments WHERE user_id = ? AND status = 'issued' AND kind = 'subscription'
            ) AND NOT EXISTS (
                SELECT 1 FROM subscriptions WHERE user_id = ? AND tariff IN ('Старт', 'Комфорт', 'Премиум', 'Максимум', 'Семейный')
            )
        """, (friend_id, inviter_id, inviter_id, friend_id, friend_id))
        await db.commit()


async def referral_code(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO referral_codes(user_id, code) VALUES (?, ?) ON CONFLICT(user_id) DO NOTHING",
            (user_id, secrets.token_urlsafe(18)),
        )
        async with db.execute("SELECT code FROM referral_codes WHERE user_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
        await db.commit()
        return row[0]


async def lookup_referral_code(code):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT user_id FROM referral_codes WHERE code = ?", (code,)) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else None


async def referral_counts(inviter_id):
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("""
            SELECT COUNT(*), COUNT(CASE WHEN state IN ('pending', 'rewarded', 'ineligible') THEN 1 END),
                   COUNT(CASE WHEN state = 'rewarded' THEN 1 END)
            FROM referrals WHERE inviter_id = ?
        """, (inviter_id,))
        return await cursor.fetchone()


async def pending_referrals(*, friend_id=None):
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            """SELECT r.friend_id, r.inviter_id FROM referrals r
               WHERE r.state = 'pending' AND (? IS NULL OR r.friend_id = ?) AND NOT EXISTS (
                   SELECT 1 FROM referral_payment_checks c JOIN payment_refund_observations f
                     ON f.transaction_id=c.payment_id
                   WHERE c.friend_id=r.friend_id AND f.status='full')
               ORDER BY r.friend_id""",
            (friend_id, friend_id),
        )
        return await cursor.fetchall()


async def finish_referral(friend_id, inviter_id, expiry):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "UPDATE referrals SET state = 'rewarded' WHERE friend_id = ? AND state = 'pending'",
            (friend_id,),
        )
        if cursor.rowcount:
            await db.execute("UPDATE subscriptions SET expires_at = ? WHERE user_id = ?", (expiry, inviter_id))
            await db.execute(
                "UPDATE subscription_expiry_targets SET applied = 1 WHERE operation_id = ?",
                (f"referral:{friend_id}",),
            )
        await db.commit()
        return bool(cursor.rowcount)


async def due_notices():
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("""
            WITH due AS (
                SELECT user_id, expires_at,
                    CASE WHEN julianday(expires_at) <= julianday('now') THEN 'expired'
                         ELSE 'ending' END AS kind
                FROM subscriptions
                WHERE status = 'active' AND julianday(expires_at) <= julianday('now', '+3 days')
                  AND (tariff IN ('Старт', 'Комфорт', 'Премиум', 'Максимум', 'Семейный')
                       OR julianday(expires_at) <= julianday('now'))
            )
            SELECT user_id, expires_at, kind FROM due
            WHERE NOT EXISTS (
                SELECT 1 FROM subscription_notices n
                WHERE n.user_id = due.user_id AND n.expires_at = due.expires_at AND n.kind = due.kind
            )
        """)
        return await cursor.fetchall()


async def record_notice(user_id, expires_at, kind):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT OR IGNORE INTO subscription_notices VALUES (?, ?, ?)", (user_id, expires_at, kind))
        await db.commit()


async def save_subscription(
    *,
    user_id,
    username,
    tariff,
    devices,
    days,
    vpn_client_id,
    vpn_key,
    expires_at=None,
    created_by_bot=False,
    finalize_trial=False,
):
    expiry = expires_at or (
        utcnow() + timedelta(days=days)
    ).isoformat()

    async with aiosqlite.connect(DB_NAME) as db:
        if finalize_trial:
            await db.execute("BEGIN IMMEDIATE")
            claim = await db.execute(
                "UPDATE trial_claims SET status='claimed', claimed_at=? "
                "WHERE user_id=? AND status='processing'", (utcnow().isoformat(), user_id),
            )
            if claim.rowcount != 1:
                raise RuntimeError("Пробный период не был зарезервирован")
            await db.execute(
                "UPDATE subscription_expiry_targets SET applied=1 WHERE user_id=? AND operation_id=?",
                (user_id, f"trial:{user_id}"),
            )
        await db.execute("""
            INSERT INTO subscriptions (
                user_id,
                username,
                status,
                tariff,
                devices,
                expires_at,
                vpn_client_id,
                vpn_key
            )
            VALUES (?, ?, 'active', ?, ?, ?, ?, ?)

            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                status = 'active',
                tariff = excluded.tariff,
                devices = excluded.devices,
                expires_at = excluded.expires_at,
                vpn_client_id = excluded.vpn_client_id,
                vpn_key = excluded.vpn_key
        """, (
            user_id,
            username,
            tariff,
            devices,
            expiry,
            vpn_client_id,
            vpn_key
        ))

        if created_by_bot:
            await db.execute("""
                INSERT INTO managed_vpn_profiles(user_id, uuid) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET uuid = excluded.uuid,
                    warned_at = NULL, warned_expiry = NULL, state = 'live'
            """, (user_id, vpn_client_id))

        await db.commit()

    return expiry


async def upgrade_subscription_devices(
    user_id,
    *,
    new_tariff,
    new_devices,
    payment_id=None,
):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            UPDATE subscriptions
            SET tariff = ?, devices = ?
            WHERE user_id = ?
        """, (
            new_tariff,
            new_devices,
            user_id
        ))

        if payment_id is not None:
            now = utcnow().isoformat()
            await db.execute(
                "UPDATE payment_issuance SET status = 'completed', updated_at = ? WHERE payment_id = ?",
                (now, payment_id),
            )
            await db.execute(
                "UPDATE payments SET status = 'issued', updated_at = ? WHERE transaction_id = ?",
                (now, payment_id),
            )
        await db.commit()


async def save_payment(
    *,
    transaction_id,
    user_id,
    username,
    tariff,
    devices,
    amount,
    days,
    kind="subscription",
    target_devices=None
):
    now = utcnow().isoformat()

    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            INSERT OR IGNORE INTO payments (
                transaction_id,
                user_id,
                username,
                tariff,
                devices,
                amount,
                days,
                status,
                created_at,
                updated_at,
                kind,
                target_devices
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
        """, (
            transaction_id,
            user_id,
            username,
            tariff,
            devices,
            amount,
            days,
            now,
            now,
            kind,
            target_devices
        ))

        cur = await db.execute("""
            SELECT user_id, amount
            FROM payments
            WHERE transaction_id = ?
        """, (transaction_id,))

        row = await cur.fetchone()

        if (
            not row
            or int(row[0]) != int(user_id)
            or int(row[1]) != int(amount)
        ):
            raise RuntimeError(
                "Не удалось безопасно сохранить платёж"
            )

        await db.commit()


async def get_payment(transaction_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row

        cur = await db.execute(
            "SELECT * FROM payments WHERE transaction_id = ?",
            (transaction_id,)
        )

        row = await cur.fetchone()

        return dict(row) if row else None


async def get_pending_payments():
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row

        cur = await db.execute("""
            SELECT *
            FROM payments
            WHERE status IN (
                'pending',
                'confirmed',
                'processing'
            )
            ORDER BY created_at
        """)

        return [
            dict(row)
            for row in await cur.fetchall()
        ]


async def update_payment_status(transaction_id, status):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            UPDATE payments
            SET status = ?, updated_at = ?
            WHERE transaction_id = ?
        """, (
            status,
            utcnow().isoformat(),
            transaction_id
        ))

        await db.commit()


async def confirm_payment(transaction_id):
    now = utcnow().isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("""
            INSERT OR IGNORE INTO referral_payment_checks(friend_id, payment_id, eligible)
            SELECT p.user_id, p.transaction_id, EXISTS (
                SELECT 1 FROM subscriptions s WHERE s.user_id = r.inviter_id
                AND s.status = 'active' AND julianday(s.expires_at) > julianday(?)
                AND s.tariff IN ('Старт', 'Комфорт', 'Премиум', 'Максимум', 'Семейный')
            ) FROM payments p JOIN referrals r ON r.friend_id = p.user_id
            WHERE p.transaction_id = ? AND p.kind = 'subscription' AND r.state = 'invited'
            AND NOT EXISTS (
                SELECT 1 FROM payments past WHERE past.user_id = p.user_id
                AND past.kind = 'subscription' AND past.status = 'issued'
            ) AND NOT EXISTS (
                SELECT 1 FROM subscriptions s WHERE s.user_id = p.user_id
                AND s.tariff IN ('Старт', 'Комфорт', 'Премиум', 'Максимум', 'Семейный')
            )
        """, (now, transaction_id))
        await db.execute(
            "UPDATE payments SET status = 'confirmed', updated_at = ? WHERE transaction_id = ? AND status = 'pending'",
            (now, transaction_id),
        )
        await db.commit()


async def get_payment_issuance_status(payment_id):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("""
            SELECT status
            FROM payment_issuance
            WHERE payment_id = ?
        """, (payment_id,))

        row = await cur.fetchone()

        return row[0] if row else None


async def claim_payment_issuance(payment_id: str, user_id: int) -> bool:
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("BEGIN IMMEDIATE")

        cursor = await db.execute(
            """
            SELECT status, user_id, julianday(updated_at) < julianday(?)
            FROM payment_issuance
            WHERE payment_id = ?
            """,
            ((utcnow() - timedelta(minutes=ISSUANCE_LEASE_MINUTES)).isoformat(), payment_id)
        )
        row = await cursor.fetchone()

        if row is None:
            await db.execute(
                """
                INSERT INTO payment_issuance
                (payment_id, user_id, status, created_at, updated_at)
                VALUES (?, ?, 'processing', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """,
                (payment_id, user_id)
            )
            await db.commit()
            return True

        status, owner_id, stale = row
        if owner_id != user_id:
            return False

        if status == "failed" or (status == "processing" and stale):
            await db.execute(
                """
                UPDATE payment_issuance
                SET status = 'processing',
                    updated_at = CURRENT_TIMESTAMP,
                    error_type = NULL
                WHERE payment_id = ? AND user_id = ?
                """,
                (payment_id, user_id)
            )
            await db.commit()
            return True

        await db.commit()
        return False

async def finish_payment_issuance(payment_id: str):
    now = utcnow().isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("""
            UPDATE referrals SET state = CASE WHEN (
                SELECT eligible FROM referral_payment_checks WHERE payment_id = ?
            ) = 1 THEN 'pending' ELSE 'ineligible' END
            WHERE state = 'invited' AND friend_id = (
                SELECT friend_id FROM referral_payment_checks WHERE payment_id = ?
            )
        """, (payment_id, payment_id))
        await db.execute(
            "UPDATE subscription_expiry_targets SET applied = 1 WHERE operation_id = ?",
            (f"payment:{payment_id}",),
        )
        await db.execute(
            "UPDATE payment_issuance SET status = 'completed', updated_at = ? WHERE payment_id = ?",
            (now, payment_id),
        )
        await db.execute(
            "UPDATE payments SET status = 'issued', updated_at = ? WHERE transaction_id = ?",
            (now, payment_id),
        )
        await db.commit()

async def fail_payment_issuance(payment_id, error_type):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            UPDATE payment_issuance
            SET
                status = 'failed',
                error_type = ?,
                updated_at = ?
            WHERE
                payment_id = ?
                AND status != 'completed'
        """, (
            str(error_type)[:100],
            utcnow().isoformat(),
            payment_id
        ))

        await db.commit()


async def claim_trial(user_id):
    now = utcnow()

    now_text = now.isoformat()

    stale_before = (
        now - timedelta(minutes=ISSUANCE_LEASE_MINUTES)
    ).isoformat()

    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute("BEGIN IMMEDIATE")

        try:
            inserted = await db.execute("""
                INSERT OR IGNORE INTO trial_claims (
                    user_id,
                    claimed_at,
                    status
                )
                VALUES (?, ?, 'processing')
            """, (
                user_id,
                now_text
            ))
            if inserted.rowcount:
                await db.commit()
                return True

            cur = await db.execute("""
                SELECT claimed_at, status
                FROM trial_claims
                WHERE user_id = ?
            """, (user_id,))

            row = await cur.fetchone()

            if not row:
                await db.commit()
                return False

            if row[1] != "processing":
                await db.commit()
                return False

            if (row[0] or "") >= stale_before:
                await db.commit()
                return False

            await db.execute("""
                UPDATE trial_claims
                SET claimed_at = ?, status = 'processing'
                WHERE user_id = ? AND status = 'processing'
            """, (
                now_text,
                user_id
            ))

            await db.commit()

            return True

        except Exception:
            await db.rollback()
            raise


async def finish_trial_claim(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            UPDATE trial_claims
            SET
                status = 'claimed',
                claimed_at = ?
            WHERE user_id = ?
        """, (
            utcnow().isoformat(),
            user_id
        ))

        await db.commit()


async def cancel_trial_claim(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            DELETE FROM trial_claims
            WHERE user_id = ?
            AND status = 'processing'
        """, (user_id,))

        await db.commit()
