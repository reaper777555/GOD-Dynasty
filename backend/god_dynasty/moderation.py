from __future__ import annotations

import asyncio
import errno
import logging
import os
import re
import sqlite3
import unicodedata
from base64 import urlsafe_b64encode
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

import discord

from .db import Database, retry_sqlite_lock, sqlite_lock_contention
from .moderation_receipts import InvalidModerationReceipt, ModerationReceiptSpool, StoredActionReceipt


LOG = logging.getLogger(__name__)
MESSAGE_LINK = re.compile(r"https://discord\.com/channels/(\d{17,20})/(\d{17,20})/(\d{17,20})/?\Z")
ACTION_LABELS = {
    "warn": "Отправить замечание", "dismiss": "Закрыть без мер", "delete": "Удалить сообщение",
    "timeout": "Тайм-аут", "kick": "Кик", "ban": "Бан", "unban": "Снять бан",
}
ACTION_PERMISSIONS = {
    "warn": "manage_messages", "dismiss": "manage_messages", "delete": "manage_messages",
    "timeout": "moderate_members", "kick": "kick_members", "ban": "ban_members",
}
ACTION_EVENTS = {
    "warn": "moderation_warned", "dismiss": "moderation_dismissed", "delete": "moderation_deleted",
    "timeout": "moderation_timeout", "kick": "moderation_kick", "ban": "moderation_ban",
    "unban": "moderation_unban",
}
NO_MENTIONS = discord.AllowedMentions.none()
RESOLVED_BAN_CASES = """
    SELECT c.*, a.actor_id AS ban_actor_id, a.created_at AS ban_started_at, a.finished_at AS ban_finished_at
    FROM god_moderation_cases AS c JOIN god_moderation_actions AS a ON a.action_id=(
        SELECT action_id FROM god_moderation_actions WHERE case_id=c.case_id
        ORDER BY created_at DESC, action_id DESC LIMIT 1
    )
    WHERE c.guild_id=? AND c.state='resolved' AND a.action='ban' AND a.result='sent' AND a.finished_at IS NOT NULL
"""
_PENDING_ACTIONS = """
    SELECT c.*, a.action_id, a.action, a.actor_id, a.duration_seconds, a.created_at AS action_started_at
    FROM god_moderation_cases AS c JOIN god_moderation_actions AS a ON a.case_id=c.case_id
    WHERE c.guild_id=? AND c.state='executing' AND c.updated_at=a.created_at
      AND a.result='pending' AND a.finished_at IS NULL
"""
BAN_AUDIT_LIMIT = 100
BAN_AUDIT_CLOCK_MARGIN = timedelta(seconds=5)
_RECEIPT_RETRY_DELAYS = (0.05, 0.20)
_RECEIPT_RETRY_MIN_SECONDS = 5
_RECEIPT_RETRY_MAX_SECONDS = 60
_OUTCOME_STATES = {"sent": "resolved", "failed": "open", "uncertain": "review"}
BAN_REVIEW_TEXT = {
    "confirmed": "Текущий бан и запись в журнале Discord совпадают с этим случаем GOD.",
    "missing": "Discord не показывает действующий бан участника.",
    "different": "Текущий бан или последнее решение в журнале Discord отличается от этого случая.",
    "unconfirmed": "Данных Discord недостаточно, чтобы подтвердить связь текущего бана с этим случаем.",
}
MessageChannel = discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread
QUOTED_TEXT = re.compile(r"```[\s\S]*?(?:```|$)|`[^`\n]+`|^\s*>.*$", re.MULTILINE)
PROFANITY = re.compile(
    r"(?<![\w])(?:бля(?:дь|ть|ди)|хуй|хуя|хую|хуём|хуем|хуёвый|хуевый|нахуй|похуй|охуел[аи]?|"
    r"пизд(?:а|ы|у|е|ой|ец|ёж|еж)|еб(?:ать|ал[аи]?|аный|аная|аные|анные)|"
    r"ёб(?:аный|аная|аные|анные|нул[аи]?)|сука|суки|мудак|мудаки|уёбок|уебок)(?![\w])",
    re.IGNORECASE,
)


def _discord_case_reason(case_id: str, actor_id: int) -> str:
    return f"GOD case {case_id}, moderator {actor_id}"


def _receipt_database_unavailable(error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    return sqlite_lock_contention(error) or code is not None and code & 0xFF in {sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL}


class _ModerationReceiptUnavailable(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Case:
    case_id: str
    subject_id: int
    channel_id: int
    message_id: int | None
    rule_id: int | None
    trigger_kind: str
    state: str
    notice: str

    @classmethod
    def from_row(cls, row: Any) -> Case:
        return cls(**{field: row[field] for field in cls.__dataclass_fields__})

    def jump_url(self, guild_id: int) -> str | None:
        if self.message_id:
            return f"https://discord.com/channels/{guild_id}/{self.channel_id}/{self.message_id}"
        return None


@dataclass(frozen=True, slots=True)
class ActionReceipt:
    case: Case
    action_id: str
    action: str
    actor_id: int
    result: str
    duration: int | None
    started: datetime
    finished: datetime


class ModerationDesk:
    def __init__(self, bot, database: Database, timeline, *, staff_channel_id: int,
                 watched_channels: frozenset[int], rule_ids: frozenset[int], model=None,
                 warn_on_text: bool = False, watch_all_channels: bool = False) -> None:
        self.bot = bot
        self.db = database
        self.timeline = timeline
        self.guild_id = int(bot.settings.guild_id)
        self.staff_channel_id = staff_channel_id
        self.watched_channels = watched_channels
        self.watch_all_channels = watch_all_channels
        self.rule_ids = rule_ids
        self.model = model
        self.warn_on_text = warn_on_text
        self._bursts: OrderedDict[tuple[int, int], deque[tuple[float, int]]] = OrderedDict()
        self._thread_checks = asyncio.Semaphore(4)
        self._pending_receipts: dict[str, ActionReceipt] = {}
        self._unread_receipts: set[str] = set()
        self._receipt_task: asyncio.Task[None] | None = None
        self._closing = False
        self._receipt_spool = ModerationReceiptSpool(Path(database.path)) if os.name == "posix" else None

    async def _find(self, case_id: str) -> Case | None:
        row = await self.db.fetchone(
            "SELECT * FROM god_moderation_cases WHERE guild_id = ? AND case_id = ?",
            (self.guild_id, case_id),
        )
        return Case.from_row(row) if row is not None else None

    async def _create(self, *, key: str, subject_id: int, channel_id: int, message_id: int | None,
                      rule_id: int | None, kind: str, notice: str, time: datetime,
                      actor_id: int | None = None) -> tuple[Case, bool]:
        stamp = time.isoformat()
        async with self.db.transaction() as conn:
            if notice == "pending":
                previous = await (await conn.execute(
                    """SELECT 1 FROM god_moderation_cases WHERE guild_id=? AND subject_id=?
                       AND notice IN ('pending','sent','unavailable','uncertain') AND created_at>=? LIMIT 1""",
                    (self.guild_id, subject_id, (time - timedelta(minutes=10)).isoformat()),
                )).fetchone()
                if previous is not None:
                    notice = "cooldown"
            result = await conn.execute(
                """INSERT INTO god_moderation_cases (case_id,guild_id,source_key,subject_id,channel_id,
                   message_id,rule_id,trigger_kind,state,notice,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,'open',?,?,?) ON CONFLICT(guild_id,source_key) DO NOTHING""",
                (uuid4().hex, self.guild_id, key, subject_id, channel_id, message_id, rule_id,
                 kind, notice, stamp, stamp),
            )
            row = await (await conn.execute(
                "SELECT * FROM god_moderation_cases WHERE guild_id=? AND source_key=?", (self.guild_id, key),
            )).fetchone()
            case = Case.from_row(row)
            if result.rowcount:
                await self._event(case, event_id=case.case_id, kind="moderation_flagged", time=time,
                                  actor_id=actor_id, connection=conn)
        return case, bool(result.rowcount)

    async def _event(self, case: Case, *, event_id: str, kind: str, time: datetime,
                     actor_id: int | None = None, result: str | None = None,
                     duration: int | None = None, connection=None) -> None:
        facts: dict[str, Any] = {"case_id": case.case_id}
        if case.rule_id:
            facts["rule_id"] = case.rule_id
        if result is not None:
            facts["result"] = result
        if duration is not None:
            facts["duration_seconds"] = duration
        await self.timeline.record(
            guild_id=self.guild_id, source="moderation", source_id=event_id, kind=kind,
            occurred_at=time, actor_user_id=actor_id, subject_user_id=case.subject_id,
            channel_id=case.channel_id, reference_id=case.message_id, facts=facts, connection=connection,
        )

    def _in_scope(self, channel_id: int | None) -> bool:
        return channel_id is not None and (self.watch_all_channels or channel_id in self.watched_channels)

    @staticmethod
    def _visible_to_bot(guild: discord.Guild, channel: Any) -> bool:
        bot_member = guild.me
        if bot_member is None or not isinstance(channel, MessageChannel):
            return False
        if isinstance(channel, discord.Thread) and channel.parent is None:
            return False
        permissions = channel.permissions_for(bot_member)
        if not permissions.view_channel:
            return False
        if isinstance(channel, discord.Thread) and channel.is_private():
            return channel.me is not None or permissions.manage_threads
        return True

    async def on_automod(self, action: discord.AutoModAction) -> None:
        if (self.bot.diagnostic_only or action.guild_id != self.guild_id
                or action.rule_id not in self.rule_ids or not self._in_scope(action.channel_id)):
            return
        kind = action.action.type
        if kind not in {discord.AutoModRuleActionType.block_message, discord.AutoModRuleActionType.send_alert_message}:
            return
        guild = self.bot.get_guild(self.guild_id)
        if guild is None or not self._visible_to_bot(guild, guild.get_channel_or_thread(action.channel_id)):
            return
        if action.member is not None and action.member.bot:
            return
        now = datetime.now(UTC)
        target = action.message_id or action.alert_system_message_id
        # A blocked message has no Discord message ID. Coalesce identical receipts
        # in a short interval rather than inventing distinct warnings from replays.
        key = (f"automod:{action.rule_id}:{target}" if target else
               f"block:{action.rule_id}:{action.channel_id}:{action.user_id}:{int(now.timestamp()) // 15}")
        blocked = kind is discord.AutoModRuleActionType.block_message
        case, inserted = await self._create(
            key=key, subject_id=action.user_id, channel_id=action.channel_id,
            message_id=action.message_id, rule_id=action.rule_id,
            kind="automod", notice="discord" if blocked else "pending", time=now,
        )
        if inserted and case.notice == "pending":
            await self._send_notice(case, guild)

    async def on_message(self, message: discord.Message) -> bool:
        if (not self.warn_on_text or self.bot.diagnostic_only or message.guild is None
                or message.guild.id != self.guild_id or not self._in_scope(message.channel.id)
                or message.author.bot or message.webhook_id is not None):
            return False
        if datetime.now(UTC) - message.created_at > timedelta(minutes=1):
            return False
        if not self._visible_to_bot(message.guild, message.channel):
            return False
        text = unicodedata.normalize("NFKC", message.content)
        profanity = bool(PROFANITY.search(QUOTED_TEXT.sub(" ", text)))
        flood = self._flood(message.channel.id, message.author.id, message.id)
        if not profanity and not flood:
            return False
        case, inserted = await self._create(
            key=f"text:{message.id}", subject_id=message.author.id, channel_id=message.channel.id,
            message_id=message.id, rule_id=None, kind="profanity" if profanity else "flood",
            notice="pending", time=message.created_at,
        )
        if inserted and case.notice == "pending":
            await self._send_notice(case, message.guild)
        return True

    def _flood(self, channel_id: int, author_id: int, message_id: int) -> bool:
        now = monotonic()
        key = (channel_id, author_id)
        bucket = self._bursts.setdefault(key, deque(maxlen=8))
        self._bursts.move_to_end(key)
        if len(self._bursts) > 2048:
            self._bursts.popitem(last=False)
        while bucket and now - bucket[0][0] > 8:
            bucket.popleft()
        if any(prior == message_id for _, prior in bucket):
            return False
        bucket.append((now, message_id))
        return len(bucket) == 7

    async def _send_notice(self, case: Case, guild: discord.Guild) -> None:
        try:
            member = await guild.fetch_member(case.subject_id)
            advice = ("Пожалуйста, объединяйте частые сообщения в одно."
                      if case.trigger_kind == "flood" else "Пожалуйста, общайтесь без мата и оскорблений.")
            await member.send(f"Замечание от GOD Dynasty. {advice}", allowed_mentions=NO_MENTIONS)
            outcome = "sent"
        except discord.Forbidden:
            outcome = "unavailable"
        except (discord.HTTPException, OSError, TimeoutError):
            outcome = "uncertain"
        async with self.db.transaction() as conn:
            await conn.execute("UPDATE god_moderation_cases SET notice=? WHERE case_id=?", (outcome, case.case_id))
            if outcome == "sent":
                await self._event(case, event_id=f"{case.case_id}-notice", kind="moderation_warned",
                                  time=datetime.now(UTC), connection=conn)

    async def _staff(self, interaction: discord.Interaction) -> discord.Member | None:
        if (self.bot.diagnostic_only or interaction.guild is None or interaction.guild.id != self.guild_id
                or interaction.channel_id != self.staff_channel_id):
            return None
        try:
            member = await interaction.guild.fetch_member(interaction.user.id)
        except discord.HTTPException:
            return None
        if not self.bot.access.is_leadership(member) or not interaction.channel.permissions_for(member).view_channel:
            return None
        return member

    async def _source(self, guild: discord.Guild, actor: discord.Member,
                      channel_id: int) -> MessageChannel | None:
        if guild.id != self.guild_id or not self._in_scope(channel_id):
            return None
        source = guild.get_channel_or_thread(channel_id)
        if not self._visible_to_bot(guild, source):
            return None
        permissions = source.permissions_for(actor)
        if not permissions.view_channel or not permissions.read_message_history:
            return None
        if isinstance(source, discord.Thread) and source.is_private():
            # The parent ACL cannot establish a staff member's private thread membership.
            try:
                async with asyncio.timeout(3), self._thread_checks:
                    membership = await source.fetch_member(actor.id)
            except (discord.HTTPException, OSError, TimeoutError):
                return None
            if membership.id != actor.id:
                return None
        return source

    async def can_review_channel(self, guild: discord.Guild, actor: discord.Member, channel_id: int) -> bool:
        return await self._source(guild, actor, channel_id) is not None

    async def _reviewable_channels(self, guild: discord.Guild, actor: discord.Member, rows: list[Any]) -> set[int]:
        channel_ids = tuple(dict.fromkeys(row["channel_id"] for row in rows))
        visible = await asyncio.gather(*(self.can_review_channel(guild, actor, cid) for cid in channel_ids))
        return {channel_id for channel_id, allowed in zip(channel_ids, visible) if allowed}

    async def open(self, interaction: discord.Interaction, *, ban_history: bool = False) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        actor = await self._staff(interaction)
        if actor is None or (ban_history and not actor.guild_permissions.ban_members):
            await interaction.followup.send("Раздел недоступен.", ephemeral=True)
            return
        if ban_history:
            rows = await self.db.fetchall(RESOLVED_BAN_CASES + " ORDER BY c.updated_at DESC LIMIT 50", (self.guild_id,))
        else:
            rows = await self.db.fetchall(
                """SELECT * FROM god_moderation_cases WHERE guild_id = ? AND state IN ('open','review','executing')
                   ORDER BY updated_at DESC LIMIT 50""", (self.guild_id,),
            )
        reviewable = await self._reviewable_channels(interaction.guild, actor, rows)
        cases = [Case.from_row(row) for row in rows if row["channel_id"] in reviewable][:15]
        view = ModerationQueue(self, actor.id, cases, ban_history=ban_history, can_review_bans=actor.guild_permissions.ban_members)
        empty = "Нет завершённых случаев с баном в доступных каналах." if ban_history else "Нет открытых случаев в доступных каналах."
        embed = discord.Embed(title="Баны GOD" if ban_history else "Модерация GOD",
                              description="Откройте случай из списка." if cases else empty)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True, allowed_mentions=NO_MENTIONS)

    async def _current_ban_status(self, guild: discord.Guild, case: Case, decision: Any) -> str:
        if guild.id != self.guild_id or self.bot.user is None:
            return "unconfirmed"
        reason = _discord_case_reason(case.case_id, decision["ban_actor_id"])
        try:
            async with asyncio.timeout(8):
                try:
                    current = await guild.fetch_ban(discord.Object(case.subject_id))
                except discord.NotFound as exc:
                    return "missing" if exc.code == 10026 else "unconfirmed"
                if current.user.id != case.subject_id or current.reason != reason:
                    return "different"
                issued = await anext((
                    entry async for entry in guild.audit_logs(limit=BAN_AUDIT_LIMIT, action=discord.AuditLogAction.ban)
                    if getattr(entry.target, "id", None) == case.subject_id
                ), None)
                if issued is None:
                    return "unconfirmed"
                started = datetime.fromisoformat(decision["ban_started_at"])
                finished = datetime.fromisoformat(decision["ban_finished_at"])
                if started.utcoffset() is None or finished.utcoffset() is None or finished < started:
                    return "unconfirmed"
                if (issued.user_id != self.bot.user.id or issued.reason != reason
                        or not started - BAN_AUDIT_CLOCK_MARGIN <= issued.created_at <= finished + BAN_AUDIT_CLOCK_MARGIN):
                    return "different"
                count = 0
                async for entry in guild.audit_logs(limit=BAN_AUDIT_LIMIT, action=discord.AuditLogAction.unban, after=issued):
                    count += 1
                    if getattr(entry.target, "id", None) == case.subject_id:
                        return "different"
                return "confirmed" if count < BAN_AUDIT_LIMIT else "unconfirmed"
        except (discord.HTTPException, OSError, TimeoutError, TypeError, ValueError):
            return "unconfirmed"

    async def open_case(self, interaction: discord.Interaction, case_id: str) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        actor = await self._staff(interaction)
        case = await self._find(case_id) if actor else None
        if case is None or not await self.can_review_channel(interaction.guild, actor, case.channel_id):
            await interaction.followup.send("Случай недоступен.", ephemeral=True)
            return
        decision = None
        if case.state == "resolved":
            decision = await self.db.fetchone(RESOLVED_BAN_CASES + " AND c.case_id=?", (self.guild_id, case.case_id))
            if decision and not actor.guild_permissions.ban_members:
                await interaction.followup.send("Случай недоступен.", ephemeral=True)
                return
        notices = {"discord": "Замечание показал Discord", "sent": "Замечание отправлено в личку",
                   "unavailable": "Личное сообщение недоступно", "uncertain": "Доставка не подтверждена",
                   "pending": "Доставка не подтверждена", "none": "Ручная проверка",
                   "cooldown": "Повтор после недавнего замечания"}
        embed = discord.Embed(title="Случай модерации", description=notices[case.notice])
        embed.add_field(name="Участник", value=f"<@{case.subject_id}>")
        embed.add_field(name="Канал", value=f"<#{case.channel_id}>")
        if case.state in {"review", "executing"}:
            embed.add_field(name="Действие", value="Сверьте результат в журнале Discord.", inline=False)
        if decision:
            status = await self._current_ban_status(interaction.guild, case, decision)
            description = BAN_REVIEW_TEXT[status]
            if status != "missing":
                description += " Снятие бана выполняется в настройках сервера Discord после сверки."
            embed.add_field(name="Сверка бана", value=description, inline=False)
        await interaction.followup.send(embed=embed, view=CaseView(self, actor.id, case), ephemeral=True,
                                        allowed_mentions=NO_MENTIONS)

    async def analyze(self, interaction: discord.Interaction, case_id: str) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        actor = await self._staff(interaction)
        case = await self._find(case_id) if actor else None
        if case is None or not await self.can_review_channel(interaction.guild, actor, case.channel_id):
            await interaction.followup.send("Случай недоступен.", ephemeral=True)
            return
        yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        rows = await self.db.fetchall(
            "SELECT channel_id FROM god_moderation_cases WHERE guild_id=? AND subject_id=? AND created_at>=?",
            (self.guild_id, case.subject_id, yesterday),
        )
        reviewable = await self._reviewable_channels(interaction.guild, actor, rows)
        count = sum(row["channel_id"] in reviewable for row in rows)
        basis = {"automod": "Сработало правило Discord", "profanity": "Сработал словарь брани GOD",
                 "flood": "Зафиксирована короткая серия сообщений", "reported": "Модератор добавил ссылку на сообщение"}[case.trigger_kind]
        embed = discord.Embed(title="Разбор случая", description=f"{basis}. Доступных записей за 24 часа: **{count}**.")
        advice = "Откройте исходное сообщение, проверьте правило и контекст. Свяжите повторные случаи при проверке."
        if self.model is not None:
            guidance = await self.model.generate(
                "Ты помощник модератора GOD. Пиши по-русски. У тебя только метаданные. "
                "Дай один шаг проверки. Предположения обозначай явно. Решение принимает модератор.",
                f"Источник: {basis}. Доступных записей за 24 часа: {count}. Текст сообщения в анализ не передан.",
            )
            if guidance:
                advice = guidance[:700]
        embed.add_field(name="Что проверить", value=advice, inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True, allowed_mentions=NO_MENTIONS)

    async def report(self, interaction: discord.Interaction, link: str) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        actor = await self._staff(interaction)
        match = MESSAGE_LINK.fullmatch(link.strip())
        if actor is None or match is None or int(match[1]) != self.guild_id:
            await interaction.followup.send("Нужна ссылка на сообщение из канала GOD с включённой модерацией.", ephemeral=True)
            return
        channel_id, message_id = int(match[2]), int(match[3])
        source = await self._source(interaction.guild, actor, channel_id)
        if source is None:
            await interaction.followup.send("Сообщение недоступно.", ephemeral=True)
            return
        try:
            message = await source.fetch_message(message_id)
        except discord.HTTPException:
            await interaction.followup.send("Сообщение недоступно.", ephemeral=True)
            return
        if message.author.bot or message.webhook_id is not None:
            await interaction.followup.send("Сообщения ботов и вебхуков не принимаются в очередь.", ephemeral=True)
            return
        now = datetime.now(UTC)
        await self._create(key=f"manual:{message_id}", subject_id=message.author.id,
                           channel_id=channel_id, message_id=message_id, rule_id=None,
                           kind="reported", notice="none", time=now, actor_id=actor.id)
        await interaction.followup.send("Случай в очереди модерации.", ephemeral=True)

    async def act(self, interaction: discord.Interaction, case_id: str, action: str, reason: str,
                  duration: int | None) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        actor = await self._staff(interaction)
        case = await self._find(case_id) if actor else None
        permission = ACTION_PERMISSIONS.get(action)
        source = await self._source(interaction.guild, actor, case.channel_id) if case else None
        if action == "unban" and actor is not None and source is not None and actor.guild_permissions.ban_members:
            await interaction.followup.send("Откройте «Баны GOD» для сверки. Снятие бана выполняется в Discord.", ephemeral=True)
            return
        if (actor is None or case is None or source is None or permission is None
                or not getattr(actor.guild_permissions, permission, False)):
            await interaction.followup.send("Недостаточно прав для этого решения.", ephemeral=True)
            return
        if not reason.strip() or len(reason) > 250 or (action == "timeout" and not 60 <= (duration or 0) <= 86_400):
            await interaction.followup.send("Укажите причину. Тайм-аут допускается от 1 до 1440 минут.", ephemeral=True)
            return
        if action != "dismiss" and case.subject_id in {int(actor.id), interaction.guild.owner_id, self.bot.user.id}:
            await interaction.followup.send("Действие недоступно для этого участника.", ephemeral=True)
            return
        now = datetime.now(UTC)
        action_id = uuid4().hex
        async with self.db.transaction() as conn:
            reserved = await conn.execute(
                """UPDATE god_moderation_cases SET state='executing',updated_at=?
                   WHERE case_id=? AND (state='open' OR (?='dismiss' AND state='review'))""",
                (now.isoformat(), case_id, action),
            )
            if reserved.rowcount:
                await conn.execute(
                    """INSERT INTO god_moderation_actions(action_id,case_id,actor_id,action,reason,duration_seconds,result,created_at)
                       VALUES (?,?,?,?,?,?,'pending',?)""",
                    (action_id, case_id, actor.id, action, reason.strip(), duration, now.isoformat()),
                )
        if not reserved.rowcount:
            await interaction.followup.send("Случай уже обработан или требует сверки.", ephemeral=True)
            return
        dispatched = False

        def mark_dispatched() -> None:
            nonlocal dispatched
            dispatched = True

        try:
            await asyncio.wait_for(
                self._execute(interaction.guild, actor, source, case, action, duration, action_id, mark_dispatched), timeout=12,
            )
        except asyncio.CancelledError:
            self._defer_receipt(ActionReceipt(case, action_id, action, actor.id, "uncertain", duration, now, datetime.now(UTC)))
            raise
        except (PermissionError, discord.Forbidden, discord.NotFound):
            result = "uncertain" if dispatched else "failed"
        except discord.HTTPException as error:
            result = "uncertain" if dispatched or error.status >= 500 else "failed"
        except (discord.RateLimited, OSError, TimeoutError):
            result = "uncertain"
        else:
            result = "sent"
        receipt = ActionReceipt(case, action_id, action, actor.id, result, duration, now, datetime.now(UTC))
        try:
            await self._spool_receipt(receipt)
            recorded = await retry_sqlite_lock(self._store_receipt, receipt, retry_delays=_RECEIPT_RETRY_DELAYS)
        except asyncio.CancelledError:
            self._defer_receipt(receipt)
            raise
        except sqlite3.OperationalError as error:
            if not _receipt_database_unavailable(error):
                raise
            self._defer_receipt(receipt)
            LOG.warning("GOD moderation receipt deferred while SQLite is unavailable")
            if result == "uncertain":
                pending = "Сверьте результат в Discord. Запись решения пока ожидает доступа к базе данных."
            else:
                pending = "Бот сохранит результат решения, когда база данных снова станет доступна."
            await interaction.followup.send(pending, ephemeral=True)
            return
        outcome = {"sent": "Решение записано.", "failed": "Действие не выполнено. Проверьте доступ и состояние участника.",
                   "uncertain": "Сверьте результат в Discord перед новым действием."}
        await interaction.followup.send(outcome[result if recorded else "uncertain"], ephemeral=True)

    async def _store_receipt(self, receipt: ActionReceipt) -> bool:
        async with self.db.transaction() as conn:
            recorded = await self._finish_action(
                conn, receipt.case, action_id=receipt.action_id, action=receipt.action, actor_id=receipt.actor_id,
                result=receipt.result, state=_OUTCOME_STATES[receipt.result], duration=receipt.duration,
                finished=receipt.finished, started=receipt.started,
            )
        if recorded:
            await self._remove_spooled_receipt(self._spool_facts(receipt))
        return recorded

    def _spool_facts(self, receipt: ActionReceipt) -> StoredActionReceipt:
        return StoredActionReceipt(self.guild_id, receipt.case.case_id, receipt.action_id, receipt.action, receipt.actor_id,
                                   receipt.result, receipt.duration, receipt.started, receipt.finished)

    async def _spool_receipt(self, receipt: ActionReceipt) -> None:
        if self._receipt_spool is not None:
            try:
                await asyncio.to_thread(self._receipt_spool.put, self._spool_facts(receipt))
            except (OSError, ValueError, RecursionError) as error:
                LOG.warning("GOD moderation receipt could not be staged: %s", type(error).__name__)

    async def _read_spooled_receipt(self, action_id: str) -> StoredActionReceipt | None:
        if self._receipt_spool is not None:
            try:
                return await asyncio.to_thread(self._receipt_spool.get, action_id)
            except (InvalidModerationReceipt, ValueError, RecursionError) as error:
                LOG.warning("GOD moderation receipt could not be verified: %s", type(error).__name__)
            except OSError as error:
                if error.errno not in {errno.ELOOP, errno.ENOTDIR}:
                    raise _ModerationReceiptUnavailable from error
                LOG.warning("GOD moderation receipt could not be verified: %s", type(error).__name__)
        return None

    async def _remove_spooled_receipt(self, receipt: StoredActionReceipt) -> None:
        if self._receipt_spool is not None:
            try:
                await asyncio.to_thread(self._receipt_spool.remove, receipt)
            except (OSError, ValueError, RecursionError) as error:
                LOG.warning("GOD moderation receipt cleanup postponed: %s", type(error).__name__)

    def _defer_receipt(self, receipt: ActionReceipt) -> None:
        if self._closing:
            return
        self._pending_receipts[receipt.action_id] = receipt
        self._start_receipt_worker()

    def _start_receipt_worker(self) -> None:
        if self._receipt_task is None or self._receipt_task.done():
            self._receipt_task = asyncio.create_task(self._retry_pending_receipts(), name="god-moderation-receipts")

    async def _retry_pending_receipts(self) -> None:
        delay = _RECEIPT_RETRY_MIN_SECONDS
        while self._pending_receipts or self._unread_receipts:
            await asyncio.sleep(delay)
            for action_id, receipt in tuple(self._pending_receipts.items()):
                try:
                    await self._spool_receipt(receipt)
                    await self._store_receipt(receipt)
                except Exception as error:
                    if isinstance(error, sqlite3.OperationalError) and _receipt_database_unavailable(error):
                        break
                    LOG.error("GOD moderation receipt remains pending: %s", type(error).__name__)
                else:
                    del self._pending_receipts[action_id]
            for action_id in tuple(self._unread_receipts):
                try:
                    await self._retry_unread_receipt(action_id)
                except sqlite3.OperationalError as error:
                    LOG.warning("GOD interrupted moderation receipt remains pending: %s", type(error).__name__)
                    break
                except _ModerationReceiptUnavailable:
                    LOG.warning("GOD interrupted moderation receipt remains unreadable")
                else:
                    self._unread_receipts.remove(action_id)
            delay = min(delay * 2, _RECEIPT_RETRY_MAX_SECONDS)

    async def close(self) -> None:
        self._closing = True
        task = self._receipt_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._receipt_task = None
        self._pending_receipts.clear()
        self._unread_receipts.clear()

    async def _finish_action(self, conn, case: Case, *, action_id: str, action: str, actor_id: int,
                             result: str, state: str, duration: int | None, finished: datetime,
                             started: datetime | None = None) -> bool:
        stamp = finished.isoformat()
        recorded = await conn.execute(
            """UPDATE god_moderation_actions SET result=?,finished_at=?
               WHERE action_id=? AND case_id=? AND result='pending' AND finished_at IS NULL
                 AND action=? AND actor_id=? AND duration_seconds IS ? AND created_at=COALESCE(?,created_at)
                 AND EXISTS (SELECT 1 FROM god_moderation_cases AS c
                             WHERE c.case_id=god_moderation_actions.case_id AND c.guild_id=?
                               AND c.state='executing' AND c.updated_at=god_moderation_actions.created_at)""",
            (result, stamp, action_id, case.case_id, action, actor_id, duration,
             started.isoformat() if started is not None else None, self.guild_id),
        )
        if not recorded.rowcount:
            return False
        await conn.execute("UPDATE god_moderation_cases SET state=?,updated_at=? WHERE case_id=?",
                           (state, stamp, case.case_id))
        await self._event(case, event_id=action_id, kind=ACTION_EVENTS[action], time=finished,
                          actor_id=actor_id, result=result, duration=duration, connection=conn)
        return True

    async def recover_interrupted_actions(self) -> int:
        """Restore verified local outcomes and put remaining interrupted actions in review."""
        if self.bot.diagnostic_only:
            return 0
        review = 0
        restored = []
        unread = set()
        async with self.db.transaction() as conn:
            async with conn.execute(_PENDING_ACTIONS, (self.guild_id,)) as cursor:
                rows = await cursor.fetchall()
            finished = datetime.now(UTC)
            for row in rows:
                try:
                    reviewed, receipt = await self._finish_interrupted(conn, row, finished)
                except _ModerationReceiptUnavailable:
                    unread.add(row["action_id"])
                    continue
                review += reviewed
                if receipt is not None:
                    restored.append(receipt)
        if unread and not self._closing:
            self._unread_receipts.update(unread)
            self._start_receipt_worker()
            LOG.warning("GOD moderation receipts awaiting storage access at startup: %s", len(unread))
        for receipt in restored:
            await self._remove_spooled_receipt(receipt)
        if restored:
            LOG.info("GOD moderation receipts restored: %s", len(restored))
        await self._cleanup_committed_spooled_receipts()
        return review

    async def _finish_interrupted(self, conn, row, finished: datetime) -> tuple[bool, StoredActionReceipt | None]:
        if row["action"] not in ACTION_EVENTS:
            return False, None
        receipt = await self._read_spooled_receipt(row["action_id"])
        case = Case.from_row(row)
        if (receipt is not None and receipt.action_id == row["action_id"]
                and receipt.finished_at <= finished + BAN_AUDIT_CLOCK_MARGIN
                and self._spooled_receipt_matches(receipt, row)):
            restored = await self._finish_action(
                conn, case, action_id=receipt.action_id, action=receipt.action, actor_id=receipt.actor_id,
                duration=receipt.duration, result=receipt.result, state=_OUTCOME_STATES[receipt.result],
                finished=receipt.finished_at, started=receipt.started_at,
            )
            return False, receipt if restored else None
        reviewed = await self._finish_action(
            conn, case, action_id=row["action_id"], action=row["action"], actor_id=row["actor_id"],
            duration=row["duration_seconds"], result="uncertain", state="review", finished=finished,
        )
        return reviewed, None

    async def _retry_unread_receipt(self, action_id: str) -> None:
        async with self.db.transaction() as conn:
            async with conn.execute(_PENDING_ACTIONS + " AND a.action_id=?", (self.guild_id, action_id)) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return
            _, receipt = await self._finish_interrupted(conn, row, datetime.now(UTC))
        if receipt is not None:
            await self._remove_spooled_receipt(receipt)

    def _spooled_receipt_matches(self, receipt: StoredActionReceipt, row) -> bool:
        return receipt.matches(guild_id=self.guild_id, case_id=row["case_id"], actor_id=row["actor_id"], action=row["action"],
                               duration=row["duration_seconds"], started_at=row["action_started_at"])

    async def _cleanup_committed_spooled_receipts(self) -> None:
        if self._receipt_spool is None:
            return
        try:
            candidates = await asyncio.to_thread(self._receipt_spool.cleanup_candidates)
            for action_id in candidates:
                receipt = await self._read_spooled_receipt(action_id)
                if receipt is None or receipt.action_id != action_id:
                    continue
                row = await self.db.fetchone(
                    """SELECT a.case_id, a.action, a.actor_id, a.duration_seconds, a.result, a.finished_at,
                              a.created_at AS action_started_at
                       FROM god_moderation_actions AS a JOIN god_moderation_cases AS c USING (case_id)
                       WHERE a.action_id=? AND c.guild_id=?""", (action_id, self.guild_id),
                )
                if (row is not None and self._spooled_receipt_matches(receipt, row) and row["result"] == receipt.result
                        and row["finished_at"] == receipt.finished_at.isoformat()):
                    await self._remove_spooled_receipt(receipt)
        except (OSError, ValueError, RecursionError, sqlite3.OperationalError, _ModerationReceiptUnavailable) as error:
            LOG.warning("GOD moderation receipt cleanup deferred: %s", type(error).__name__)

    async def _execute(self, guild, actor, source, case, action, duration, action_id: str,
                       mark_dispatched: Callable[[], None]) -> None:
        if action == "dismiss":
            return
        reason = _discord_case_reason(case.case_id, actor.id)
        member = await guild.fetch_member(case.subject_id)
        bot_member = guild.me
        if bot_member is None or member.top_role >= bot_member.top_role:
            raise PermissionError
        if actor.id != guild.owner_id and member.top_role >= actor.top_role:
            raise PermissionError
        if action == "warn":
            nonce = "mw-" + urlsafe_b64encode(bytes.fromhex(action_id)).decode("ascii").rstrip("=")
            mark_dispatched()
            await member.send("Замечание от модерации GOD Dynasty. Соблюдайте правила общения.",
                              allowed_mentions=NO_MENTIONS, nonce=nonce)
        elif action == "delete" and case.message_id:
            message = await source.fetch_message(case.message_id)
            if message.author.id != case.subject_id or not source.permissions_for(actor).manage_messages:
                raise PermissionError
            mark_dispatched()
            await message.delete()
        elif action == "timeout":
            timeout = timedelta(seconds=duration)
            mark_dispatched()
            await member.timeout(timeout, reason=reason)
        elif action == "kick":
            mark_dispatched()
            await member.kick(reason=reason)
        elif action == "ban":
            mark_dispatched()
            await guild.ban(member, delete_message_seconds=0, reason=reason)
        else:
            raise PermissionError


class CaseOwnedView(discord.ui.View):
    def __init__(self, actor_id: int) -> None:
        super().__init__(timeout=300)
        self.actor_id = actor_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.actor_id:
            return True
        await interaction.response.send_message("Панель открыта другим участником.", ephemeral=True)
        return False


class ModerationQueue(CaseOwnedView):
    def __init__(self, desk: ModerationDesk, actor_id: int, cases: list[Case], *,
                 ban_history: bool, can_review_bans: bool) -> None:
        super().__init__(actor_id)
        self.desk = desk
        if cases:
            select = discord.ui.Select(placeholder="Выбрать случай", options=[
                discord.SelectOption(label=f"Участник {case.subject_id}", value=case.case_id,
                                     description=f"Случай {case.case_id[:8]}") for case in cases
            ])

            async def choose(interaction: discord.Interaction) -> None:
                await desk.open_case(interaction, select.values[0])

            select.callback = choose
            self.add_item(select)
        if can_review_bans:
            switch = discord.ui.Button(label="Открытые случаи" if ban_history else "Баны GOD",
                                       style=discord.ButtonStyle.secondary, row=1)

            async def switch_queue(interaction: discord.Interaction) -> None:
                await desk.open(interaction, ban_history=not ban_history)

            switch.callback = switch_queue
            self.add_item(switch)

    @discord.ui.button(label="Добавить по ссылке", style=discord.ButtonStyle.secondary, row=1)
    async def report(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_modal(ReportModal(self.desk))


class ReportModal(discord.ui.Modal, title="Добавить случай"):
    link = discord.ui.TextInput(label="Ссылка на сообщение", max_length=130)

    def __init__(self, desk: ModerationDesk) -> None:
        super().__init__(timeout=300)
        self.desk = desk

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.desk.report(interaction, str(self.link.value))


class CaseView(CaseOwnedView):
    def __init__(self, desk: ModerationDesk, actor_id: int, case: Case) -> None:
        super().__init__(actor_id)
        url = case.jump_url(desk.guild_id)
        if url:
            self.add_item(discord.ui.Button(label="Открыть сообщение", url=url, row=1))
        if case.state != "resolved":
            review = discord.ui.Button(label="Разобрать", style=discord.ButtonStyle.secondary, row=1)

            async def analyze(interaction: discord.Interaction) -> None:
                await desk.analyze(interaction, case.case_id)

            review.callback = analyze
            self.add_item(review)
        if case.state in {"open", "review"}:
            actions = (["dismiss"] if case.state == "review"
                       else [action for action in ACTION_LABELS if action != "unban"
                             and (action != "delete" or case.message_id is not None)])
            options = [discord.SelectOption(label=ACTION_LABELS[action], value=action) for action in actions]
            select = discord.ui.Select(placeholder="Выбрать решение", options=options, row=0)

            async def pick(interaction: discord.Interaction) -> None:
                await interaction.response.send_modal(DecisionModal(desk, actor_id, case.case_id, select.values[0]))

            select.callback = pick
            self.add_item(select)


class DecisionModal(discord.ui.Modal, title="Решение модератора"):
    reason = discord.ui.TextInput(label="Причина", max_length=250)

    def __init__(self, desk: ModerationDesk, actor_id: int, case_id: str, action: str) -> None:
        super().__init__(timeout=300)
        self.desk, self.actor_id, self.case_id, self.action = desk, actor_id, case_id, action
        self.minutes = discord.ui.TextInput(label="Минуты", default="10", max_length=4)
        if action == "timeout":
            self.add_item(self.minutes)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        duration = None
        if self.action == "timeout":
            raw = str(self.minutes.value)
            if not raw.isascii() or not raw.isdecimal() or not 1 <= int(raw) <= 1440:
                await interaction.response.send_message("Введите от 1 до 1440 минут.", ephemeral=True)
                return
            duration = int(raw) * 60
        if interaction.user.id != self.actor_id:
            await interaction.response.send_message("Панель открыта другим участником.", ephemeral=True)
            return
        view = ConfirmDecision(self.desk, self.actor_id, self.case_id, self.action, str(self.reason.value), duration)
        await interaction.response.send_message(f"Подтвердить решение «{ACTION_LABELS[self.action]}»?",
                                                view=view, ephemeral=True, allowed_mentions=NO_MENTIONS)


class ConfirmDecision(CaseOwnedView):
    def __init__(self, desk: ModerationDesk, actor_id: int, case_id: str, action: str,
                 reason: str, duration: int | None) -> None:
        super().__init__(actor_id)
        self.desk, self.case_id, self.action, self.reason, self.duration = desk, case_id, action, reason, duration

    @discord.ui.button(label="Подтвердить", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.desk.act(interaction, self.case_id, self.action, self.reason, self.duration)
