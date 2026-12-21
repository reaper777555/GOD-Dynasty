"""Serialize family role changes and keep self-nickname permission exclusive to guests."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

import discord
from discord.ext import commands, tasks


LOG = logging.getLogger(__name__)
GUEST_NICKNAME_PERMISSIONS = discord.Permissions(change_nickname=True).value


class GuestNicknameMembershipChanged(RuntimeError):
    """The member left or rejoined while a role was being granted."""


class GuestNicknameCog(commands.Cog):
    def __init__(self, bot: commands.Bot, *, guild_id: int, family_role_id: int, guest_role_id: int | None) -> None:
        self.bot = bot
        self.guild_id = guild_id
        self.family_role_id = family_role_id
        self.guest_role_id = guest_role_id
        self._locks = tuple(asyncio.Lock() for _ in range(64))

    def _lock(self, member_id: int) -> asyncio.Lock:
        return self._locks[member_id % len(self._locks)]

    def _guest_role(self, guild: discord.Guild) -> discord.Role:
        if self.guest_role_id is None:
            raise RuntimeError("GOD guest nickname role is not configured")
        role = guild.get_role(self.guest_role_id)
        if (
            guild.id != self.guild_id or role is None or not role.is_assignable()
            or role.id in {guild.id, self.family_role_id}
            or role.permissions.value != GUEST_NICKNAME_PERMISSIONS
        ):
            raise RuntimeError("GOD guest nickname role is unavailable or has unexpected permissions")
        return role

    def role_needed(self, member: discord.Member) -> bool:
        return not member.bot and member.get_role(self.family_role_id) is None

    async def grant_family_role(
        self, member: discord.Member, family: discord.Role, *, reason: str,
        expected_joined_at: datetime | None = None,
        before_role_change: Callable[[], Awaitable[None]] | None = None,
        before_family_dispatch: Callable[[], Awaitable[None]] | None = None,
        verify_family_dispatch: Callable[[], Awaitable[None]] | None = None,
        on_family_dispatch: Callable[[], None] | None = None,
        validate_candidate: Callable[[discord.Member], None] | None = None,
    ) -> None:
        if member.guild.id != self.guild_id or family.id != self.family_role_id:
            raise ValueError("unexpected GOD admission role")
        guest = self._guest_role(member.guild) if self.guest_role_id is not None else None

        async def current_membership() -> discord.Member:
            current = await member.guild.fetch_member(member.id)
            if (current.id != member.id or current.guild.id != self.guild_id or current.bot
                    or (expected_joined_at is not None and current.joined_at != expected_joined_at)):
                raise GuestNicknameMembershipChanged("Discord membership changed during family role dispatch")
            if validate_candidate is not None:
                validate_candidate(current)
            return current

        async with self._lock(member.id):
            if before_role_change is not None:
                await before_role_change()
            current = await current_membership()
            role_change_started = False
            try:
                if guest is not None and current.get_role(guest.id) is not None:
                    role_change_started = True
                    await current.remove_roles(guest, reason="GOD admission removes guest nickname permission")
                    if before_role_change is not None:
                        await before_role_change()
                    if expected_joined_at is not None or before_role_change is not None or on_family_dispatch is not None:
                        current = await current_membership()
                if current.get_role(family.id) is None and before_family_dispatch is not None:
                    await before_family_dispatch()
                    current = await current_membership()
                needs_family_role = current.get_role(family.id) is None
                if verify_family_dispatch is not None:
                    await verify_family_dispatch()
                    current = await current_membership()
                if needs_family_role and current.get_role(family.id) is None:
                    if on_family_dispatch is not None:
                        on_family_dispatch()
                    role_change_started = True
                    await current.add_roles(family, reason=reason)
            except (Exception, asyncio.CancelledError):
                if role_change_started and guest is not None:
                    try:
                        # Re-read the same membership before restoring permissions after an interrupted admission.
                        async with asyncio.timeout(5):
                            await self._reconcile_locked(member.guild, member.id, guest, expected_joined_at=expected_joined_at)
                    except (discord.HTTPException, RuntimeError, TimeoutError):
                        LOG.warning("GOD guest nickname reconciliation deferred after an interrupted admission")
                raise

    async def _reconcile_locked(
        self, guild: discord.Guild, member_id: int, role: discord.Role, *, expected_joined_at: datetime | None = None,
    ) -> bool:
        try:
            member = await guild.fetch_member(member_id)
        except discord.NotFound:
            return False
        if (member.id != member_id or member.guild.id != self.guild_id
                or (expected_joined_at is not None and member.joined_at != expected_joined_at)):
            return False
        needs_role = self.role_needed(member)
        if needs_role == (member.get_role(role.id) is not None):
            return False
        if needs_role:
            await member.add_roles(role, reason="GOD guest nickname policy")
        else:
            await member.remove_roles(role, reason="GOD family nickname policy")
        return True

    async def reconcile_member(self, member: discord.Member) -> bool:
        if self.guest_role_id is None or member.guild.id != self.guild_id:
            return False
        if self.role_needed(member) == (member.get_role(self.guest_role_id) is not None):
            return False
        async with self._lock(member.id):
            return await self._reconcile_locked(member.guild, member.id, self._guest_role(member.guild))

    async def _handle_event(self, member: discord.Member) -> None:
        try:
            await self.reconcile_member(member)
        except (discord.HTTPException, RuntimeError):
            LOG.warning("GOD guest nickname role update deferred; periodic reconciliation will retry")

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        await self._handle_event(member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if self.guest_role_id is not None and (
            before.get_role(self.family_role_id) != after.get_role(self.family_role_id)
            or before.get_role(self.guest_role_id) != after.get_role(self.guest_role_id)
        ):
            await self._handle_event(after)

    @tasks.loop(minutes=5)
    async def reconcile_all(self) -> None:
        guild = self.bot.get_guild(self.guild_id)
        if guild is None:
            return
        try:
            self._guest_role(guild)
            async for member in guild.fetch_members(limit=None):
                await self._handle_event(member)
        except (discord.HTTPException, RuntimeError):
            LOG.warning("GOD guest nickname role reconciliation could not read the full server")

    @reconcile_all.before_loop
    async def before_reconcile_all(self) -> None:
        await self.bot.wait_until_ready()

    async def cog_load(self) -> None:
        if self.guest_role_id is not None:
            self.reconcile_all.start()

    async def cog_unload(self) -> None:
        self.reconcile_all.cancel()
