"""Read-only ranking contributions outside the immutable chat/voice archive."""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


MARATHON_REFERENCES = ("idempotency:god_marathon", "idempotency:miki_marathon")
CANCELLATION_REFERENCE = "idempotency:points_log_cancel"
ACTIVITY_REFERENCES = ("activity_daily", "activity_live", "idempotency:activity_live")


def _instant(value: object) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
        return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


async def ranking_adjustments(connection, *, as_of: date, since: date | None,
                              timezone: ZoneInfo, reset_ctes: str,
                              activity_days: set[tuple[str, int]]) -> list[tuple[str, int, int]]:
    """Return day/user/delta without crediting money or rewriting activity.

    A cancellation belongs to its original award's day and score reset epoch.
    Miki corrections/reset affect only that source, never chat or GOD marathon.
    """
    end = datetime.combine(as_of + timedelta(days=1), time(), timezone).astimezone(UTC)
    epoch_rows = await (await connection.execute(reset_ctes + """
        SELECT a.user_id, MAX(family_reset.reset_ms, COALESCE(personal_reset.reset_ms, 0)) AS reset_ms
        FROM (SELECT DISTINCT user_id FROM points_ledger) a
        CROSS JOIN family_activity_reset family_reset
        LEFT JOIN user_activity_reset personal_reset ON personal_reset.user_id=a.user_id
    """)).fetchall()
    epochs = {int(row["user_id"]): int(row["reset_ms"]) for row in epoch_rows}
    rows = await (await connection.execute("""
        SELECT e.*, c.amount AS cancelled_amount, c.created_at AS cancelled_at
        FROM points_ledger e LEFT JOIN points_ledger c
          ON c.user_id=e.user_id AND c.reference_type=? AND c.reference_id=e.entry_id AND c.amount<0
        WHERE e.reference_type IN (?,?) OR (
            e.reason='daily_activity' AND e.reference_type IN (?,?,?) AND c.entry_id IS NOT NULL
        )
    """, (CANCELLATION_REFERENCE, *MARATHON_REFERENCES, *ACTIVITY_REFERENCES))).fetchall()
    # A reset with no positive source balances still starts a new source epoch.
    global_resets = await (await connection.execute("""
        SELECT created_at FROM miki_marathon_event_receipts
        WHERE CASE WHEN json_valid(result_json) THEN json_type(result_json, '$.reset_users')='integer' ELSE 0 END
    """)).fetchall()
    global_epoch = max((stamp for row in global_resets
                        if (stamp := _instant(row["created_at"])) is not None and stamp < end), default=None)
    source_epochs: dict[int, datetime] = {}
    for row in rows:
        if (row["reference_type"] == MARATHON_REFERENCES[1] and row["reason"] == "miki_marathon_reset"
                and row["amount"] < 0 and (stamp := _instant(row["created_at"])) is not None and stamp < end):
            user = int(row["user_id"])
            source_epochs[user] = max(stamp, source_epochs.get(user, stamp))

    adjustments: dict[tuple[str, int], int] = defaultdict(int)
    miki: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in rows:
        user, amount, reference = int(row["user_id"]), int(row["amount"]), row["reference_type"]
        stamp = _instant(row["created_at"])
        if stamp is None or stamp >= end or stamp.timestamp() * 1000 <= epochs.get(user, 0):
            continue
        reversal = int(row["cancelled_amount"] or 0)
        cancelled_at = _instant(row["cancelled_at"])
        if (amount <= 0 or reversal < -amount or cancelled_at is None or cancelled_at >= end):
            reversal = 0
        if reference in ACTIVITY_REFERENCES:
            raw_day = row["reference_id"] if reference == "activity_daily" else row["reference_id"][:10]
            try:
                day = date.fromisoformat(raw_day)
            except ValueError:
                continue
            if reversal and (day.isoformat(), user) in activity_days and day <= as_of and (since is None or day >= since):
                adjustments[(day.isoformat(), user)] += reversal
            continue
        day = stamp.astimezone(timezone).date()
        if since is not None and day < since:
            continue
        if reference == MARATHON_REFERENCES[1]:
            if row["reason"] == "miki_marathon_reset":
                continue
            source_epoch = max((epoch for epoch in (global_epoch, source_epochs.get(user)) if epoch is not None), default=None)
            if source_epoch is not None and stamp <= source_epoch:
                continue
            miki[user][day.isoformat()] += amount + reversal
        elif amount > 0:
            adjustments[(day.isoformat(), user)] += amount + reversal
    for user, days in miki.items():
        # A correction of old Miki points must not consume this week's chat points.
        if sum(days.values()) > 0:
            for day, amount in days.items():
                adjustments[(day, user)] += amount
    return [(day, user, amount) for (day, user), amount in sorted(adjustments.items()) if amount]
