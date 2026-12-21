"""Observe eligible GOD marathon posts and deliver their recorded reactions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
import logging
import sqlite3

import aiohttp
import discord
from discord.ext import commands, tasks

from .db import retry_sqlite_lock
from .god_marathon import GodMarathon, MarathonReceipt, MediaKind


LOG = logging.getLogger(__name__)
_DISCORD_TIMEOUT = 8
_DISCORD_CONNECTION_ERRORS = (discord.RateLimited, aiohttp.ClientError, TimeoutError, OSError)
_SQLITE_RETRY_DELAYS = (0.25, 1, 2)
_REACTION_BATCH_SIZE = 20
_MESSAGE_TYPES = (discord.MessageType.default, discord.MessageType.reply)
_IMAGE_EXTENSIONS = {"avif", "bmp", "gif", "heic", "heif", "jpeg", "jpg", "png", "webp"}
_VIDEO_EXTENSIONS = {"avi", "m4v", "mkv", "mov", "mp4", "mpeg", "mpg", "webm"}


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _media_kind(attachments: Sequence[discord.Attachment]) -> MediaKind | None:
    has_video = False
    for attachment in attachments:
        content_type = (attachment.content_type or "").partition(";")[0].strip().lower()
        extension = attachment.filename.rpartition(".")[2].lower()
        if content_type in ("", "application/octet-stream"):
            if extension in _IMAGE_EXTENSIONS:
                return "photo"
            has_video |= extension in _VIDEO_EXTENSIONS
        elif content_type.startswith("image/") and content_type != "image/svg+xml":
            return "photo"
        elif content_type.startswith("video/"):
            has_video = True
    return "video" if has_video else None


class GodMarathonDiscord(commands.Cog):
    def __init__(
        self, bot: commands.Bot, store: GodMarathon, *, guild_id: int, channel_id: int,
        family_role_id: int, clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.bot = bot
        self.store = store
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.family_role_id = family_role_id
        self._started_at = clock()
        self._reacting: set[int] = set()
        self._reaction_cursor = 0

    async def cog_load(self) -> None:
        self.retry_reactions.start()

    async def cog_unload(self) -> None:
        self.retry_reactions.cancel()

    def _trusted_channel(self, guild: discord.Guild | None, channel: object) -> bool:
        if (guild is None or guild.id != self.guild_id or not isinstance(channel, discord.TextChannel)
                or channel.guild.id != self.guild_id or channel.id != self.channel_id
                or channel.type != discord.ChannelType.text or self.family_role_id == guild.id):
            return False
        family = guild.get_role(self.family_role_id)
        return (family is not None and not channel.permissions_for(guild.default_role).view_channel
                and channel.permissions_for(family).view_channel)

    @staticmethod
    def _ordinary_post(message: discord.Message) -> bool:
        return not message.author.bot and message.webhook_id is None and message.type in _MESSAGE_TYPES

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        guild = message.guild
        if (guild is None or not self._trusted_channel(guild, message.channel)
                or message.created_at < self._started_at or not self._ordinary_post(message)):
            return
        media_kind = _media_kind(message.attachments)
        if media_kind is None:
            return
        member = message.author
        if not isinstance(member, discord.Member):
            try:
                async with asyncio.timeout(_DISCORD_TIMEOUT):
                    member = await guild.fetch_member(message.author.id)
            except discord.NotFound:
                return
            except (discord.HTTPException, *_DISCORD_CONNECTION_ERRORS) as error:
                LOG.warning("Could not verify marathon poster's membership (%s)", type(error).__name__)
                return
        if (member.id != message.author.id or member.guild.id != self.guild_id or member.bot
                or not any(role.id == self.family_role_id for role in member.roles)):
            return

        try:
            receipt = await retry_sqlite_lock(
                self.store.observe, user_id=member.id, channel_id=self.channel_id, message_id=message.id,
                media_kind=media_kind, posted_at=message.created_at, retry_delays=_SQLITE_RETRY_DELAYS,
            )
        except (sqlite3.Error, ValueError) as error:
            LOG.warning("Could not record marathon post (%s)", type(error).__name__)
            return
        await self._deliver_reaction(message.channel, receipt, message)

    async def _deliver_reaction(
        self, channel: discord.TextChannel, receipt: MarathonReceipt, message: discord.Message | None = None,
    ) -> bool:
        """Return false when the worker should retry this receipt before advancing."""
        message_id = receipt.message_id
        if (receipt.guild_id != self.guild_id or receipt.channel_id != self.channel_id
                or not self._trusted_channel(channel.guild, channel)
                or receipt.reaction_sent_at is not None or receipt.reaction_unavailable_at is not None
                or message_id in self._reacting):
            return True

        self._reacting.add(message_id)
        try:
            unavailable = False
            try:
                async with asyncio.timeout(_DISCORD_TIMEOUT):
                    if message is None:
                        message = await channel.fetch_message(message_id)
                    if (message.id != message_id or message.channel.id != self.channel_id
                            or message.guild is None or message.guild.id != self.guild_id
                            or message.author.id != receipt.user_id or not self._ordinary_post(message)):
                        LOG.warning("Marathon reaction target did not match its receipt")
                        return True
                    await message.add_reaction(receipt.reaction)
            except discord.NotFound as error:
                if error.code != 10008:  # Unknown Message
                    LOG.warning("Marathon reaction target lookup failed (Discord %s)", error.code)
                    return error.code != 10003  # Unknown Channel
                unavailable = True
            except discord.HTTPException as error:
                LOG.warning("Marathon reaction remains pending (Discord %s)", error.code)
                return error.status < 500 and error.status != 429
            except _DISCORD_CONNECTION_ERRORS as error:
                LOG.warning("Marathon reaction remains pending (%s)", type(error).__name__)
                return False

            try:
                await retry_sqlite_lock(
                    self.store.mark_reaction_sent, channel_id=self.channel_id, message_id=message_id,
                    unavailable=unavailable, retry_delays=_SQLITE_RETRY_DELAYS,
                )
            except sqlite3.Error as error:
                LOG.warning("Could not record marathon reaction delivery (%s)", type(error).__name__)
                return False
            return True
        finally:
            self._reacting.discard(message_id)

    @tasks.loop(seconds=15)
    async def retry_reactions(self) -> None:
        guild = self.bot.get_guild(self.guild_id)
        channel = guild.get_channel(self.channel_id) if guild is not None else None
        if not isinstance(channel, discord.TextChannel) or not self._trusted_channel(guild, channel):
            return
        try:
            pending = await self.store.pending_reactions(
                channel_id=self.channel_id, limit=_REACTION_BATCH_SIZE, after_message_id=self._reaction_cursor,
            )
        except sqlite3.Error as error:
            LOG.warning("Could not read pending marathon reactions (%s)", type(error).__name__)
            return
        for receipt in pending:
            if not await self._deliver_reaction(channel, receipt):
                return
            self._reaction_cursor = receipt.message_id
        if len(pending) < _REACTION_BATCH_SIZE:
            self._reaction_cursor = 0

    @retry_reactions.before_loop
    async def _wait_until_ready(self) -> None:
        await self.bot.wait_until_ready()
