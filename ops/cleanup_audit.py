"""Classify expired subscriptions from a read-only SQLite snapshot."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def classify(path: Path) -> dict[str, int]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        rows = db.execute("""
            WITH expirations AS (
                SELECT s.*, CASE
                    WHEN trim(expires_at) = '' THEN NULL
                    WHEN CAST(expires_at AS TEXT) NOT GLOB '*[^0-9]*'
                    THEN julianday(CAST(expires_at AS INTEGER), 'unixepoch')
                    ELSE julianday(expires_at)
                END AS expiry
                FROM subscriptions s
            ), decisions AS (
                SELECT CASE
                    WHEN expiry IS NULL THEN 'unknown_expiry'
                    WHEN expiry > julianday('now') THEN 'active'
                    WHEN expiry > julianday('now', '-2 days') THEN 'expired_under_48h'
                    WHEN expiry > julianday('now', '-3 days') THEN 'expired_48_to_72h'
                    WHEN vpn_client_id IS NULL OR vpn_client_id = '' THEN 'no_profile'
                    WHEN EXISTS (SELECT 1 FROM payments p WHERE p.user_id = e.user_id
                        AND p.status IN ('pending', 'confirmed', 'processing')) THEN 'pending_payment'
                    WHEN EXISTS (SELECT 1 FROM payment_issuance i WHERE i.user_id = e.user_id
                        AND i.status = 'processing') THEN 'pending_issuance'
                    WHEN EXISTS (SELECT 1 FROM subscription_expiry_targets t WHERE t.user_id = e.user_id
                        AND t.applied = 0) THEN 'pending_expiry_change'
                    WHEN EXISTS (SELECT 1 FROM trial_claims c WHERE c.user_id = e.user_id
                        AND c.status = 'processing') THEN 'pending_trial'
                    WHEN EXISTS (SELECT 1 FROM referrals r WHERE r.inviter_id = e.user_id
                        AND r.state = 'pending') THEN 'pending_referral'
                    WHEN EXISTS (SELECT 1 FROM managed_vpn_profiles m WHERE m.user_id = e.user_id
                        AND m.uuid = e.vpn_client_id AND m.state = 'removed') THEN 'removed'
                    WHEN EXISTS (SELECT 1 FROM managed_vpn_profiles m WHERE m.user_id = e.user_id
                        AND m.uuid = e.vpn_client_id) THEN 'managed_requires_replica_verification'
                    ELSE 'requires_h1_ownership_and_replica_verification'
                END AS outcome FROM expirations e
            )
            SELECT outcome, count(*) FROM decisions GROUP BY outcome
        """)
        return dict(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    arguments = parser.parse_args()
    print(json.dumps(classify(arguments.snapshot), sort_keys=True))
