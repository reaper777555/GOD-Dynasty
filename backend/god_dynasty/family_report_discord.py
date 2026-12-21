from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import sqlite3
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Mapping

import aiohttp
import discord
from discord.ext import commands, tasks

from .activity import ActivityService
from .db import sqlite_lock_contention
from .discord_ui import _format_number, audit_delivery_fragment, format_duration, set_panel_footer
from .family_birthdays import CalendarBirthday, calendar_birthdays
from .family_reports import (
    MANUAL_REPORT_REVISION, Birthday, FamilyReports, FamilyReportSettings, ScheduledReportDispatch, report_notification_key,
    valid_manual_report_revision,
)
from .recruitment_cases import (
    RECRUITER_NEWS_CATEGORY_ID as _RECRUITER_NEWS_CATEGORY_ID,
    RECRUITER_NEWS_CHANNEL_ID as _RECRUITER_NEWS_CHANNEL_ID,
    RecruitmentCases,
)
from .recruitment_roster_discord import render_recruitment_roster
from .recruitment_roster_report import RecruitmentRosterReport, read_recruitment_roster_report, read_recruitment_roster_state


LOG = logging.getLogger(__name__)
_RED = discord.Colour.from_rgb(206, 34, 54)
_BIRTHDAY_MARKER = "GOD_BIRTHDAY_PANEL:v1"
_BIRTHDAY_PAGE_SIZE = 15
# Discord confirms a missing member or user, or that their DMs cannot be reached.
_UNAVAILABLE_REPORT_RECIPIENT_CODES = frozenset({10007, 10013, 50007, 50278})


class FamilyReportDeliveryUnavailable(RuntimeError):
    """A validated report can be delivered when temporary dependencies recover."""


def _plain_name(name: str) -> str:
    clean = re.sub(r"<(?:@!?|@&|#)[0-9]+>", " ", name)
    clean = re.sub(r"[<>\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", clean)
    return " ".join(clean.split())[:80]


def _marker(key: str) -> str:
    return "GOD • " + hashlib.sha256(key.encode()).hexdigest()[:24]


def _report_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    if not rows:
        return ["Нет записей за этот период."]

    def line(cells: list[str]) -> str:
        safe = [discord.utils.escape_mentions(discord.utils.escape_markdown(cell.replace("|", "¦"))) for cell in cells]
        return "| " + " | ".join(safe) + " |"

    separator = "| " + " | ".join(["---"] * len(headers)) + " |"
    return [line(headers), separator, *(line(row) for row in rows)]


def _short_list(rows: list[str], *, limit: int = 5, empty: str = "Нет записей") -> str:
    if not rows:
        return empty
    shown = rows[:limit]
    if len(rows) > limit:
        shown.append(f"Ещё {len(rows) - limit} в файле отчёта")
    return "\n".join(shown)


def _birthday_calendar_page(
    rows: list[CalendarBirthday], *, today: date, page: int,
) -> tuple[discord.Embed, int, int]:
    pages = max(1, (len(rows) + _BIRTHDAY_PAGE_SIZE - 1) // _BIRTHDAY_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    first = page * _BIRTHDAY_PAGE_SIZE
    shown = []
    for row in rows[first:first + _BIRTHDAY_PAGE_SIZE]:
        name = discord.utils.escape_mentions(discord.utils.escape_markdown(row.name))
        today_label = " · сегодня" if row.next_on == today else ""
        shown.append(f"**{row.day:02d}.{row.month:02d}** · {name}{today_label}")
    embed = discord.Embed(
        title="Дни рождения семьи",
        description="\n".join(shown) if shown else "Зарегистрированных дней рождения пока нет.",
        colour=_RED,
    )
    embed.set_footer(text=f"Дат в календаре: {len(rows)} · Страница {page + 1} из {pages}")
    return embed, page, pages


class BirthdayModal(discord.ui.Modal, title="Мой день рождения"):
    def __init__(self, cog: FamilyReportCog, member: discord.Member, birthday: Birthday | None) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.owner_id = member.id
        self.birthday = discord.ui.TextInput(
            required=True, max_length=5, placeholder="15.07",
            default=f"{birthday.day:02d}.{birthday.month:02d}" if birthday else None,
        )
        self.public = discord.ui.TextInput(
            required=False, max_length=3, placeholder="да",
            default="да" if birthday and birthday.public_greeting else None,
        )
        self.add_item(discord.ui.Label(text="День и месяц (ДД.ММ)", component=self.birthday))
        self.add_item(discord.ui.Label(text="Поздравить в канале семьи? (да / нет)", component=self.public))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.owner_id or not self.cog.is_family_interaction(interaction):
            await interaction.response.send_message("Доступно участникам семьи GOD.", ephemeral=True)
            return
        public_answer = self.public.value.strip().casefold()
        if public_answer not in {"да", "нет", ""}:
            await interaction.response.send_message("Укажите «да» или «нет» для поздравления в канале.", ephemeral=True)
            return
        try:
            birthday = await self.cog.reports.save_birthday(
                self.owner_id, self.birthday.value, public_greeting=public_answer == "да",
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        destination = ("в закрытом канале семьи или лично, если канал недоступен"
                       if birthday.public_greeting else "в личных сообщениях")
        await interaction.response.send_message(
            f"Сохранили {birthday.day:02d}.{birthday.month:02d}. Дата видна в календаре семьи. Поздравим {destination}.",
            ephemeral=True,
        )


class BirthdayCalendarView(discord.ui.View):
    def __init__(self, cog: FamilyReportCog, owner_id: int) -> None:
        super().__init__(timeout=900)
        self.cog = cog
        self.owner_id = owner_id
        self.page = 0

    async def show(self, interaction: discord.Interaction, *, step: int = 0, first: bool = False) -> None:
        if (interaction.user.id != self.owner_id or not self.cog.is_family_interaction(interaction)
                or interaction.guild is None):
            await interaction.response.send_message("Календарь доступен участникам семьи GOD.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=first)
        today, rows = await self.cog._birthday_calendar(interaction.guild)
        embed, self.page, pages = _birthday_calendar_page(rows, today=today, page=self.page + step)
        self.previous.disabled = self.page == 0
        self.following.disabled = self.page == pages - 1
        await interaction.edit_original_response(embed=embed, view=self, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Назад", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.show(interaction, step=-1)

    @discord.ui.button(label="Дальше", style=discord.ButtonStyle.secondary)
    async def following(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.show(interaction, step=1)

    @discord.ui.button(label="Обновить", style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.show(interaction)


class BirthdayView(discord.ui.View):
    def __init__(self, cog: FamilyReportCog) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        if cog.birthday_calendar_url:
            self.add_item(discord.ui.Button(label="На сайте", url=cog.birthday_calendar_url, row=0))

    @discord.ui.button(label="Открыть календарь", style=discord.ButtonStyle.secondary,
                       custom_id="god:family:birthday_calendar:v1", row=0)
    async def open_calendar(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await BirthdayCalendarView(self.cog, interaction.user.id).show(interaction, first=True)

    @discord.ui.button(label="Указать день рождения", style=discord.ButtonStyle.primary,
                       custom_id="god:family:birthday:v1", row=0)
    async def open_birthday(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if not self.cog.is_family_interaction(interaction) or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Доступно участникам семьи GOD.", ephemeral=True)
            return
        existing = await self.cog.reports.birthdays({interaction.user.id})
        await interaction.response.send_modal(BirthdayModal(self.cog, interaction.user, existing[0] if existing else None))


class FamilyReportCog(commands.Cog):
    def __init__(
        self, bot: commands.Bot, reports: FamilyReports, activity: ActivityService, *, guild_id: int,
        family_role_id: int, recruiter_role_id: int, birthday_channel_id: int | None,
        voice_ids: frozenset[int], presence_enabled: bool, birthday_calendar_url: str | None = None,
    ) -> None:
        self.bot = bot
        self.reports = reports
        self.activity = activity
        self.guild_id = guild_id
        self.family_role_id = family_role_id
        self.recruiter_role_id = recruiter_role_id
        self.birthday_channel_id = birthday_channel_id
        self.birthday_calendar_url = birthday_calendar_url
        self.voice_ids = voice_ids
        self.presence_enabled = presence_enabled
        self.birthday_view = BirthdayView(self)
        self._presence: dict[int, datetime] = {}
        self._closed_presence: deque[tuple[dict[int, datetime], datetime]] = deque()
        self._presence_lock = asyncio.Lock()
        self._roster_lock = asyncio.Lock()
        self._roster_session: object | None = None
        self._roster_ready = False
        self._last_birthday_check: tuple[date, int] | None = None
        self._birthday_panel_lock = asyncio.Lock()
        self._birthday_panel_message: discord.Message | None = None
        self._birthday_panel_count: int | None = None
        self._recruitment_report_wait: tuple[date, datetime] | None = None

    async def cog_load(self) -> None:
        self.bot.add_view(self.birthday_view)
        self.notification_worker.start()

    async def cog_unload(self) -> None:
        self.notification_worker.cancel()
        self.birthday_view.stop()
        await self._checkpoint_presence(datetime.now(UTC), close=True)

    def _has_role(self, member: discord.Member, role_id: int) -> bool:
        return not member.bot and any(role.id == role_id for role in member.roles)

    def is_family_interaction(self, interaction: discord.Interaction) -> bool:
        return bool(
            interaction.guild_id == self.guild_id
            and isinstance(interaction.user, discord.Member)
            and self._has_role(interaction.user, self.family_role_id)
        )

    def _members(self, guild: discord.Guild) -> dict[int, discord.Member]:
        return {member.id: member for member in guild.members if self._has_role(member, self.family_role_id)}

    def _birthday_channel(
        self, guild: discord.Guild, *, fetched: discord.TextChannel | None = None,
    ) -> discord.TextChannel | None:
        if not self.birthday_channel_id or guild.id != self.guild_id or guild.me is None:
            return None
        channel = guild.get_channel(self.birthday_channel_id) if fetched is None else fetched
        family = guild.get_role(self.family_role_id)
        if (not isinstance(channel, discord.TextChannel) or family is None
                or channel.id != self.birthday_channel_id or channel.guild.id != guild.id):
            return None
        if channel.overwrites_for(guild.default_role).view_channel is not False:
            return None
        if any(rule.view_channel is True and target.id not in {family.id, guild.me.id}
               for target, rule in channel.overwrites.items()):
            return None
        bot_permissions = channel.permissions_for(guild.me)
        if (channel.permissions_for(guild.default_role).view_channel
            or not channel.permissions_for(family).view_channel or not bot_permissions.view_channel
            or not bot_permissions.send_messages or not bot_permissions.embed_links or not bot_permissions.read_message_history):
            return None
        return channel

    async def _birthday_channel_still_private(self, guild: discord.Guild) -> bool:
        if self._birthday_channel(guild) is None:
            return False
        try:
            channel = await guild.fetch_channel(self.birthday_channel_id)
        except (discord.NotFound, discord.Forbidden):
            return False
        return isinstance(channel, discord.TextChannel) and self._birthday_channel(guild, fetched=channel) is not None

    async def _birthday_calendar(self, guild: discord.Guild) -> tuple[date, list[CalendarBirthday]]:
        today = datetime.now(self.reports.timezone).date()
        names = {member.id: _plain_name(member.display_name) or "Участник GOD" for member in self._members(guild).values()}
        return today, calendar_birthdays(await self.reports.birthdays(set(names)), names, today=today)

    async def _ensure_birthday_panel(self, guild: discord.Guild) -> None:
        channel = self._birthday_channel(guild)
        if channel is None:
            return
        async with self._birthday_panel_lock:
            _, rows = await self._birthday_calendar(guild)
            count = len(rows)
            if self._birthday_panel_message is not None and self._birthday_panel_count == count:
                return
            embed = discord.Embed(
                title="🎂 Дни рождения GOD",
                description=(f"Дат в календаре: **{count}**\n"
                             "Укажи день и месяц, чтобы добавить дату или изменить поздравление."),
                colour=_RED,
            )
            set_panel_footer(embed, _BIRTHDAY_MARKER)
            existing = self._birthday_panel_message or await self._find_message(channel, _BIRTHDAY_MARKER)
            if not await self._birthday_channel_still_private(guild):
                return
            args = {"embed": embed, "view": self.birthday_view, "allowed_mentions": discord.AllowedMentions.none()}
            try:
                if existing is None:
                    existing = await channel.send(**args)
                else:
                    await existing.edit(**args)
                if not existing.pinned:
                    await existing.pin(reason="Панель дней рождения GOD")
            except discord.NotFound:
                self._birthday_panel_message = None
                return
            self._birthday_panel_message = existing
            self._birthday_panel_count = count

    @commands.Cog.listener()
    async def on_raw_message_delete(self, event: discord.RawMessageDeleteEvent) -> None:
        if (event.guild_id == self.guild_id and event.channel_id == self.birthday_channel_id
                and self._birthday_panel_message is not None and event.message_id == self._birthday_panel_message.id):
            self._birthday_panel_message = None

    async def _find_message(
        self, channel: Any, marker: str, *, after: datetime | None = None
    ) -> discord.Message | None:
        marker_fragment = f"#{audit_delivery_fragment(marker)}"
        async for message in channel.history(limit=None, after=after, oldest_first=False):
            if message.author.id == getattr(self.bot.user, "id", None) and any(
                embed.footer.text == marker or str(embed.footer.icon_url or "").endswith(marker_fragment)
                for embed in message.embeds
            ):
                return message
        return None

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        self._birthday_panel_message = None
        guild = await self._start_roster_session()
        if guild is not None:
            try:
                await self._ensure_birthday_panel(guild)
            except discord.HTTPException:
                LOG.warning("Birthday panel could not be updated")

    async def _start_roster_session(self) -> discord.Guild | None:
        self._roster_session = object()
        self._roster_ready = False
        guild = self.bot.get_guild(self.guild_id)
        return guild if guild is not None and await self._ensure_roster(guild) else None

    async def _ensure_roster(self, guild: discord.Guild) -> bool:
        session = self._roster_session
        async with self._roster_lock:
            if session is None or session is not self._roster_session or guild.unavailable:
                return False
            if self._roster_ready:
                return True
            try:
                if not guild.chunked:
                    await guild.chunk(cache=True)
                roster = {
                    member.id: (self._has_role(member, self.family_role_id), self._has_role(member, self.recruiter_role_id))
                    for member in guild.members if not member.bot
                }
                await self.reports.observe_roster(
                    {user: roles for user, roles in roster.items() if any(roles)},
                    display_names={member.id: _plain_name(member.display_name) for member in guild.members if member.id in roster},
                )
                if session is not self._roster_session or guild.unavailable:
                    return False
                await self._restart_presence(guild)
            except sqlite3.OperationalError as error:
                if not sqlite_lock_contention(error):
                    raise
                LOG.warning("GOD family roster initialization will retry after SQLite contention")
                return False
            self._roster_ready = session is self._roster_session and not guild.unavailable
            return self._roster_ready

    @commands.Cog.listener()
    async def on_disconnect(self) -> None:
        self._roster_session = None
        self._roster_ready = False
        await self._checkpoint_presence(datetime.now(UTC), close=True)

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        await self._start_roster_session()

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if after.guild.id != self.guild_id or after.bot:
            return
        old_family = self._has_role(before, self.family_role_id)
        family = self._has_role(after, self.family_role_id)
        old_recruiter = self._has_role(before, self.recruiter_role_id)
        recruiter = self._has_role(after, self.recruiter_role_id)
        if (old_family, old_recruiter) != (family, recruiter) or ((family or recruiter) and before.display_name != after.display_name):
            await self.reports.observe_roles(
                after.id, family=family, recruiter=recruiter,
                family_added=family and not old_family, now=datetime.now(UTC),
                display_name=_plain_name(after.display_name),
            )
            await self._set_presence(after)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.guild.id != self.guild_id or member.bot:
            return
        family = self._has_role(member, self.family_role_id)
        recruiter = self._has_role(member, self.recruiter_role_id)
        if family or recruiter:
            await self.reports.observe_roles(member.id, family=family, recruiter=recruiter,
                                             family_added=family, now=datetime.now(UTC), display_name=_plain_name(member.display_name))

    @commands.Cog.listener()
    async def on_raw_member_remove(self, event: discord.RawMemberRemoveEvent) -> None:
        if event.guild_id != self.guild_id or event.user.bot:
            return
        await self.reports.observe_roles(event.user.id, family=False, recruiter=False,
                                         family_added=False, now=datetime.now(UTC))
        await self._set_presence(event.user, leaving=True)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if (member.guild.id == self.guild_id and before.channel != after.channel
            and self._has_role(member, self.family_role_id) and any(
                channel is not None and channel.id in self.voice_ids and channel != member.guild.afk_channel
                for channel in (before.channel, after.channel)
            )):
            await self.reports.observe_voice(member.id, now=datetime.now(UTC))

    @commands.Cog.listener()
    async def on_presence_update(self, _before: discord.Member, after: discord.Member) -> None:
        if after.guild.id == self.guild_id:
            await self._set_presence(after)

    def _online(self, member: discord.Member) -> bool:
        return self._has_role(member, self.family_role_id) and member.status in {
            discord.Status.online, discord.Status.idle, discord.Status.dnd,
        }

    async def _flush_presence(self) -> None:
        if not self._closed_presence:
            return

        async def persist_closed() -> None:
            while self._closed_presence:
                starts, end = self._closed_presence[0]
                await self.reports.record_presence(starts, end)
                self._closed_presence.popleft()

        # A cancelled checkpoint must wait for the write to settle before releasing the lock.
        write = asyncio.create_task(persist_closed())
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await asyncio.gather(write, return_exceptions=True)
            raise

    async def _set_presence(self, member: discord.Member | discord.User, *, leaving: bool = False) -> None:
        if not self.presence_enabled:
            return
        now = datetime.now(UTC)
        online = not leaving and isinstance(member, discord.Member) and self._online(member)
        async with self._presence_lock:
            if online:
                self._presence.setdefault(member.id, now)
            elif (started := self._presence.pop(member.id, None)) is not None:
                self._closed_presence.append(({member.id: started}, now))
            try:
                await self._flush_presence()
            except sqlite3.OperationalError as error:
                if not sqlite_lock_contention(error):
                    raise
                LOG.warning("GOD presence interval will retry after SQLite contention")

    async def _restart_presence(self, guild: discord.Guild) -> None:
        if not self.presence_enabled:
            return
        now = datetime.now(UTC)
        async with self._presence_lock:
            if self._presence:
                self._closed_presence.append((self._presence, now))
            self._presence = {member.id: now for member in self._members(guild).values() if self._online(member)}
            await self._flush_presence()

    async def _checkpoint_presence(self, now: datetime, *, close: bool = False) -> None:
        if not self.presence_enabled:
            return
        async with self._presence_lock:
            if self._presence:
                self._closed_presence.append((self._presence, now))
            self._presence = {} if close else {
                user_id: max(now, started) for user_id, started in self._presence.items()
            }
            await self._flush_presence()

    async def _dm_or_greeting(
        self, channel: Any, *, key: str, day: date, embed: discord.Embed | list[discord.Embed], now: datetime,
        attachment: tuple[str, bytes] | None = None, content: str | None = None,
        mention: discord.Member | None = None, mention_role: discord.Role | None = None,
        before_send: Callable[[], Awaitable[bool]] | None = None,
        on_delivery: Callable[[discord.Message, bool], Awaitable[None]] | None = None,
        retry_requested_at: datetime | None = None,
    ) -> bool:
        if await self.reports.notification_recorded(key, retry_requested_at=retry_requested_at):
            return True
        marker = _marker(key)
        existing = await self._find_message(channel, marker, after=self.reports.day_start(day))
        recovered = existing is not None
        if existing is None:
            if before_send is not None and not await before_send():
                return False
            kwargs: dict[str, Any] = {
                "nonce": marker.removeprefix("GOD • "),
                "allowed_mentions": discord.AllowedMentions(
                    users=[mention] if mention else False, roles=[mention_role] if mention_role else False,
                    everyone=False, replied_user=False,
                ),
            }
            if isinstance(embed, list):
                if not 1 <= len(embed) <= 4:
                    raise ValueError("A family report needs one to four cards")
                first = embed[0].copy()
                set_panel_footer(first, marker)
                kwargs["embeds"] = [first, *embed[1:]]
            else:
                first = embed.copy()
                set_panel_footer(first, marker)
                kwargs["embed"] = first
            if attachment is not None:
                filename, data = attachment
                kwargs["file"] = discord.File(io.BytesIO(data), filename=filename)
            try:
                existing = await channel.send(content, **kwargs)
            finally:
                if "file" in kwargs:
                    kwargs["file"].close()
        if on_delivery is not None:
            await on_delivery(existing, recovered)
        await self.reports.record_notification(key, sent=True, now=now, retry_requested_at=retry_requested_at)
        return True

    async def _birthday_greetings(self, guild: discord.Guild, today: date, now: datetime) -> None:
        slot = today, int(now.timestamp()) // 300
        if guild.id != self.guild_id or self._last_birthday_check == slot:
            return
        members = self._members(guild)
        channel = self._birthday_channel(guild)
        for birthday in await self.reports.birthdays(set(members)):
            if birthday.next_on_or_after(today) != today:
                continue
            member = members[birthday.user_id]
            key = f"birthday:{self.guild_id}:{today.isoformat()}:{member.id}"
            if await self.reports.notification_recorded(key):
                continue
            embed = discord.Embed(title="🎉 С днём рождения!",
                description="GOD Dynasty желает тебе удачных игр, хороших людей рядом и ярких моментов.", colour=_RED)
            try:
                if birthday.public_greeting and channel is not None:
                    sent = await self._dm_or_greeting(
                        channel, key=key, day=today, embed=embed, now=now, content=member.mention, mention=member,
                        before_send=lambda: self._birthday_channel_still_private(guild),
                    )
                    if sent:
                        continue
                await self._dm_or_greeting(await member.create_dm(), key=key, day=today, embed=embed, now=now)
            except discord.Forbidden:
                await self.reports.record_notification(key, sent=False, now=now)
            except (discord.HTTPException, aiohttp.ClientError, TimeoutError):
                LOG.warning("Temporary failure delivering GOD birthday greeting")
        self._last_birthday_check = slot

    async def _family_assignments_from_audit(
        self, guild: discord.Guild, *, start: datetime, end: datetime,
    ) -> set[int] | None:
        added: set[int] = set()
        try:
            async with asyncio.timeout(12):
                async for entry in guild.audit_logs(
                    action=discord.AuditLogAction.member_role_update, limit=None, before=end,
                    after=start - timedelta(milliseconds=1), oldest_first=True,
                ):
                    user_id = getattr(entry.target, "id", None)
                    if isinstance(user_id, int) and user_id > 0 and not getattr(entry.target, "bot", False) and any(
                        role.id == self.family_role_id for role in getattr(entry.after, "roles", ())
                    ):
                        added.add(user_id)
        except (discord.HTTPException, aiohttp.ClientError, TimeoutError):
            LOG.warning("Discord audit lookup for GOD family role changes was unavailable")
            return None
        return added

    async def _recruitment_discord_members(self, guild: discord.Guild) -> dict | None:
        try:
            async with asyncio.timeout(12):
                members = {
                    str(member.id): SimpleNamespace(
                        roles=frozenset(role.id for role in member.roles), display_name=member.display_name,
                        bot=member.bot, joined_at=member.joined_at.isoformat() if member.joined_at else None,
                    )
                    async for member in guild.fetch_members(limit=None)
                    if member.guild.id == guild.id
                }
        except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, TimeoutError):
            LOG.warning("Discord roster check unavailable for the GOD recruitment report")
            members = None
        return members or None

    def _recruitment_settings(self, guild: discord.Guild):
        settings = getattr(self.bot, "settings", None)
        if (settings is not None and settings.guild_id == guild.id == self.guild_id
                and getattr(settings, "majestic_family_snapshot_path", None) is not None):
            return settings
        return None

    async def _read_recruitment_report(
        self, guild: discord.Guild, *, start: datetime, end: datetime, now: datetime,
    ) -> RecruitmentRosterReport | None:
        if (settings := self._recruitment_settings(guild)) is None:
            return None
        members = await self._recruitment_discord_members(guild)
        return await read_recruitment_roster_report(
            self.reports.database, settings, start=start, end=end, now=now, discord_members=members,
        )

    async def _reconcile_recruitment_cases(self, guild: discord.Guild) -> None:
        settings = self._recruitment_settings(guild)
        if settings is None or settings.shadow_mode:
            return
        discord_members = await self._recruitment_discord_members(guild)
        checked = datetime.now(UTC)
        status, source_at, _, tracked = await read_recruitment_roster_state(
            self.reports.database, settings, now=checked, discord_members=discord_members,
        )
        await RecruitmentCases(self.reports.database, guild.id).reconcile(
            roster_status=status, source_at=source_at, checked_at=checked, discord_checked=discord_members is not None,
            members={m["static_id"]: (m["name"], m.get("discord_link_status", "unavailable")) for m in tracked},
        )

    async def _recruiter_news_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        settings = getattr(self.bot, "settings", None)
        if (settings is None or settings.shadow_mode or guild.id != self.guild_id or settings.guild_id != guild.id
                or guild.me is None or _RECRUITER_NEWS_CHANNEL_ID is None or _RECRUITER_NEWS_CATEGORY_ID is None):
            return None
        channel = await guild.fetch_channel(_RECRUITER_NEWS_CHANNEL_ID)
        if (channel.id != _RECRUITER_NEWS_CHANNEL_ID or channel.guild.id != guild.id
                or channel.type != discord.ChannelType.text or channel.category_id != _RECRUITER_NEWS_CATEGORY_ID):
            return None
        if channel.overwrites_for(guild.default_role).view_channel is not False:
            return None
        family = guild.get_role(self.family_role_id)
        recruiter = guild.get_role(self.recruiter_role_id)
        if family is None or recruiter is None or channel.permissions_for(family).view_channel:
            return None
        recruiter_permissions = channel.permissions_for(recruiter)
        if not recruiter_permissions.view_channel or not recruiter_permissions.read_message_history:
            return None
        allowed = settings.recruiter_role_ids | settings.leadership_role_ids | {guild.me.id}
        if any(overwrite.view_channel is True and target.id not in allowed
               for target, overwrite in channel.overwrites.items()):
            return None
        permissions = channel.permissions_for(guild.me)
        if not all(getattr(permissions, flag) for flag in (
            "view_channel", "read_message_history", "send_messages", "embed_links", "attach_files",
        )):
            return None
        return channel

    async def _daily_recruiter_digest(
        self, guild: discord.Guild, dispatch: ScheduledReportDispatch, now: datetime,
    ) -> None:
        settings = self._recruitment_settings(guild)
        if (settings is None or settings.shadow_mode
                or _RECRUITER_NEWS_CHANNEL_ID is None or _RECRUITER_NEWS_CATEGORY_ID is None):
            return
        key = f"recruiter-report:{guild.id}:{dispatch.day.isoformat()}:{_RECRUITER_NEWS_CHANNEL_ID}"
        day = dispatch.day.isoformat()
        cases = RecruitmentCases(self.reports.database, guild.id)
        if await self.reports.notification_recorded(key):
            if await cases.delivery(day) is None and (channel := await self._recruiter_news_channel(guild)) is not None:
                existing = await self._find_message(channel, _marker(key), after=self.reports.day_start(dispatch.day))
                if existing is not None:
                    await cases.save_delivery(day=day, message_id=existing.id, delivered_at=existing.created_at, complete=None)
            return
        channel = await self._recruiter_news_channel(guild)
        recruiter = guild.get_role(self.recruiter_role_id)
        if channel is None or recruiter is None:
            raise FamilyReportDeliveryUnavailable("The GOD recruiter news channel is unavailable or not private")
        report_day, start, end = self.reports.report_window(dispatch.day, now, include_today=False)
        roster, decisions = await asyncio.gather(
            self._read_recruitment_report(guild, start=start, end=end, now=now),
            self.reports.accepted_between(start, end),
        )
        if roster is None:
            raise FamilyReportDeliveryUnavailable("No GOD Majestic roster is configured for the recruitment report")
        complete = roster.roster_status == "ready" and roster.discord_checked and roster.journal_status == "complete"
        if not complete:
            if self._recruitment_report_wait is None or self._recruitment_report_wait[0] != dispatch.day:
                self._recruitment_report_wait = dispatch.day, now
            if now - self._recruitment_report_wait[1] < timedelta(minutes=7):
                return
        embed, text = render_recruitment_roster(
            roster, report_day=report_day, roster_url=self.bot.settings.public_base_url + "/staff/roster",
            accepted_count=len(decisions),
        )

        async def channel_still_private() -> bool:
            current = await self.reports.due_dispatches(datetime.now(UTC))
            return (any(candidate.day == dispatch.day and candidate.effective_at == dispatch.effective_at
                        and candidate.scheduled_at == dispatch.scheduled_at for candidate in current)
                    and await self._recruiter_news_channel(guild) is not None)

        async def record_publication(message: discord.Message, recovered: bool) -> None:
            await cases.save_delivery(day=day, message_id=message.id, delivered_at=message.created_at,
                                      complete=None if recovered else complete)

        await self._dm_or_greeting(
            channel, key=key, day=dispatch.day, embed=embed, now=now,
            content=f"{recruiter.mention} Ежедневная сводка рекрутеров.", mention_role=recruiter,
            attachment=(f"GOD-recruiters-{report_day.isoformat()}.md", text.encode("utf-8")),
            before_send=channel_still_private, on_delivery=record_publication,
        )

    async def _daily_digest(
        self, guild: discord.Guild, today: date, now: datetime, settings: FamilyReportSettings,
        *, revision: str | None = None, retry_transient: bool = False, include_today: bool = False,
        scheduled_dispatch: ScheduledReportDispatch | None = None,
        observed_until: datetime | None = None, retry_requested_at: datetime | None = None,
    ) -> None:
        if revision is not None and (
            not 1 <= len(revision) <= 40 or not revision.isascii()
            or not all(char.isalnum() or char in "-_" for char in revision)
        ):
            raise ValueError("Invalid family report revision")
        pending: list[tuple[int, str]] = []
        for raw_id in settings.recipient_ids:
            key = report_notification_key(self.guild_id, today, raw_id, revision, include_today=include_today)
            if not await self.reports.notification_recorded(key, retry_requested_at=retry_requested_at):
                pending.append((int(raw_id), key))
        if not pending:
            return
        report_day, start, end = self.reports.report_window(today, observed_until or now, include_today=include_today)
        cutoff = {"observed_until": end} if include_today else {}
        members = self._members(guild)
        display_names = {member.id: _plain_name(member.display_name) for member in guild.members if not member.bot}
        activity_rows, counted_messages, context, recruiters, decisions, birthdays, presence, audited_assignments = await asyncio.gather(
            self.activity.preview_day(report_day, **cutoff), self.reports.counted_messages(report_day, **cutoff),
            self.reports.member_activity_context(**cutoff),
            self.reports.recruitment(start, end), self.reports.accepted_between(start, end),
            self.reports.birthdays(set(members)), self.reports.presence(report_day, **cutoff),
            self._family_assignments_from_audit(guild, start=start, end=end),
        )
        activity = {row.user_id: row for row in activity_rows}
        cards, text = self._render_digest(
            today=today, members=members, activity=activity, context=context, recruiters=recruiters,
            decisions=decisions, birthdays=birthdays, presence=presence, settings=settings,
            audited_assignments=audited_assignments, counted_messages=counted_messages, display_names=display_names,
            observed_at=end if include_today else None, report_day=report_day,
        )
        try:
            roster = await self._read_recruitment_report(guild, start=start, end=end, now=now)
            if roster is not None:
                roster_card, roster_text = render_recruitment_roster(
                    roster, report_day=report_day, roster_url=self.bot.settings.public_base_url + "/staff/roster",
                    accepted_count=len(decisions),
                )
                cards.append(roster_card)
                text += "\n\n" + roster_text
        except (OSError, sqlite3.Error, TimeoutError):
            LOG.warning("GOD family report could not add the recruitment roster section", exc_info=True)
        needs_retry = False
        for user_id, key in pending:
            async def recipient_allowed() -> bool:
                if scheduled_dispatch is not None:
                    return await self.reports.automatic_dispatch_current(
                        scheduled_dispatch, str(user_id), now=datetime.now(UTC),
                    )
                if revision is not None:
                    return str(user_id) in (await self.reports.settings()).recipient_ids
                return True

            async def record_unavailable() -> None:
                if scheduled_dispatch is not None and not await recipient_allowed():
                    return
                await self.reports.record_notification(
                    key, sent=False, now=now, retry_requested_at=retry_requested_at,
                )

            try:
                async with asyncio.timeout(15 if retry_transient or scheduled_dispatch is not None else None):
                    if not await recipient_allowed():
                        if revision is not None:
                            await record_unavailable()
                        continue
                    member = await guild.fetch_member(user_id)
                    if member.bot:
                        await record_unavailable()
                        continue
                    delivered = await self._dm_or_greeting(
                        await member.create_dm(), key=key, day=today, embed=cards, now=now,
                        content="Обновлённая сводка." if revision and revision != MANUAL_REPORT_REVISION else None,
                        attachment=(f"GOD-Dynasty-{report_day.isoformat()}.md", text.encode("utf-8")),
                        before_send=recipient_allowed if scheduled_dispatch is not None or revision is not None else None,
                        retry_requested_at=retry_requested_at,
                    )
                    if not delivered and revision is not None:
                        await record_unavailable()
            except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, TimeoutError) as error:
                if isinstance(error, discord.HTTPException) and error.code in _UNAVAILABLE_REPORT_RECIPIENT_CODES:
                    await record_unavailable()
                else:
                    LOG.warning("Temporary failure delivering GOD family report")
                    needs_retry = True
        if retry_transient and needs_retry:
            raise FamilyReportDeliveryUnavailable("Some family report deliveries need to be retried")

    async def deliver_manual_report(self, guild: discord.Guild, payload: Mapping[str, Any]) -> int:
        if guild.id != self.guild_id:
            raise ValueError("Invalid queued family report guild")
        if not self._roster_ready or guild.unavailable:
            raise FamilyReportDeliveryUnavailable("The GOD family roster is unavailable")
        now = datetime.now(UTC)
        day = date.fromisoformat(str(payload["day"]))
        configuration = payload["settings"]
        revision = payload.get("revision", MANUAL_REPORT_REVISION)
        include_today = payload.get("include_today", False)
        if (day > now.astimezone(self.reports.timezone).date() or not isinstance(configuration, Mapping) or type(include_today) is not bool
                or not valid_manual_report_revision(revision)):
            raise ValueError("Invalid queued family report")
        settings = FamilyReportSettings.from_payload(configuration)
        retry_requested_at = None
        if "retry_requested_at" in payload:
            retry_requested_at = datetime.fromisoformat(str(payload["retry_requested_at"]))
            if retry_requested_at.tzinfo is None:
                raise ValueError("Invalid queued family report retry")
        observed_until = await self.reports.manual_report_requested_at(
            self.guild_id, day, revision=revision, include_today=True,
        ) if include_today else None
        await self._daily_digest(
            guild, day, now, settings, revision=revision, retry_transient=True, include_today=include_today,
            observed_until=observed_until, retry_requested_at=retry_requested_at,
        )
        delivery = await self.reports.manual_report_delivery(
            self.guild_id, day, recipient_count=len(settings.recipient_ids), revision=revision, include_today=include_today,
        )
        return delivery["sent"]

    def _render_digest(
        self, *, today: date, members: Mapping[int, discord.Member], activity: Mapping[int, Any],
        context: Mapping[int, dict[str, Any]], recruiters: list[dict[str, Any]],
        decisions: list[dict[str, Any]], birthdays: list[Birthday], presence: Mapping[int, int],
        settings: FamilyReportSettings, audited_assignments: set[int] | None,
        counted_messages: Mapping[int, int], display_names: Mapping[int, str],
        report_day: date | None = None, observed_at: datetime | None = None,
    ) -> tuple[list[discord.Embed], str]:
        report_day = report_day or today - timedelta(days=1)
        period_label = (f"С начала дня до {observed_at.astimezone(self.reports.timezone):%H:%M} МСК"
                        if observed_at is not None else "Итоги дня по МСК")
        idle_cutoff = self.reports.day_start(today - timedelta(days=settings.voice_idle_days)).timestamp()
        new_from = self.reports.day_start(report_day).astimezone(UTC)
        new_before = (observed_at or self.reports.day_start(today)).astimezone(UTC)
        recruiter_since = today - timedelta(days=settings.recruiter_idle_days)
        recruiter_cutoff = self.reports.day_start(recruiter_since)
        recruiter_names = {int(row["user_id"]): str(row.get("display_name") or "") for row in recruiters}
        candidate_names = {int(row["applicant_user_id"]): str(row.get("applicant_display_name") or "") for row in decisions}

        def label(user_id: int) -> str:
            if not user_id:
                return "Исполнитель не указан"
            member = members.get(user_id)
            for name in (display_names.get(user_id), getattr(member, "display_name", ""),
                         context.get(user_id, {}).get("display_name"), recruiter_names.get(user_id),
                         candidate_names.get(user_id)):
                if name and (clean := _plain_name(name)):
                    return clean
            return "Имя недоступно"

        def card_label(user_id: int) -> str:
            return discord.utils.escape_mentions(discord.utils.escape_markdown(label(user_id)))

        def attachment_label(user_id: int) -> str:
            return f"{label(user_id)} ({user_id})" if user_id else label(user_id)

        def stamp(value: datetime) -> str:
            return value.astimezone(self.reports.timezone).strftime("%d.%m.%Y %H:%M")

        members_ordered = sorted(members, key=lambda user: (-getattr(activity.get(user), "voice_seconds", 0), user))
        activity_rows: list[list[str]] = []
        idle_rows: list[list[str]] = []
        unknown_voice_rows: list[list[str]] = []
        top_voice: list[str] = []
        voice_members = voice_total = messages_total = active_members = 0
        assigned_members = set(audited_assignments or ())
        for user_id, seen in context.items():
            assigned_at = seen.get("assigned_at")
            if assigned_at and new_from <= datetime.fromisoformat(assigned_at) < new_before:
                assigned_members.add(user_id)
        for user_id in members_ordered:
            member = members[user_id]
            voice = getattr(activity.get(user_id), "voice_seconds", 0)
            messages = counted_messages.get(user_id, 0)
            voice_total += voice
            messages_total += messages
            if voice or messages:
                active_members += 1
            if voice:
                voice_members += 1
                top_voice.append(f"{card_label(user_id)} — **{format_duration(voice)}**")
            seen = context.get(user_id, {})
            last_voice = seen.get("last_voice_at")
            live_voice = getattr(getattr(member, "voice", None), "channel", None)
            afk = getattr(getattr(member, "guild", None), "afk_channel", None)
            currently_present = (observed_at is None and live_voice is not None
                                 and live_voice.id in self.voice_ids and live_voice != afk)
            if not currently_present and not voice:
                if last_voice is None:
                    unknown_voice_rows.append([attachment_label(user_id)])
                elif last_voice < idle_cutoff:
                    idle_rows.append([attachment_label(user_id), stamp(datetime.fromtimestamp(last_voice, UTC))])
            online = format_duration(presence[user_id]) if self.presence_enabled and user_id in presence else "—"
            last = "—"
            if currently_present:
                last = "Сейчас в голосе"
            elif last_voice is not None:
                last = stamp(datetime.fromtimestamp(last_voice, UTC))
            elif voice:
                last = report_day.strftime("%d.%m.%Y")
            activity_rows.append([attachment_label(user_id), format_duration(voice), _format_number(messages), online, last])

        calendar = sorted(birthdays, key=lambda item: (item.next_on_or_after(today), item.user_id))
        upcoming = [item for item in calendar if (item.next_on_or_after(today) - today).days <= settings.birthday_horizon_days]
        decision_rows = [[
            attachment_label(int(item["applicant_user_id"])), attachment_label(int(item["actor_user_id"] or 0)),
            stamp(datetime.fromisoformat(item["created_at"])),
        ] for item in decisions]
        inactive_recruiters: list[list[str]] = []
        unknown_recruiters: list[list[str]] = []
        recruiter_rows: list[list[str]] = []
        for row in recruiters:
            actor = attachment_label(int(row["user_id"]))
            accepted_at = datetime.fromisoformat(row["last_accepted_at"]) if row["last_accepted_at"] else None
            last_accepted = stamp(accepted_at) if accepted_at else "Нет записи"
            recruiter_rows.append([actor, str(row["claimed"]), str(row.get("invited", 0)), str(row["interviewed"]), str(row["accepted"]),
                                   str(row["rejected"]), last_accepted])
            if row.get("current_recruiter"):
                if accepted_at is None:
                    unknown_recruiters.append([actor])
                elif accepted_at < recruiter_cutoff:
                    inactive_recruiters.append([actor, last_accepted])

        overview = discord.Embed(
            title=f"Ежедневная сводка · {report_day:%d.%m.%Y}", colour=_RED,
            description=f"{period_label}\nВремя в голосе складывается по участникам семьи.",
        )
        overview.add_field(name="Время в голосе", value=f"**{format_duration(voice_total)}**")
        overview.add_field(name="Учтённые сообщения", value=f"**{_format_number(messages_total)}**")
        active_display = f"{_format_number(active_members)} из {_format_number(len(members))}"
        overview.add_field(name="Активные участники", value=f"**{active_display}**")

        voice_lines = [f"Были в голосе **{voice_members}** · без входов {settings.voice_idle_days} дн. **{len(idle_rows)}**"
                       f" · без наблюдений **{len(unknown_voice_rows)}**"]
        if top_voice:
            voice_lines.append(_short_list(top_voice, limit=3))
        overview.add_field(name="🎧 Голосовая активность", inline=False, value="\n".join(voice_lines))

        assignment_title = "Получили роль GOD" if audited_assignments is not None else "Выдачи роли GOD по данным бота"
        assignments_caption = "получили роль GOD" if audited_assignments is not None else "выдачи роли GOD по данным бота"
        acceptance_lines = [f"Принятые заявки · **{_format_number(len(decisions))}** · "
                            f"{assignments_caption} **{_format_number(len(assigned_members))}**"]
        if decisions:
            acceptance_lines.append(_short_list([
                f"{card_label(int(row['applicant_user_id']))} → {card_label(int(row['actor_user_id'] or 0))}"
                for row in decisions
            ], limit=2))
        overview.add_field(name="📝 Приём в семью", inline=False, value="\n".join(acceptance_lines))
        overview.add_field(name=f"Рекрутеры · {recruiter_since:%d.%m}–{report_day:%d.%m}", inline=False,
                           value=f"Без приёмов за {settings.recruiter_idle_days} дн. **{len(inactive_recruiters)}**"
                                 f" · без истории приёмов **{len(unknown_recruiters)}**")

        overview.add_field(name=f"🎂 Дни рождения · {settings.birthday_horizon_days} дн.", inline=False, value=_short_list([
            f"**{item.next_on_or_after(today):%d.%m}** — {card_label(item.user_id)}" for item in upcoming
        ], limit=3, empty="В этом периоде дат нет"))

        headers = ["Участник", "Время в голосе", "Учтённые сообщения", "В сети", "Последнее наблюдение в голосе"]
        if not self.presence_enabled or observed_at is not None:
            headers.pop(3)
            for row in activity_rows:
                row.pop(3)
        sections = [
            ("Активность участников", headers, activity_rows),
            (f"Давно не заходили в голос ({settings.voice_idle_days} дн.)", ["Участник", "Последний голос"], idle_rows),
            ("Входы в голос не наблюдались", ["Участник"], unknown_voice_rows),
            (assignment_title, ["Участник"], [[attachment_label(user)] for user in sorted(assigned_members)]),
            ("Принятые заявки", ["Кандидат", "Кто принял", "МСК"], decision_rows),
            ("Работа рекрутеров", ["Рекрутер", "Взял", "Вызовы", "Провёл обзвон", "Принял", "Отказы", "Последний приём"], recruiter_rows),
            (f"Рекрутеры без приёма с {recruiter_since:%d.%m.%Y} по {report_day:%d.%m.%Y}",
             ["Рекрутер", "Последний приём"], inactive_recruiters),
            ("Рекрутеры без истории приёмов", ["Рекрутер"], unknown_recruiters),
            (f"Ближайшие дни рождения ({settings.birthday_horizon_days} дн.)", ["Дата", "Участник"], [
                [item.next_on_or_after(today).strftime("%d.%m.%Y"), attachment_label(item.user_id)] for item in upcoming
            ]),
            ("Все дни рождения", ["День и месяц", "Участник"], [
                [f"{item.day:02d}.{item.month:02d}", attachment_label(item.user_id)] for item in calendar
            ]),
        ]
        lines = [f"# Ежедневная сводка GOD Dynasty · {report_day:%d.%m.%Y}", "", period_label, "",
                 f"Активные участники · **{active_display}**",
                 f"Время в голосе · **{format_duration(voice_total)}**",
                 f"Учтённые сообщения · **{_format_number(messages_total)}**",
                 f"Принятые заявки · **{_format_number(len(decisions))}**",
                 f"{assignment_title} · **{_format_number(len(assigned_members))}**", ""]
        for heading, columns, rows in sections:
            lines.extend([f"## {heading}", "", *_report_table(columns, rows), ""])
        lines.extend(["## О данных", "",
            "Время в голосе складывается по участникам семьи. Учитываются сессии в учётных голосовых каналах "
            "без AFK и одиночного времени. Активные участники — те, у кого есть учтённое сообщение или время в голосе. "
            "Сообщения считаются с учётом интервала между ними. Лимит баллов применяется отдельно."])
        if self.presence_enabled and observed_at is None:
            lines.extend(["", "В сети — наблюдавшийся видимый статус Discord. Прочерк означает отсутствие наблюдений."])
        if audited_assignments is None:
            lines.extend(["", "Журнал Discord был недоступен. В разделе основной роли показаны выдачи, которые зафиксировал бот."])
        return [overview], "\n".join(lines)

    @tasks.loop(minutes=1)
    async def notification_worker(self) -> None:
        guild = self.bot.get_guild(self.guild_id)
        if guild is None or guild.unavailable:
            return
        if not self._roster_ready:
            try:
                if not await self._ensure_roster(guild):
                    return
            except Exception:
                LOG.exception("GOD family roster initialization failed")
                return
        now = datetime.now(UTC)
        local = now.astimezone(self.reports.timezone)
        if self.birthday_channel_id is not None:
            try:
                await self._ensure_birthday_panel(guild)
            except Exception:
                LOG.exception("GOD birthday calendar tick failed")
        try:
            await self._checkpoint_presence(now)
        except Exception:
            LOG.exception("GOD presence checkpoint failed")
        try:
            await self._reconcile_recruitment_cases(guild)
        except Exception:
            LOG.exception("GOD recruitment case reconciliation failed")
        if local.hour >= 7:
            try:
                await self._birthday_greetings(guild, local.date(), now)
            except Exception:
                LOG.exception("GOD birthday greeting tick failed")
        try:
            dispatches = await self.reports.due_dispatches(now)
        except Exception:
            LOG.exception("GOD family report schedule check failed")
            return
        for dispatch in dispatches:
            try:
                await self._daily_digest(guild, dispatch.day, now, dispatch.settings, scheduled_dispatch=dispatch)
            except Exception:
                LOG.exception("GOD family report tick failed for %s", dispatch.day.isoformat())
        if dispatches:
            try:
                async with asyncio.timeout(45):
                    await self._daily_recruiter_digest(guild, dispatches[-1], now)
            except Exception:
                LOG.exception("GOD recruiter report tick failed for %s", dispatches[-1].day.isoformat())

    @notification_worker.before_loop
    async def before_notifications(self) -> None:
        await self.bot.wait_until_ready()
