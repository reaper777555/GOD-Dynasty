"""GOD leave panel. Publishing the card is separate from loading its handlers."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord.ext import commands, tasks

from .config import Settings
from .discord_access import discard_missing_dm
from .discord_ui import BRAND_COLOUR, public_site_link, set_panel_footer
from .family_leave import LeaveError, LeaveStore, can_review, review_link
from .member_return import load_open_return


AFK = "god:leave:afk:v1"
LEAVE = "god:leave:apply:v1"
STATUS = "god:leave:status:v1"
_MSK = ZoneInfo("Europe/Moscow")
_NO_MENTIONS = discord.AllowedMentions.none()
_DURATIONS = {15: "15 минут", 30: "30 минут", 40: "40 минут", 60: "1 час",
              90: "1 час 30 минут", 120: "2 часа", 180: "3 часа"}
_STATUS = {"pending": "На рассмотрении", "approved": "Одобрено", "declined": "Отклонено",
           "cancelled": "Отменено", "finished": "Завершено"}
_PLAY = "Играть можно. Вход в игру не завершает отпуск. Участие в делах семьи добровольное."
_REVIEW = "Заявку рассматривает лидер или заместитель."
_LEAVE_RULE = "Сбор можно пропустить, если к его началу отпуск уже одобрен и действует."
_AFK_RULE = "АФК освобождает от сбора, если оформлено до объявления и действует на начало сбора."
_SCHEDULE = (
    "**Как выбрать срок · МСК**\n"
    "Укажи последний день целиком или точное время возврата.\n"
    "> 12–14 июня включительно → возврат 15 июня в 00:00\n"
    "> Для возврата 14 июня в 18:30 выбери «Свои даты и время»."
)
_LOG = logging.getLogger(__name__)
_NETWORK_ERRORS = (discord.RateLimited, aiohttp.ClientError, TimeoutError, OSError)


class _Entry(discord.ui.Button):
    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("LeaveCog")
        if cog is None:
            await interaction.response.send_message("Оформление отпусков временно недоступно.", ephemeral=True)
            return
        await cog.open(interaction, self.custom_id)


def leave_panel(*, art_name: str | None, site: str) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    panel = discord.ui.Container(accent_colour=BRAND_COLOUR)
    if art_name:
        panel.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(
            f"attachment://{art_name}", description="Отпуска семьи GOD Dynasty",
        )))
    panel.add_item(discord.ui.TextDisplay(
        "## Отпуск и АФК\n"
        f"**АФК** · До 3 часов без согласования и смены ника. {_AFK_RULE}\n\n"
        "**Отпуск** · Выбери даты или оформи бессрочно. "
        f"{_REVIEW} {_LEAVE_RULE}\n\n{_PLAY}"
    ))
    panel.add_item(discord.ui.TextDisplay(_SCHEDULE))
    panel.add_item(discord.ui.ActionRow(
        _Entry(label="Отойти до 3 ч", custom_id=AFK, style=discord.ButtonStyle.secondary),
        _Entry(label="Оформить отпуск", custom_id=LEAVE, style=discord.ButtonStyle.primary),
    ))
    panel.add_item(discord.ui.TextDisplay("-# В «Мой статус» можно проверить решение, отменить заявку или вернуться раньше."))
    actions = discord.ui.ActionRow(_Entry(label="Мой статус", custom_id=STATUS, style=discord.ButtonStyle.secondary))
    if base := public_site_link(site):
        actions.add_item(discord.ui.Button(label="Отпуска на сайте", url=base + "dashboard/leave"))
    panel.add_item(actions)
    view.add_item(panel)
    return view


def _dates(first: str, last: str, now: int) -> tuple[int, int | None]:
    """A date alone is inclusive. A supplied return time is the exclusive end."""
    def parse(text: str) -> datetime:
        pattern = "%d.%m.%Y %H:%M" if " " in text else "%d.%m.%Y"
        return datetime.strptime(text, pattern).replace(tzinfo=_MSK)

    try:
        start = parse(first)
        end = parse(last) if last else None
        if end and " " not in last:
            end += timedelta(days=1)
    except (ValueError, OverflowError):
        raise LeaveError("Проверь даты. Укажи ДД.ММ.ГГГГ или ДД.ММ.ГГГГ ЧЧ:ММ.") from None
    if start.date() < datetime.fromtimestamp(now, _MSK).date():
        raise LeaveError("Выбери начало с сегодняшнего дня или позже по МСК.")
    if end and (end <= start or end.timestamp() <= now):
        raise LeaveError("Возврат должен быть в будущем и позже начала отпуска.")
    return int(start.timestamp()), int(end.timestamp()) if end else None


def _when(stamp: int) -> str:
    value = datetime.fromtimestamp(stamp, _MSK)
    return value.strftime("%d.%m.%Y в %H:%M:%S МСК" if value.second else "%d.%m.%Y в %H:%M МСК")


def _period(data: dict) -> str:
    lines = [f"Начало · {_when(data['starts_at'])}"]
    returned = data.get("ended_at")
    if returned is not None and returned != data["ends_at"]:
        lines.append(f"Досрочный возврат · {_when(returned)}")
    elif data["ends_at"] is None:
        lines.append("Срок · бессрочно, без даты окончания")
    else:
        end = datetime.fromtimestamp(data["ends_at"], _MSK)
        if end.time() == datetime.min.time() and data.get("kind") != "afk":
            lines.append(f"По {end - timedelta(days=1):%d.%m.%Y} включительно")
        lines.append(f"Возврат · {_when(data['ends_at'])}")
    return "\n".join(lines)


def _leave_details(data: dict) -> str:
    note = ("На время отпуска в нике будет INACTIVE и дата последнего дня." if data["ends_at"] else
            "В нике будет INACTIVE без даты. Напомним о возврате в ЛС раз в 14 дней.")
    return f"{note}\n{_LEAVE_RULE}\n{_PLAY}"


async def _show(interaction: discord.Interaction, text: str, view: discord.ui.View | None = None) -> None:
    await interaction.edit_original_response(content=text, view=view, allowed_mentions=_NO_MENTIONS)


class _Private(discord.ui.View):
    def __init__(self, cog: LeaveCog, owner: int) -> None:
        super().__init__(timeout=600)
        self.cog, self.owner = cog, owner

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.cog.authorize(interaction, self.owner, modal=isinstance(self, _Dates))


class _OpenStatus(_Private):
    @discord.ui.button(label="Мой статус")
    async def show_status(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.cog.status(interaction)


class _Away(_Private):
    @discord.ui.select(placeholder="Сколько времени тебя не будет?", options=[
        discord.SelectOption(label=label, value=str(minutes)) for minutes, label in _DURATIONS.items()
    ])
    async def duration(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        if len(select.values) != 1 or select.values[0] not in {str(n) for n in _DURATIONS}:
            await _show(interaction, "Выбери время из списка.", self)
            return
        minutes = int(select.values[0])
        estimate = int(time.time()) + minutes * 60
        await _show(interaction, f"**АФК на {_DURATIONS[minutes]}**\n"
                    f"Если подтвердить сейчас, возврат будет {_when(estimate)}.\n"
                    f"Отсчёт начнётся при подтверждении. Согласование не нужно, ник не изменится.\n{_AFK_RULE}",
                    _Confirm(self.cog, self.owner, minutes=minutes))


class _Dates(_Private):
    def __init__(self, cog: LeaveCog, owner: int, *, draft: dict | None = None) -> None:
        super().__init__(cog, owner)
        self.draft = draft or {}

    @discord.ui.button(label="Ближайшие даты", style=discord.ButtonStyle.primary)
    async def quick(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_modal(_LeaveModal(self.cog, self.owner, manual=False, draft=self.draft))

    @discord.ui.button(label="Свои даты и время")
    async def manual(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_modal(_LeaveModal(self.cog, self.owner, manual=True, draft=self.draft))


class _LeaveModal(discord.ui.Modal, title="Заявка на отпуск"):
    def __init__(self, cog: LeaveCog, owner: int, *, manual: bool, draft: dict) -> None:
        super().__init__(timeout=600)
        self.cog, self.owner = cog, owner
        today = datetime.fromtimestamp(time.time(), _MSK).date()
        if manual:
            self.first = discord.ui.TextInput(default=draft.get("first", f"{today:%d.%m.%Y}"), max_length=16)
            self.last = discord.ui.TextInput(required=False, default=draft.get("last"), max_length=16,
                                             placeholder="Пусто — без даты окончания")
        else:
            days = [today + timedelta(days=i) for i in range(24)]
            weekdays = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")

            def options(field: str) -> list[discord.SelectOption]:
                return [discord.SelectOption(
                    label=f"{day:%d.%m.%Y} · {weekdays[day.weekday()]}", value=f"{day:%d.%m.%Y}",
                    default=draft.get(field) == f"{day:%d.%m.%Y}",
                ) for day in days]

            self.first = discord.ui.Select(options=options("first"), placeholder="Выбери первый день", required=True)
            self.last = discord.ui.Select(options=[
                discord.SelectOption(label="Без даты окончания", value="open", default=draft.get("last") == ""),
                *options("last"),
            ], placeholder="Выбери последний день", required=True)
        self.reason = discord.ui.TextInput(style=discord.TextStyle.paragraph, min_length=1, max_length=500,
                                           default=draft.get("reason"))
        self.add_item(discord.ui.Label(
            text="Начало (МСК)", component=self.first,
            description=("ДД.ММ.ГГГГ или ДД.ММ.ГГГГ ЧЧ:ММ. К началу сбора отпуск должен быть одобрен и действовать."
                         if manual else _LEAVE_RULE),
        ))
        self.add_item(discord.ui.Label(
            text="Последний день или возврат (МСК)" if manual else "Последний день включительно (МСК)",
            component=self.last,
            description=("Дата без времени — возврат в 00:00 следующего дня. Пустое поле — бессрочно." if manual else
                         "Возврат в 00:00 следующего дня. Можно выбрать бессрочный отпуск."),
        ))
        self.add_item(discord.ui.Label(text="Причина отпуска", description="Видна тебе и руководству.", component=self.reason))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.cog.authorize(interaction, self.owner):
            return

        def value(field: discord.ui.TextInput | discord.ui.Select) -> str:
            if isinstance(field, discord.ui.TextInput):
                return field.value.strip()
            if len(field.values) != 1 or field.values[0] not in {item.value for item in field.options}:
                raise LeaveError("Выбери даты из списка или введи их вручную.")
            return "" if field.values[0] == "open" else field.values[0]

        try:
            first, last = value(self.first), value(self.last)
        except LeaveError as error:
            await _show(interaction, str(error), _Dates(self.cog, self.owner, draft={"reason": self.reason.value[:500]}))
            return
        reason = self.reason.value.strip()
        try:
            start, end = _dates(first, last, int(time.time()))
            if not 1 <= len(reason) <= 500:
                raise LeaveError("Укажи причину от 1 до 500 знаков.")
        except LeaveError as error:
            draft = dict(first=first, last=last, reason=reason[:500])
            await _show(interaction, str(error), _Dates(self.cog, self.owner, draft=draft))
            return
        data = dict(starts_at=start, ends_at=end, availability="away", reason=reason)
        draft = dict(first=first, last=last, reason=reason)
        await _show(interaction, f"**Проверь заявку на отпуск**\n{_period(data)}\n{_leave_details(data)}\n\n"
                    f"{_REVIEW} Причина видна тебе и руководству.",
                    _Confirm(self.cog, self.owner, request=data, draft=draft))


class _Confirm(_Private):
    def __init__(self, cog: LeaveCog, owner: int, *, minutes: int = 0,
                 request: dict | None = None, finish: dict | None = None, draft: dict | None = None) -> None:
        super().__init__(cog, owner)
        self.minutes, self.request, self.finish = minutes, request, finish
        self.draft = draft
        if minutes:
            self.confirm.label = "Отойти"
        elif finish:
            self.confirm.label = "Подтвердить"
        else:
            self.confirm.label = "Отправить заявку"
            self.cancel.label = "Изменить"

    def _previous(self) -> _Private:
        if self.minutes:
            return _Away(self.cog, self.owner)
        if self.request:
            return _Dates(self.cog, self.owner, draft=self.draft)
        return _OpenStatus(self.cog, self.owner)

    @discord.ui.button(style=discord.ButtonStyle.primary)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        # Consume the confirmation before awaiting storage, even on double-click.
        if self.is_finished():
            return
        self.stop()
        view = _OpenStatus(self.cog, self.owner)
        try:
            if self.finish:
                result = await self.cog.store.finish(self.owner, self.finish["id"], revision=self.finish["revision"])
                title = "С возвращением! Отсутствие завершено." if result["status"] == "finished" else "Заявка отменена."
                text = f"**{title}**\n{_period(result)}"
            elif self.minutes:
                start = int(time.time())
                end = start + self.minutes * 60
                await self.cog.store.submit(self.owner, starts_at=start, ends_at=end,
                                            reason="", availability="away", kind="afk")
                text = f"**АФК на {_DURATIONS[self.minutes]}**\nВозврат · {_when(end)}\nНик не изменился.\n{_AFK_RULE}"
            else:
                await self.cog.store.submit(self.owner, **self.request)
                text = (f"**Заявка на отпуск отправлена**\n{_period(self.request)}\n"
                        f"{_REVIEW} Решение придёт в ЛС, если они открыты.\n{_LEAVE_RULE}\n{_PLAY}")
            if not self.finish:
                text += "\nДля отмены или возврата нажми «Мой статус»."
        except LeaveError as error:
            text = str(error)
            view = self._previous()
        except sqlite3.Error:
            text = "Не удалось подтвердить результат. Проверь «Мой статус» перед повторной попыткой."
        await _show(interaction, text, view)

    @discord.ui.button(label="Назад")
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not self.is_finished():
            self.stop()
            if self.finish:
                await self.cog.status(interaction)
            else:
                text = "Выбери длительность АФК." if self.minutes else "Заявка ещё не отправлена. Измени данные и проверь срок."
                await _show(interaction, text, self._previous())


class _Status(_Private):
    def __init__(self, cog: LeaveCog, owner: int, data: dict, page: int, count: int) -> None:
        super().__init__(cog, owner)
        self.page = page
        self.data = {key: data[key] for key in ("id", "revision", "kind", "starts_at", "ends_at")}
        active = data["status"] == "approved" and data["starts_at"] <= time.time()
        self.finish.label = "Я вернулся" if active else "Отменить заявку"
        if data["status"] not in ("pending", "approved"):
            self.remove_item(self.finish)
        if page == 0:
            self.remove_item(self.previous)
        if page + 1 >= count:
            self.remove_item(self.next_page)

    @discord.ui.button(style=discord.ButtonStyle.primary)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        label = "Завершить отсутствие сейчас?" if button.label == "Я вернулся" else "Отменить заявку?"
        await _show(interaction, f"**{label}**\n{_period(self.data)}", _Confirm(self.cog, self.owner, finish=self.data))

    @discord.ui.button(label="Назад")
    async def previous(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.cog.status(interaction, self.page - 1)

    @discord.ui.button(label="Дальше")
    async def next_page(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.cog.status(interaction, self.page + 1)


class LeaveCog(commands.Cog):
    def __init__(self, bot: commands.Bot, store: LeaveStore, settings: Settings, channel_id: int | None) -> None:
        self.bot, self.store, self.settings, self.channel_id = bot, store, settings, channel_id
        self.panel = leave_panel(art_name=None, site=settings.public_base_url)

    @property
    def notifications_enabled(self) -> bool:
        return self.settings.discord_enabled and not self.settings.shadow_mode and not self.panel.is_finished()

    @property
    def enabled(self) -> bool:
        return self.notifications_enabled and bool(self.channel_id)

    async def cog_load(self) -> None:
        if self.enabled:
            self.bot.add_view(self.panel)
        if self.notifications_enabled:
            self.notifications.start()
            self.review_notifications.start()

    async def cog_unload(self) -> None:
        self.panel.stop()
        self.notifications.cancel()
        self.review_notifications.cancel()

    async def _member(self, guild: discord.Guild, user_id: int) -> discord.Member | None:
        member = await guild.fetch_member(user_id)
        if (member.id == user_id and member.guild.id == self.settings.guild_id and not member.bot
                and not member.pending and any(role.id == self.settings.member_role_id for role in member.roles)
                and await load_open_return(self.store.database, self.settings.guild_id, user_id) is None):
            return member
        return None

    async def authorize(self, interaction: discord.Interaction, owner: int, *,
                        opening: bool = False, modal: bool = False) -> bool:
        guild = interaction.guild
        if (not self.enabled or guild is None or guild.id != self.settings.guild_id
                or interaction.channel_id != self.channel_id or interaction.user.id != owner or interaction.user.bot
                or (not opening and interaction.message is not None and not interaction.message.flags.ephemeral)):
            await interaction.response.send_message("Открой свою форму в канале отпусков GOD.", ephemeral=True)
            return False
        if not modal:
            # Only the public entry must create a new response. Subsequent
            # component clicks edit that user's ephemeral message in place.
            await interaction.response.defer(ephemeral=True, thinking=opening or interaction.message is None)
        message = "Нужна роль FQ и завершённая проверка возвращения в семью."
        try:
            async with asyncio.timeout(1.8 if modal else 8):
                if await self._member(guild, owner):
                    return True
        except discord.NotFound:
            pass
        except (discord.HTTPException, sqlite3.Error, *_NETWORK_ERRORS):
            message = "Не удалось проверить роль FQ. Попробуй ещё раз."
        if modal:
            await interaction.response.send_message(message, ephemeral=True)
        else:
            await _show(interaction, message)
        return False

    async def open(self, interaction: discord.Interaction, action: str) -> None:
        owner = interaction.user.id
        if not await self.authorize(interaction, owner, opening=True):
            return
        if action == AFK:
            await _show(interaction, f"**АФК до 3 часов**\nВыбери длительность. Согласование не нужно, ник не изменится.\n{_AFK_RULE}",
                        _Away(self, owner))
        elif action == LEAVE:
            await _show(interaction, f"**Когда планируешь отпуск?**\nВыбери даты на ближайшие 24 дня или введи свои. "
                        f"Можно без даты окончания.\n{_REVIEW} {_LEAVE_RULE}\n\n{_SCHEDULE}\n\n{_PLAY}",
                        _Dates(self, owner))
        elif action == STATUS:
            await self.status(interaction)

    async def status(self, interaction: discord.Interaction, page: int = 0) -> None:
        owner = interaction.user.id
        try:
            rows = await self.store.list_for(owner, mine=True)
        except (LeaveError, sqlite3.Error):
            await _show(interaction, "Не удалось получить статус. Попробуй ещё раз.", _OpenStatus(self, owner))
            return
        rows = [row for row in rows if row["user_id"] == str(owner)]
        if not rows:
            await _show(interaction, "У тебя нет отпусков или АФК за последние 90 дней и на будущее.")
            return
        # Show current and upcoming absences first, then newest history.
        rows.sort(key=lambda row: (0, row["starts_at"]) if row["status"] in ("pending", "approved")
                  else (1, -row["starts_at"]))
        page = min(max(page, 0), len(rows) - 1)
        row = rows[page]
        title = "АФК" if row["kind"] == "afk" else "Отпуск"
        state = _STATUS[row["status"]]
        if row["status"] == "approved" and row["starts_at"] <= time.time():
            state = "Сейчас"
        text = f"**{title} · {state}**\n{_period(row)}"
        if row["kind"] == "leave":
            if row["status"] == "pending":
                text += f"\n{_REVIEW}\n{_LEAVE_RULE}\n{_PLAY}"
            elif row["status"] == "approved":
                text += f"\nОтпуск одобрен руководством.\n{_leave_details(row)}"
        elif row["status"] == "approved":
            text += f"\n{_AFK_RULE}"
        if row.get("dm_status") in ("failed", "blocked"):
            text += "\nНе удалось доставить ЛС. Проверь настройки личных сообщений."
        if len(rows) > 1:
            text += f"\n-# {page + 1} из {len(rows)}"
        view = _Status(self, owner, row, page, len(rows))
        await _show(interaction, text, view if view.children else None)

    @tasks.loop(seconds=30)
    async def notifications(self) -> None:
        try:
            await self.deliver_pending()
        except (sqlite3.Error, LeaveError, OSError) as error:
            _LOG.warning("GOD leave notifications deferred (%s)", type(error).__name__)

    @tasks.loop(seconds=30)
    async def review_notifications(self) -> None:
        # Slow or unreachable reviewers must not delay decisions and reminders.
        try:
            await self.deliver_pending(review=True)
        except (sqlite3.Error, LeaveError, OSError) as error:
            _LOG.warning("GOD leave review notifications deferred (%s)", type(error).__name__)

    @review_notifications.before_loop
    @notifications.before_loop
    async def _ready(self) -> None:
        await self.bot.wait_until_ready()

    async def _plan_reviews(self, guild: discord.Guild) -> None:
        if not await self.store.needs_review_recipients():
            return
        if not guild.chunked:
            async with asyncio.timeout(15):
                await guild.chunk()
            if not guild.chunked:
                return
        targets = {self.settings.superadmin_user_id}
        for role_id in {self.settings.leader_role_id, self.settings.deputy_role_id}:
            role = guild.get_role(role_id)
            if role is not None:
                targets.update(m.id for m in role.members if not m.bot and not m.pending)
        await self.store.plan_review_notifications(targets)

    async def _reviewer(self, guild: discord.Guild, notice: dict) -> discord.Member | None:
        uid = notice["recipient_id"]
        if uid == notice["user_id"]:
            return None
        member = await guild.fetch_member(uid)
        if (member.id == uid and member.guild.id == self.settings.guild_id and not member.bot
                and not member.pending and can_review(self.settings, uid, frozenset(r.id for r in member.roles))):
            return member
        return None

    async def deliver_pending(self, *, review: bool = False) -> None:
        if not self.notifications_enabled:
            return
        guild = self.bot.get_guild(self.settings.guild_id)
        if guild is None or guild.id != self.settings.guild_id or guild.unavailable:
            return
        if review:
            try:
                await self._plan_reviews(guild)
            except (discord.DiscordException, RuntimeError, *_NETWORK_ERRORS) as error:
                _LOG.warning("GOD leave reviewer lookup deferred (%s)", type(error).__name__)
            notices = await self.store.claim_notifications(limit=5, review=True)
            await asyncio.gather(*(self._deliver_one(guild, notice) for notice in notices))
        else:
            for notice in await self.store.claim_notifications(limit=5):
                await self._deliver_one(guild, notice)

    async def _deliver_one(self, guild: discord.Guild, notice: dict) -> None:
        delivered = blocked = False
        try:
            async with asyncio.timeout(30):
                delivered = await self._deliver(guild, notice)
                if delivered is None:  # Cancelled, rebound or reclaimed by a different worker.
                    return
                blocked = not delivered
        except discord.HTTPException as error:
            blocked = error.code in {10007, 10013, 50007, 50278}
        except (discord.DiscordException, *_NETWORK_ERRORS):
            pass
        except Exception as error:
            if notice["notice_type"] != "review":
                raise
            # Keep unrelated recipients moving, without logging DM contents or Discord responses.
            _LOG.warning("GOD leave review DM deferred (%s)", type(error).__name__)
        await self.store.complete_notification(
            notice["notice_id"], notice["token"], delivered=delivered, blocked=blocked,
        )

    async def _deliver(self, guild: discord.Guild, notice: dict) -> bool | None:
        review = notice["notice_type"] == "review"

        async def current() -> bool:
            return self.notifications_enabled and await self.store.is_notification_current(
                notice["notice_id"], notice["token"], review=notice if review else None,
            )

        if not await current():
            return None
        member = await self._reviewer(guild, notice) if review else await self._member(guild, int(notice["user_id"]))
        if member is None:
            return False
        marker = "god:leave:notice:" + notice["notice_id"]
        channel = None
        try:
            channel = await member.create_dm()
            if review and (not isinstance(channel, discord.DMChannel)
                           or [user.id for user in channel.recipients] != [member.id]):
                return False
            if notice["attempts"] > 1:
                # A previous send may have succeeded just before the worker stopped.
                bounds = {"after": datetime.fromtimestamp(notice["created_at"] - 60, UTC)} if review else {}
                if await self.bot._find_marker_message(
                    channel, marker, bot_authored=True, history_limit=None, **bounds,
                ):
                    return True
            # Opening a DM and searching history can outlast a membership change.
            if review:
                if await self._reviewer(guild, notice) is None:
                    return False
            elif await load_open_return(self.store.database, self.settings.guild_id, member.id) is not None:
                return False
            if not await current():
                return None
            if review:
                title = "Новая заявка на отпуск"
                text = "Заявка ждёт решения. Открой раздел «Отпуска» на сайте GOD, чтобы её рассмотреть."
            elif notice["notice_type"] == "finish":
                title = "Руководство завершило АФК" if notice["kind"] == "afk" else "Руководство завершило отпуск"
                text = _period(notice) + "\nПроверить статус можно в канале отпусков."
            elif notice["notice_type"] == "reminder":
                title = "Ты всё ещё в отпуске?"
                text = (f"{_period(notice)}\n{_PLAY}\n"
                        "Для возврата нажми «Мой статус» → «Я вернулся». Следующее напоминание через 14 дней.")
            else:
                title = "Заявка отклонена" if notice["status"] == "declined" else "Отпуск одобрен"
                text = _period(notice)
                if notice["status"] == "approved":
                    text += "\n" + _PLAY
                text += "\nПроверить статус можно в разделе «Отпуска»."
            embed = discord.Embed(title=title, description=text, colour=BRAND_COLOUR)
            set_panel_footer(embed, marker, "GOD Dynasty · Отпуска")
            view = discord.ui.View(timeout=None)
            if review:
                base = public_site_link(self.settings.public_base_url)
                if base and len(url := base.rstrip("/") + review_link(notice["id"])) <= 512:
                    view.add_item(discord.ui.Button(label="Рассмотреть заявку", url=url))
            elif self.channel_id:
                view.add_item(discord.ui.Button(
                    label="Открыть канал отпусков", url=f"https://discord.com/channels/{guild.id}/{self.channel_id}",
                ))
            elif base := public_site_link(self.settings.public_base_url):
                view.add_item(discord.ui.Button(
                    label="Мои заявки", url=base.rstrip("/") + "/dashboard/leave",
                ))
            await channel.send(embed=embed, view=view if view.children else None, allowed_mentions=_NO_MENTIONS,
                               nonce=sha256(marker.encode()).hexdigest()[:24])
        except (discord.NotFound, discord.Forbidden) as error:
            discard_missing_dm(member, channel, error)
            raise
        return True
