"""Translate fresh Discord evidence into the member return lifecycle."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import discord

from .db import Database
from .member_return import joined_key, observe_return_presence, record_discord_return_departure, record_return_exit, same_discord_visit


LOG = logging.getLogger(__name__)
MISSING_MEMBERSHIP_BATCH = 4


async def checked_discord_member(
    guild: discord.Guild, user_id: int, *, timeout: float | None = 6,
) -> discord.Member | None:
    """Only Discord's confirmed unknown member means absence from this guild."""
    try:
        async with asyncio.timeout(timeout):
            member = await guild.fetch_member(user_id)
    except discord.NotFound as error:
        if error.code == 10007:
            return None
        raise
    if member.id != user_id or getattr(member, "guild", guild).id != guild.id:
        raise ValueError("Discord returned a different membership")
    return member


async def _departure_audit(
    guild: discord.Guild, user_id: int, joined_at: datetime | None, now: datetime,
) -> tuple[str, int | None, str | None]:
    operator = getattr(guild, "me", None)
    if not getattr(getattr(operator, "guild_permissions", None), "view_audit_log", False):
        return "discord_departure", None, None
    after = now - timedelta(minutes=2)
    if joined_at is not None:
        after = max(after, joined_at)
    found: list[tuple[datetime, str, int | None, str | None]] = []
    try:
        async with asyncio.timeout(4):
            for action, kind in ((discord.AuditLogAction.kick, "discord_kick"), (discord.AuditLogAction.ban, "discord_ban")):
                async for entry in guild.audit_logs(limit=12, after=after, action=action, oldest_first=False):
                    if getattr(entry.target, "id", None) == user_id and entry.created_at <= now + timedelta(seconds=5):
                        reason = entry.reason[:300] if entry.reason else None
                        found.append((entry.created_at, kind, getattr(entry.user, "id", None), reason))
    except (discord.HTTPException, OSError, TimeoutError):
        pass
    if not found:
        return "discord_departure", None, None
    _, kind, actor, reason = max(found, key=lambda event: event[0])
    return kind, actor, reason


async def observe_discord_presence(database: Database, member: discord.Member, family_role_id: int) -> None:
    if getattr(member, "bot", False) or getattr(member, "joined_at", None) is None:
        return
    await observe_return_presence(
        database, member.guild.id, member.id, member.joined_at, now=datetime.now(UTC),
        family_role=any(role.id == family_role_id for role in member.roles),
    )


async def record_checked_discord_departure(
    database: Database, guild: discord.Guild, user: Any, family_role_id: int, *, now: datetime,
) -> None:
    former = getattr(user, "joined_at", None)
    kind, actor, reason = await _departure_audit(guild, user.id, former, now)
    await record_discord_return_departure(
        database, guild.id, user.id, now=now, event_joined_at=former,
        event_had_family=any(role.id == family_role_id for role in getattr(user, "roles", ())),
        kind=kind, actor_id=actor, reason=reason,
    )


async def reconcile_missing_discord_memberships(
    database: Database, guild: discord.Guild, *, after_user_id: int,
    gateway_current: Callable[[], bool],
) -> tuple[int, int]:
    """Recover missed leave events from confirmed absences, four visits at a time."""
    def cache_ready() -> bool:
        return not guild.unavailable and guild.chunked and gateway_current()

    if not cache_ready():
        return after_user_id, 0
    absent = await database.fetchall(
        """SELECT m.user_id,m.joined_at FROM member_return_memberships m
           WHERE m.guild_id=? AND m.user_id>? AND m.family_confirmed=1
             AND m.user_id NOT IN (SELECT value FROM json_each(?))
             AND NOT EXISTS (
                 SELECT 1 FROM member_return_exit_evidence e
                 WHERE e.guild_id=m.guild_id AND e.user_id=m.user_id AND e.source_key='discord:' || m.joined_at
             )
           ORDER BY m.user_id LIMIT ?""",
        (guild.id, after_user_id, json.dumps([member.id for member in guild.members]), MISSING_MEMBERSHIP_BATCH),
    )
    recorded = 0
    for visit in absent:
        if not cache_ready():
            return after_user_id, recorded
        user_id, joined_at = visit["user_id"], visit["joined_at"]
        if guild.get_member(user_id) is not None or joined_key(joined_at) != joined_at:
            continue
        try:
            # One request at a time in this worker. Let discord.py finish any
            # global rate-limit sleep before sending another request.
            current = await checked_discord_member(guild, user_id, timeout=None)
        except (discord.HTTPException, OSError, TimeoutError, ValueError) as error:
            LOG.debug("GOD missing Discord membership check deferred (%s)", type(error).__name__)
            continue
        if current is not None or not cache_ready() or guild.get_member(user_id) is not None:
            continue

        # This is the time absence was verified. The gateway may have missed the actual exit.
        checked_at = datetime.now(UTC)
        former = datetime.fromisoformat(joined_at)
        if former > checked_at:
            continue
        source_key = f"discord:{joined_at}"
        async with database.transaction() as connection:
            async with connection.execute(
                """SELECT 1 FROM member_return_memberships m
                   WHERE m.guild_id=? AND m.user_id=? AND m.joined_at=? AND m.family_confirmed=1
                     AND NOT EXISTS (
                         SELECT 1 FROM member_return_exit_evidence e
                         WHERE e.guild_id=m.guild_id AND e.user_id=m.user_id AND e.source_key=?
                     )""",
                (guild.id, user_id, joined_at, source_key),
            ) as cursor:
                same_visit = await cursor.fetchone()
            if same_visit is None or not cache_ready() or guild.get_member(user_id) is not None:
                continue
            case = await record_return_exit(
                connection, guild_id=guild.id, user_id=user_id, source_key=source_key, kind="discord_departure",
                exit_at=checked_at, former_joined_at=former,
            )
            recorded += case is not None
    next_after_user_id = absent[-1]["user_id"] if len(absent) == MISSING_MEMBERSHIP_BATCH else 0
    return next_after_user_id, recorded


async def record_checked_family_role_loss(
    database: Database, guild: discord.Guild, member: discord.Member, family_role_id: int, now: datetime,
) -> bool:
    """Identify a human FQ removal without treating automatic revocations as discipline."""
    member_joined = getattr(member, "joined_at", None)
    membership = joined_key(member_joined)
    operator = getattr(guild, "me", None)
    if membership is None or not getattr(getattr(operator, "guild_permissions", None), "view_audit_log", False):
        return False
    try:
        async with asyncio.timeout(4):
            async for entry in guild.audit_logs(
                limit=16, after=max(member_joined, now - timedelta(minutes=1)),
                action=discord.AuditLogAction.member_role_update, oldest_first=False,
            ):
                if getattr(entry.target, "id", None) != member.id or entry.created_at > now + timedelta(seconds=5):
                    continue
                before = {role.id for role in getattr(entry.before, "roles", ())}
                after = {role.id for role in getattr(entry.after, "roles", ())}
                if family_role_id not in before - after:
                    continue
                actor = getattr(entry.user, "id", None)
                if actor is None:
                    return False
                if actor == operator.id or getattr(entry.user, "bot", False):
                    return True
                async with database.transaction() as connection:
                    saved = await (await connection.execute(
                        "SELECT joined_at FROM member_return_memberships WHERE guild_id=? AND user_id=?",
                        (guild.id, member.id),
                    )).fetchone()
                    if saved and same_discord_visit(membership, saved["joined_at"]):
                        member_joined = datetime.fromisoformat(saved["joined_at"])
                    await record_return_exit(
                        connection, guild_id=guild.id, user_id=member.id, source_key=f"fq-audit:{entry.id}",
                        kind="fq_removed", exit_at=entry.created_at, former_joined_at=member_joined, actor_id=actor,
                        reason=entry.reason[:300] if entry.reason else None,
                    )
                await observe_discord_presence(database, member, family_role_id)
                return True
    except (discord.HTTPException, OSError, TimeoutError):
        return False
    return False


async def queue_family_role_loss_check(
    database: Database, guild_id: int, user_id: int, member_joined_at: datetime | None, now: datetime,
) -> None:
    membership = joined_key(member_joined_at)
    if membership is None:
        return
    await database.execute(
        """INSERT INTO member_return_role_loss_checks VALUES (?,?,?,?)
           ON CONFLICT(guild_id,user_id) DO UPDATE SET joined_at=excluded.joined_at,observed_at=excluded.observed_at
           WHERE joined_at<excluded.joined_at OR (joined_at=excluded.joined_at AND observed_at<excluded.observed_at)""",
        (guild_id, user_id, membership, int(now.timestamp())),
    )


async def recheck_family_role_losses(database: Database, guild: discord.Guild, family_role_id: int, *, now: datetime) -> None:
    """Discord's audit event can appear after the member event; keep checking that same visit."""
    expire = int((now - timedelta(minutes=10)).timestamp())
    pending = await database.fetchall(
        "SELECT * FROM member_return_role_loss_checks WHERE guild_id=? ORDER BY observed_at LIMIT 4", (guild.id,),
    )
    if pending and pending[0]["observed_at"] < expire:
        await database.execute(
            "DELETE FROM member_return_role_loss_checks WHERE guild_id=? AND observed_at<?", (guild.id, expire),
        )
    for row in pending:
        if row["observed_at"] < expire:
            continue
        try:
            current = await checked_discord_member(guild, row["user_id"])
        except (discord.HTTPException, OSError, TimeoutError, ValueError):
            continue
        observed_at = datetime.fromtimestamp(row["observed_at"], UTC)
        finished = (current is None or not same_discord_visit(joined_key(current.joined_at), row["joined_at"])
                    or any(role.id == family_role_id for role in current.roles))
        if finished or await record_checked_family_role_loss(database, guild, current, family_role_id, observed_at):
            await database.execute(
                """DELETE FROM member_return_role_loss_checks WHERE guild_id=? AND user_id=?
                   AND joined_at=? AND observed_at=?""", (guild.id, row["user_id"], row["joined_at"], row["observed_at"]),
            )
