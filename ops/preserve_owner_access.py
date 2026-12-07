"""Back up SQLite, verify owner payments, and preserve the current owner entitlement."""

import argparse
import asyncio
import os
from pathlib import Path
from time import time

import aiosqlite

from h1_client import get_client
from lte import one
from ops.sqlite_backup import backup
from platega_client import MERCHANT_ID, get_transaction
from refunds import verified_observation
from tariffs import TARIFFS

OWNER_PROFILE = """
    SELECT user_id, vpn_client_id, tariff, devices,
           CASE WHEN expires_at NOT GLOB '*[^0-9]*' THEN CAST(expires_at AS INTEGER)
                ELSE unixepoch(expires_at) END AS expiry
    FROM subscriptions WHERE user_id=? AND status='active'
"""
OWNER_PAYMENTS = """
    SELECT p.transaction_id,p.user_id,p.amount
    FROM payments p JOIN payment_issuance i ON i.payment_id=p.transaction_id AND i.user_id=p.user_id
    WHERE p.user_id=? AND p.status='issued' AND i.status='completed' ORDER BY p.transaction_id
"""


async def preserve(path, owner, expected, *, now):
    async with aiosqlite.connect(path) as db:
        db.row_factory = aiosqlite.Row
        profile = await one(db, OWNER_PROFILE, (owner,))
        async with db.execute(OWNER_PAYMENTS, (owner,)) as cur:
            payments = await cur.fetchall()
    tariffs = {t["name"]: t["devices"] for t in TARIFFS.values()}
    if (not profile or not profile["vpn_client_id"] or not profile["expiry"] or profile["expiry"] <= now
            or tariffs.get(profile["tariff"]) != profile["devices"] or len(payments) != expected):
        raise RuntimeError("Профиль или число платежей требуют ручной сверки")
    panel = await get_client(f"tg_{owner}")
    if not panel or panel.get("uuid") != profile["vpn_client_id"]:
        raise RuntimeError("H1 не подтвердил принадлежность профиля")
    observations = []
    for payment in payments:
        result = verified_observation(payment, await get_transaction(payment["transaction_id"]), MERCHANT_ID)
        if result is None or result[0] != "full":
            raise RuntimeError("Подтверждены не все ожидаемые полные возвраты")
        observations.append((payment["transaction_id"], *result))

    async with aiosqlite.connect(path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(OWNER_PAYMENTS, (owner,)) as cur:
            current = await cur.fetchall()
        if current != payments or await one(db, OWNER_PROFILE, (owner,)) != profile:
            raise RuntimeError("Данные подписки изменились во время сверки")
        existing = await one(db, """
            SELECT user_id,profile_uuid,tariff,devices,expires_at FROM service_entitlements WHERE user_id=?
        """, (owner,))
        if existing and tuple(existing) != tuple(profile):
            raise RuntimeError("Служебное право уже существует и отличается от текущего профиля")
        await db.execute("INSERT OR IGNORE INTO service_entitlements VALUES (?,?,?,?,?,?)", (*profile, now))
        await db.executemany("""
            INSERT OR IGNORE INTO payment_refund_observations
                (transaction_id,status,amount_kopecks,observed_at,admin_notified,user_notified)
            VALUES (?,?,?,?,1,1)
        """, [(*row, now) for row in observations])
        await db.commit()
    return len(observations)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("backup", type=Path)
    parser.add_argument("--expected-refunds", type=int, required=True)
    args = parser.parse_args()
    try:
        owner = int(os.environ["LTE_ADMIN_CHAT_ID"])
        if min(owner, args.expected_refunds) <= 0 or not args.database.is_file():
            raise ValueError
        backup(args.database, args.backup)
        count = asyncio.run(preserve(args.database, owner, args.expected_refunds, now=int(time())))
    except Exception as exc:
        parser.exit(1, f"Сверка остановлена ({type(exc).__name__}).\n")
    print(f"OWNER_ACCESS_VERIFIED 1 REFUNDS_VERIFIED {count}")


if __name__ == "__main__":
    main()
