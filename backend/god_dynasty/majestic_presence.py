"""Compare complete Majestic roster observations and deliver verified changes."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

from .config import Settings
from .db import Database
from .discord_ui import GOD_LOGO_URL, audit_delivery_fragment
from .majestic_family import STATIC_ID
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .majestic_roster import note_roster_absences
from .outbox import MAJESTIC_PRESENCE_TOPIC, OutboxService
from .security import PersonalDataCipher, PersonalDataError


LOG = logging.getLogger(__name__)
MAX_SAMPLE_GAP = timedelta(minutes=4)
MAX_NET_GAP = timedelta(hours=24)
NET_AFTER_GAP = "net_after_gap"
DELIVERY_LIFETIME = timedelta(minutes=10)
NET_DELIVERY_LIFETIME = timedelta(hours=24)
MAX_CHANGES_PER_MESSAGE = 10
RETRY_HISTORY_LIMIT = 250
RECENT_CHANGE_LIMIT = 30
RECENT_CHANGE_AGE = timedelta(hours=24)
JOIN_COLOUR = 0x3BA55D
EXIT_COLOUR = 0x8792A3
_MOSCOW = ZoneInfo("Europe/Moscow")


def _observation_time(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    return None


def _observed_members(value: object) -> list[dict[str, Any]] | None:
    if not isinstance(value, list) or not value:
        return None
    seen = set()
    for entry in value:
        if not isinstance(entry, dict):
            return None
        static_id, name, rank = entry.get("static_id"), entry.get("name"), entry.get("rank")
        if (not isinstance(static_id, str) or not STATIC_ID.fullmatch(static_id) or static_id in seen
                or not isinstance(name, str) or not name.strip() or type(entry.get("online")) is not bool
                or (rank is not None and not isinstance(rank, str))):
            return None
        seen.add(static_id)
    return value


def _gap_metadata(payload: Mapping[str, Any], observed_at: datetime) -> dict[str, str]:
    if "observation_kind" not in payload and "previous_observed_at" not in payload:
        return {}
    previous = _observation_time(payload.get("previous_observed_at"))
    if (payload.get("observation_kind") != NET_AFTER_GAP or previous is None
            or not MAX_SAMPLE_GAP < observed_at - previous <= MAX_NET_GAP):
        raise ValueError("invalid Majestic member observation window")
    return {"observation_kind": NET_AFTER_GAP, "previous_observed_at": previous.isoformat()}


def _presence_changes(previous: Mapping[str, Any], current: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        entry for entry in current
        if type(previous.get(entry["static_id"])) is bool
        and previous[entry["static_id"]] != entry["online"]
    ]


class MajesticPresenceStore:
    def __init__(self, database: Database, cipher: PersonalDataCipher, outbox: OutboxService) -> None:
        self.database = database
        self.cipher = cipher
        self.outbox = outbox

    async def _queue_changes(
        self, connection: Any, guild_id: int, channel_id: int | None, observed_text: str,
        changes: list[dict[str, Any]], interval: Mapping[str, str],
    ) -> None:
        for offset in range(0, len(changes), MAX_CHANGES_PER_MESSAGE):
            details = {"changes": changes[offset:offset + MAX_CHANGES_PER_MESSAGE]}
            await self.outbox.enqueue(
                MAJESTIC_PRESENCE_TOPIC, "majestic_members", str(guild_id),
                {
                    "guild_id": guild_id, "channel_id": channel_id, "observed_at": observed_text,
                    **interval, "details": self.cipher.encrypt_mapping(details).decode("ascii"),
                },
                dedupe_key=f"majestic-presence:{guild_id}:{observed_text}:{offset}",
                connection=connection,
            )

    async def observe(
        self, guild_id: int, snapshot: Mapping[str, Any], *, channel_id: int | None,
    ) -> int:
        if not isinstance(snapshot, Mapping) or snapshot.get("status") != "ready":
            return 0
        current = _observed_members(snapshot.get("members"))
        observed_at = _observation_time(snapshot.get("observed_at"))
        if current is None or observed_at is None:
            return 0
        observed_text = observed_at.isoformat()
        members = {entry["static_id"]: entry["online"] for entry in current}
        async with self.database.transaction() as connection:
            async with connection.execute(
                "SELECT observed_at, encrypted_members FROM majestic_presence_checkpoint WHERE guild_id=?",
                (guild_id,),
            ) as cursor:
                saved = await cursor.fetchone()
            changes = []
            interval = {}
            if saved is not None:
                previous_at = _observation_time(saved["observed_at"])
                if previous_at is None:
                    LOG.warning("Majestic presence checkpoint time is invalid; recording a new baseline")
                elif observed_at <= previous_at:
                    return 0
                elif observed_at - previous_at <= MAX_NET_GAP:
                    try:
                        previous = self.cipher.decrypt_mapping(saved["encrypted_members"])
                    except PersonalDataError:
                        LOG.warning("Majestic presence checkpoint is unreadable; recording a new baseline")
                    else:
                        changes = _presence_changes(previous, current)
                        if observed_at - previous_at > MAX_SAMPLE_GAP:
                            interval = {"observation_kind": NET_AFTER_GAP, "previous_observed_at": previous_at.isoformat()}
            await connection.execute(
                """
                INSERT INTO majestic_presence_checkpoint (guild_id, observed_at, encrypted_members) VALUES (?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE
                SET observed_at=excluded.observed_at, encrypted_members=excluded.encrypted_members
                """,
                (guild_id, observed_text, self.cipher.encrypt_mapping(members)),
            )
            await note_roster_absences(connection, guild_id, members, int(observed_at.timestamp()))
            await self._queue_changes(connection, guild_id, channel_id, observed_text, changes, interval)
        return len(changes)

    async def enqueue_verified_gap(
        self, guild_id: int, earlier: Mapping[str, Any], later: Mapping[str, Any], *, channel_id: int,
    ) -> int:
        """Queue a missing interval from two independently validated collector snapshots."""
        if (not isinstance(earlier, Mapping) or not isinstance(later, Mapping)
                or earlier.get("status") not in ("ready", "stale") or later.get("status") not in ("ready", "stale")
                or type(channel_id) is not int or channel_id <= 0):
            raise ValueError("complete verified Majestic observations required")
        previous_at = _observation_time(earlier.get("observed_at"))
        current_at = _observation_time(later.get("observed_at"))
        previous_members = _observed_members(earlier.get("members"))
        current_members = _observed_members(later.get("members"))
        now = datetime.now(UTC)
        if (previous_at is None or current_at is None or previous_members is None or current_members is None
                or not MAX_SAMPLE_GAP < current_at - previous_at <= MAX_NET_GAP
                or not timedelta() <= now - current_at <= NET_DELIVERY_LIFETIME):
            raise ValueError("invalid verified Majestic gap")
        previous = {entry["static_id"]: entry["online"] for entry in previous_members}
        if previous.keys() != {entry["static_id"] for entry in current_members}:
            raise ValueError("verified gap recovery requires unchanged Majestic membership")
        changes = _presence_changes(previous, current_members)
        if not changes:
            return 0
        observed_text = current_at.isoformat()
        interval = {"observation_kind": NET_AFTER_GAP, "previous_observed_at": previous_at.isoformat()}
        async with self.database.transaction() as connection:
            saved = await (await connection.execute(
                "SELECT observed_at FROM majestic_presence_checkpoint WHERE guild_id=?", (guild_id,),
            )).fetchone()
            checkpoint = _observation_time(saved["observed_at"]) if saved is not None else None
            if checkpoint is None or checkpoint < current_at:
                raise ValueError("verified gap is ahead of the current Majestic checkpoint")
            existing = await (await connection.execute(
                """
                SELECT 1
                FROM outbox
                WHERE topic=? AND aggregate_id=? AND (
                    NOT json_valid(payload_json) OR
                    CASE WHEN json_valid(payload_json) THEN
                        julianday(json_extract(payload_json,'$.observed_at')) IS NULL OR
                        julianday(json_extract(payload_json,'$.observed_at')) > julianday(?) AND
                        julianday(json_extract(payload_json,'$.observed_at')) <= julianday(?)
                    END
                )
                LIMIT 1
                """, (MAJESTIC_PRESENCE_TOPIC, str(guild_id), previous_at.isoformat(), observed_text),
            )).fetchone()
            if existing is not None:
                return 0
            await self._queue_changes(connection, guild_id, channel_id, observed_text, changes, interval)
        return len(changes)

    async def recent_changes(self, guild_id: int, current_ids: set[str]) -> list[dict[str, Any]]:
        if not current_ids:
            return []
        since = datetime.now(UTC) - RECENT_CHANGE_AGE
        rows = await self.database.fetchall(
            """
            SELECT payload_json FROM outbox
            WHERE topic=? AND aggregate_id=? AND created_at>=?
            ORDER BY created_at DESC, rowid DESC LIMIT ?
            """,
            (MAJESTIC_PRESENCE_TOPIC, str(guild_id), since.isoformat().replace("+00:00", "Z"), RECENT_CHANGE_LIMIT),
        )
        events = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
                if not isinstance(payload, dict) or payload.get("guild_id") != guild_id:
                    continue
                observed_at = _observation_time(payload.get("observed_at"))
                if observed_at is None or observed_at < since:
                    continue
                interval = _gap_metadata(payload, observed_at)
                changes = _observed_members(self.cipher.decrypt_mapping(payload["details"]).get("changes"))
            except (KeyError, TypeError, ValueError):
                continue
            for change in changes or ():
                if change["static_id"] in current_ids:
                    event = {
                        "observed_at": observed_at.isoformat(), "name": change["name"],
                        "static_id": change["static_id"], "online": change["online"],
                        **interval,
                    }
                    if rank := change.get("rank"):
                        event["rank"] = rank
                    events.append(event)
        return sorted(events, key=lambda event: event["observed_at"], reverse=True)[:RECENT_CHANGE_LIMIT]


class MajesticPresenceCog(commands.Cog):
    def __init__(self, bot: commands.Bot, settings: Settings, store: MajesticPresenceStore) -> None:
        self.bot = bot
        self.settings = settings
        self.store = store

    def _channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        channel_id = self.settings.majestic_presence_channel_id
        if not channel_id or guild.id != self.settings.guild_id or guild.me is None:
            return None
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.type != discord.ChannelType.text:
            return None
        family = guild.get_role(self.settings.member_role_id)
        if family is None or channel.permissions_for(guild.default_role).view_channel:
            return None
        family_permissions = channel.permissions_for(family)
        if not family_permissions.view_channel or not family_permissions.read_message_history or family_permissions.send_messages:
            return None
        bot_roles = {role.id for role in guild.me.roles if role.tags and role.tags.bot_id == guild.me.id}
        readers = {guild.me.id, family.id, self.settings.recruiter_role_id, *self.settings.leadership_role_ids,
                   *self.settings.superadmin_user_ids, *bot_roles}
        if any(overwrite.view_channel is True and target.id not in readers
               for target, overwrite in channel.overwrites.items()):
            return None
        bot_permissions = channel.permissions_for(guild.me)
        return channel if all((bot_permissions.view_channel, bot_permissions.send_messages,
                               bot_permissions.read_message_history, bot_permissions.embed_links)) else None

    async def cog_load(self) -> None:
        self.capture.start()

    async def cog_unload(self) -> None:
        self.capture.cancel()

    @tasks.loop(seconds=10)
    async def capture(self) -> None:
        guild = self.bot.get_guild(self.settings.guild_id)
        snapshot_path = self.settings.majestic_family_snapshot_path
        if guild is None or guild.unavailable or snapshot_path is None:
            return
        try:
            snapshot = await asyncio.to_thread(read_current_members, snapshot_path.with_name(MEMBERS_FILE_NAME))
            await self.store.observe(guild.id, snapshot, channel_id=self.settings.majestic_presence_channel_id)
        except (OSError, sqlite3.OperationalError, PersonalDataError):
            LOG.warning("Majestic member observation is unavailable")

    @capture.before_loop
    async def wait_for_discord(self) -> None:
        await self.bot.wait_until_ready()

    async def deliver_queued(
        self, guild: discord.Guild, payload: Mapping[str, Any], *, message_id: str, attempts: int,
    ) -> int:
        if payload.get("guild_id") != guild.id or not message_id:
            raise PermissionError("Majestic presence event has an invalid destination")
        destination = payload.get("channel_id")
        if destination is None or destination == self.settings.family_roster_channel_id:
            return 0
        observed_at = _observation_time(payload.get("observed_at"))
        if observed_at is None:
            raise ValueError("invalid Majestic member observation time")
        interval = _gap_metadata(payload, observed_at)
        lifetime = NET_DELIVERY_LIFETIME if interval else DELIVERY_LIFETIME
        if datetime.now(UTC) - observed_at > lifetime:
            return 0
        channel = self._channel(guild)
        if channel is None or guild.me is None or destination != channel.id:
            raise PermissionError("Majestic presence channel is unavailable")
        marker = audit_delivery_fragment(f"GOD_MAJESTIC_PRESENCE={message_id}")
        footer_url = f"{GOD_LOGO_URL}#{marker}"
        if attempts > 1:
            first_possible_delivery = observed_at
            if interval:
                queued_at = _observation_time(await self.store.database.fetchval(
                    "SELECT created_at FROM outbox WHERE message_id=? AND topic=?",
                    (message_id, MAJESTIC_PRESENCE_TOPIC),
                ))
                if queued_at is not None:
                    first_possible_delivery = max(observed_at, queued_at)
            scanned = 0
            async for previous in channel.history(limit=RETRY_HISTORY_LIMIT, after=first_possible_delivery - timedelta(minutes=1)):
                scanned += 1
                if previous.author.id == guild.me.id and any(
                    str(embed.footer.icon_url or "") == footer_url for embed in previous.embeds
                ):
                    return int(previous.id)
            if scanned == RETRY_HISTORY_LIMIT:
                raise RuntimeError("Majestic presence retry requires Discord history review")

        changes = _observed_members(self.store.cipher.decrypt_mapping(payload["details"]).get("changes"))
        if changes is None:
            raise ValueError("invalid Majestic member changes")
        window = ""
        if interval:
            earlier = datetime.fromisoformat(interval["previous_observed_at"]).astimezone(_MOSCOW)
            latest = observed_at.astimezone(_MOSCOW)
            window = f"Статус изменился между проверками {earlier:%d.%m.%Y %H:%M} и {latest:%d.%m.%Y %H:%M} МСК.\n\n"
        embeds = []
        for online, title, colour in ((True, "Вход в игру", JOIN_COLOUR), (False, "Выход из игры", EXIT_COLOUR)):
            lines = []
            for entry in changes:
                if entry["online"] == online:
                    name = " ".join(entry["name"].split())[:85]
                    name = discord.utils.escape_mentions(discord.utils.escape_markdown(name))
                    line = f"**{name}** · `#{entry['static_id']}`"
                    if rank := entry.get("rank"):
                        rank = discord.utils.escape_mentions(discord.utils.escape_markdown(rank))
                        line += f" · {rank}"
                    lines.append(line)
            if lines:
                if interval:
                    title = "Теперь в игре" if online else "Теперь вне игры"
                embed = discord.Embed(
                    title=title, description=window + "\n".join(lines), colour=colour,
                    timestamp=None if interval else observed_at,
                )
                embed.set_footer(text="Проверено в Majestic ID", icon_url=GOD_LOGO_URL if embeds else footer_url)
                embeds.append(embed)
        posted = await channel.send(embeds=embeds, nonce=marker[-24:], allowed_mentions=discord.AllowedMentions.none())
        return int(posted.id)
