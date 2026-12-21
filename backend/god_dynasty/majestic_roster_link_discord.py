"""Deliver the family role for a committed manual Majestic roster link."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime
import logging
import sqlite3

import discord
from discord.ext import commands

from .config import Settings
from .guest_nicknames import GuestNicknameCog, GuestNicknameMembershipChanged
from .majestic_roster_links import (
    RosterLink, RosterLinkConflict, RosterLinkEvidenceUnavailable, RosterLinkStore, can_link_roster_member,
)


_LAST_ATTEMPT = 8
LOG = logging.getLogger(__name__)


class _LinkRejected(RuntimeError):
    """An established contradiction that needs a fresh operator decision."""


class MajesticRosterLinkCog(commands.Cog):
    def __init__(self, bot: commands.Bot, settings: Settings, store: RosterLinkStore) -> None:
        self.bot = bot
        self.settings = settings
        self.store = store

    async def _target(self, guild: discord.Guild, link: RosterLink, joined_at: datetime) -> discord.Member:
        try:
            member = await guild.fetch_member(link.discord_user_id)
        except discord.NotFound as error:
            if error.code != 10007:  # Unknown Member
                raise
            raise _LinkRejected("target_left_discord") from None
        if (member.id != link.discord_user_id or member.guild.id != guild.id or member.bot
                or member.joined_at != joined_at):
            raise _LinkRejected("discord_membership_changed")
        return member

    async def _verify_actor(self, guild: discord.Guild, link: RosterLink) -> None:
        try:
            actor = await guild.fetch_member(link.actor_user_id)
        except discord.NotFound as error:
            if error.code != 10007:  # Unknown Member
                raise
            raise _LinkRejected("actor_access_changed") from None
        if (actor.id != link.actor_user_id or actor.guild.id != guild.id or actor.bot
                or not can_link_roster_member(
                    self.settings, actor.id, {role.id for role in actor.roles}, character_kind=link.character_kind,
                )):
            raise _LinkRejected("actor_access_changed")

    async def _verify_dispatch(self, guild: discord.Guild, link: RosterLink) -> None:
        if await self.store.require_current(link.id) != link:
            raise RosterLinkConflict("Committed roster link changed during verification")
        try:
            await self._verify_actor(guild, link)
        except (discord.HTTPException, TimeoutError) as error:
            raise RosterLinkEvidenceUnavailable("Discord operator permission check is unavailable") from error

    async def _grant_and_verify(
        self, guild: discord.Guild, link: RosterLink, member: discord.Member, role: discord.Role, joined_at: datetime,
    ) -> None:
        reason = "GOD Dynasty · подтверждённая ручная привязка к составу Majestic"
        guest = self.bot.get_cog("GuestNicknameCog")
        marker: int | None = None
        dispatched = False
        dispatch_error: discord.HTTPException | TimeoutError | None = None

        async def record_dispatch() -> None:
            nonlocal marker
            marker = await self.store.begin_role_dispatch(link)
            if marker is None:
                raise RosterLinkEvidenceUnavailable("The roster link can no longer begin a family role dispatch")

        def mark_dispatch() -> None:
            nonlocal dispatched
            dispatched = True

        async def release_if_unsent(
            error: (discord.HTTPException | TimeoutError | asyncio.CancelledError |
                    RosterLinkEvidenceUnavailable | sqlite3.OperationalError),
        ) -> None:
            if marker is None or dispatched:
                return
            if isinstance(error, discord.HTTPException):
                uncertain_lookup = isinstance(error, discord.NotFound) and error.code != 10007
                if not (uncertain_lookup or error.status == 429 or 500 <= error.status < 600):
                    return
            try:
                async with asyncio.timeout(5):
                    await self.store.release_unstarted_role_dispatch(link, marker)
            except (sqlite3.Error, TimeoutError):
                LOG.warning("Could not clear an unstarted GOD family role dispatch reservation")

        try:
            if isinstance(guest, GuestNicknameCog):
                await guest.grant_family_role(
                    member, role, reason=reason, expected_joined_at=joined_at,
                    before_role_change=lambda: self._verify_dispatch(guild, link),
                    before_family_dispatch=record_dispatch,
                    verify_family_dispatch=lambda: self._verify_dispatch(guild, link),
                    on_family_dispatch=mark_dispatch,
                )
            else:
                await self._verify_dispatch(guild, link)
                current = await self._target(guild, link, joined_at)
                if current.get_role(role.id) is not None:
                    await self._verify_dispatch(guild, link)
                    if (await self._target(guild, link, joined_at)).get_role(role.id) is None:
                        raise RosterLinkEvidenceUnavailable("Discord family role changed during verification")
                    return
                await record_dispatch()
                await self._target(guild, link, joined_at)
                await self._verify_dispatch(guild, link)
                current = await self._target(guild, link, joined_at)
                if current.get_role(role.id) is not None:
                    return
                mark_dispatch()
                await current.add_roles(role, reason=reason)
        except GuestNicknameMembershipChanged:
            raise _LinkRejected("discord_membership_changed") from None
        except (asyncio.CancelledError, RosterLinkEvidenceUnavailable, sqlite3.OperationalError) as error:
            await release_if_unsent(error)
            raise
        except (discord.HTTPException, TimeoutError) as error:
            if not dispatched:
                if isinstance(error, discord.Forbidden):
                    raise _LinkRejected("discord_role_permission_denied") from None
                if isinstance(error, discord.NotFound) and error.code == 10007:
                    raise _LinkRejected("target_left_discord") from None
                await release_if_unsent(error)
                raise
            dispatch_error = error

        try:
            recovered = await self._target(guild, link, joined_at)
        except (discord.HTTPException, TimeoutError, asyncio.CancelledError) as error:
            # Incomplete readback can be retried. Keep any sent dispatch reserved.
            await release_if_unsent(error)
            raise
        if recovered.get_role(role.id) is not None:
            return
        if isinstance(dispatch_error, discord.Forbidden):
            raise _LinkRejected("discord_role_permission_denied") from None
        if dispatched:
            raise _LinkRejected("verification_unconfirmed") from None
        error = RosterLinkEvidenceUnavailable("Discord family role readback is unavailable")
        await release_if_unsent(error)
        raise error

    async def _apply(self, guild: discord.Guild, link: RosterLink) -> None:
        if self.settings.shadow_mode:
            raise _LinkRejected("role_grant_disabled")
        if guild.unavailable:
            raise RosterLinkEvidenceUnavailable("Discord guild is unavailable")
        try:
            joined_at = datetime.fromisoformat(link.discord_joined_at)
        except ValueError:
            raise _LinkRejected("discord_membership_changed") from None
        if joined_at.utcoffset() is None:
            raise _LinkRejected("discord_membership_changed")
        await self._verify_actor(guild, link)
        member = await self._target(guild, link, joined_at)
        role_id = self.settings.member_role_id
        role = guild.get_role(role_id)
        if role is None or role.id != role_id or role.guild.id != guild.id or role.id == guild.id:
            raise _LinkRejected("family_role_unavailable")
        if member.get_role(role_id) is not None:
            confirmed = await self._target(guild, link, joined_at)
            await self._verify_dispatch(guild, link)
            if (confirmed.get_role(role_id) is None
                    or (await self._target(guild, link, joined_at)).get_role(role_id) is None):
                if await self.store.role_dispatch_started(link):
                    raise _LinkRejected("verification_unconfirmed")
                raise RosterLinkEvidenceUnavailable("Discord family role changed during verification")
            return
        if await self.store.role_dispatch_started(link):
            raise _LinkRejected("verification_unconfirmed")
        if guild.me is None:
            raise RosterLinkEvidenceUnavailable("Discord bot membership is unavailable")
        if not guild.me.guild_permissions.manage_roles or not role.is_assignable():
            raise _LinkRejected("discord_role_permission_denied")
        await self._grant_and_verify(guild, link, member, role, joined_at)

    async def deliver_queued(self, guild: discord.Guild, payload: Mapping[str, object], *, attempts: int) -> int:
        link_id = payload.get("link_id")
        if (guild.id != self.settings.guild_id or type(payload.get("guild_id")) is not int
                or payload["guild_id"] != guild.id or not isinstance(link_id, str) or not link_id
                or payload.keys() != {"guild_id", "link_id"}):
            raise ValueError("invalid GOD Majestic roster link destination")
        link = await self.store.get(link_id)
        if link is None or link.status != "pending":
            return 0
        if link.id != link_id or link.guild_id != guild.id:
            raise ValueError("invalid committed GOD Majestic roster link destination")
        try:
            async with asyncio.timeout(40):
                current = await self.store.require_current(link_id)
                if current is None:
                    return 0
                if current != link:
                    raise RosterLinkConflict("Committed roster link changed before delivery")
                await self._apply(guild, link)
        except _LinkRejected as error:
            return int(await self.store.finish(link, status="failed", reason=str(error)))
        except RosterLinkConflict:
            return int(await self.store.finish(link, status="failed", reason="binding_or_source_changed"))
        except (RosterLinkEvidenceUnavailable, discord.HTTPException, TimeoutError):
            if attempts < _LAST_ATTEMPT:
                raise
            return int(await self.store.finish(link, status="failed", reason="verification_unconfirmed"))
        return int(await self.store.finish(link, status="linked"))
