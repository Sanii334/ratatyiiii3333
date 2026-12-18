"""Count legacy VPN cutover candidates on a frozen SQLite backup; never migrate.

Use a private SQLite online backup, not a raw copy of an open WAL database.
First run ops.verify_restore SNAPSHOT --drill. Then run this module against
the same, closed snapshot with a fixed --as-of timestamp.

Operator sequence:
1. Verify the old rollback revision, test an isolated restore, and take a new
   consistent snapshot before switching. Keep one bot writer and record the
   exact release/flags; do not upload the database or dump rows.
2. Inventory this snapshot. Reconcile pending financial/issuance work, XUI
   bindings without a matching subscription, and profile conflicts first.
   A legacy candidate only passed local checks. Separately verify H1 ownership,
   active entitlement and new five-node 3x-ui readiness. Leave unmapped or
   special service entitlements on H1. Repeat after fulfillment is quiescent.
3. Pilot with an approved disposable account; preserve H1 profiles, links,
   historical payments and LTE data. No mass rewrite or deletes from here.
4. If the pilot fails, pause new fulfillment. Retain the current DB and
   capture a new snapshot. Before starting the old H1-only writer, reconcile
   any XUI orders and operations so it cannot wrongly fulfill them on H1.
   Do not restore an old DB over orders received after the snapshot.
"""
import argparse
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

_REQUIRED = {
    "subscriptions", "payments", "payment_issuance", "trial_claims",
    "subscription_expiry_targets", "referrals", "managed_vpn_profiles",
    "removed_vpn_profiles", "service_entitlements",
    "payment_refund_observations", "payment_refund_revocations",
}
_XUI = {"xui_entitlement_bindings", "xui_entitlement_operations"}
_XUI_CTE = """
    xui_bindings AS (SELECT user_id, client_id FROM xui_entitlement_bindings),
    xui_ops AS (SELECT user_id, completed FROM xui_entitlement_operations)
"""
_NO_XUI_CTE = """
    xui_bindings(user_id, client_id) AS (SELECT NULL, NULL WHERE 0),
    xui_ops(user_id, completed) AS (SELECT NULL, NULL WHERE 0)
"""
_REFUND_CTE = """
    refund_reviews AS (
        SELECT p.user_id FROM payment_refund_reconciliation q JOIN payments p USING(transaction_id)
        WHERE q.resolved_at IS NULL
    )
"""
_NO_REFUND_CTE = "refund_reviews(user_id) AS (SELECT NULL WHERE 0)"
_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?"
    r"(?:Z|[+-]\d{2}:\d{2})?\Z", re.ASCII
)
_EPOCH = re.compile(r"[0-9]{1,12}\Z")
_BUCKETS = (
    "subscriptions_without_profile", "xui_subscriptions", "xui_binding_mismatches",
    "h1_identity_conflicts", "h1_removed", "h1_removal_in_progress",
    "h1_unknown_expiry", "h1_expired", "h1_inactive_unexpired",
    "h1_active_pending", "h1_active_service_entitlement",
    "h1_active_unmanaged", "h1_active_incomplete",
    "h1_active_candidates_for_provider_review",
)
_PENDING_REASONS = (
    "payment", "issuance", "expiry_change", "trial", "referral", "refund_review", "xui",
)


def parse_as_of(value: str) -> datetime:
    if not _TIMESTAMP.fullmatch(value):
        raise argparse.ArgumentTypeError("Provide an ISO 8601 date/time with a UTC offset")
    try:
        time = datetime.fromisoformat(value)
        if time.utcoffset() is not None:
            return time.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise argparse.ArgumentTypeError("Provide an ISO 8601 date/time with a UTC offset")


def _expiry_state(value, as_of: datetime) -> str:
    if not isinstance(value, (str, int)):
        return "unknown"
    value = str(value)
    try:
        if _EPOCH.fullmatch(value) and int(value) > 0:
            expiry = datetime.fromtimestamp(int(value), timezone.utc)
        elif _TIMESTAMP.fullmatch(value):
            expiry = datetime.fromisoformat(value)
            if expiry.utcoffset() is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
        else:
            return "unknown"
        return "future" if expiry > as_of else "expired"
    except (ValueError, OSError, OverflowError):
        return "unknown"


def _assess(db: sqlite3.Connection, as_of: datetime) -> dict[str, int]:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    used = tables & _XUI
    if not _REQUIRED <= tables or (used and used != _XUI):
        raise ValueError("Incomplete inventory schema")
    db.create_function("cutover_expiry_state", 1, lambda value: _expiry_state(value, as_of),
                       deterministic=True)
    xui_cte = _XUI_CTE if used else _NO_XUI_CTE
    refund_cte = _REFUND_CTE if "payment_refund_reconciliation" in tables else _NO_REFUND_CTE
    # Interpolation chooses only fixed CTE strings above.
    query = f"""WITH {xui_cte}, {refund_cte},
    pending(user_id, reason) AS (
        SELECT user_id, 'payment' FROM payments WHERE status IN ('pending','confirmed','processing')
        UNION ALL SELECT user_id, 'issuance' FROM payment_issuance WHERE status='processing'
        UNION ALL SELECT user_id, 'expiry_change' FROM subscription_expiry_targets WHERE applied=0
        UNION ALL SELECT user_id, 'trial' FROM trial_claims WHERE status='processing'
        UNION ALL SELECT inviter_id, 'referral' FROM referrals WHERE state='pending'
        UNION ALL SELECT p.user_id, 'refund_review'
            FROM payment_refund_observations r JOIN payments p USING(transaction_id)
            WHERE r.status IN ('full','disputed') AND NOT EXISTS (
                SELECT 1 FROM payment_refund_revocations v WHERE v.transaction_id=r.transaction_id
            )
        UNION ALL SELECT user_id, 'refund_review' FROM refund_reviews
        UNION ALL SELECT user_id, 'xui' FROM xui_ops WHERE completed=0
    ),
    duplicates AS (
        SELECT lower(trim(vpn_client_id)) AS profile FROM subscriptions
        WHERE trim(coalesce(vpn_client_id,'')) <> '' GROUP BY 1 HAVING count(*) > 1
    ),
    decisions AS (
        SELECT CASE
            WHEN b.user_id IS NOT NULL THEN
                CASE WHEN b.client_id = s.vpn_client_id THEN 'xui_subscriptions'
                     ELSE 'xui_binding_mismatches' END
            WHEN trim(coalesce(s.vpn_client_id,'')) = '' THEN 'subscriptions_without_profile'
            WHEN d.profile IS NOT NULL OR (m.user_id IS NOT NULL AND m.uuid <> s.vpn_client_id)
                 OR EXISTS (
                    SELECT 1 FROM xui_bindings other
                    WHERE lower(other.client_id)=lower(trim(s.vpn_client_id))
                 ) THEN 'h1_identity_conflicts'
            WHEN m.state='removed' OR EXISTS (
                SELECT 1 FROM removed_vpn_profiles r WHERE r.uuid=s.vpn_client_id
            ) THEN 'h1_removed'
            WHEN m.state='deleting' THEN 'h1_removal_in_progress'
            WHEN cutover_expiry_state(s.expires_at)='unknown' THEN 'h1_unknown_expiry'
            WHEN cutover_expiry_state(s.expires_at)='expired' THEN 'h1_expired'
            WHEN s.status <> 'active' THEN 'h1_inactive_unexpired'
            WHEN EXISTS (SELECT 1 FROM pending p WHERE p.user_id=s.user_id)
                THEN 'h1_active_pending'
            WHEN EXISTS (SELECT 1 FROM service_entitlements e WHERE e.user_id=s.user_id)
                THEN 'h1_active_service_entitlement'
            WHEN m.user_id IS NULL THEN 'h1_active_unmanaged'
            WHEN trim(coalesce(s.vpn_key,'')) = '' OR s.devices IS NULL
                OR s.devices NOT IN (3,5,7,10) OR trim(coalesce(s.tariff,'')) = ''
                THEN 'h1_active_incomplete'
            ELSE 'h1_active_candidates_for_provider_review'
        END AS bucket
        FROM subscriptions s
        LEFT JOIN managed_vpn_profiles m ON m.user_id=s.user_id
        LEFT JOIN xui_bindings b ON b.user_id=s.user_id
        LEFT JOIN duplicates d ON d.profile=lower(trim(s.vpn_client_id))
    )
    SELECT bucket, count(*) FROM decisions GROUP BY bucket
    UNION ALL SELECT 'pending_' || reason || '_users', count(DISTINCT user_id)
        FROM pending GROUP BY reason
    UNION ALL SELECT 'pending_any_users', count(DISTINCT user_id) FROM pending
    UNION ALL SELECT 'xui_bindings_without_subscription', count(*)
        FROM xui_bindings b WHERE NOT EXISTS (
            SELECT 1 FROM subscriptions s WHERE s.user_id=b.user_id
        )
    UNION ALL SELECT 'xui_operations_without_binding', count(*)
        FROM xui_ops o WHERE NOT EXISTS (
            SELECT 1 FROM xui_bindings b WHERE b.user_id=o.user_id
        )
    UNION ALL SELECT 'total_subscriptions', count(*) FROM subscriptions
    """  # nosec B608: only fixed CTE strings, no external interpolation
    counts = dict.fromkeys((*_BUCKETS, *(f"pending_{r}_users" for r in _PENDING_REASONS)), 0)
    counts.update(dict(db.execute(query)))
    return counts


def inventory(snapshot: Path, as_of: datetime) -> dict[str, int]:
    if as_of.utcoffset() is None:
        raise ValueError("An explicit as-of timezone is required")
    snapshot = snapshot.resolve(strict=True)
    if not snapshot.is_file() or any(
        snapshot.with_name(snapshot.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ValueError("Use a closed, standalone online backup")
    # A frozen backup is immutable. Do not attach, recover or create WAL/SHM.
    with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Snapshot integrity check failed")
        return _assess(db, as_of)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("snapshot", type=Path, help="Closed online backup; not the live DB")
    parser.add_argument("--as-of", type=parse_as_of, required=True, metavar="ISO_8601")
    args = parser.parse_args()
    try:
        counts = inventory(args.snapshot, args.as_of)
    except (OSError, sqlite3.Error, ValueError):
        parser.exit(1, "Inventory failed: unreadable, inconsistent or incomplete SQLite snapshot\n")
    print(json.dumps(counts, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
