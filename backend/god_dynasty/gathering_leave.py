"""Attendance exemptions at the start of a gathering, without private request details."""

from datetime import datetime
from typing import Any

import aiosqlite


async def gathering_leaves(
    connection: aiosqlite.Connection, guild_id: int, gathering_id: str, starts_at: str, created_at: str,
    *, user_id: int | None = None,
) -> dict[str, dict[str, Any]]:
    start = int(datetime.fromisoformat(starts_at).timestamp())
    # A user can select an earlier time today. Only an actual decision made
    # before the gathering counts, including for a subsequently finished leave.
    rows = await connection.execute_fetchall(
        """
        SELECT r.static_id,r.kind,r.starts_at,coalesce(r.ended_at,r.ends_at) AS ends_at,r.created_at
        FROM family_leave_requests r
        JOIN member_identities i ON i.guild_id=r.guild_id AND i.user_id=r.user_id
            AND i.static_id=r.static_id AND i.binding_revision=r.binding_revision
            AND i.proof IN ('accepted','roster','admin')
        JOIN family_leave_history h ON h.request_id=r.id AND h.status='approved'
        WHERE r.guild_id=:guild AND (:user IS NULL OR r.user_id=:user) AND r.binding_deleted=0
            AND r.status IN ('approved','finished') AND r.starts_at<=:start
            AND (r.ends_at IS NULL OR r.ends_at>:start) AND (r.ended_at IS NULL OR r.ended_at>:start)
            AND r.created_at<:start AND h.occurred_at<:start
        """,
        {"guild": guild_id, "user": user_id, "start": start},
    )
    created = int(datetime.fromisoformat(created_at).timestamp())
    announced = created
    if any(row["kind"] == "afk" for row in rows):
        # A Discord edit keeps the original message ID. Never move the cutoff
        # forward when the organizer changes the schedule or republishes.
        async with connection.execute(
            """SELECT p.discord_message_id,min(v.published_at) AS first_receipt
               FROM family_gathering_publications p
               LEFT JOIN family_gathering_published_voice_routes v USING (gathering_id)
               WHERE p.gathering_id=? GROUP BY p.discord_message_id""",
            (gathering_id,),
        ) as cursor:
            publication = await cursor.fetchone()
        if publication and publication["discord_message_id"]:
            message_at = ((int(publication["discord_message_id"]) >> 22) + 1420070400000) // 1000
            announced = min(
                (ts for ts in (message_at, publication["first_receipt"]) if ts is not None and ts >= created),
                default=created,
            )
    return {
        row["static_id"]: {
            "kind": row["kind"], "starts_at": row["starts_at"], "ends_at": row["ends_at"],
            "exempt": row["kind"] == "leave" or row["created_at"] < announced,
        }
        for row in rows
    }
