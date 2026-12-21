from __future__ import annotations

from .db import LIVE_TOPICS, Database


async def fetch_versions(database: Database) -> dict[str, int]:
    """Read all committed invalidation counters in one SQLite snapshot."""
    stored = {
        str(row["topic"]): int(row["version"])
        for row in await database.fetchall("""
            SELECT topic, version + CASE WHEN topic='leaderboard' THEN (
                SELECT COUNT(*) FROM points_ledger e WHERE e.reference_type IN (
                    'idempotency:god_marathon','idempotency:miki_marathon'
                ) OR (e.reference_type='idempotency:points_log_cancel' AND EXISTS (
                    SELECT 1 FROM points_ledger original WHERE original.entry_id=e.reference_id
                      AND original.user_id=e.user_id AND original.amount>0 AND (
                        original.reference_type IN ('idempotency:god_marathon','idempotency:miki_marathon')
                        OR (original.reason='daily_activity' AND original.reference_type IN (
                            'activity_daily','activity_live','idempotency:activity_live'
                        ))
                      )
                ))
            ) ELSE 0 END AS version FROM live_topic_versions
        """)
    }
    return {topic: stored.get(topic, 0) for topic in LIVE_TOPICS}
