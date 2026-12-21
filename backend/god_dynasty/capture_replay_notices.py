"""Private GOD replay notices. Receiving a notice does not grant web access."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import discord

from .capture_replays import REPLAY_ID, ReplayFeedbackUnavailable, _REVIEW_PRESENT, _stamp
from .db import Database
from .discord_access import KOLLER_ROLE_ID
from .discord_ui import BRAND_COLOUR
from .outbox import CAPTURE_REPLAY_NOTICE_TOPIC, OutboxMessage, OutboxService


_OVERDUE = timedelta(hours=12)
_INTERVAL = timedelta(days=1)
_PENDING = f"""
    FROM capture_replay_submissions r JOIN capture_replay_payloads p USING(replay_id)
    WHERE r.guild_id=? AND r.channel_id=? AND NOT {_REVIEW_PRESENT}
"""


class CaptureReplayNotices:
    def __init__(self, bot: Any, database: Database, outbox: OutboxService, *, clock=lambda: datetime.now(UTC)) -> None:
        self.bot = bot
        self.settings = bot.settings
        self.database = database
        self.outbox = outbox
        self.clock = clock
        self.guild_id = self.settings.guild_id
        self.channel_id = self.settings.capture_replays_channel_id
        self.since: datetime | None = None

    async def activate(self) -> None:
        if self.settings.shadow_mode or not self.settings.discord_enabled or not self.channel_id:
            return
        # A first history scan must never turn old messages into new arrivals.
        # A restart must still pick up posts submitted while the bot was offline.
        key = f"replay-notices-start:{self.guild_id}:{self.channel_id}"
        await self.database.execute(
            "INSERT OR IGNORE INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES (?,'{}',0,?)",
            (key, _stamp(self.clock())),
        )
        self.since = datetime.fromisoformat(await self.database.fetchval(
            "SELECT updated_at FROM service_settings WHERE setting_key=?", (key,),
        ))

    def _eligible(self, member: discord.Member) -> bool:
        return (
            not member.bot and member.guild.id == self.guild_id
            and any(role.id in {KOLLER_ROLE_ID, self.settings.leader_role_id, self.settings.deputy_role_id}
                    for role in member.roles)
        )

    async def _member(self, guild: discord.Guild, recipient: int) -> discord.Member | None:
        try:
            member = await guild.fetch_member(recipient)
        except discord.NotFound as error:
            if error.code in {10007, 10013}:
                return None
            raise
        return member if member.id == recipient and self._eligible(member) else None

    async def _pending(self, replay: str | None) -> tuple[int, str | None]:
        now = self.clock()
        scope = (self.guild_id, self.channel_id)
        if replay is not None:
            submitted = await self.database.fetchval(
                f"SELECT r.submitted_at {_PENDING} AND r.replay_id=? AND r.submitted_at>=? AND r.submitted_at>?",
                (*scope, replay, _stamp(self.since), _stamp(now - _OVERDUE)),
            )
            return int(submitted is not None), submitted
        row = await self.database.fetchone(
            f"SELECT count(*), min(r.submitted_at) {_PENDING} AND r.submitted_at<=?",
            (*scope, _stamp(now - _OVERDUE)),
        )
        return row[0], row[1]

    def _prefix(self, kind: str, recipient: int) -> str:
        return f"{kind}:{self.guild_id}:{self.channel_id}:{recipient}:"

    async def _queue(self, guild: discord.Guild, replay: str | None) -> int:
        if not guild.chunked:
            await guild.chunk(cache=True)
            if not guild.chunked:
                raise ConnectionError("Discord replay reviewer list is incomplete")
        targets = {member.id for member in guild.members if self._eligible(member)}
        now = self.clock()
        kind = "replay_alert" if replay else "replay_digest"
        key = replay or now.date().isoformat()
        count = 0
        async with self.database.transaction() as connection:
            for recipient in sorted(targets):
                prefix = self._prefix(kind, recipient)
                if not replay:
                    # Check elapsed time from actual delivery, including delayed jobs across midnight.
                    recent = await (await connection.execute(
                        """SELECT 1 FROM outbox WHERE dedupe_key GLOB ? AND (
                            status IN ('pending','processing') OR julianday(coalesce(sent_at,created_at))>julianday(?)
                        ) LIMIT 1""", (prefix + "*", _stamp(now - _INTERVAL)),
                    )).fetchone()
                    if recent:
                        continue
                await self.outbox.enqueue(
                    CAPTURE_REPLAY_NOTICE_TOPIC, kind, key,
                    {"guild_id": self.guild_id, "channel_id": self.channel_id, "recipient_id": recipient},
                    dedupe_key=prefix + key, connection=connection,
                )
                count += 1
        return count

    async def plan_digest(self, guild: discord.Guild) -> int:
        if (self.since is None or self.settings.shadow_mode or not self.settings.discord_enabled
                or guild.id != self.guild_id or guild.unavailable or self.clock() < self.since + _OVERDUE):
            return 0
        return await self._queue(guild, None) if (await self._pending(None))[0] else 0

    async def deliver(self, guild: discord.Guild, message: OutboxMessage) -> int:
        kind, key, payload = message.aggregate_type, message.aggregate_id, message.payload
        scope = {"guild_id": self.guild_id, "channel_id": self.channel_id}
        if (self.since is None or self.settings.shadow_mode or not self.settings.discord_enabled
                or guild.id != self.guild_id or guild.unavailable):
            raise ConnectionError("GOD replay notifications unavailable")
        if message.topic != CAPTURE_REPLAY_NOTICE_TOPIC:
            raise ValueError("invalid replay notice topic")
        if kind == "replay_new":
            if payload != scope or not REPLAY_ID.fullmatch(key) or message.dedupe_key != f"replay-new:{key}":
                raise ValueError("invalid replay intake notice")
            if (await self._pending(key))[0]:
                await self._queue(guild, key)
            return 0
        recipient = payload.get("recipient_id")
        if (type(recipient) is not int or recipient <= 0 or payload != {**scope, "recipient_id": recipient}
                or kind not in {"replay_alert", "replay_digest"}
                or message.dedupe_key != self._prefix(kind, recipient) + key
                or (kind == "replay_alert" and not REPLAY_ID.fullmatch(key))
                or (kind == "replay_digest" and datetime.strptime(key, "%Y-%m-%d").date() > self.clock().date())):
            raise ValueError("invalid replay notice recipient or binding")
        replay = key if kind == "replay_alert" else None
        if not (await self._pending(replay))[0]:
            return 0
        member = await self._member(guild, recipient)
        if member is None:
            return 0
        try:
            channel = await member.create_dm()
            if channel.recipient is None or channel.recipient.id != recipient:
                raise PermissionError("Discord did not confirm the replay notice recipient")
            token = hashlib.sha256(message.dedupe_key.encode()).hexdigest()[:24]
            marker = f"GOD:replay-notice:{token}"
            if message.attempts > 1:
                created = await self.database.fetchval("SELECT created_at FROM outbox WHERE message_id=?", (message.message_id,))
                async for prior in channel.history(limit=None, after=datetime.fromisoformat(created) - timedelta(minutes=1)):
                    if prior.author.id == self.bot.user.id and any(embed.footer.text == marker for embed in prior.embeds):
                        return prior.id
            member = await self._member(guild, recipient)
            count, oldest = await self._pending(replay)
            if member is None or not count or not oldest:
                return 0
            embed = discord.Embed(colour=BRAND_COLOUR)
            when = discord.utils.format_dt(datetime.fromisoformat(oldest), style="R")
            if replay:
                embed.title = "Новый откат с капта"
                embed.description = f"Поступил на проверку {when}."
            else:
                embed.title = "Откаты ждут проверки"
                embed.description = f"В очереди 12 часов и дольше — **{count}**.\nСамый ранний откат поступил {when}."
            view = None
            roles = {role.id for role in member.roles}
            if KOLLER_ROLE_ID in roles or roles & (self.settings.staff_role_ids | self.settings.tech_support_agent_role_ids):
                path = "/staff/capture-replays" + (f"?replay={replay}" if replay else "")
                view = discord.ui.View(timeout=None)
                view.add_item(discord.ui.Button(
                    label="Открыть откат" if replay else "Открыть очередь", url=self.bot._site_url(path),
                ))
            else:
                embed.description += "\n\nДоступ к разбору есть у проверяющих GOD."
            embed.set_footer(text=marker)
            sent = await channel.send(embed=embed, view=view, nonce=token, allowed_mentions=discord.AllowedMentions.none())
            return sent.id
        except discord.Forbidden as error:
            if error.code in {50007, 50278}:
                raise ReplayFeedbackUnavailable("Discord не разрешил отправить личное сообщение.") from error
            raise
