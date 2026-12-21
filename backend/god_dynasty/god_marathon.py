from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Literal

from .activity import ActivityService
from .db import Database
from .economy import EconomyService


MARATHON_COOLDOWN = timedelta(hours=24)
MediaKind = Literal["photo", "video"]


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Marathon timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _validate_ids(*values: int) -> None:
    if any(type(value) is not int or not 0 < value < 2**63 for value in values):
        raise ValueError("Marathon requires positive Discord snowflakes")


@dataclass(frozen=True, slots=True)
class MarathonReceipt:
    guild_id: int
    message_id: int
    channel_id: int
    user_id: int
    media_kind: MediaKind
    posted_at: str
    awarded_points: int
    next_eligible_at: str | None
    reaction: str
    reaction_sent_at: str | None = None
    reaction_unavailable_at: str | None = None


class GodMarathon:
    """Record eligible Discord posts and the corresponding economy credit atomically."""

    def __init__(self, database: Database, guild_id: int, activity_service: ActivityService | None = None) -> None:
        _validate_ids(guild_id)
        self.database = database
        self.guild_id = guild_id
        self.activity = activity_service if activity_service is not None else ActivityService(database)
        self.economy = EconomyService(database)

    async def observe(
        self, *, user_id: int, channel_id: int, message_id: int, media_kind: MediaKind, posted_at: datetime,
    ) -> MarathonReceipt:
        _validate_ids(user_id, channel_id, message_id)
        if media_kind not in ("photo", "video"):
            raise ValueError("Marathon only accepts a photo or a video")
        timestamp = _timestamp(posted_at)
        async with self.database.transaction() as connection:
            existing = await (await connection.execute(
                "SELECT * FROM god_marathon_receipts WHERE guild_id = ? AND message_id = ?",
                (self.guild_id, message_id),
            )).fetchone()
            if existing is not None:
                receipt = MarathonReceipt(**dict(existing))
                if (receipt.channel_id, receipt.user_id, receipt.media_kind, receipt.posted_at) != (
                    channel_id, user_id, media_kind, timestamp,
                ):
                    raise ValueError("Marathon message details do not match the recorded event")
                return receipt

            local_day = posted_at.astimezone(self.activity.timezone).date()
            rules, _ = await self.activity.scoring_rules_for(local_day, connection=connection)
            configured_points = rules.marathon_photo_points if media_kind == "photo" else rules.marathon_video_points
            daily_limit = rules.marathon_photo_daily_limit if media_kind == "photo" else rules.marathon_video_daily_limit
            awarded_points = 0
            reaction = "📸" if media_kind == "photo" else "🎥"
            if daily_limit is None:
                # Rules saved before daily quotas retain the exact shared 24h policy.
                previous = await (await connection.execute(
                    """
                    SELECT posted_at FROM god_marathon_receipts
                    WHERE guild_id = ? AND user_id = ? AND awarded_points > 0
                    ORDER BY posted_at DESC LIMIT 1
                    """,
                    (self.guild_id, user_id),
                )).fetchone()
                next_eligible_at = None
                if previous is not None:
                    last_paid = datetime.fromisoformat(previous["posted_at"])
                    if last_paid.tzinfo is None:
                        last_paid = last_paid.replace(tzinfo=UTC)
                    next_eligible_at = _timestamp(last_paid + MARATHON_COOLDOWN)
                if configured_points > 0 and (next_eligible_at is None or timestamp >= next_eligible_at):
                    awarded_points = configured_points
                    next_eligible_at = _timestamp(posted_at.astimezone(UTC) + MARATHON_COOLDOWN)
            else:
                day_start = _timestamp(datetime.combine(local_day, time(), self.activity.timezone))
                day_end = _timestamp(datetime.combine(local_day + timedelta(days=1), time(), self.activity.timezone))
                paid_count = int((await (await connection.execute(
                    """SELECT COUNT(*) FROM god_marathon_receipts
                       WHERE guild_id=? AND user_id=? AND media_kind=? AND awarded_points>0
                         AND posted_at>=? AND posted_at<?""",
                    (self.guild_id, user_id, media_kind, day_start, day_end),
                )).fetchone())[0])
                if configured_points > 0 and paid_count < daily_limit:
                    awarded_points = configured_points
                    paid_count += 1
                # Preserve the old runtime's shared cooldown marker on all paid
                # receipts, so rollback cannot award again too soon. Calendar
                # quota qualification above deliberately never reads this marker.
                next_eligible_at = _timestamp(posted_at.astimezone(UTC) + MARATHON_COOLDOWN) if awarded_points else (
                    day_end if paid_count >= daily_limit else None
                )
            if awarded_points > 0:
                reaction = "✅"
                award_key = f"{self.guild_id}:{message_id}"
                await self.economy.adjust_points(
                    user_id, awarded_points, reason="god_marathon", reference_type="god_marathon",
                    idempotency_key=award_key, connection=connection,
                )
                await self.economy.adjust_wallet(
                    user_id, awarded_points, reason="god_marathon", reference_type="god_marathon",
                    idempotency_key=award_key, connection=connection,
                )

            await connection.execute(
                """
                INSERT INTO god_marathon_receipts(
                    guild_id, message_id, channel_id, user_id, media_kind, posted_at,
                    awarded_points, next_eligible_at, reaction
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (self.guild_id, message_id, channel_id, user_id, media_kind, timestamp,
                 awarded_points, next_eligible_at, reaction),
            )
            return MarathonReceipt(
                self.guild_id, message_id, channel_id, user_id, media_kind, timestamp,
                awarded_points, next_eligible_at, reaction,
            )

    async def pending_reactions(
        self, *, channel_id: int, limit: int = 50, after_message_id: int = 0,
    ) -> list[MarathonReceipt]:
        _validate_ids(channel_id)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Marathon reaction batch size must be between 1 and 100")
        if type(after_message_id) is not int or not 0 <= after_message_id < 2**63:
            raise ValueError("Invalid marathon reaction message cursor")
        rows = await self.database.fetchall(
            """
            SELECT * FROM god_marathon_receipts WHERE guild_id = ? AND channel_id = ?
                AND message_id > ?
                AND reaction_sent_at IS NULL AND reaction_unavailable_at IS NULL
            ORDER BY message_id LIMIT ?
            """,
            (self.guild_id, channel_id, after_message_id, limit),
        )
        return [MarathonReceipt(**dict(row)) for row in rows]

    async def mark_reaction_sent(self, *, channel_id: int, message_id: int, unavailable: bool = False) -> None:
        _validate_ids(channel_id, message_id)
        now = _timestamp(datetime.now(UTC))
        await self.database.execute(
            """
            UPDATE god_marathon_receipts SET reaction_sent_at = ?, reaction_unavailable_at = ?
            WHERE guild_id = ? AND channel_id = ? AND message_id = ?
                AND reaction_sent_at IS NULL AND reaction_unavailable_at IS NULL
            """,
            (None if unavailable else now, now if unavailable else None, self.guild_id, channel_id, message_id),
        )
