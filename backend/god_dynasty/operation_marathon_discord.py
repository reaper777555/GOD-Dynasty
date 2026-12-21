"""Import operation evidence from the configured private Discord Marathon channel."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
import logging
import sqlite3

import aiohttp
import discord
from discord.ext import commands, tasks

from .god_marathon_discord import GodMarathonDiscord, _media_kind
from .operation_marathon import OperationMarathon, OperationMarathonScan


LOG = logging.getLogger(__name__)
_PAGE_SIZE = 50
_DISCORD_TIMEOUT = 8
_HISTORY_SETTLE_SECONDS = 10
_SCAN_ERRORS = (discord.DiscordException, aiohttp.ClientError, OSError, sqlite3.Error, ValueError)


class OperationMarathonDiscord(commands.Cog):
    def __init__(
        self, marathon: GodMarathonDiscord, store: OperationMarathon, *,
        clock: Callable[[], datetime] = discord.utils.utcnow,
    ) -> None:
        self.marathon = marathon
        self.store = store
        self.clock = clock

    async def cog_load(self) -> None:
        self.catch_up.start()

    async def cog_unload(self) -> None:
        self.catch_up.cancel()

    @tasks.loop(seconds=20)
    async def catch_up(self) -> None:
        guild = self.marathon.bot.get_guild(self.marathon.guild_id)
        if guild is None or guild.me is None:
            return
        channel = guild.get_channel(self.marathon.channel_id)
        if not isinstance(channel, discord.TextChannel) or not self.marathon._trusted_channel(guild, channel):
            return
        permissions = channel.permissions_for(guild.me)
        if not permissions.view_channel or not permissions.read_message_history:
            return
        try:
            scans = await self.store.pending_scans()
        except sqlite3.Error as error:
            LOG.warning("Could not read operations pending Marathon import (%s)", type(error).__name__)
            return
        for scan in scans:
            try:
                await self._scan(guild, channel, scan)
            except _SCAN_ERRORS as error:
                LOG.warning("Operation Marathon history scan deferred (%s)", type(error).__name__)

    @catch_up.before_loop
    async def _wait_until_ready(self) -> None:
        await self.marathon.bot.wait_until_ready()

    async def _scan(self, guild: discord.Guild, channel: discord.TextChannel, scan: OperationMarathonScan) -> None:
        horizon = min(scan.ends_at, int(self.clock().timestamp()) - _HISTORY_SETTLE_SECONDS)
        if horizon <= max(scan.starts_at, scan.covered_until):
            return
        start = discord.utils.time_snowflake(datetime.fromtimestamp(scan.starts_at, UTC))
        before = discord.utils.time_snowflake(datetime.fromtimestamp(horizon, UTC))
        after = max(start - 1, scan.cursor_snowflake)
        if after >= before:
            return
        async with asyncio.timeout(_DISCORD_TIMEOUT):
            messages = [
                message async for message in channel.history(
                    after=discord.Object(id=after), before=discord.Object(id=before),
                    oldest_first=True, limit=_PAGE_SIZE,
                )
            ]
        eligible: dict[int, bool] = {}
        cursor = after
        for message in messages:
            if not (cursor < message.id < before) or message.channel.id != channel.id or message.guild != guild:
                raise ValueError("Discord history returned a message outside its verified range")
            cursor = message.id
            if not self.marathon._ordinary_post(message) or _media_kind(message.attachments) is None:
                continue
            user_id = message.author.id
            if user_id not in eligible:
                eligible[user_id] = await self._current_family_member(guild, user_id)
            if eligible[user_id]:
                await self.store.record(
                    scan.operation_id, user_id=user_id, message_id=message.id, posted_at=message.created_at,
                )
        # A full page does not certify anything past its last message. A short page covers the
        # exclusive horizon, including intervals without messages.
        covered_until = horizon if len(messages) < _PAGE_SIZE else None
        await self.store.advance_scan(
            scan.operation_id, previous_cursor=scan.cursor_snowflake,
            cursor_snowflake=before - 1 if covered_until is not None else cursor, covered_until=covered_until,
        )

    async def _current_family_member(self, guild: discord.Guild, user_id: int) -> bool:
        try:
            async with asyncio.timeout(_DISCORD_TIMEOUT):
                member = await guild.fetch_member(user_id)
        except discord.NotFound as error:
            if error.code == 10007:  # Unknown Member
                return False
            raise
        if member.id != user_id or member.guild != guild:
            raise ValueError("Discord returned a different Marathon post author")
        return not member.bot and any(role.id == self.marathon.family_role_id for role in member.roles)
