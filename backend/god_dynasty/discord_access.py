from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Collection

import aiosqlite
import discord
from discord.ext import commands, tasks

from .community_channels import optional_id
from .config import Settings
from .db import Database


KOLLER_ROLE_ID = optional_id("GOD_KOLLER_ROLE_ID")
ACCESS_TOPIC = "discord_access"
TASK_BOARD_TOPIC = "task_board"
_GUILD_REVISION = "0"
_MAX_PENDING_ACCESS_USERS = 256
AccessVersion = tuple[int, int]
LOG = logging.getLogger(__name__)


class DiscordUnavailable(RuntimeError):
    """Discord did not supply a verified response."""


class DiscordMemberNotFound(DiscordUnavailable):
    """The requested account could not be resolved as a guild member."""


class DiscordUserNotFound(DiscordMemberNotFound):
    """Discord does not recognize the requested user ID."""


def discard_missing_dm(
    account: discord.User | discord.Member | None,
    channel: discord.abc.Messageable | None,
    error: discord.HTTPException,
) -> None:
    if (isinstance(error, discord.NotFound) and error.code == 10003  # Unknown Channel
            and account is not None and isinstance(channel, discord.DMChannel)
            and channel.recipient is not None and channel.recipient.id == account.id
            and account.dm_channel is channel):
        # create_dm() reuses the cached Discord channel. The next retry must obtain a fresh route.
        channel._state._remove_private_channel(channel)


def can_decide_application(settings: Settings, user_id: int, roles: frozenset[int]) -> bool:
    decision_roles = settings.staff_role_ids & (settings.recruiter_role_ids | settings.leadership_role_ids)
    return user_id in settings.superadmin_user_ids or bool(roles & decision_roles)


def can_review_family_departure(settings: Settings, user_id: int, roles: frozenset[int]) -> bool:
    return user_id in settings.superadmin_user_ids or bool(roles & settings.leadership_role_ids)


def can_review_restricted_return(settings: Settings, user_id: int, roles: frozenset[int]) -> bool:
    return user_id in settings.superadmin_user_ids or bool(roles & {settings.leader_role_id, settings.deputy_role_id})


def can_manage_task_board(settings: Settings, user_id: str, roles: frozenset[int]) -> bool:
    return (
        int(user_id) in settings.superadmin_user_ids
        or settings.leader_role_id in roles
        or bool(roles & settings.tech_support_agent_role_ids)
    )


def site_role_ids(settings: Settings) -> frozenset[int]:
    return (
        frozenset({settings.member_role_id}) | settings.staff_role_ids
        | settings.leadership_role_ids | settings.economy_admin_role_ids
        | settings.tech_support_agent_role_ids
    )


def observed_site_roles(settings: Settings) -> frozenset[int]:
    # Role observation also includes replay-only access. Keep the existing
    # family-identity rules that depend on site_role_ids independent of it.
    roles = site_role_ids(settings)
    return roles if KOLLER_ROLE_ID is None else roles | {KOLLER_ROLE_ID}


async def record_access_change(
    database: Database, guild_id: int, user_id: int | None = None, *, connection: aiosqlite.Connection | None = None,
) -> None:
    target = database if connection is None else connection
    await target.execute(
        """
        INSERT INTO discord_access_revisions (guild_id, user_id, revision) VALUES (?, ?, 1)
        ON CONFLICT (guild_id, user_id) DO UPDATE SET revision = revision + 1
        """,
        (guild_id, _GUILD_REVISION if user_id is None else str(user_id)),
    )


async def access_versions(
    database: Database, guild_id: int, user_ids: Collection[str], *, connection: aiosqlite.Connection | None = None,
) -> dict[str, AccessVersion]:
    if not user_ids:
        return {}
    keys = (_GUILD_REVISION, *user_ids)
    placeholders = ",".join("?" for _ in keys)
    query = f"SELECT user_id, revision FROM discord_access_revisions WHERE guild_id = ? AND user_id IN ({placeholders})"
    if connection is None:
        rows = await database.fetchall(query, (guild_id, *keys))
    else:
        async with connection.execute(query, (guild_id, *keys)) as cursor:
            rows = await cursor.fetchall()
    versions = {row["user_id"]: row["revision"] for row in rows}
    guild_version = versions.get(_GUILD_REVISION, 0)
    return {user_id: (guild_version, versions.get(user_id, 0)) for user_id in user_ids}


class DiscordAccessChanges(commands.Cog):
    """Invalidate site access using Discord Gateway events, never authorize from cached objects."""

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.guild_id = settings.guild_id
        self.roles = observed_site_roles(settings)
        self._pending: set[int | None] = set()
        self._flush_lock = asyncio.Lock()
        self._storage_deferred = False

    async def cog_load(self) -> None:
        self.retry_pending.start()

    async def cog_unload(self) -> None:
        self.retry_pending.cancel()

    def _roles_for(self, member: discord.Member) -> frozenset[int]:
        return frozenset(role.id for role in member.roles if role.id in self.roles)

    def _queue_invalidation(self, user_ids: Collection[int | None]) -> None:
        self._pending.update(user_ids)
        if None in self._pending or len(self._pending) > _MAX_PENDING_ACCESS_USERS:
            self._pending = {None}

    async def _flush_pending(self) -> None:
        if not self._pending or self._flush_lock.locked():
            return
        async with self._flush_lock:
            # Events arriving during this commit belong to the next batch.
            batch, self._pending = self._pending, set()
            try:
                async with self.database.transaction() as connection:
                    for user_id in batch:
                        await record_access_change(self.database, self.guild_id, user_id, connection=connection)
            except sqlite3.DatabaseError:
                self._queue_invalidation(batch)
                if not self._storage_deferred:
                    LOG.warning("GOD Discord access revision storage is unavailable", exc_info=True)
                    self._storage_deferred = True
            except asyncio.CancelledError:
                self._queue_invalidation(batch)
                raise
            else:
                self._storage_deferred = False

    async def _invalidate(self, user_id: int | None = None) -> None:
        self._queue_invalidation((user_id,))
        await self._flush_pending()

    @tasks.loop(seconds=5)
    async def retry_pending(self) -> None:
        await self._flush_pending()

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if after.guild.id == self.guild_id and self._roles_for(before) != self._roles_for(after):
            await self._invalidate(after.id)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.guild.id == self.guild_id and self._roles_for(member):
            await self._invalidate(member.id)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        if payload.guild_id == self.guild_id:
            await self._invalidate(payload.user.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        if role.guild.id == self.guild_id and role.id in self.roles:
            await self._invalidate()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self._invalidate()

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        await self._invalidate()
