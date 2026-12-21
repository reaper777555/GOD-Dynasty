"""Schedule optional notifications for an existing Discord gathering card."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import re
from typing import TYPE_CHECKING, Any

from .outbox import OutboxService

if TYPE_CHECKING:
    from aiosqlite import Connection

    from .db import Database


GATHERING_REMINDER_TOPIC = "gathering.reminder"
_DELIVERY_WINDOW = timedelta(seconds=55)
_INVALID_MINUTES = "Укажите до пяти разных значений от 1 до 180 минут."


def normalize_reminder_minutes(value: object) -> list[int]:
    if (
        not isinstance(value, list) or len(value) > 5
        or any(type(item) is not int or not 1 <= item <= 180 for item in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError(_INVALID_MINUTES)
    return sorted(value, reverse=True)


def parse_reminder_minutes(value: str | None) -> list[int]:
    if not value or not value.strip():
        return []
    parts = re.split(r"[,\s]+", value.strip())
    if any(not re.fullmatch(r"[0-9]{1,3}", part) for part in parts):
        raise ValueError(_INVALID_MINUTES)
    return normalize_reminder_minutes([int(part) for part in parts])


def reminder_key(gathering_id: str, offset_minutes: int, starts_at: str) -> str:
    schedule = sha256(starts_at.encode("ascii")).hexdigest()[:16]
    return f"gathering:{gathering_id}:reminder:{offset_minutes}:{schedule}"


def reminder_window(starts_at: datetime | str, offset_minutes: int) -> tuple[datetime, datetime]:
    """Return the inclusive due time and exclusive delivery deadline in UTC."""
    start = datetime.fromisoformat(starts_at) if isinstance(starts_at, str) else starts_at
    if start.utcoffset() is None:
        raise ValueError("gathering reminder start needs a timezone")
    start = start.astimezone(UTC)
    due_at = start - timedelta(minutes=offset_minutes)
    return due_at, min(start, due_at + _DELIVERY_WINDOW)


def _due(starts_at: str, offset_minutes: int, now: datetime) -> bool:
    due_at, deadline_at = reminder_window(starts_at, offset_minutes)
    return due_at <= now < deadline_at


async def describe_reminders(
    connection: Connection, *, gathering_id: str, starts_at: str | None, offsets: Sequence[int],
    active: bool, has_announcement: bool, now: datetime,
) -> list[dict[str, Any]]:
    if not offsets:
        return []
    async with connection.execute(
        """
        SELECT offset_minutes,discord_channel_id,discord_message_id,sent_at
        FROM family_gathering_reminder_receipts WHERE gathering_id=?
        """, (gathering_id,),
    ) as cursor:
        receipts = {row["offset_minutes"]: row for row in await cursor.fetchall()}

    reminders = []
    for offset in offsets:
        receipt = receipts.get(offset)
        due_at, deadline_at = reminder_window(starts_at, offset) if starts_at else (None, None)
        if receipt is not None:
            state = "sent"
        elif not active or due_at is None or deadline_at is None:
            state = "closed"
        elif now >= deadline_at:
            state = "expired_unconfirmed"
        elif not has_announcement:
            state = "awaiting_publication"
        elif now < due_at:
            state = "scheduled"
        else:
            state = "pending"
        reminders.append({
            "offset_minutes": offset,
            "due_at": due_at.isoformat().replace("+00:00", "Z") if due_at is not None else None,
            "deadline_at": deadline_at.isoformat().replace("+00:00", "Z") if deadline_at is not None else None,
            "state": state,
            "sent_at": receipt["sent_at"] if receipt is not None else None,
            "discord_message_id": receipt["discord_message_id"] if receipt is not None else None,
            "discord_channel_id": receipt["discord_channel_id"] if receipt is not None else None,
        })
    return reminders


class GatheringReminders:
    def __init__(self, database: Database, guild_id: int) -> None:
        self.database = database
        self.guild_id = guild_id
        self.outbox = OutboxService(database)

    async def enqueue_due(self, now: datetime) -> int:
        rows = await self.database.fetchall(
            """
            SELECT g.id,g.starts_at,reminder.value AS offset_minutes
            FROM family_gatherings g
            JOIN family_gathering_publications p ON p.gathering_id=g.id
            JOIN json_each(g.reminder_minutes_json) reminder
            LEFT JOIN family_gathering_reminder_receipts receipt
              ON receipt.gathering_id=g.id AND receipt.offset_minutes=reminder.value
            WHERE g.guild_id=? AND g.status='active' AND g.starts_at IS NOT NULL
              AND p.discord_message_id IS NOT NULL AND p.delivered_revision=p.revision
              AND receipt.gathering_id IS NULL
            """, (self.guild_id,),
        )
        due = [row for row in rows if _due(row["starts_at"], row["offset_minutes"], now)]
        if not due:
            return 0
        async with self.database.transaction() as connection:
            for row in due:
                gathering_id, starts_at, offset = row["id"], row["starts_at"], row["offset_minutes"]
                await self.outbox.enqueue(
                    GATHERING_REMINDER_TOPIC, "gathering", gathering_id,
                    {"guild_id": self.guild_id, "offset_minutes": offset, "starts_at": starts_at},
                    dedupe_key=reminder_key(gathering_id, offset, starts_at), connection=connection,
                )
        return len(due)

    async def get_delivery(
        self, gathering_id: str, offset_minutes: int, starts_at: str, now: datetime,
        *, for_recovery: bool = False,
    ) -> dict[str, Any] | None:
        if not for_recovery and not _due(starts_at, offset_minutes, now):
            return None
        row = await self.database.fetchone(
            """
            SELECT g.title,p.discord_channel_id,p.discord_message_id,p.revision AS publication_revision,
                   p.delivered_revision,
                   COALESCE((
                       SELECT c.created_at FROM family_gathering_changes c
                       WHERE c.gathering_id=g.id AND c.guild_id=g.guild_id
                         AND json_extract(c.detail_json,'$.publication')='requested'
                       ORDER BY version LIMIT 1
                   ),g.created_at) AS publication_requested_at
            FROM family_gatherings g JOIN family_gathering_publications p ON p.gathering_id=g.id
            WHERE g.id=? AND g.guild_id=? AND p.discord_message_id IS NOT NULL
              AND (? OR (g.status='active' AND g.starts_at=?
                   AND EXISTS (SELECT 1 FROM json_each(g.reminder_minutes_json) WHERE value=?)))
              AND NOT EXISTS (SELECT 1 FROM family_gathering_reminder_receipts
                              WHERE gathering_id=g.id AND offset_minutes=?)
            """, (gathering_id, self.guild_id, for_recovery, starts_at, offset_minutes, offset_minutes),
        )
        return dict(row) if row is not None else None

    async def record_sent(
        self, gathering_id: str, offset_minutes: int, channel_id: int, message_id: int, at: datetime,
    ) -> bool:
        sent_at = at.astimezone(UTC).isoformat().replace("+00:00", "Z")
        return bool(await self.database.execute(
            """
            INSERT OR IGNORE INTO family_gathering_reminder_receipts
                (gathering_id,offset_minutes,discord_channel_id,discord_message_id,sent_at)
            SELECT g.id,?,?,?,? FROM family_gatherings g
            JOIN family_gathering_publications p ON p.gathering_id=g.id
            WHERE g.id=? AND g.guild_id=? AND p.discord_channel_id=?
            """, (offset_minutes, str(channel_id), str(message_id), sent_at, gathering_id,
                   self.guild_id, str(channel_id)),
        ))
