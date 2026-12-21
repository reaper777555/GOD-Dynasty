"""Send the configured GOD administrator private notices for human role grants."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

from .db import Database
from .discord_access import discard_missing_dm
from .outbox import MANUAL_ROLE_GRANT_TOPIC, OutboxMessage, OutboxService


LOG = logging.getLogger(__name__)
_ACTION = discord.AuditLogAction.member_role_update
_AGGREGATE = "manual_role_grant"
_MOSCOW = ZoneInfo("Europe/Moscow")
_NO_MENTIONS = discord.AllowedMentions.none()


class ManualRoleGrantDeliveryUnavailable(ConnectionError):
    """The configured recipient's private notice needs another attempt."""


def _positive_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**64


def _cursor(value: str) -> int:
    cursor = json.loads(value)
    if not _positive_id(cursor):
        raise ValueError("invalid manual role audit cursor")
    return cursor


def _dedupe_key(guild_id: int, audit_id: int) -> str:
    return f"{MANUAL_ROLE_GRANT_TOPIC}:{guild_id}:{audit_id}"


def _display_name(account: object) -> str | None:
    value = getattr(account, "display_name", None) or getattr(account, "name", None)
    return value.strip()[:100] or None if isinstance(value, str) else None


def _escape_label(value: str) -> str:
    return discord.utils.escape_markdown(discord.utils.escape_mentions(value), ignore_links=False)


class ManualRoleGrantNotices(commands.Cog):
    def __init__(
        self, bot: commands.Bot, *, guild_id: int, recipient_id: int, database: Database, outbox: OutboxService,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.bot = bot
        self.guild_id = guild_id
        self.recipient_id = recipient_id
        self.database = database
        self.outbox = outbox
        self.clock = clock
        self.cursor_key = f"discord.manual_role_grant.cursor:{guild_id}"

    async def cog_load(self) -> None:
        self.poll.start()

    async def cog_unload(self) -> None:
        self.poll.cancel()

    @tasks.loop(seconds=25)
    async def poll(self) -> None:
        try:
            async with asyncio.timeout(22):
                await self.poll_once()
        except (discord.HTTPException, OSError, sqlite3.Error, TimeoutError, ValueError) as error:
            LOG.warning("GOD manual role audit scan deferred (%s)", type(error).__name__)

    @poll.before_loop
    async def wait_for_discord(self) -> None:
        await self.bot.wait_until_ready()

    async def _starting_cursor(self) -> int:
        saved = await self.database.fetchval(
            "SELECT value_json FROM service_settings WHERE setting_key=?", (self.cursor_key,),
        )
        if saved is not None:
            return _cursor(saved)
        now = self.clock()
        await self.database.execute(
            """INSERT OR IGNORE INTO service_settings(setting_key,value_json,updated_by,updated_at)
               VALUES (?,?,0,?)""",
            (self.cursor_key, json.dumps(discord.utils.time_snowflake(now, high=True)), now.isoformat()),
        )
        return _cursor(await self.database.fetchval(
            "SELECT value_json FROM service_settings WHERE setting_key=?", (self.cursor_key,),
        ))

    async def _human_grant(self, entry: discord.AuditLogEntry) -> dict | None:
        target = entry.target
        actor_id, target_id = entry.user_id, getattr(target, "id", None)
        roles = {
            role.id: role.name for role in getattr(entry.after, "roles", ())
            if _positive_id(getattr(role, "id", None)) and role.id != self.guild_id
            and isinstance(getattr(role, "name", None), str) and role.name.strip()
        }
        if not roles or not _positive_id(actor_id) or not _positive_id(target_id):
            return None
        actor = entry.user
        if actor is None or actor.id != actor_id or type(getattr(actor, "bot", None)) is not bool:
            try:
                actor = await self.bot.fetch_user(actor_id)
            except discord.NotFound as error:
                if error.code != 10013:  # Unknown User
                    raise
                LOG.warning("GOD manual role audit actor unavailable for entry %s", entry.id)
                return None
        if actor.id != actor_id or type(getattr(actor, "bot", None)) is not bool:
            raise ValueError("Discord did not confirm the role audit actor")
        if actor.bot:
            return None
        return {
            "guild_id": self.guild_id, "recipient_id": self.recipient_id,
            "actor_id": actor_id, "target_id": target_id,
            "actor_name": _display_name(actor), "target_name": _display_name(target),
            "roles": [{"id": role_id, "name": name} for role_id, name in sorted(roles.items())],
        }

    async def poll_once(self) -> int:
        guild = self.bot.get_guild(self.guild_id)
        if (guild is None or guild.id != self.guild_id or guild.unavailable or guild.me is None
                or not guild.me.guild_permissions.view_audit_log):
            return 0
        after = await self._starting_cursor()
        entries = [
            entry async for entry in guild.audit_logs(
                action=_ACTION, after=discord.Object(id=after), oldest_first=True, limit=100,
            )
            if _positive_id(entry.id) and entry.id > after and entry.guild.id == self.guild_id
            and entry.action == _ACTION
        ]
        if not entries:
            return 0
        grants = [(entry.id, await self._human_grant(entry)) for entry in sorted(entries, key=lambda row: row.id)]
        noticed = 0
        async with self.database.transaction() as connection:
            async with connection.execute(
                "SELECT value_json FROM service_settings WHERE setting_key=?", (self.cursor_key,),
            ) as query:
                checkpoint = _cursor((await query.fetchone())[0])
            for audit_id, grant in grants:
                if audit_id <= checkpoint:
                    continue
                if grant is not None:
                    await self.outbox.enqueue(
                        MANUAL_ROLE_GRANT_TOPIC, _AGGREGATE, str(audit_id), grant,
                        dedupe_key=_dedupe_key(self.guild_id, audit_id), connection=connection,
                    )
                    noticed += 1
                checkpoint = audit_id
            if checkpoint > after:
                await connection.execute(
                    "UPDATE service_settings SET value_json=?,updated_at=? WHERE setting_key=?",
                    (json.dumps(checkpoint), self.clock().isoformat(), self.cursor_key),
                )
        return noticed

    async def deliver(self, guild: discord.Guild, message: OutboxMessage) -> int:
        payload = message.payload
        if (guild.id != self.guild_id or message.topic != MANUAL_ROLE_GRANT_TOPIC
                or message.aggregate_type != _AGGREGATE
                or set(payload) != {"guild_id", "recipient_id", "actor_id", "target_id", "actor_name", "target_name", "roles"}
                or payload["guild_id"] != self.guild_id or payload["recipient_id"] != self.recipient_id
                or not _positive_id(payload["actor_id"]) or not _positive_id(payload["target_id"])
                or any(payload[key] is not None and not isinstance(payload[key], str)
                       for key in ("actor_name", "target_name"))):
            raise ValueError("invalid GOD manual role grant notice scope")
        try:
            audit_id = int(message.aggregate_id)
        except (TypeError, ValueError) as error:
            raise ValueError("invalid GOD manual role audit event") from error
        if (not _positive_id(audit_id) or message.aggregate_id != str(audit_id)
                or message.dedupe_key != _dedupe_key(self.guild_id, audit_id)):
            raise ValueError("invalid GOD manual role grant notice binding")
        roles = payload["roles"]
        if not isinstance(roles, list) or not roles or any(
            not isinstance(role, dict) or set(role) != {"id", "name"}
            or not _positive_id(role["id"]) or not isinstance(role["name"], str) or not role["name"].strip()
            for role in roles
        ):
            raise ValueError("invalid GOD manual role grant changes")

        timestamp = discord.utils.snowflake_time(audit_id)
        footer = f"GOD · Запись журнала {audit_id} [{self.guild_id}]"
        card = discord.Embed(title="Ручная выдача ролей · GOD", colour=discord.Colour.blue(), timestamp=timestamp)
        for label, key in (("Кто выдал", "actor"), ("Кому", "target")):
            account_id, name = payload[f"{key}_id"], payload[f"{key}_name"]
            details = f"<@{account_id}> · `{account_id}`"
            if name:
                details = f"{_escape_label(name[:100])}\n{details}"
            card.add_field(name=label, value=details, inline=False)
        card.add_field(name="Когда", value=timestamp.astimezone(_MOSCOW).strftime("%d.%m.%Y %H:%M:%S МСК"))
        role_lines = "\n".join(f"{_escape_label(role['name'])} · `{role['id']}`" for role in roles)
        attach_roles = len(role_lines) > 1024
        if attach_roles:
            card.add_field(name="Роли", value=f"{len(roles)} · полный список в файле", inline=False)
        else:
            card.add_field(name="Роли", value=role_lines, inline=False)
        card.set_footer(text=footer)

        recipient = channel = None
        try:
            async with asyncio.timeout(30):
                recipient = await guild.fetch_member(self.recipient_id)
                if recipient.id != self.recipient_id or recipient.bot:
                    raise ManualRoleGrantDeliveryUnavailable("Discord did not confirm the GOD notice recipient")
                channel = await recipient.create_dm()
                if message.attempts > 1:
                    existing = await self.bot._find_marker_message(channel, footer, bot_authored=True, history_limit=100)
                    if existing is not None:
                        return int(existing.id)
                attachments = {}
                if attach_roles:
                    role_file = "\n".join(f"{role['name']} ({role['id']})" for role in roles)
                    attachments["file"] = discord.File(io.BytesIO(role_file.encode("utf-8")), filename="roles.txt")
                sent = await channel.send(
                    embed=card, allowed_mentions=_NO_MENTIONS,
                    nonce=sha256(message.dedupe_key.encode()).hexdigest()[:24], **attachments,
                )
        except discord.HTTPException as error:
            discard_missing_dm(recipient, channel, error)
            raise ManualRoleGrantDeliveryUnavailable(f"Discord role grant DM unavailable ({error.code})") from error
        return int(sent.id)
