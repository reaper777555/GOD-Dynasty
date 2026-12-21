"""Deliver verified Majestic ID journal entries to the private GOD channel."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

from .config import Settings
from .discord_ui import BRAND_COLOUR, GOD_LOGO_URL, audit_delivery_fragment
from .leave_nickname import current_family_nickname, has_leave_marker
from .majestic_family import STATIC_ID, majestic_occurrence_utc, read_capture_envelope
from .majestic_journal import MajesticJournalEvent, MajesticJournalStore
from .member_identity import MemberIdentityStore, split_identity_nickname
from .security import PersonalDataError


LOG = logging.getLogger(__name__)
RETRY_HISTORY_LIMIT = 250


class MajesticJournalDeliveryUnavailable(RuntimeError):
    """Discord temporarily rejected a private journal delivery."""


def _game_dollars(minor_units: int, *, show_sign: bool = False) -> str:
    sign = "−" if minor_units < 0 else "+" if show_sign and minor_units > 0 else ""
    whole, fraction = divmod(abs(minor_units), 100)
    suffix = f",{fraction:02d}" if fraction else ""
    return f"{sign}${format(whole, ',').replace(',', ' ')}{suffix}"


def majestic_event_embed(
    event: MajesticJournalEvent, *, page_url: str, marker: str, source_timezone: str | None = None,
    nickname_labels: Mapping[str, str] | None = None,
) -> discord.Embed:
    entry = event.entry
    title = "Операция казны" if event.section == "money" else "Журнал семьи"
    operation = discord.utils.escape_mentions(discord.utils.escape_markdown(entry["operation"]))
    embed = discord.Embed(title=title, description=operation, colour=BRAND_COLOUR, url=page_url)
    if event.section == "money":
        embed.add_field(name="Сумма", value=_game_dollars(entry["delta_minor_units"], show_sign=True))
        if "balance_after_minor_units" in entry:
            embed.add_field(name="Остаток", value=_game_dollars(entry["balance_after_minor_units"]))
    for key, label in (("actor", "Инициатор"), ("target", "Участник")):
        participant = entry.get(key)
        if not isinstance(participant, Mapping):
            continue
        parts = []
        name = participant.get("name")
        static_id = participant.get("static_id")
        if nickname_labels and isinstance(static_id, str):
            name = nickname_labels.get(static_id, name)
        if isinstance(name, str) and name:
            parts.append(discord.utils.escape_mentions(discord.utils.escape_markdown(name)))
        if isinstance(static_id, str) and STATIC_ID.fullmatch(static_id):
            parts.append(f"Static ID `{static_id}`")
        if parts:
            embed.add_field(name=label, value=" · ".join(parts))
    occurred = majestic_occurrence_utc(entry["occurred_local"], source_timezone=source_timezone)
    if occurred is not None:
        label = "Время (МСК)"
        when = occurred.astimezone(ZoneInfo("Europe/Moscow"))
    else:
        label = "Время в Majestic ID"
        when = datetime.fromisoformat(entry["occurred_local"])
    embed.add_field(name=label, value=when.strftime("%d.%m.%Y · %H:%M"), inline=False)
    embed.set_footer(text="Majestic ID · GOD Dynasty", icon_url=f"{GOD_LOGO_URL}#{marker}")
    return embed


class MajesticFamilyLog(commands.Cog):
    def __init__(
        self, bot: commands.Bot, settings: Settings, store: MajesticJournalStore,
        *, identities: MemberIdentityStore | None = None,
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.store = store
        self.identities = identities

    async def cog_load(self) -> None:
        self.capture.start()

    async def cog_unload(self) -> None:
        self.capture.cancel()

    def _private_channel(self, guild: discord.Guild) -> discord.TextChannel:
        channel_id = self.settings.majestic_family_log_channel_id
        channel = guild.get_channel(channel_id) if channel_id else None
        if guild.id != self.settings.guild_id or not isinstance(channel, discord.TextChannel) or guild.me is None:
            raise PermissionError("Majestic journal channel is unavailable")
        if channel.overwrites_for(guild.default_role).view_channel is not False:
            raise PermissionError("Majestic journal requires an explicit private channel")
        restricted = [guild.default_role, guild.get_role(self.settings.member_role_id),
                      guild.get_role(self.settings.recruiter_role_id)]
        if any(role is None or channel.permissions_for(role).view_channel for role in restricted):
            raise PermissionError("Majestic journal is not private")
        allowed = {guild.me.id, *self.settings.leadership_role_ids, *self.settings.superadmin_user_ids}
        if any(overwrite.view_channel is True and target.id not in allowed for target, overwrite in channel.overwrites.items()):
            raise PermissionError("unexpected Majestic journal reader")
        for role_id in self.settings.leadership_role_ids:
            role = guild.get_role(role_id)
            if role is None:
                raise PermissionError("Majestic journal leadership role is unavailable")
            access = channel.permissions_for(role)
            if not (access.view_channel and access.read_message_history) or access.send_messages:
                raise PermissionError("Majestic journal must be read-only to leadership")
        bot = channel.permissions_for(guild.me)
        if not (bot.view_channel and bot.send_messages and bot.embed_links and bot.read_message_history):
            raise PermissionError("bot cannot deliver the private Majestic journal")
        return channel

    @tasks.loop(seconds=10)
    async def capture(self) -> None:
        guild = self.bot.get_guild(self.settings.guild_id)
        path = self.settings.majestic_family_snapshot_path
        if guild is None or path is None:
            return
        try:
            # The encrypted journal can advance during a Discord delivery outage.
            envelope = await asyncio.to_thread(read_capture_envelope, path)
            await self.store.ingest_snapshot(envelope)
        except (PersonalDataError, sqlite3.OperationalError) as error:
            LOG.warning("Majestic journal capture unavailable: %s", type(error).__name__)
        except (FileNotFoundError, ValueError, RecursionError):
            return
        except OSError as error:
            LOG.warning("Majestic journal capture unavailable: %s", type(error).__name__)

    @capture.before_loop
    async def wait_for_discord(self) -> None:
        await self.bot.wait_until_ready()

    async def _nickname_labels(self, guild: discord.Guild, event: MajesticJournalEvent) -> dict[str, str]:
        if self.identities is None or guild.id != self.settings.guild_id or guild.unavailable or not self.bot.is_ready():
            return {}
        static_ids = {
            static_id for key in ("actor", "target")
            if isinstance(participant := event.entry.get(key), Mapping)
            and isinstance(static_id := participant.get("static_id"), str) and STATIC_ID.fullmatch(static_id)
        }
        labels = {}
        for static_id in static_ids:
            try:
                identity = await self.identities.resolve_static(guild.id, static_id)
            except sqlite3.Error as error:
                LOG.warning("Majestic Discord nickname lookup unavailable: %s", type(error).__name__)
                return {}
            if (identity is None or identity.guild_id != guild.id or identity.static_id != static_id
                    or not identity.verified or identity.sync_status != "synced"):
                continue
            member = guild.get_member(identity.user_id)
            if (member is None or member.bot or member.guild.id != guild.id
                    or not any(role.id == self.settings.member_role_id for role in member.roles)):
                continue
            if member.nick != identity.nickname:
                if not has_leave_marker(member.nick):
                    continue
                try:
                    if member.nick != await current_family_nickname(self.identities.database, identity):
                        continue
                except sqlite3.Error as error:
                    LOG.warning("Majestic Discord leave lookup unavailable: %s", type(error).__name__)
                    return {}
            # The journal keeps the permanent label, including the part truncated for the marker.
            name, suffix = split_identity_nickname(identity.nickname)
            if name and suffix == static_id:
                labels[static_id] = name
        return labels

    async def deliver_queued(
        self, guild: discord.Guild, payload: Mapping[str, object], *, message_id: str, attempts: int,
    ) -> int:
        channel = self._private_channel(guild)
        event_id = payload.get("event_id")
        if (
            not isinstance(event_id, str) or not message_id or payload.get("guild_id") != guild.id
            or payload.get("channel_id") != channel.id
        ):
            raise ValueError("invalid Majestic journal destination")
        event = await self.store.read_event(event_id)
        if event is None:
            raise ValueError("Majestic journal event is unavailable")
        marker = audit_delivery_fragment(f"GOD_MAJESTIC_EVENT={event_id}")
        if attempts > 1:
            after = datetime.fromisoformat(event.observed_at) - timedelta(minutes=1)
            scanned = 0
            async for message in channel.history(limit=RETRY_HISTORY_LIMIT, after=after, oldest_first=False):
                scanned += 1
                if message.author.id == guild.me.id and any(
                    str(embed.footer.icon_url or "") == f"{GOD_LOGO_URL}#{marker}" for embed in message.embeds
                ):
                    return int(message.id)
            if scanned == RETRY_HISTORY_LIMIT:
                raise RuntimeError("Majestic journal retry requires Discord history review")
        if event.section == "money":
            event = await self.store.delivery_event(event)
        embed = majestic_event_embed(
            event, page_url=f"{self.settings.public_base_url}/staff/majestic-family", marker=marker,
            source_timezone=self.settings.majestic_collector_timezone,
            nickname_labels=await self._nickname_labels(guild, event),
        )
        channel = self._private_channel(guild)
        try:
            posted = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), nonce=marker[-24:])
        except discord.HTTPException as error:
            message = f"Discord journal delivery failed: HTTP {error.status}"
            if error.status == 429 or 500 <= error.status < 600:
                raise MajesticJournalDeliveryUnavailable(message) from None
            raise RuntimeError(message) from None
        return int(posted.id)
