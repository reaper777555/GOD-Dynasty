from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import quote

import discord
from discord.ext import commands, tasks

from .applications import ApplicationStatus
from .discord_ui import (
    BRAND_COLOUR, _format_number, audit_delivery_fragment, audit_event_embed, format_duration, set_panel_footer,
)
from .operations import ActivityOverview, OperationsReport, OperationsService

if TYPE_CHECKING:
    from .assistant import LocalModel
    from .bot import GodDynastyBot


LOG = logging.getLogger(__name__)
PANEL_MARKER = "GOD_OPERATIONS_DASHBOARD:v1"
_STATUS = {
    "new": "Новые",
    "in_review": "В работе",
    "needs_info": "Нужно уточнение",
    "interview": "Собеседование",
    "accepted_pending_role": "Ожидают роль",
}
_EVENT_LABELS = {
    "member_joined": "Участник вошёл",
    "member_left": "Участник вышел",
    "member_roles_changed": "Изменились роли",
    "member_kicked": "Участник исключён",
    "member_banned": "Участник заблокирован",
    "member_unbanned": "Блокировка снята",
    "channel_permissions_changed": "Изменились права канала",
    "interview_invited": "Кандидат вызван на обзвон",
    "interview_joined": "Кандидат вошёл в голосовую",
    "interview_left": "Кандидат вышел из голосовой",
    "interview_decision": "Зафиксировано решение по обзвону",
    "moderation_flagged": "Открыт разбор",
    "moderation_warned": "Выдано предупреждение",
    "moderation_escalated": "Разбор передан руководству",
    "moderation_dismissed": "Разбор закрыт",
    "moderation_timeout": "Применено ограничение общения",
    "moderation_kick": "Участник исключён",
    "moderation_ban": "Участник заблокирован",
    "moderation_unban": "Блокировка снята",
    "moderation_deleted": "Сообщение удалено",
}
_ANALYSIS_PROMPT = (
    "Выбери самый срочный показатель для руководства GOD. Ответь только кодом."
)
_FACT_PROMPTS = {
    "F1": "Открыто {0}, старше суток {2}", "F2": "Принято {0}/{1}",
    "F3": "Учтённые сообщения {0}/{1}", "F4": "Время в голосе {0} с / {1} с",
    "F5": "Активные {0}/{1}", "F6": "Взято {0}/{1}, {2} мин",
}
_FACT_NEXT_ACTIONS = {
    "F1": "Откройте очередь заявок и начните с тех, что ждут дольше суток.",
    "F2": "Сверьте решения по заявкам за два дня и отдельно проверьте случаи в ожидании роли.",
    "F3": "Сверьте зачтённые сообщения за два завершённых дня и состояние учётных каналов.",
    "F4": "Откройте голосовую активность за оба дня и проверьте состав учётных комнат.",
    "F5": "Проверьте, сколько участников набрали зачтённую активность в оба дня.",
    "F6": "Посмотрите, какие заявки дольше всего ждали, пока их возьмут в работу.",
}
_REPORT_LABELS = {
    "F1": "Очередь заявок сейчас", "F2": "Принятые заявки", "F3": "Учтённые сообщения",
    "F4": "Время в голосе", "F5": "Активные участники", "F6": "Ожидание до начала работы по заявке",
}


def _activity_description(data: ActivityOverview) -> str:
    if data.members is None or data.messages is None or data.voice_seconds is None:
        return "Пока нет данных о составе семьи для подсчёта."
    return (
        f"Активные участники · {_format_number(data.members)}\n"
        f"Учтённые сообщения · {_format_number(data.messages)}\n"
        f"Время в голосе · {format_duration(data.voice_seconds)}"
    )


def _timestamp(raw: object) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _model_opinion(raw: str | None, facts: Mapping[str, tuple[int, ...]]) -> str | None:
    selected = (raw or "").strip()
    return selected if selected in facts and selected in _FACT_NEXT_ACTIONS else None


def _report_facts(report: OperationsReport) -> dict[str, str]:
    queue, review = report.today_queue, report.first_review
    wait = (
        f"Половину взятых заявок начали разбирать примерно за **{format_duration(review.median_minutes * 60)}** или быстрее"
        if review.median_minutes is not None else "Время ожидания пока неизвестно"
    )
    facts = {
        "F1": (
            f"Открыто **{_format_number(queue.total)}** · Новых **{_format_number(queue.count(ApplicationStatus.NEW))}**\n"
            f"Новых старше 24 ч · **{_format_number(queue.new_older_than_day)}**"
        ),
        "F6": (
            f"Взяли в работу **{_format_number(review.claimed)} из {_format_number(review.submitted)}** поданных заявок\n{wait}"
        ),
    }
    for key, (new, old) in report.daily_totals().items():
        old_value = _report_daily_value(key, old)
        new_value = _report_daily_value(key, new)
        facts[key] = f"{old_value} → **{new_value}**"
    return facts


def _report_daily_value(key: str, value: int | None) -> str:
    if value is None:
        return "нет данных"
    return format_duration(value) if key == "F4" else _format_number(value)


def _day_range(report: OperationsReport) -> str:
    earlier = report.day - timedelta(days=1)
    return f"{earlier:%d.%m.%Y} → {report.day:%d.%m.%Y}"


def _recruitment_range(report: OperationsReport) -> str:
    review = report.first_review
    return f"{review.start:%d.%m.%Y}–{review.end:%d.%m.%Y}"


def report_embed(report: OperationsReport, *, analysis_unavailable: bool = False) -> discord.Embed:
    facts = _report_facts(report)
    embed = discord.Embed(title="Сравнение двух дней", colour=BRAND_COLOUR)
    if analysis_unavailable:
        embed.description = "Разбор ИИ сейчас недоступен."
    embed.add_field(name=_REPORT_LABELS["F1"], value=facts["F1"], inline=False)
    embed.add_field(name=_day_range(report), value="\n".join(
        f"{_REPORT_LABELS[key]} · {facts[key]}" for key in ("F2", "F3", "F4", "F5")
    ), inline=False)
    embed.add_field(name=f"{_REPORT_LABELS['F6']} · {_recruitment_range(report)}", value=facts["F6"], inline=False)
    embed.set_footer(text="Дни по МСК · Время в голосе суммарно по семье")
    return embed


class OperationsView(discord.ui.View):
    def __init__(self, dashboard: OperationsDashboardCog) -> None:
        super().__init__(timeout=None)
        self.dashboard = dashboard
        if dashboard.open_moderation is None:
            self.remove_item(self.moderation)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.dashboard.check_access(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await super().on_error(interaction, error, item)
        if interaction.response.type is discord.InteractionResponseType.deferred_channel_message:
            await interaction.edit_original_response(content="Сейчас не удалось загрузить данные. Попробуйте ещё раз.")
        elif not interaction.response.is_done():
            await interaction.response.send_message("Сейчас не удалось выполнить действие. Попробуйте ещё раз.", ephemeral=True)

    @discord.ui.button(label="Заявки", style=discord.ButtonStyle.primary, custom_id="god:ops:applications:v1")
    async def applications(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.dashboard.show_applications(interaction)

    @discord.ui.button(label="Активность", style=discord.ButtonStyle.secondary, custom_id="god:ops:activity:v1")
    async def activity(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.dashboard.show_activity(interaction)

    @discord.ui.button(label="Сравнить дни", style=discord.ButtonStyle.secondary, custom_id="god:ops:report:v1")
    async def report(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.dashboard.show_report(interaction)

    @discord.ui.button(label="Модерация", style=discord.ButtonStyle.secondary, custom_id="god:ops:moderation:v1")
    async def moderation(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.dashboard.show_moderation(interaction)

    @discord.ui.button(label="Журнал", style=discord.ButtonStyle.secondary, custom_id="god:ops:journal:v1")
    async def journal(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.dashboard.show_journal(interaction)


class ReportView(discord.ui.View):
    def __init__(self, dashboard: OperationsDashboardCog, owner_id: int, report: OperationsReport) -> None:
        super().__init__(timeout=300)
        self.dashboard = dashboard
        self.owner_id = owner_id
        self.report = report
        self.analysis_lock = asyncio.Lock()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.dashboard.check_access(interaction, leadership=True, owner_id=self.owner_id)

    @discord.ui.button(label="Разобрать с ИИ", style=discord.ButtonStyle.primary)
    async def analyze(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if self.analysis_lock.locked():
            await interaction.response.send_message("Разбор уже готовится.", ephemeral=True)
            return
        async with self.analysis_lock:
            await self.dashboard.show_opinion(interaction, self.report)


class OperationsDashboardCog(commands.Cog):
    def __init__(
        self,
        bot: GodDynastyBot,
        *,
        channel_id: int,
        facts: OperationsService,
        model: LocalModel | None = None,
        open_moderation: Callable[[discord.Interaction], Awaitable[None]] | None = None,
        can_review_channel: Callable[[discord.Guild, discord.Member, int], Awaitable[bool]] | None = None,
    ) -> None:
        self.bot = bot
        self.channel_id = channel_id
        self.facts = facts
        self.model = model
        self.open_moderation = open_moderation
        self.can_review_channel = can_review_channel
        self.view = OperationsView(self)
        self._message: discord.Message | None = None
        self._last_payload: tuple[object, ...] | None = None
        self._last_edit: datetime | None = None

    async def cog_load(self) -> None:
        self.bot.add_view(self.view)
        self.publisher.start()

    async def cog_unload(self) -> None:
        self.publisher.cancel()
        self.view.stop()

    def _staff_channel(self, guild: discord.Guild | None) -> discord.TextChannel | None:
        if guild is None or guild.id != self.facts.guild_id or guild.me is None or guild.unavailable:
            return None
        channel = guild.get_channel(self.channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.permissions_for(guild.default_role).view_channel:
            return None
        policy = self.bot.access
        family_role = guild.get_role(policy.member_role_id)
        if family_role is None or channel.permissions_for(family_role).view_channel:
            return None
        bot_roles = {role.id for role in guild.me.roles if role.tags and role.tags.bot_id == guild.me.id}
        approved = {
            guild.me.id, *policy.recruiter_role_ids, *policy.leadership_role_ids,
            *policy.superadmin_user_ids, *bot_roles,
        }
        if any(overwrite.view_channel is True and target.id not in approved for target, overwrite in channel.overwrites.items()):
            return None
        permissions = channel.permissions_for(guild.me)
        if not (permissions.view_channel and permissions.read_message_history and permissions.send_messages
                and permissions.embed_links and getattr(permissions, "pin_messages", permissions.manage_messages)):
            return None
        return channel

    async def check_access(
        self, interaction: discord.Interaction, *, leadership: bool = False, owner_id: int | None = None,
    ) -> bool:
        channel = self._staff_channel(interaction.guild)
        policy = self.bot.access
        role_allowed = policy.is_leadership(interaction.user) if leadership else policy.is_reviewer(interaction.user)
        if (
            not self.bot.diagnostic_only and channel is not None and interaction.channel_id == channel.id
            and role_allowed and not interaction.user.bot and interaction.permissions.view_channel
            and (owner_id is None or owner_id == interaction.user.id)
        ):
            return True
        await self.bot._respond(interaction, "Эта панель доступна сотрудникам GOD с соответствующей ролью.", ephemeral=True)
        return False

    def _managed(self, message: discord.Message) -> bool:
        marker = f"#{audit_delivery_fragment(PANEL_MARKER)}"
        return message.author.id == getattr(self.bot.user, "id", None) and any(
            str(embed.footer.icon_url or "").endswith(marker) for embed in message.embeds
        )

    def _voice_now(self) -> int | None:
        # The activity tracker already limits its sessions to configured rooms.
        tracker = getattr(self.bot, "voice_tracker", None)
        if tracker is None or not tracker.sessions:
            return None
        return len({
            member.user_id for session in tracker.sessions.values() for member in session.participants.values()
            if member.has_family_role and not (member.is_bot or member.is_afk or member.is_waiting or member.is_interview)
        })

    async def _active_message(self, channel: discord.TextChannel) -> discord.Message | None:
        if self._message is not None:
            return self._message
        message_id = await self.facts.panel_message_id(channel.id)
        if message_id is None:
            return None
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            return None
        return message if self._managed(message) else None

    @tasks.loop(seconds=45)
    async def publisher(self) -> None:
        if self.bot.diagnostic_only:
            return
        channel = self._staff_channel(self.bot.get_guild(self.facts.guild_id))
        if channel is None:
            return
        now = datetime.now(UTC)
        queue = activity = None
        try:
            async with asyncio.timeout(10):
                queue, activity = await asyncio.gather(self.facts.queue(now), self.facts.activity_today(now))
        except (TimeoutError, sqlite3.Error):
            LOG.warning("GOD operations dashboard facts unavailable")
        voice_now = self._voice_now()
        payload = (queue, activity, voice_now)
        if payload == self._last_payload and self._last_edit and now - self._last_edit < timedelta(minutes=2):
            return
        embed = discord.Embed(title="Управление GOD", colour=discord.Colour.from_rgb(145, 28, 48), timestamp=now)
        set_panel_footer(embed, PANEL_MARKER, "Последняя проверка")
        if queue is None or activity is None:
            embed.description = "Данные сейчас недоступны."
        else:
            embed.add_field(name="Заявки", value=f"{queue.total} открыто · {queue.count(ApplicationStatus.NEW)} новых\n"
                            f"{queue.new_older_than_day} новых старше 24 ч", inline=False)
            embed.add_field(name="Активность сегодня", value=_activity_description(activity), inline=False)
            if voice_now is not None:
                embed.add_field(name="Сейчас в учётных голосовых каналах", value=str(voice_now), inline=False)
        try:
            message = await self._active_message(channel)
            if message is None:
                message = await self.bot._upsert_panel_message(channel, marker=PANEL_MARKER, embed=embed, view=self.view)
                await self.facts.remember_panel(channel.id, message.id, now)
            else:
                edited = await message.edit(embed=embed, view=self.view, allowed_mentions=discord.AllowedMentions.none())
                message = edited or message
                if not message.pinned:
                    await message.pin(reason="GOD: панель управления")
            self._message = message
            self._last_payload, self._last_edit = payload, now
        except discord.NotFound:
            self._message = None
        except (discord.HTTPException, sqlite3.Error) as exc:
            LOG.warning("GOD operations dashboard could not refresh (%s)", type(exc).__name__)

    @publisher.before_loop
    async def before_publisher(self) -> None:
        await self.bot.wait_until_ready()

    async def _reply(
        self, interaction: discord.Interaction, *, embed: discord.Embed, view: discord.ui.View | None = None,
    ) -> None:
        await interaction.edit_original_response(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())

    def _site_view(self, label: str, path: str) -> discord.ui.View:
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label=label, url=self.bot._site_url(path)))
        return view

    def _case_url(self, interaction: discord.Interaction, application_id: str) -> str:
        guild = interaction.guild
        if guild is not None:
            ticket = self.bot._application_ticket_channel(guild, application_id)
            if ticket is not None and ticket.permissions_for(interaction.user).view_channel:
                return ticket.jump_url
        return self.bot._site_url(f"/staff/applications?application={quote(application_id, safe='')}")

    async def show_applications(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(UTC)
        summary, cases = await asyncio.gather(self.facts.queue(now), self.facts.next_applications())
        description = "\n".join(f"{label} · {summary.counts.get(key, 0)}" for key, label in _STATUS.items())
        embed = discord.Embed(title=f"Открытые заявки · {summary.total}", description=description, timestamp=now)
        choices: list[str] = []
        for index, case in enumerate(cases, start=1):
            url = self._case_url(interaction, str(case["application_id"]))
            submitted = _timestamp(case.get("submitted_at"))
            age = f" · {discord.utils.format_dt(submitted, 'R')}" if submitted else ""
            status = _STATUS.get(str(case["status"]), "Открыта")
            reviewer = " · Назначен рекрутер" if case.get("reviewer_user_id") else ""
            choices.append(f"[Открыть заявку {index}]({url}) · {status}{age}{reviewer}")
        if choices:
            embed.description += "\n\n**Очередь**\n" + "\n".join(choices)
        await self._reply(interaction, embed=embed, view=self._site_view("Все заявки", "/staff/applications"))

    async def show_activity(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(UTC)
        data = await self.facts.activity_today(now)
        embed = discord.Embed(title=f"Активность сегодня · {data.day:%d.%m.%Y}",
                              description=_activity_description(data), timestamp=now)
        voice_now = self._voice_now()
        if voice_now is not None:
            embed.add_field(name="Сейчас в учётных голосовых каналах", value=str(voice_now))
        await self._reply(interaction, embed=embed)

    async def show_report(self, interaction: discord.Interaction) -> None:
        if not await self.check_access(interaction, leadership=True):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(UTC)
        report = await self.facts.report(now)
        embed = report_embed(report)
        embed.timestamp = now
        view = ReportView(self, interaction.user.id, report) if self.model is not None else None
        await self._reply(interaction, embed=embed, view=view)

    async def show_opinion(self, interaction: discord.Interaction, report: OperationsReport) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        priority_facts = report.priority_facts()
        model = self.model
        raw = None
        if model is not None:
            try:
                lines = [f"{key} {_FACT_PROMPTS[key].format(*values)}"
                         for key, values in priority_facts.items()]
                if lines:
                    async with asyncio.timeout(16):
                        raw = await model.generate(_ANALYSIS_PROMPT, "\n".join(lines), choices=tuple(priority_facts))
            except (OSError, TimeoutError):
                LOG.warning("GOD AI report analysis unavailable")
        selected = _model_opinion(raw, priority_facts)
        if selected is None:
            embed = report_embed(report, analysis_unavailable=True)
        else:
            embed = discord.Embed(title="Рекомендация ИИ по отчёту", colour=BRAND_COLOUR)
            label = _REPORT_LABELS[selected]
            if selected == "F6":
                label += f" · {_recruitment_range(report)}"
            elif selected != "F1":
                label += f" · {_day_range(report)}"
            embed.add_field(name=label, value=_report_facts(report)[selected], inline=False)
            embed.add_field(name="Что проверить", value=_FACT_NEXT_ACTIONS[selected], inline=False)
        await self._reply(interaction, embed=embed)

    async def show_moderation(self, interaction: discord.Interaction) -> None:
        if not await self.check_access(interaction, leadership=True):
            return
        if self.open_moderation is not None:
            await self.open_moderation(interaction)

    async def show_journal(self, interaction: discord.Interaction) -> None:
        if not await self.check_access(interaction, leadership=True):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await self.facts.recent_journal()
        url = self.bot._site_url("/staff/audit")
        lines = []
        reviewable: dict[int, bool] = {}
        for row in rows:
            if row.get("source") == "moderation":
                source_channel = int(row.get("channel_id") or 0)
                if not self.can_review_channel or not source_channel:
                    continue
                if source_channel not in reviewable:
                    reviewable[source_channel] = await self.can_review_channel(
                        interaction.guild, interaction.user, source_channel,
                    )
                if not reviewable[source_channel]:
                    continue
            action = str(row["action"])
            title = _EVENT_LABELS.get(action) or audit_event_embed(
                row, guild_id=self.facts.guild_id, guild_name="GOD Dynasty", journal_url=url,
            ).title
            detail = row.get("detail")
            outcome = detail.get("result") if isinstance(detail, Mapping) else None
            if action == "interview_invited":
                if outcome == "uncertain":
                    title = "Доставка вызова на обзвон не подтверждена"
                elif outcome == "failure":
                    title = "Вызов на обзвон не доставлен"
            elif row.get("source") == "moderation":
                if outcome == "uncertain":
                    title = "Результат действия модератора требует сверки"
                elif outcome == "failed":
                    title = "Действие модератора не выполнено"
            when = _timestamp(row["created_at"])
            application = row.get("application_id")
            link = ""
            if application:
                link = f" · [Заявка]({self._case_url(interaction, str(application))})"
            stamp = f" · {discord.utils.format_dt(when, 'R')}" if when else ""
            lines.append(f"{title}{stamp}{link}")
        embed = discord.Embed(title="Последние события", description="\n".join(lines) or "Записей пока нет.")
        await self._reply(interaction, embed=embed, view=self._site_view("Полный журнал", "/staff/audit"))
