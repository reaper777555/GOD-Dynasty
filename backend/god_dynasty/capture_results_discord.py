"""Publish confirmed GOD capture results to their read-only Discord channel."""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

from .capture_results import (
    CAPTURE_RESULT_AGGREGATE, CAPTURE_RESULT_TOPIC, CaptureResultsStore, capture_result_key, capture_revision_key,
)
from .community_channels import channel_pair
from .config import Settings
from .db import Database
from .gatherings import RosterSnapshot
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .outbox import OutboxMessage


LOG = logging.getLogger(__name__)
CAPTURE_RESULTS_CHANNEL_ID, CAPTURE_RESULTS_CATEGORY_ID = channel_pair(
    "GOD_CAPTURE_RESULTS_CHANNEL_ID", "GOD_CAPTURE_RESULTS_CATEGORY_ID",
)
_RECOVERY_LIMIT = 1000
_MOSCOW = ZoneInfo("Europe/Moscow")
_NO_MENTIONS = discord.AllowedMentions.none()
_WRITE_PERMISSIONS = (
    "send_messages", "send_messages_in_threads", "create_public_threads", "create_private_threads",
)
_BOT_PERMISSIONS = ("view_channel", "read_message_history", "send_messages", "embed_links")
_OUTCOMES = {
    "win": ("Победа GOD", 0x448361),
    "loss": ("Поражение GOD", 0xA84955),
    None: ("", 0x747E92),
}


class CaptureResultsUnavailable(PermissionError):
    """The exact delivery cannot proceed automatically."""


class CaptureResultsDestinationUnavailable(CaptureResultsUnavailable):
    """The same private destination can be checked again after a Discord change."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _date(value: object) -> datetime:
    if not isinstance(value, str):
        raise CaptureResultsUnavailable("capture result timestamp is missing")
    try:
        timestamp = datetime.fromisoformat(value)
    except (ValueError, OverflowError) as exc:
        raise CaptureResultsUnavailable("capture result timestamp is invalid") from exc
    if timestamp.utcoffset() is None:
        raise CaptureResultsUnavailable("capture result timestamp requires a timezone")
    return timestamp


def _label(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > 200:
        raise CaptureResultsUnavailable("capture result contains an unavailable name")
    return value.strip()


def _safe_text(value: str) -> str:
    return discord.utils.escape_mentions(discord.utils.escape_markdown(value, ignore_links=False))


def _valid_damage(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value < 2**53 and math.isfinite(value)


def _damage_text(value: int | float) -> str:
    if 0 < value < .01:
        return "<0,01"
    if isinstance(value, int) or value.is_integer():
        return f"{int(value):,}".replace(",", "\u202f")
    return f"{value:,.2f}".rstrip("0").rstrip(".").replace(",", "\u202f").replace(".", ",")


def _units(text: str) -> int:
    # Keep both BMP and supplementary characters inside Discord's field limits.
    return len(text.encode("utf-16-le")) // 2


def _capture_card(
    result: Mapping[str, object], *, footer_icon: str,
) -> tuple[discord.Embed, discord.File | None]:
    match_id = result.get("match_id")
    time_text = _date(result.get("played_at")).astimezone(_MOSCOW).strftime("%d.%m.%Y · %H:%M:%S МСК")
    opponent = _label(result.get("opponent"))
    outcome = result.get("outcome")
    if (outcome is not None and not isinstance(outcome, str)) or outcome not in _OUTCOMES:
        raise CaptureResultsUnavailable("capture result outcome is invalid")
    label, color = _OUTCOMES[outcome]
    outcome_suffix = f" · {label}" if label else ""
    embed = discord.Embed(
        title=f"Итоги капта{outcome_suffix}",
        description=f"**GOD Dynasty против {_safe_text(opponent)}**\n{time_text}",
        color=color,
    )
    footer = f"Majestic RP · Капт #{match_id}"
    embed.set_footer(text=footer, icon_url=footer_icon)

    players = result.get("players")
    if not isinstance(players, list) or not players:
        raise CaptureResultsUnavailable("capture result roster is invalid")
    leaderboard: list[tuple[str, int | float]] = []
    for entry in players:
        if not isinstance(entry, Mapping) or not _valid_damage(entry.get("damage")):
            raise CaptureResultsUnavailable("capture result contains invalid damage")
        leaderboard.append((_label(entry.get("name")), entry["damage"]))
    leaderboard.sort(key=lambda player: -player[1])
    lines = [
        f"`{rank}.` {_safe_text(name)} · **{_damage_text(damage)}**"
        for rank, (name, damage) in enumerate(leaderboard, 1)
    ]
    chunks: list[str] = []
    for line in lines:
        if chunks and _units(f"{chunks[-1]}\n{line}") <= 1024:
            chunks[-1] += f"\n{line}"
        else:
            chunks.append(line)
    heading = f"Урон игроков GOD · {len(lines)}"
    continuation = "Урон · продолжение"
    embed_units = sum(map(_units, (embed.title or "", embed.description or "", footer, heading)))
    if len(chunks) <= 25 and embed_units + sum(map(_units, chunks)) + _units(continuation) * (len(chunks) - 1) <= 6000:
        for index, chunk in enumerate(chunks):
            embed.add_field(name=heading if index == 0 else continuation, value=chunk, inline=False)
        return embed, None

    embed.add_field(name=heading, value=chunks[0], inline=False)
    embed.add_field(name="Полная таблица", value="Урон всех игроков в приложенном файле.", inline=False)
    full_table = [
        f"Капт #{match_id} · {time_text}",
        f"GOD Dynasty против {opponent}{outcome_suffix}",
        "",
        *(f"{rank}. {name} · {_damage_text(damage)}" for rank, (name, damage) in enumerate(leaderboard, 1)),
    ]
    attachment = discord.File(BytesIO("\n".join(full_table).encode("utf-8")), filename=f"capture-{match_id}.txt")
    return embed, attachment


class CaptureResultsDiscord(commands.Cog):
    def __init__(
        self, bot: commands.Bot, settings: Settings, database: Database, *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.clock = clock
        self._revision_lock = asyncio.Lock()
        self.store = CaptureResultsStore(
            database, guild_id=settings.guild_id,
            archive_path=settings.database_path.with_name("majestic-captures.json"),
            publish_from=settings.capture_results_publish_from,
        )

    async def cog_load(self) -> None:
        if not self.settings.shadow_mode and self.settings.capture_results_channel_id is not None:
            if self.settings.capture_results_channel_id != CAPTURE_RESULTS_CHANNEL_ID or CAPTURE_RESULTS_CATEGORY_ID is None:
                raise ValueError("GOD_CAPTURE_RESULTS_CHANNEL_ID requires its configured GOD_CAPTURE_RESULTS_CATEGORY_ID")
            self.ingest.start()

    async def cog_unload(self) -> None:
        self.ingest.cancel()

    def _private_channel(self, guild: discord.Guild, channel: object) -> discord.TextChannel:
        sender = guild.me
        bot_id = getattr(self.bot.user, "id", None)
        if self.settings.shadow_mode or guild.id != self.settings.guild_id:
            raise CaptureResultsUnavailable("capture result delivery scope is invalid")
        if not isinstance(channel, discord.TextChannel) or sender is None or bot_id is None:
            raise CaptureResultsDestinationUnavailable("capture results channel or bot member is unavailable")
        if (channel.guild.id != guild.id
                or channel.id != self.settings.capture_results_channel_id
                or sender.id != bot_id):
            raise CaptureResultsUnavailable("capture result delivery scope is invalid")
        if (CAPTURE_RESULTS_CATEGORY_ID is None or channel.category_id != CAPTURE_RESULTS_CATEGORY_ID
                or channel.id != CAPTURE_RESULTS_CHANNEL_ID):
            raise CaptureResultsDestinationUnavailable("capture results channel needs its configured category")
        if channel.overwrites_for(guild.default_role).view_channel is not False:
            raise CaptureResultsDestinationUnavailable("capture results channel requires an explicit privacy rule")

        audience = self.settings.leadership_role_ids | {self.settings.member_role_id}
        if guild.id in audience:
            raise CaptureResultsUnavailable("capture results audience is invalid")
        for role_id in audience:
            role = guild.get_role(role_id)
            if role is None:
                raise CaptureResultsDestinationUnavailable("a capture results role is unavailable")
            access = channel.permissions_for(role)
            if not (access.view_channel and access.read_message_history) or any(
                getattr(access, permission) for permission in _WRITE_PERMISSIONS
            ):
                raise CaptureResultsDestinationUnavailable("capture results must be read-only to family and leadership")
        for target, overwrite in channel.overwrites.items():
            if target.id == sender.id:
                continue
            if overwrite.view_channel is True and target.id not in audience:
                raise CaptureResultsDestinationUnavailable("capture results have an unexpected reader")
            if any(getattr(overwrite, permission) is True for permission in _WRITE_PERMISSIONS):
                raise CaptureResultsDestinationUnavailable("capture results have an unexpected writer")
        access = channel.permissions_for(sender)
        if not all(getattr(access, permission) for permission in _BOT_PERMISSIONS):
            raise CaptureResultsDestinationUnavailable("bot cannot post private capture results")
        return channel

    async def _fresh_channel(self, guild: discord.Guild, channel_id: int) -> discord.TextChannel:
        try:
            channel = await guild.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden) as exc:
            raise CaptureResultsDestinationUnavailable("capture results destination is no longer accessible") from exc
        return self._private_channel(guild, channel)

    async def confirmed_message_url(self, guild: discord.Guild, channel_id: int, message_id: int) -> str:
        await self._fresh_channel(guild, channel_id)
        return f"https://discord.com/channels/{guild.id}/{channel_id}/{message_id}"

    @tasks.loop(seconds=45)
    async def ingest(self) -> None:
        channel_id = self.settings.capture_results_channel_id
        if channel_id is None or self.settings.shadow_mode:
            return
        try:
            snapshot = getattr(self.settings, "majestic_family_snapshot_path", None)
            source = RosterSnapshot.from_members_capture(
                await asyncio.to_thread(read_current_members, snapshot.with_name(MEMBERS_FILE_NAME)),
            ) if snapshot is not None else None
            # The local result also drives scoring. The outbox validates Discord privacy at delivery.
            await self.store.ingest(channel_id, now=self.clock(), source=source)
        except (sqlite3.Error, OSError, ValueError, TimeoutError) as exc:
            LOG.warning("GOD capture result ingestion deferred (%s)", type(exc).__name__)

    @staticmethod
    def _matches(message: discord.Message, channel_id: int, sender_id: int, footer_icon: str) -> bool:
        return message.channel.id == channel_id and message.author.id == sender_id and any(
            str(embed.footer.icon_url or "") == footer_icon for embed in message.embeds
        )

    async def deliver(self, guild: discord.Guild, message: OutboxMessage) -> int:
        payload = message.payload
        if not isinstance(payload, Mapping):
            raise CaptureResultsUnavailable("capture result delivery scope is invalid")
        channel_id = self.settings.capture_results_channel_id
        match_id = payload.get("match_id")
        revision = payload.get("revision")
        initial_fields = {"guild_id", "channel_id", "match_id"}
        is_revision = "revision" in payload
        if (self.settings.shadow_mode or channel_id is None or guild.id != self.settings.guild_id
                or message.topic != CAPTURE_RESULT_TOPIC or message.aggregate_type != CAPTURE_RESULT_AGGREGATE
                or set(payload) != (initial_fields | {"revision"} if is_revision else initial_fields)
                or type(payload["guild_id"]) is not int or payload["guild_id"] != guild.id
                or type(payload["channel_id"]) is not int or payload["channel_id"] != channel_id
                or type(match_id) is not int or not 0 < match_id < 2**53
                or message.aggregate_id != str(match_id)):
            raise CaptureResultsUnavailable("capture result delivery scope is invalid")
        initial_key = capture_result_key(guild.id, match_id)
        if is_revision and (type(revision) is not int or not 0 < revision < 2**53):
            raise CaptureResultsUnavailable("capture result revision is invalid")
        job_key = capture_revision_key(guild.id, match_id, revision) if is_revision else initial_key
        if message.dedupe_key != job_key:
            raise CaptureResultsUnavailable("capture result delivery scope is invalid")
        if guild.unavailable:
            raise CaptureResultsDestinationUnavailable("Discord guild is temporarily unavailable")
        digest = sha256(initial_key.encode("ascii")).hexdigest()
        footer_icon = self.settings.public_base_url.rstrip("/") + f"/god-plus-logo.jpg#capture-{digest[:32]}"
        if is_revision:
            async with self._revision_lock:
                return await self._edit_result(guild, channel_id, match_id, revision, footer_icon)

        channel = await self._fresh_channel(guild, channel_id)
        result = await self.store.get_delivery(match_id, channel_id)
        if result is None or result.get("match_id") != match_id:
            raise CaptureResultsUnavailable("confirmed capture result is unavailable")
        if result["discord_message_id"] is not None:
            return int(result["discord_message_id"])

        now = self.clock()
        started = await self.store.mark_attempt(match_id, channel_id, at=now)
        if started is None:
            latest = await self.store.get_delivery(match_id, channel_id)
            if latest is not None and latest["discord_message_id"] is not None:
                return int(latest["discord_message_id"])
            raise CaptureResultsUnavailable("confirmed capture result no longer accepts publication")
        # A new proof can replace a queued result before mark_attempt freezes it.
        result = await self.store.get_delivery(match_id, channel_id)
        if result is None or result.get("match_id") != match_id:
            raise CaptureResultsUnavailable("confirmed capture result is unavailable")
        if result["discord_message_id"] is not None:
            return int(result["discord_message_id"])
        after = _date(started) - timedelta(minutes=1)
        sender_id = guild.me.id
        sent = None
        scanned = 0
        try:
            async for candidate in channel.history(limit=_RECOVERY_LIMIT + 1, after=after, oldest_first=False):
                if self._matches(candidate, channel_id, sender_id, footer_icon):
                    sent = candidate
                    break
                scanned += 1
                if scanned > _RECOVERY_LIMIT:
                    raise CaptureResultsUnavailable("capture result recovery requires review")
        except (discord.NotFound, discord.Forbidden) as exc:
            raise CaptureResultsDestinationUnavailable("cannot read the capture results destination history") from exc

        if sent is None:
            channel = await self._fresh_channel(guild, channel_id)
            embed, attachment = _capture_card(result, footer_icon=footer_icon)
            options = {"file": attachment} if attachment is not None else {}
            try:
                if attachment is not None and not channel.permissions_for(guild.me).attach_files:
                    raise CaptureResultsDestinationUnavailable("bot cannot include the complete capture roster")
                sent = await channel.send(
                    embed=embed, allowed_mentions=_NO_MENTIONS, nonce=f"cap-{digest[:21]}", **options,
                )
            except (discord.NotFound, discord.Forbidden) as exc:
                raise CaptureResultsDestinationUnavailable("cannot post to the capture results destination") from exc
            finally:
                if attachment is not None:
                    attachment.close()
            if not self._matches(sent, channel_id, sender_id, footer_icon):
                raise CaptureResultsUnavailable("Discord did not confirm the exact capture result")
        if not await self.store.record_sent(match_id, channel_id, sent.id, at=self.clock()):
            raise CaptureResultsUnavailable("capture result delivery receipt does not match")
        return sent.id

    async def _edit_result(
        self, guild: discord.Guild, channel_id: int, match_id: int, revision: int, footer_icon: str,
    ) -> int:
        result = await self.store.get_revision(match_id, channel_id)
        if result is None or result.get("match_id") != match_id or revision > result["desired_revision"]:
            raise CaptureResultsUnavailable("confirmed capture correction is unavailable")
        message_id = int(result["discord_message_id"] or 0)
        if revision < result["desired_revision"] or revision <= result["applied_revision"]:
            return message_id
        if not message_id:
            raise CaptureResultsDestinationUnavailable("waiting for the original capture result receipt")

        channel = await self._fresh_channel(guild, channel_id)
        sender_id = guild.me.id
        try:
            original = await channel.fetch_message(message_id)
        except discord.NotFound as exc:
            if exc.code == 10008:  # Discord Unknown Message
                raise CaptureResultsUnavailable("original capture result message was removed; review required") from exc
            raise CaptureResultsDestinationUnavailable("cannot verify the original capture result message") from exc
        except discord.Forbidden as exc:
            raise CaptureResultsDestinationUnavailable("cannot verify the original capture result message") from exc
        if original.id != message_id or not self._matches(original, channel_id, sender_id, footer_icon):
            raise CaptureResultsUnavailable("original capture result message does not match; review required")

        latest = await self.store.get_revision(match_id, channel_id)
        if latest is None or latest["discord_message_id"] != result["discord_message_id"]:
            raise CaptureResultsUnavailable("capture correction lost its original message receipt")
        if latest["desired_revision"] != revision or latest["applied_revision"] >= revision:
            return message_id
        embed, attachment = _capture_card(latest, footer_icon=footer_icon)
        try:
            if attachment is not None and not channel.permissions_for(guild.me).attach_files:
                raise CaptureResultsDestinationUnavailable("bot cannot include the complete capture roster")
            edited = await original.edit(
                embed=embed, attachments=[attachment] if attachment is not None else [], allowed_mentions=_NO_MENTIONS,
            )
        except discord.NotFound as exc:
            if exc.code == 10008:
                raise CaptureResultsUnavailable("original capture result message was removed; review required") from exc
            raise CaptureResultsDestinationUnavailable("cannot edit the original capture result message") from exc
        except discord.Forbidden as exc:
            raise CaptureResultsDestinationUnavailable("cannot edit the original capture result message") from exc
        finally:
            if attachment is not None:
                attachment.close()
        if edited.id != message_id or not self._matches(edited, channel_id, sender_id, footer_icon):
            raise CaptureResultsUnavailable("Discord did not confirm the exact capture correction")
        if not await self.store.record_revision(match_id, channel_id, message_id, revision, at=self.clock()):
            raise CaptureResultsUnavailable("capture correction receipt does not match")
        return message_id
