"""Track recruiter work against confirmed Majestic and Discord observations."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .community_channels import channel_pair
from .db import Database


CASE_KINDS = frozenset({"unlinked", "outside_server", "without_role", "conflict"})
DISCORD_CASES = frozenset({"outside_server", "without_role"})
RECRUITER_NEWS_CHANNEL_ID, RECRUITER_NEWS_CATEGORY_ID = channel_pair(
    "GOD_RECRUITER_NEWS_CHANNEL_ID", "GOD_RECRUITER_NEWS_CATEGORY_ID",
)


def _verified(kind: str, member_status: str | None) -> bool:
    return member_status != "unavailable" or kind not in DISCORD_CASES


class RecruitmentCases:
    def __init__(self, database: Database, guild_id: int) -> None:
        self.database = database
        self.guild_id = guild_id

    async def reconcile(
        self, *, roster_status: str, source_at: datetime | None, checked_at: datetime,
        members: Mapping[str, tuple[str, str]], discord_checked: bool,
    ) -> None:
        checked = checked_at.isoformat(timespec="microseconds")
        source = source_at.isoformat(timespec="microseconds") if source_at else None
        async with self.database.transaction() as connection:
            state = await (await connection.execute(
                "SELECT checked_at,source_at FROM recruitment_case_sync WHERE guild_id=?", (self.guild_id,),
            )).fetchone()
            if state is not None and (checked <= state["checked_at"] or (
                source is not None and state["source_at"] is not None and source < state["source_at"]
            )):
                return
            ready = roster_status == "ready" and source_at is not None and bool(members)
            await connection.execute(
                """INSERT INTO recruitment_case_sync VALUES (?,?,?,?,?)
                   ON CONFLICT(guild_id) DO UPDATE SET checked_at=excluded.checked_at,
                   source_at=coalesce(excluded.source_at,recruitment_case_sync.source_at),
                   roster_ready=excluded.roster_ready,discord_checked=excluded.discord_checked""",
                (self.guild_id, checked, source, int(ready), int(ready and discord_checked)),
            )
            if not ready:
                return

            cases = [
                (self.guild_id, static_id, kind, name, checked)
                for static_id, (name, kind) in members.items()
                if kind in CASE_KINDS and (discord_checked or kind not in DISCORD_CASES)
            ]
            await connection.executemany(
                """INSERT INTO recruitment_cases (guild_id,static_id,kind,name,opened_at) VALUES (?,?,?,?,?)
                   ON CONFLICT(guild_id,static_id,kind) DO UPDATE SET name=excluded.name,
                   opened_at=CASE WHEN closed_at IS NULL THEN opened_at ELSE excluded.opened_at END,
                   assignee=CASE WHEN closed_at IS NULL THEN assignee ELSE NULL END,
                   closed_at=NULL,verified=1
                   WHERE closed_at IS NOT NULL OR name<>excluded.name OR verified=0""", cases,
            )
            pending = await connection.execute_fetchall(
                "SELECT static_id,kind,verified FROM recruitment_cases WHERE guild_id=? AND closed_at IS NULL",
                (self.guild_id,),
            )
            closed = []
            uncertain = []
            for case in pending:
                current = members.get(case["static_id"])
                kind = case["kind"]
                evidence = current is None or (
                    _verified(kind, current[1]) and (discord_checked or kind not in DISCORD_CASES)
                )
                if evidence and (current is None or current[1] != kind):
                    closed.append((checked, self.guild_id, case["static_id"], kind))
                elif not evidence and case["verified"]:
                    uncertain.append((self.guild_id, case["static_id"], kind))
            await connection.executemany(
                "UPDATE recruitment_cases SET verified=0 WHERE guild_id=? AND static_id=? AND kind=?",
                uncertain,
            )
            await connection.executemany(
                "UPDATE recruitment_cases SET closed_at=? WHERE guild_id=? AND static_id=? AND kind=?",
                closed,
            )

    async def status(self, actor_id: int, now: datetime) -> dict[str, Any]:
        async with self.database.read_transaction() as connection:
            sync = await (await connection.execute(
                "SELECT * FROM recruitment_case_sync WHERE guild_id=?", (self.guild_id,),
            )).fetchone()
            cases = await connection.execute_fetchall(
                """SELECT c.static_id,c.kind,c.name,c.opened_at,c.assignee,c.verified,o.display_name AS assignee_name
                   FROM recruitment_cases c LEFT JOIN family_member_observations o ON o.user_id=c.assignee
                   WHERE c.guild_id=? AND c.closed_at IS NULL
                   ORDER BY c.opened_at,c.static_id,c.kind""", (self.guild_id,),
            )
        # A stopped worker must not leave the last good response displaying as current.
        fresh = bool(sync and sync["roster_ready"] and sync["source_at"] and sync["checked_at"]
                     and 0 <= (now - datetime.fromisoformat(sync["source_at"])).total_seconds() <= 180
                     and 0 <= (now - datetime.fromisoformat(sync["checked_at"])).total_seconds() <= 120)
        discord_checked = fresh and bool(sync["discord_checked"])
        return {"roster_checked": fresh, "discord_checked": discord_checked,
                "checked_at": sync["checked_at"] if sync else None,
                "cases": [{"static_id": row["static_id"], "kind": row["kind"], "name": row["name"],
                           "opened_at": row["opened_at"], "mine": row["assignee"] == actor_id,
                           "assigned": row["assignee"] is not None, "assignee_name": row["assignee_name"],
                           "verified": fresh and bool(row["verified"]) and (discord_checked or row["kind"] not in DISCORD_CASES)}
                          for row in cases]}

    async def claim(self, *, static_id: str, kind: str, actor_id: int, now: datetime) -> bool:
        async with self.database.transaction() as connection:
            updated = await connection.execute(
                """UPDATE recruitment_cases SET assignee=? WHERE guild_id=? AND static_id=? AND kind=?
                   AND closed_at IS NULL AND verified=1 AND (assignee IS NULL OR assignee=?)
                   AND EXISTS (SELECT 1 FROM recruitment_case_sync s WHERE s.guild_id=recruitment_cases.guild_id
                               AND s.roster_ready=1 AND unixepoch(?) - unixepoch(s.source_at) BETWEEN 0 AND 180
                               AND unixepoch(?) - unixepoch(s.checked_at) BETWEEN 0 AND 120
                               AND (s.discord_checked=1 OR recruitment_cases.kind NOT IN ('outside_server','without_role')))""",
                (actor_id, self.guild_id, static_id, kind, actor_id, now.isoformat(), now.isoformat()),
            )
            return updated.rowcount == 1

    async def save_delivery(self, *, day: str, message_id: int, delivered_at: datetime, complete: bool | None) -> None:
        await self.database.execute(
            """INSERT INTO recruitment_report_deliveries VALUES (?,?,?,?,?)
               ON CONFLICT(guild_id,dispatch_day) DO NOTHING""",
            (self.guild_id, day, str(message_id), delivered_at.isoformat(), complete),
        )

    async def delivery(self, day: str) -> dict[str, Any] | None:
        if RECRUITER_NEWS_CHANNEL_ID is None or RECRUITER_NEWS_CATEGORY_ID is None:
            return None
        row = await self.database.fetchone(
            """SELECT message_id,delivered_at,complete FROM recruitment_report_deliveries
               WHERE guild_id=? AND dispatch_day=?""", (self.guild_id, day),
        )
        if row is None:
            return None
        return {"delivered_at": row["delivered_at"],
                "url": f"https://discord.com/channels/{self.guild_id}/{RECRUITER_NEWS_CHANNEL_ID}/{row['message_id']}",
                "complete": bool(row["complete"]) if row["complete"] is not None else None}
