from __future__ import annotations

from .community_settings import BRAND_IMAGE

import re
import secrets
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date, datetime, timezone
from hashlib import sha256
from typing import Any, Mapping, Protocol, Sequence
from urllib.parse import urlencode, urlsplit
from weakref import WeakValueDictionary

import discord

from .applications import (
    DISCORD_DEPARTURE_REASON, DISCORD_DEPARTURE_REASON_CODE,
    RETURN_GAME_DEPARTURE_REASON, RETURN_GAME_DEPARTURE_REASON_CODE,
)
from .audit import sanitize_audit_detail


BRAND_COLOUR = discord.Colour.from_rgb(206, 34, 54)
GOD_LOGO_URL = BRAND_IMAGE
SUCCESS_COLOUR = discord.Colour.from_rgb(47, 191, 113)
WARNING_COLOUR = discord.Colour.from_rgb(245, 158, 11)
APPLICATION_MARKER_PREFIX = "GOD_APPLICATION_ID="
APPLICATION_VERSION_MARKER_PREFIX = "GOD_APPLICATION_VERSION="
_MAX_APPLICATION_REVIEW_VERSION = (1 << 63) - 1
CUSTOM_ID_PREFIX = "god:"
AUDIT_EVENT_MARKER_PREFIX = "GOD_AUDIT_EVENT_ID="
APPLICATION_SUBMISSION_LOG_MARKER_PREFIX = "GOD_APPLICATION_SUBMITTED_ID="
APPLICATION_ENTRY_MARKER = "GOD_APPLICATION_ENTRY=v2"
NO_APPLICATION_RECRUITER = "Никто не приглашал"
LEGACY_APPLICATION_ENTRY_MARKERS: tuple[str, ...] = ("GOD_APPLICATION_ENTRY=v1",)
_APPLICATION_REJECT_MODAL_PREFIX = "god:application:reject-form:v1:"
_APPLICATION_REJECT_MODAL_ID = re.compile(
    rf"{re.escape(_APPLICATION_REJECT_MODAL_PREFIX)}"
    r"(?P<owner>[1-9][0-9]{0,19}):(?P<message>[1-9][0-9]{0,19}):[0-9a-f]{16}"
)
_LIVE_APPLICATION_REJECT_MODALS: WeakValueDictionary[str, discord.ui.Modal] = WeakValueDictionary()
_LEGACY_INTERVIEW_SELECT_ID = "god:application:interview-select:v2"
_APPLICATION_INTERVIEW_SELECT_PREFIX = "god:application:interview-select:v3:"
_APPLICATION_INTERVIEW_SELECT_ID = re.compile(
    rf"{re.escape(_APPLICATION_INTERVIEW_SELECT_PREFIX)}(?P<owner>[1-9][0-9]{{0,19}}):[0-9a-f]{{16}}"
)
_LIVE_APPLICATION_INTERVIEW_SELECTS: WeakValueDictionary[str, discord.ui.View] = WeakValueDictionary()
_APPLICATION_REVIEW_OTHER_ACTIONS = {
    "timeline": "История",
    "brief": "Обзор ИИ",
    "interview_completed": "Обзвон проведён",
    "check_refused": "Отказ от проверки на софт",
}
SYSTEM_PANEL_MARKERS: Mapping[str, str] = {
    "shop": "GOD_SYSTEM_PANEL:bonuses:v1",
    "raffle": "GOD_SYSTEM_PANEL:giveaway:v1",
    "applications": "GOD_SYSTEM_PANEL:applications:v1",
    "orders": "GOD_SYSTEM_PANEL:rewards:v1",
    "audit": "GOD_SYSTEM_PANEL:audit:v1",
    "status": "GOD_SYSTEM_PANEL:status:v1",
    "news": "GOD_SYSTEM_PANEL:news:v1",
}


def public_site_link(public_base_url: str) -> str | None:
    if not public_base_url or len(public_base_url) > 2047 or any(
        character.isspace() or ord(character) < 32 or character == "\\"
        for character in public_base_url
    ):
        return None
    try:
        origin = urlsplit(public_base_url)
        port = origin.port
    except ValueError:
        return None
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.username is not None
        or origin.password is not None
        or origin.path not in {"", "/"}
        or origin.query
        or origin.fragment
        or "?" in public_base_url
        or "#" in public_base_url
        or port == 0
    ):
        return None
    return origin._replace(path="/").geturl()


def application_site_button(public_base_url: str, *, row: int | None = None) -> discord.ui.Button | None:
    if url := public_site_link(public_base_url):
        return discord.ui.Button(label="Сайт GOD", url=url, row=row)
    return None


def _clip(value: object, limit: int = 1024) -> str:
    text = str(value or "").strip()
    if not text:
        return "—"
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _mapping(value: object) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: getattr(value, item.name) for item in fields(value)}
    if hasattr(value, "__dict__"):
        return vars(value)
    return {}


def _get(value: object, *names: str, default: Any = None) -> Any:
    source = _mapping(value)
    for name in names:
        if name in source:
            return source[name]
        try:
            return value[name]  # type: ignore[index]
        except (KeyError, IndexError, TypeError):
            pass
        if hasattr(value, name):
            return getattr(value, name)
    return default


def _integer(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _format_number(value: object) -> str:
    return f"{_integer(value):,}".replace(",", " ")


def format_duration(seconds: int) -> str:
    seconds = max(0, seconds)
    if 0 < seconds < 60:
        return f"{seconds} с"
    hours, minutes = divmod(seconds // 60, 60)
    if not hours:
        return f"{minutes} мин"
    return f"{_format_number(hours)} ч" + (f" {minutes} мин" if minutes else "")


@dataclass(slots=True)
class ApplicationDraft:
    owner_id: int
    guild_id: int
    image_name: str = ""
    image_content_type: str = ""
    image_path: str = ""
    image_size: int = 0
    image_bytes: bytes = field(default=b"", repr=False)
    answers: dict[str, str] = field(default_factory=dict)
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    submitted: bool = False
    discord_draft_id: str | None = None
    return_case_id: int | None = None
    return_joined_at: str | None = None

    def public_payload(self) -> dict[str, Any]:
        """Return the service payload without exposing bytes in logs or reprs."""

        return {
            "discord_user_id": str(self.owner_id),
            "guild_id": str(self.guild_id),
            "image_name": self.image_name,
            "image_content_type": self.image_content_type,
            "image_path": self.image_path,
            "image_size": self.image_size,
            "image_bytes": self.image_bytes,
            "answers": dict(self.answers),
            "started_at": self.started_at.isoformat(),
        }


class ApplicationController(Protocol):
    async def finalize_application(
        self, interaction: discord.Interaction, draft: ApplicationDraft
    ) -> discord.TextChannel | None: ...

    async def application_review_version(
        self, interaction: discord.Interaction, *, application_id: str,
    ) -> int | None: ...

    async def handle_application_review(
        self,
        interaction: discord.Interaction,
        *,
        action: str,
        application_id: str,
        source_message_id: int,
        reason: str = "",
        expected_version: int | None = None,
    ) -> None: ...

    async def handle_application_interview(
        self,
        interaction: discord.Interaction,
        *,
        application_id: str,
        voice_channel_id: int,
        source_message_id: int,
        expected_version: int,
    ) -> None: ...


def parse_application_id(message: object | None) -> str | None:
    markers = {
        line.removeprefix(APPLICATION_MARKER_PREFIX)
        for embed in getattr(message, "embeds", ()) or ()
        for line in str(getattr(getattr(embed, "footer", None), "text", "") or "").splitlines()
        if line.startswith(APPLICATION_MARKER_PREFIX)
    }
    if len(markers) != 1:
        return None
    application_id = markers.pop()
    return application_id if 0 < len(application_id) <= 128 and application_id.split() == [application_id] else None


def parse_application_review_version(message: object | None) -> int | None:
    markers = [
        line.removeprefix(APPLICATION_VERSION_MARKER_PREFIX)
        for embed in getattr(message, "embeds", ()) or ()
        for line in str(getattr(getattr(embed, "footer", None), "text", "") or "").splitlines()
        if line.startswith(APPLICATION_VERSION_MARKER_PREFIX)
    ]
    if len(markers) != 1 or re.fullmatch(r"[1-9][0-9]{0,18}", markers[0]) is None:
        return None
    value = int(markers[0])
    return value if value <= _MAX_APPLICATION_REVIEW_VERSION else None


def profile_embed(user: object, snapshot: object) -> discord.Embed:
    display_name = getattr(user, "display_name", None) or getattr(user, "name", None) or "Участник"
    embed = discord.Embed(
        title=f"Профиль • {_clip(display_name, 80)}",
        description="Активность за текущий день и общий баланс.",
        colour=BRAND_COLOUR,
    )
    embed.add_field(
        name="🎯 Баллы",
        value=_format_number(_get(snapshot, "points", "points_balance", "score")),
    )
    embed.add_field(
        name="💳 Кошелёк",
        value=_format_number(_get(snapshot, "wallet", "wallet_balance", "credits")),
    )
    embed.add_field(
        name="💬 Сообщения сегодня",
        value=_format_number(_get(snapshot, "messages", "message_count", "text_messages")),
    )
    seconds = _get(snapshot, "voice_seconds")
    if seconds is None:
        seconds = _integer(_get(snapshot, "voice_minutes", "minutes")) * 60
    embed.add_field(name="🎧 Время в голосе сегодня", value=format_duration(_integer(seconds)))
    total = _format_number(_get(snapshot, "daily_points", "earned_points", "points_today"))
    text_score = _get(snapshot, "text_score")
    voice_score = _get(snapshot, "voice_score")
    if text_score is not None and voice_score is not None:
        total = f"**{total}**\n{_format_number(text_score)} за сообщения + {_format_number(voice_score)} за голос"
    embed.add_field(name="📈 К начислению сегодня", value=total, inline=False)
    avatar = getattr(getattr(user, "display_avatar", None), "url", None)
    if avatar:
        embed.set_thumbnail(url=str(avatar))
    embed.set_footer(text="GOD Dynasty • AFK-канал не учитывается")
    return embed


def leaderboard_embed(rows: Sequence[object], *, title: str = "Топ активности") -> discord.Embed:
    lines: list[str] = []
    medals = ("🥇", "🥈", "🥉")
    for index, row in enumerate(rows[:20], start=1):
        user_id = str(_get(row, "user_id", "discord_user_id", "member_id", default="")).strip()
        label = f"<@{user_id}>" if user_id.isdigit() else _clip(_get(row, "name", default="Участник"), 60)
        points = _format_number(_get(row, "points", "score", "total_points"))
        prefix = medals[index - 1] if index <= len(medals) else f"`{index:02d}`"
        lines.append(f"{prefix} {label} — **{points}**")
    embed = discord.Embed(
        title=title,
        description="\n".join(lines) if lines else "Пока нет данных за этот период.",
        colour=BRAND_COLOUR,
    )
    embed.set_footer(text="Итоги активности подводятся автоматически")
    return embed


def shop_embed(items: Sequence[object], *, wallet: int | None = None) -> discord.Embed:
    embed = discord.Embed(
        title="🎁 Бонусы GOD",
        description=(
            f"Ваши баллы: **{_format_number(wallet)}**\nДля обмена используйте `/получить`."
            if wallet is not None
            else "Для обмена используйте `/получить`."
        ),
        colour=BRAND_COLOUR,
    )
    for item in items[:20]:
        item_id = _clip(_get(item, "id", "item_id"), 40)
        name = _clip(_get(item, "name", default=item_id), 80)
        price = _format_number(_get(item, "price"))
        stock = _get(item, "stock")
        stock_text = "∞" if stock is None else _format_number(stock)
        description = _clip(_get(item, "description"), 700)
        embed.add_field(
            name=f"{name} • {price}",
            value=f"`{item_id}`\n{description}\nНужно баллов: **{price}**\nДоступно: **{stock_text}**",
            inline=False,
        )
    if not items:
        embed.description = "Доступных бонусов пока нет. Руководство добавит их позже."
    return embed


def order_embed(order: object, *, staff_notice: bool = False) -> discord.Embed:
    status = _get(order, "status", default="pending")
    if status == "refunded":
        title = "Баллы за бонус возвращены"
        amount_label = "Возвращено баллов"
        description = None
        colour = WARNING_COLOUR
    elif status == "fulfilled":
        title = "Бонус выдан"
        amount_label = "Стоимость в баллах"
        description = None
        colour = SUCCESS_COLOUR
    elif status == "pending":
        title = "Новая заявка на бонус" if staff_notice else "Заявка на бонус принята"
        amount_label = "Списано баллов"
        description = ("Отметьте выдачу в кабинете управления GOD." if staff_notice
                       else "Баллы списаны. Заявка поступит в закрытый канал выдачи.")
        colour = BRAND_COLOUR if staff_notice else SUCCESS_COLOUR
    else:
        title = "Заявка на бонус закрыта"
        amount_label = "Стоимость в баллах"
        description = None
        colour = WARNING_COLOUR
    embed = discord.Embed(
        title=title,
        description=description,
        colour=colour,
    )
    embed.add_field(name="Бонус", value=_clip(_get(order, "item_name", "name", "item_id"), 120))
    embed.add_field(name="Количество", value=_format_number(_get(order, "quantity", default=1)))
    embed.add_field(name=amount_label, value=_format_number(_get(order, "total_cost", "total_price", "total")))
    if staff_notice:
        user_id = str(_get(order, "user_id", default=""))
        if user_id.isascii() and user_id.isdigit():
            embed.add_field(name="Участник", value=f"<@{user_id}>")
    embed.add_field(name="Номер", value=f"`{_clip(_get(order, 'id', 'order_id'), 80)}`", inline=False)
    return embed


@dataclass(frozen=True, slots=True)
class BonusQuote:
    guild_id: int
    owner_id: int
    item_id: str
    item_name: str
    quantity: int
    unit_price: int
    idempotency_key: str
    source: str


def bonus_quote_embed(quote: BonusQuote, *, outcome_unverified: bool = False) -> discord.Embed:
    embed = discord.Embed(
        title="Подтверждение покупки",
        description=("Запрос уже отправлен. Дождитесь проверки результата."
                     if outcome_unverified else "Проверьте условия. Баллы спишутся после подтверждения."),
        colour=BRAND_COLOUR,
    )
    embed.add_field(name="Бонус", value=_clip(quote.item_name, 120), inline=False)
    embed.add_field(name="Количество", value=_format_number(quote.quantity))
    embed.add_field(name="Цена за один", value=f"{_format_number(quote.unit_price)} баллов")
    embed.add_field(name="Итого", value=f"{_format_number(quote.quantity * quote.unit_price)} баллов")
    return embed


def raffle_embed(snapshot: object) -> discord.Embed:
    embed = discord.Embed(
        title="🎟️ Еженедельный розыгрыш",
        description=_clip(
            _get(snapshot, "description", default="Билеты начисляются за активность, итоги — по воскресеньям."),
            1800,
        ),
        colour=BRAND_COLOUR,
    )
    embed.add_field(name="Ваши билеты", value=_format_number(_get(snapshot, "tickets", "user_tickets")))
    embed.add_field(name="Всего билетов", value=_format_number(_get(snapshot, "total_tickets", "pool_size")))
    winner_id = str(_get(snapshot, "winner_user_id", "winner_id", default="")).strip()
    embed.add_field(name="Прошлый победитель", value=f"<@{winner_id}>" if winner_id.isdigit() else "—", inline=False)
    return embed


def bonus_balance_embed(*, wallet: int, catalog_size: int) -> discord.Embed:
    embed = discord.Embed(
        title="🎁 Мои бонусы",
        description="Внутренний баланс участия в GOD. Это не продажа игровой валюты.",
        colour=BRAND_COLOUR,
    )
    embed.add_field(name="Доступно баллов", value=f"**{_format_number(wallet)}**")
    embed.add_field(name="Позиций в каталоге", value=_format_number(catalog_size))
    embed.set_footer(text="Выберите «Каталог» или «Обменять» в панели канала")
    return embed


def system_panel_embed(key: str) -> discord.Embed:
    marker = SYSTEM_PANEL_MARKERS.get(key)
    if marker is None:
        raise ValueError(f"unknown GOD system panel: {key}")
    copy: dict[str, tuple[str, str, tuple[tuple[str, str], ...]]] = {
        "shop": (
            "🎁 Бонусы за участие",
            "Открой список бонусов и выбери, на что потратить баллы за активность.",
            (),
        ),
        "raffle": (
            "🎁 Розыгрыши GOD",
            "Нажми «Участвовать» под объявлением. В каждой карточке указаны приз и время подведения итогов.",
            (),
        ),
        "applications": (
            "📝 Заявка в GOD",
            "Открой анкету в канале подачи. После отправки появится закрытый канал с рекрутером.",
            (),
        ),
        "orders": (
            "📦 Выдача наград",
            "Возьми запрос в работу и отметь результат после выдачи.",
            (),
        ),
        "audit": (
            "🧾 Аудит GOD",
            "Действия состава и изменения на сервере.",
            (),
        ),
        "status": (
            "📡 Статус систем GOD",
            "Онлайн игровых серверов и состояние сервисов GOD.",
            (),
        ),
        "news": (
            "📰 Новости проекта",
            "Все публикации доступны на сайте GOD.",
            (),
        ),
    }
    title, description, panel_fields = copy[key]
    embed = discord.Embed(title=title, description=description, colour=BRAND_COLOUR)
    for name, value in panel_fields:
        embed.add_field(name=name, value=value, inline=False)
    embed.set_thumbnail(url=GOD_LOGO_URL)
    set_panel_footer(embed, marker)
    return embed


def application_entry_embed(*, public_base_url: str = "", capture_access: bool = False) -> discord.Embed:
    guide = (
        "Нажми **«Подать заявку»**. В течение 15 минут та же кнопка откроет черновик. "
        "После отправки бот откроет закрытый канал с рекрутером. Повторное нажатие покажет твой статус только тебе.\n\n"
        "**Возвращаешься?** Подай новую анкету этой же кнопкой, даже если тебе уже вернули роль."
    )
    site_url = public_site_link(public_base_url)
    if site_url:
        guide += f"\n\n[Проверить заявку на сайте]({site_url}join)"
    embed = discord.Embed(
        title="Вступить в GOD Dynasty",
        description=guide,
        colour=BRAND_COLOUR,
    )
    embed.add_field(
        name="Перед подачей",
        value=(
            "Подготовь скриншот выбора персонажа в игре или Majestic ID. "
            "Нужны ник и Static ID. Заполни все разделы анкеты. Личные данные не отправляй в общий чат."
        ),
        inline=False,
    )
    if capture_access:
        embed.add_field(
            name="Зайти на капт",
            value="Бот выдаст роль «Каптёр» и покажет два войса.",
            inline=False,
        )
    embed.set_thumbnail(url=GOD_LOGO_URL)
    set_panel_footer(embed, APPLICATION_ENTRY_MARKER)
    return embed


def application_submission_receipt(
    *, public_base_url: str, ticket_url: str | None, recovered_status: discord.Embed | None = None,
) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_colour=SUCCESS_COLOUR if ticket_url or recovered_status else WARNING_COLOUR)
    if ticket_url:
        text = "## Заявка отправлена\nОтвет рекрутера и приглашение на обзвон появятся в твоём закрытом канале."
    elif recovered_status is not None:
        text = "\n\n".join((
            "## Заявка уже сохранена",
            recovered_status.description or "",
            *(f"**{field.name}**\n{field.value}" for field in recovered_status.fields),
        ))
    else:
        text = "## Заявка сохранена\nЗакрытый канал ещё не готов. Бот повторит создание автоматически."
    container.add_item(discord.ui.TextDisplay(text))
    actions = discord.ui.ActionRow()
    if ticket_url:
        actions.add_item(discord.ui.Button(label="Открыть мой тикет", url=ticket_url))
    if site := application_site_button(public_base_url):
        actions.add_item(site)
        actions.add_item(discord.ui.Button(
            label="Исправить Static ID",
            url=f"{site.url}dashboard/support?category=static_id",
        ))
    if actions.children:
        container.add_item(actions)
    view.add_item(container)
    return view


def application_status_embed(application: object | None, *, retry_notice: str | None = None) -> discord.Embed:
    if application is None:
        return discord.Embed(
            title="Статус заявки GOD",
            description="У вас пока нет заявки. Нажмите «Подать заявку», чтобы начать.",
            colour=BRAND_COLOUR,
        )
    status = str(_get(application, "status", default="new") or "new")
    labels = {
        "new": "Отправлена",
        "in_review": "На рассмотрении",
        "needs_info": "Нужны уточнения",
        "interview": "Собеседование",
        "accepted_pending_role": "Одобрена, роль выдаётся",
        "accepted": "Принята",
        "rejected": "Отклонена",
        "check_refused": "Закрыта после отказа от проверки",
        "withdrawn": "Отозвана",
    }
    next_step = {
        "new": "Дождитесь, пока рекрутер возьмёт заявку в работу.",
        "in_review": "Следите за ответом рекрутера в закрытом канале.",
        "needs_info": "Ответьте на вопросы рекрутера в закрытом канале.",
        "interview": "Проверьте приглашение на обзвон в закрытом канале или в личных сообщениях.",
        "accepted_pending_role": "Дождитесь выдачи роли. Она появится в Discord.",
        "accepted": "Откройте кабинет GOD, чтобы увидеть разделы участника.",
        "rejected": "Бот проверит срок повторной подачи при открытии новой заявки.",
        "check_refused": "Чтобы податься заново, откройте новую заявку.",
        "withdrawn": "Чтобы податься заново, откройте новую заявку.",
    }
    application_id = _clip(_get(application, "application_id", "id"), 64)
    embed = discord.Embed(
        title="Статус заявки GOD",
        description=f"Текущий этап: **{labels.get(status, status)}**",
        colour=SUCCESS_COLOUR if status == "accepted" else BRAND_COLOUR,
    )
    embed.add_field(name="Номер", value=f"`{application_id}`", inline=False)
    if status in next_step:
        embed.add_field(name="Что дальше", value=retry_notice or next_step[status], inline=False)
    if status == "withdrawn" and _get(application, "closure_reason") == DISCORD_DEPARTURE_REASON:
        embed.add_field(name="Причина", value=DISCORD_DEPARTURE_REASON, inline=False)
    embed.set_footer(text="Личные ответы здесь не отображаются")
    return embed


# Fixed labels and typed facts are the public contract of the Discord card.
# Free-form input remains in its original workflow, not in a secondary log.
_AUDIT_TITLES = {
    "application_cooldown_update": "📋 Настроен срок повторной заявки",
    "oauth_login": "🔑 Вход на сайт", "oauth_logout": "🚪 Выход с сайта",
    "shop_purchase": "🛒 Заказ бонуса", "bonus_exchange": "🎁 Обмен баллов",
    "shop_item_update": "🎁 Изменена карточка бонуса", "shop_order_fulfill": "📦 Выдача заказа",
    "shop_order_cancel": "↩️ Отмена заказа", "shop_order_refund": "↩️ Возврат баллов",
    "ledger_adjustment": "💳 Изменён баланс", "activity_rules_update": "⚙️ Изменены правила начисления",
    "raffle_configure": "🎟️ Настроен розыгрыш", "raffle_tickets_view": "🎟️ Просмотр билетов",
    "family_report_settings": "📊 Настроена ежедневная сводка", "birthday_profile_saved": "🎂 Обновлён день рождения",
    "family_report_manual_queued": "📊 Сводка поставлена в очередь",
    "family_report_resend_queued": "📊 Сводка поставлена в очередь повторно",
    "majestic_roster_join_date_update": "📅 Изменена дата вступления в семью",
    "knowledge_card_updated": "📚 Обновлена карточка базы знаний",
    "knowledge_seeded": "📚 Оформлена база знаний",
    "project_news_saved": "📰 Сохранена новость", "project_news_publish": "📰 Публикация новости",
    "project_news_unpublish": "📰 Снятие новости с публикации", "project_news_delete": "📰 Удаление новости",
    "guild_setup": "🛠️ Настройка сервера", "activity_profile_view": "📊 Просмотр активности",
    "activity_ranking_view": "🏆 Просмотр рейтинга", "bonus_balance_view": "💳 Просмотр баланса",
    "bonus_catalog_view": "🎁 Просмотр бонусов", "system_status_view": "📡 Просмотр статуса серверов",
}
_APPLICATION_AUDIT_TITLES = {
    "application_start": "📝 Открытие анкеты", "application_submitted": "📥 Новая заявка в семью",
    "application_submit": "📥 Новая заявка в семью", "application_claimed": "👤 Заявку взяли в работу",
    "application_status_changed": "🔄 Изменён статус заявки",
    "application_personal_data_redacted": "🔒 Личные данные удалены из заявки",
    "application_ticket_create": "🎫 Создание тикета", "application_interview_call": "📞 Кандидата пригласили на обзвон",
    "application_role_grant": "🎭 Выдача роли семьи", "application_view": "🔎 Сотрудник открыл заявку",
    "application_status_view": "🔎 Просмотр статуса заявки",
    "application_review": "📋 Решение по заявке", "application_claim": "👤 Заявку взяли в работу",
    "application_call": "📞 Кандидата пригласили на обзвон", "application_accept": "📋 Решение о приёме",
    "application_reject": "📋 Решение об отказе", "application_check_refused": "🔎 Отказ от проверки на софт",
}
_APPLICATION_STAGE_CARDS = {
    "in_review": ("👤 Заявку взяли в работу", discord.Colour.blurple()),
    "needs_info": ("💬 Запрошено уточнение", WARNING_COLOUR),
    "interview": ("🎙️ Назначено собеседование", discord.Colour.blurple()),
    "accepted_pending_role": ("🕓 Заявка одобрена", WARNING_COLOUR),
    "accepted": ("✅ Кандидат принят в семью", SUCCESS_COLOUR),
    "rejected": ("❌ В приёме отказано", BRAND_COLOUR),
    "check_refused": ("🔎 Отказ от проверки на софт", BRAND_COLOUR),
    "withdrawn": ("↩️ Заявка отозвана", discord.Colour.dark_grey()),
}
_APPLICATION_CANDIDATE_ACTIONS = frozenset({
    "application_start", "application_submit", "application_submitted", "application_status_view",
})
_APPLICATION_AUDIT_ISSUES = {
    "already_member": "У участника уже есть роль семьи.",
    "denied": "Не хватило прав для этого действия.",
    "application_closed": "Заявка закрыта или недоступна.",
    "applicant_not_in_guild": "Кандидат вышел с сервера Discord.",
    "voice_access_denied": "Кандидат не может подключиться к выбранному каналу.",
}
_INTERVIEW_DELIVERY_LABELS = {
    "sent": "Отправлено",
    "blocked": "Discord отклонил отправку",
    "failed": "Ошибка отправки",
    "unavailable": "Канал недоступен",
    "skipped": "Не отправлялось",
    "uncertain": "Доставка не подтверждена",
}
_AUDIT_STATUSES = {
    "new": "Новая", "in_review": "На рассмотрении", "needs_info": "Нужны уточнения",
    "interview": "Собеседование", "accepted_pending_role": "Ожидает выдачи роли",
    "accepted": "Принята", "rejected": "Отклонена", "check_refused": "Отказ от проверки на софт",
    "withdrawn": "Отозвана", "draft": "Черновик", "published": "Опубликована",
}
_AUDIT_RESULTS = {
    "success": ("Выполнено", SUCCESS_COLOUR), "ok": ("Выполнено", SUCCESS_COLOUR),
    "applied": ("Применено", SUCCESS_COLOUR), "enabled": ("Включено", SUCCESS_COLOUR),
    "disabled": ("Выключено", WARNING_COLOUR), "denied": ("Доступ отклонён", WARNING_COLOUR),
    "failure": ("Ошибка", BRAND_COLOUR), "failed": ("Ошибка", BRAND_COLOUR),
    "pending": ("Ожидает выдачи", WARNING_COLOUR), "fulfilled": ("Выдан", SUCCESS_COLOUR),
    "cancelled": ("Отменён", WARNING_COLOUR), "refunded": ("Баллы возвращены", WARNING_COLOUR),
}
_AUDIT_SOURCES = {
    "site": "Сайт", "web": "Сайт", "discord": "Discord", "discord_slash": "Команда в Discord",
    "discord_button": "Кнопка в Discord", "discord_modal": "Форма в Discord",
    "discord_select": "Меню в Discord", "discord_webhook": "Discord",
    "application_workflow": "Анкеты GOD", "daily_worker": "Ежедневный расчёт",
    "bot": "Бот GOD", "system": "Система GOD",
}
_AUDIT_TARGETS = {
    "session": "Участник", "member_panel": "Участник",
    "member_profile": "Участник", "family_profile": "Участник", "raffle_member": "Участник",
    "score": "Счёт участника", "wallet": "Кошелёк участника", "bonus_balance": "Баланс",
    "raffle_week": "Неделя розыгрыша", "activity_scoring": "Начало действия",
    "service_settings": "Раздел настроек", "guild": "Сервер",
}
_AUDIT_MEMBER_TARGETS = frozenset({
    "session", "member_panel", "member_profile", "family_profile",
    "raffle_member", "score", "wallet", "bonus_balance",
})
_AUDIT_NUMBER_FACTS = {
    "amount": "Сумма", "delta": "Изменение", "resulting_balance": "Итоговый баланс",
    "price": "Цена", "stock": "Остаток", "quantity": "Количество",
    "recipient_count": "Получателей", "voice_idle_days": "Порог отсутствия в голосе, дн.",
    "birthday_horizon_days": "Период календаря, дн.", "recruiter_idle_days": "Порог без приёмов, дн.",
    "text_messages_per_award": "Сообщений за начисление", "text_points_per_award": "Баллов за сообщения",
    "voice_minutes_per_award": "Минут за начисление", "voice_points_per_award": "Баллов за голос",
    "text_daily_cap": "Суточный предел за сообщения", "voice_daily_cap": "Суточный предел за голос",
}
_AUDIT_ERRORS = {
    "Forbidden": "Недостаточно прав в Discord", "NotFound": "Объект Discord недоступен",
    "TimeoutError": "Сервис не ответил вовремя", "ActiveApplicationError": "Есть открытая заявка",
    "ApplicationRetryError": "Срок повторной подачи ещё не наступил",
    "ApplicationConflictError": "Заявка уже изменилась",
}
_AUDIT_ACTION_OPTIONS = {
    "grant": "Начисление", "deduct": "Списание", "fine": "Штраф", "purchase": "Покупка",
    "apply": "Применение", "preview": "Предпросмотр", "7d": "7 дней", "30d": "30 дней", "all": "Всё время",
}
_AUDIT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_AUDIT_DISCORD_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
_AUDIT_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")


def _audit_discord_id(value: object) -> str:
    text = str(value or "")
    return text if _AUDIT_DISCORD_ID.fullmatch(text) and int(text) < 2**64 else ""


def _audit_entity_id(value: object) -> str:
    text = str(value or "")
    return text if _AUDIT_ID.fullmatch(text) else ""


def _audit_time(value: object) -> datetime | None:
    try:
        timestamp = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=timezone.utc)


def _audit_date(value: object) -> str:
    try:
        return date.fromisoformat(str(value)).strftime("%d.%m.%Y")
    except ValueError:
        return ""


def audit_delivery_fragment(marker: str) -> str:
    return "record-" + sha256(marker.encode()).hexdigest()[:24]


def set_panel_footer(embed: discord.Embed, marker: str, label: str = "GOD Dynasty") -> None:
    embed.set_footer(text=label, icon_url=f"{GOD_LOGO_URL}#{audit_delivery_fragment(marker)}")


def _audit_card(event: object) -> tuple[discord.Embed, Mapping[str, Any]]:
    action = str(_get(event, "action", default=""))
    detail = sanitize_audit_detail(_get(event, "detail", default={}))
    if not isinstance(detail, Mapping):
        detail = {}
    title = _AUDIT_TITLES.get(action, "🛡️ Действие GOD")
    result, colour = _AUDIT_RESULTS.get(str(detail.get("result", "success")).casefold(), ("Зафиксировано", BRAND_COLOUR))
    embed = discord.Embed(title=title, colour=colour, timestamp=_audit_time(_get(event, "created_at")))
    actor = _audit_discord_id(_get(event, "actor_user_id"))
    embed.add_field(name="Исполнитель", value=f"<@{actor}>" if actor else "Система GOD")
    embed.add_field(name="Результат", value=result)
    embed.add_field(name="Источник", value=_AUDIT_SOURCES.get(str(detail.get("source", "site")), "Система GOD"))
    return embed, detail


def _add_audit_facts(embed: discord.Embed, detail: Mapping[str, Any]) -> None:
    # An allow-list prevents secret values hiding behind innocuous key names.
    prior = _AUDIT_STATUSES.get(str(detail.get("from_status")))
    current = _AUDIT_STATUSES.get(str(detail.get("to_status") or detail.get("status")))
    if current:
        embed.add_field(name="Статус", value=f"{prior} → {current}" if prior and prior != current else current, inline=False)
    channels = (("ticket_channel_id", "Тикет"), ("voice_channel_id", "Канал обзвона"), ("channel_id", "Канал"))
    seen: set[str] = set()
    for key, name in channels:
        channel_id = _audit_discord_id(detail.get(key))
        if channel_id and channel_id not in seen:
            seen.add(channel_id)
            embed.add_field(name=name, value=f"<#{channel_id}>", inline=False)
    facts: list[str] = []
    for key, name in _AUDIT_NUMBER_FACTS.items():
        value = detail.get(key)
        if type(value) is int and abs(value) <= 10**12 and not (key == "amount" and value == detail.get("price")):
            facts.append(f"{name} · {_format_number(value)}")
    for key, name in (("enabled", "Рассылка или функция"), ("active", "Бонус")):
        if type(detail.get(key)) is bool:
            facts.append(f"{name} · {'включено' if detail[key] else 'выключено'}")
    when = str(detail.get("delivery_time", ""))
    if _AUDIT_TIME.fullmatch(when):
        facts.append(f"Отправка · {when} МСК")
    option = _AUDIT_ACTION_OPTIONS.get(str(detail.get("adjustment_type") or detail.get("mode") or detail.get("period")))
    if option:
        facts.append(f"Режим · {option}")
    error = _AUDIT_ERRORS.get(str(detail.get("error_type")))
    if error:
        facts.append(error)
    if facts:
        embed.add_field(name="Детали", value="\n".join(facts), inline=False)


def audit_event_embed(
    event: object, *, guild_id: int, guild_name: str, journal_url: str,
) -> discord.Embed:
    embed, detail = _audit_card(event)
    target_type = str(_get(event, "target_type", default=""))
    target_id = _get(event, "target_id")
    if target_type in _AUDIT_MEMBER_TARGETS:
        member = _audit_discord_id(target_id)
        actor = _audit_discord_id(_get(event, "actor_user_id"))
        target = f"<@{member}>" if member and (member != actor or target_type in {"score", "wallet"}) else ""
    elif target_type == "service_settings" and target_id == "family_reports":
        target = "Ежедневная сводка"
    elif target_type == "guild" and str(target_id) == str(guild_id):
        target = _clip(guild_name, 100)
    elif target_type in {"raffle_week", "activity_scoring"}:
        target = _audit_date(target_id)
    else:
        target = ""
    if target:
        embed.add_field(name=_AUDIT_TARGETS[target_type], value=target, inline=False)
    _add_audit_facts(embed, detail)
    event_id = _audit_entity_id(_get(event, "event_id"))
    if event_id:
        marker = f"{AUDIT_EVENT_MARKER_PREFIX}{event_id}"
        embed.url = f"{journal_url}#{audit_delivery_fragment(marker)}"
    embed.set_footer(text="GOD · Журнал действий")
    return embed


def staff_alert_embed(
    reason: str, *, applicant_id: object = None, submitted_at: object = None,
    ticket_channel_id: object = None, draw_date: object = None,
) -> discord.Embed:
    if reason == "application_unclaimed_12h":
        embed = discord.Embed(title="⏳ Заявка ждёт рекрутера", colour=WARNING_COLOUR)
        embed.description = "Заявка остаётся без рассмотрения больше 12 часов."
        applicant = _audit_discord_id(applicant_id)
        if applicant:
            embed.add_field(name="Кандидат", value=f"<@{applicant}>")
        submitted = _audit_time(submitted_at)
        if submitted:
            embed.add_field(name="Заявка подана", value=discord.utils.format_dt(submitted, "f"))
        ticket = _audit_discord_id(ticket_channel_id)
        if ticket:
            embed.add_field(name="Тикет", value=f"<#{ticket}>", inline=False)
    else:
        explanations = {
            "prize_not_configured": "Добавьте приз в настройках розыгрыша и запустите его заново.",
            "no_entrants": "На этой неделе ни у кого не было билетов.",
        }
        embed = discord.Embed(
            title="🎟️ Розыгрыш не состоялся", description=explanations[reason], colour=WARNING_COLOUR,
        )
        scheduled = _audit_date(draw_date)
        if scheduled:
            embed.add_field(name="Дата розыгрыша", value=scheduled)
    embed.set_footer(text="GOD · Напоминания")
    return embed


def add_application_rejection_reason(embed: discord.Embed, reason: str | None) -> None:
    if not reason or not reason.strip():
        return
    reason = discord.utils.escape_mentions(discord.utils.escape_markdown(reason.strip()[:1000], ignore_links=False))
    description = f"**Причина отказа**\n{reason}"
    if embed.description:
        description = f"{embed.description}\n\n{description}"
    embed.description = description


def application_log_embed(
    event: object, *, logo_url: str, ticket_channel_id: object = None, public_reason: str | None = None,
) -> discord.Embed:
    action = str(_get(event, "action", default=""))
    detail = sanitize_audit_detail(_get(event, "detail", default={}))
    if not isinstance(detail, Mapping):
        detail = {}
    next_stage = str(detail.get("to_status") or detail.get("status") or "")
    left_guild = (
        action == "application_status_changed" and next_stage == "withdrawn"
        and detail.get("reason") == DISCORD_DEPARTURE_REASON_CODE
    )
    left_game_again = (
        action == "application_status_changed" and next_stage == "withdrawn"
        and detail.get("reason") == RETURN_GAME_DEPARTURE_REASON_CODE
    )
    title = _APPLICATION_AUDIT_TITLES.get(action, "📋 Действие с заявкой")
    colour = discord.Colour.blurple()
    result = str(detail.get("result", "success"))
    unconfirmed_interview = action == "application_interview_call" and result == "uncertain"
    warning = result in {"denied", "failure", "failed"} or unconfirmed_interview
    if unconfirmed_interview:
        colour = WARNING_COLOUR
        title = "⚠️ Доставка вызова на обзвон не подтверждена"
    elif warning:
        colour = WARNING_COLOUR
        title = {
            "application_start": "⚠️ Анкета не открылась",
            "application_submit": "⚠️ Заявка не отправилась",
            "application_interview_call": "⚠️ Не удалось пригласить на обзвон",
            "application_role_grant": "⚠️ Не удалось выдать роль семьи",
        }.get(action, "⚠️ Действие с заявкой не выполнено")
    elif action == "application_status_changed" and next_stage in _APPLICATION_STAGE_CARDS:
        title, colour = _APPLICATION_STAGE_CARDS[next_stage]
        if left_guild or left_game_again:
            title = "Заявка закрыта"
    elif action == "application_start" and result == "existing":
        title = "📋 У кандидата уже есть открытая заявка"
    embed = discord.Embed(title=title, colour=colour, timestamp=_audit_time(_get(event, "created_at")))
    actor = _audit_discord_id(_get(event, "actor_user_id"))
    candidate = _audit_discord_id(_get(event, "applicant_user_id"))
    if not candidate and action in _APPLICATION_CANDIDATE_ACTIONS:
        candidate = actor
    if candidate:
        embed.add_field(name="Кандидат", value=f"<@{candidate}>")
    if actor and actor != candidate:
        embed.add_field(name="Кто запросил" if warning else "Кто выполнил", value=f"<@{actor}>")
    if warning:
        reason = _APPLICATION_AUDIT_ISSUES.get(str(detail.get("reason"))) or _APPLICATION_AUDIT_ISSUES.get(result)
        issue = reason or _AUDIT_ERRORS.get(str(detail.get("error_type")))
        if issue:
            embed.description = issue
    else:
        stage = _AUDIT_STATUSES.get(next_stage)
        previous = _AUDIT_STATUSES.get(str(detail.get("from_status")))
        if stage and next_stage != "new":
            embed.add_field(name="Статус", value=f"{previous} → {stage}" if previous and previous != stage else stage, inline=False)
        if left_guild:
            embed.add_field(name="Причина", value=DISCORD_DEPARTURE_REASON, inline=False)
        if left_game_again:
            embed.add_field(name="Причина", value=RETURN_GAME_DEPARTURE_REASON, inline=False)
        if action == "application_status_changed" and next_stage == "rejected":
            add_application_rejection_reason(embed, public_reason)
    voice = _audit_discord_id(detail.get("voice_channel_id"))
    if voice:
        embed.add_field(name="Канал обзвона", value=f"<#{voice}>")
    if action == "application_interview_call":
        for key, label in (("dm_delivery", "Личные сообщения"), ("ticket_delivery", "Пинг в тикете")):
            delivery_status = _INTERVIEW_DELIVERY_LABELS.get(str(detail.get(key)))
            if delivery_status:
                embed.add_field(name=label, value=delivery_status)
    application_id = _application_log_record_id(event)
    if application_id:
        embed.add_field(name="Заявка", value=f"`#{application_id[:8]}`")
    delivery = application_submission_log_marker(event)
    if not delivery:
        event_id = _audit_entity_id(_get(event, "event_id"))
        delivery = f"{AUDIT_EVENT_MARKER_PREFIX}{event_id}" if event_id else ""
    icon_url = f"{logo_url}#{audit_delivery_fragment(delivery)}" if delivery else logo_url
    embed.set_footer(text="GOD · Журнал заявок", icon_url=icon_url)
    return embed


def _application_log_record_id(event: object) -> str:
    application_id = _audit_entity_id(_get(event, "stored_application_id"))
    return application_id if application_id == _get(event, "target_id") else ""


def application_log_view(event: object, *, public_base_url: str) -> discord.ui.View | None:
    application_id = _application_log_record_id(event)
    if not application_id:
        return None
    base = urlsplit(public_base_url)
    if base.scheme != "https" or not base.hostname or base.username or base.password or base.query or base.fragment:
        return None
    query = urlencode({"application": application_id})
    url = f"{public_base_url.rstrip('/')}/staff/applications?{query}"
    return link_panel_view(label="Открыть заявку", url=url)


def application_submission_log_marker(event: object) -> str | None:
    action = str(_get(event, "action"))
    detail = _get(event, "detail", default={})
    target_id = _audit_entity_id(_get(event, "target_id"))
    if (
        action in {"application_submit", "application_submitted"}
        and isinstance(detail, Mapping)
        and detail.get("result", "success") == "success"
        and target_id not in {"", "unknown", "new"}
    ):
        return f"{APPLICATION_SUBMISSION_LOG_MARKER_PREFIX}{target_id}"
    return None


class SystemPanelController(Protocol):
    diagnostic_only: bool

    async def allow_system_panel_interaction(self, interaction: discord.Interaction) -> bool: ...

    async def show_member_profile(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None: ...

    async def show_member_ranking(
        self,
        interaction: discord.Interaction,
        *,
        period: str,
        source: str = "discord_button",
    ) -> None: ...

    async def show_bonus_balance(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None: ...

    async def show_bonus_catalog(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None: ...

    async def exchange_bonus(
        self,
        interaction: discord.Interaction,
        *,
        item_code: str,
        quantity_text: str,
        source: str = "discord_button",
    ) -> None: ...

    async def confirm_bonus_checkout(
        self, interaction: discord.Interaction, checkout: BonusCheckoutView,
    ) -> None: ...

    async def show_raffle_tickets(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None: ...

    async def show_private_status(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None: ...

    async def start_application_entry(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None: ...

    async def show_application_status(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None: ...

    async def join_capture(self, interaction: discord.Interaction) -> None: ...


class _SystemPanelView(discord.ui.View):
    def __init__(self, controller: SystemPanelController) -> None:
        super().__init__(timeout=None)
        self.controller = controller

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.controller.allow_system_panel_interaction(interaction)


class BonusExchangeModal(discord.ui.Modal):
    def __init__(self, controller: SystemPanelController) -> None:
        super().__init__(
            title="Обменять баллы GOD",
            custom_id="god:panel:shop:exchange-modal:v1",
            timeout=300,
        )
        self.controller = controller
        self.item_code = discord.ui.TextInput(
            label="Код бонуса",
            placeholder="Например, premium-30d",
            min_length=1,
            max_length=64,
            custom_id="god:panel:shop:item-code:v1",
        )
        self.quantity = discord.ui.TextInput(
            label="Количество",
            placeholder="От 1 до 10",
            default="1",
            min_length=1,
            max_length=2,
            custom_id="god:panel:shop:quantity:v1",
        )
        self.add_item(self.item_code)
        self.add_item(self.quantity)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.controller.exchange_bonus(
            interaction,
            item_code=str(self.item_code.value),
            quantity_text=str(self.quantity.value),
        )


class BonusCheckoutView(discord.ui.View):
    def __init__(self, controller: SystemPanelController, quote: BonusQuote) -> None:
        super().__init__(timeout=600)
        self.controller = controller
        self.quote = quote
        self.processing = False
        self.closed = False
        self.outcome_unverified = False
        self.order: object | None = None

    @discord.ui.button(label="Подтвердить покупку", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.controller.confirm_bonus_checkout(interaction, self)


class BonusesPanelView(_SystemPanelView):
    @discord.ui.button(
        label="Мои бонусы",
        style=discord.ButtonStyle.primary,
        custom_id="god:panel:shop:balance:v1",
    )
    async def balance(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.controller.show_bonus_balance(interaction)

    @discord.ui.button(
        label="Каталог",
        style=discord.ButtonStyle.secondary,
        custom_id="god:panel:shop:catalog:v1",
    )
    async def catalog(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.controller.show_bonus_catalog(interaction)

    @discord.ui.button(
        label="Обменять",
        style=discord.ButtonStyle.success,
        custom_id="god:panel:shop:exchange:v1",
    )
    async def exchange(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.send_modal(BonusExchangeModal(self.controller))


class RafflePanelView(_SystemPanelView):
    @discord.ui.button(
        label="Мои билеты",
        style=discord.ButtonStyle.primary,
        custom_id="god:panel:raffle:tickets:v1",
    )
    async def tickets(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.controller.show_raffle_tickets(interaction)


class StatusPanelView(_SystemPanelView):
    @discord.ui.button(
        label="Обновить статус",
        style=discord.ButtonStyle.secondary,
        custom_id="god:panel:status:refresh:v1",
    )
    async def refresh(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.controller.show_private_status(interaction)


class ApplicationEntryView(_SystemPanelView):
    def __init__(self, controller: SystemPanelController, *, capture_access: bool = False) -> None:
        super().__init__(controller)
        if capture_access:
            button = discord.ui.Button(
                label="Зайти на капт",
                style=discord.ButtonStyle.success,
                custom_id="god:application:entry:capture:v1",
            )
            button.callback = self.join_capture
            self.add_item(button)

    async def join_capture(self, interaction: discord.Interaction) -> None:
        await self.controller.join_capture(interaction)

    @discord.ui.button(
        label="Подать заявку",
        style=discord.ButtonStyle.primary,
        custom_id="god:application:entry:start:v2",
    )
    async def start(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.controller.start_application_entry(interaction)


class LegacyApplicationEntryView(_SystemPanelView):
    """Keep the previous controls usable from a cached Discord panel."""

    @discord.ui.button(
        label="Статус заявки",
        style=discord.ButtonStyle.secondary,
        custom_id="god:application:entry:status:v1",
    )
    async def status(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.controller.show_application_status(interaction)

    @discord.ui.button(
        label="Продолжить заявку",
        style=discord.ButtonStyle.secondary,
        custom_id="god:application:entry:resume:v1",
    )
    async def resume(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.controller.start_application_entry(interaction)


class ApplicationReturnEntryView(_SystemPanelView):
    def __init__(self, controller: SystemPanelController) -> None:
        super().__init__(controller)
        self.timeout = 900

    @discord.ui.button(label="Подать заявку на возвращение", style=discord.ButtonStyle.primary)
    async def start(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.controller.start_application_entry(interaction, source="discord_return_button")


def link_panel_view(*, label: str, url: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(label=label, style=discord.ButtonStyle.link, url=url)
    )
    return view


def application_review_embed(application: object, *, history: Sequence[object] = ()) -> discord.Embed:
    application_id = str(_get(application, "id", "application_id", default="unknown"))
    user_id = str(
        _get(
            application,
            "user_id",
            "discord_user_id",
            "applicant_id",
            "applicant_user_id",
            default="",
        )
    )
    status = _clip(_get(application, "status", default="new"), 40)
    personal_data = _get(application, "personal_data", default={})
    answers = _get(application, "answers", "payload", default={})
    if not answers and isinstance(personal_data, Mapping):
        answers = personal_data.get("answers", personal_data)
    if not isinstance(answers, Mapping):
        answers = {}
    embed = discord.Embed(
        title="Заявка в семью · GOD Dynasty",
        description="Здесь кандидат и рекрутер могут уточнить анкету и договориться об обзвоне.",
        colour=BRAND_COLOUR,
    )
    nickname = answers.get("character_name") or answers.get("game_nickname") or "—"
    static_id = answers.get("static_id") or "—"
    source = answers.get("source") or answers.get("referral_source") or "—"
    recruiter_id = str(answers.get("recruiter_id") or "").strip()
    if recruiter_id.isdigit():
        recruiter = f"<@{recruiter_id}>"
    elif answers.get("recruiter_label") == NO_APPLICATION_RECRUITER:
        recruiter = NO_APPLICATION_RECRUITER
    else:
        recruiter = "не указан"
    embed.add_field(
        name="🛡️ IC информация",
        value=_clip(
            f"**Имя Фамилия:** {nickname}\n"
            f"**Статик:** `{static_id}`\n"
            f"**Как узнали о нас:** {source}\n"
            f"**Пригласил:** {recruiter}",
            1024,
        ),
        inline=False,
    )
    birthday = answers.get("birthday") or "—"
    if birthday == "—" and answers.get("birthday_day") and answers.get("birthday_month"):
        birthday = f"{int(answers['birthday_day']):02d}.{int(answers['birthday_month']):02d}"
    embed.add_field(
        name="👤 OOC информация",
        value=_clip(
            f"**Имя:** {answers.get('irl_name') or answers.get('real_name') or 'не указано'}\n"
            f"**Возраст:** {answers.get('age') or answers.get('ooc_age') or '—'}\n"
            f"**День рождения:** {birthday}\n"
            f"**Город:** {answers.get('city') or 'не указан'}\n"
            f"**О себе:** {answers.get('about') or 'не указано'}",
            1024,
        ),
        inline=False,
    )
    embed.add_field(
        name="📝 Вопросы семьи",
        value=_clip(
            "**В какие игры помимо GTA RP вы играете?**\n"
            f"{answers.get('family_games') or answers.get('games') or '—'}\n\n"
            "**Почему к нам?**\n"
            f"{answers.get('join_reason') or '—'}",
            1024,
        ),
        inline=False,
    )
    embed.add_field(
        name="Проверка на обзвоне",
        value=(
            "На обзвоне кандидат обязан по требованию проверяющего включить "
            "демонстрацию экрана и пройти проверку на софт. Если кандидат "
            "отказывается, проверяющий просто фиксирует отказ в заявке."
        ),
        inline=False,
    )
    if user_id.isdigit():
        embed.add_field(name="Автор", value=f"<@{user_id}>\n`{user_id}`", inline=False)
    status_labels = {
        "new": "🆕 Новая",
        "in_review": "📝 На рассмотрении",
        "needs_info": "Нужны уточнения",
        "interview": "📞 Вызван на обзвон",
        "accepted_pending_role": "Ожидает выдачи роли",
        "accepted": "✅ Принято",
        "rejected": "❌ Отклонено",
        "check_refused": "🚫 Отказ от проверки на софт",
        "withdrawn": "Закрыта",
    }
    embed.add_field(name="Статус", value=status_labels.get(status, "Статус не определён"), inline=False)
    if status == "withdrawn" and _get(application, "closure_reason") == DISCORD_DEPARTURE_REASON:
        embed.add_field(name="Причина", value=DISCORD_DEPARTURE_REASON, inline=False)
    if history:
        lines = []
        for item in history[:10]:
            submitted = _get(item, "submitted_at")
            timestamp = discord.utils.format_dt(submitted, "d") if isinstance(submitted, datetime) else "Дата не указана"
            result = status_labels.get(str(_get(item, "status")), "Статус не определён")
            lines.append(f"{timestamp} · {result}")
        if len(history) > 10:
            lines.append(f"Ещё заявок: {len(history) - 10}")
        embed.add_field(name=f"Предыдущие заявки · {len(history)}", value="\n".join(lines), inline=False)
    image_url = _get(application, "image_url", "attachment_url")
    if not image_url and isinstance(personal_data, Mapping):
        image_url = personal_data.get("image_url") or personal_data.get("attachment_url")
    if image_url:
        embed.set_image(url=str(image_url))
    footer = f"{APPLICATION_MARKER_PREFIX}{application_id}"
    version = _get(application, "version")
    if type(version) is int and 1 <= version <= _MAX_APPLICATION_REVIEW_VERSION:
        footer += f"\n{APPLICATION_VERSION_MARKER_PREFIX}{version}"
    embed.set_footer(text=footer)
    return embed


class _OwnedView(discord.ui.View):
    def __init__(self, owner_id: int, *, timeout: float = 900) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("Этот шаг анкеты открыт для другого участника.", ephemeral=True)
        return False


class GodApplicationModal(discord.ui.Modal):
    """The single five-field MIKI application modal, with GOD branding only."""

    def __init__(self, controller: ApplicationController, *, owner_id: int, guild_id: int) -> None:
        super().__init__(
            title="Заявка в GOD Dynasty",
            custom_id="god:application:modal:v2",
            timeout=900,
        )
        self.controller = controller
        self.owner_id = int(owner_id)
        self.guild_id = int(guild_id)
        self.game_nickname = discord.ui.TextInput(
            label="Игровой ник",
            placeholder="Ваш ник на Majestic RP",
            min_length=2,
            max_length=80,
            custom_id="god:application:nickname:v2",
        )
        self.static_id = discord.ui.TextInput(
            label="Static ID",
            placeholder="Например, 12345",
            min_length=1,
            max_length=32,
            custom_id="god:application:static:v2",
        )
        self.ooc_age = discord.ui.TextInput(
            label="OOC-возраст",
            placeholder="Полных лет",
            min_length=1,
            max_length=3,
            custom_id="god:application:age:v2",
        )
        self.join_reason = discord.ui.TextInput(
            label="Почему хотите вступить в GOD?",
            style=discord.TextStyle.paragraph,
            min_length=10,
            max_length=700,
            custom_id="god:application:reason:v2",
        )
        self.referral_source = discord.ui.TextInput(
            label="Откуда узнали о GOD?",
            min_length=2,
            max_length=200,
            custom_id="god:application:source:v2",
        )
        for item in (
            self.game_nickname,
            self.static_id,
            self.ooc_age,
            self.join_reason,
            self.referral_source,
        ):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message(
                "Эта форма открыта для другого участника.", ephemeral=True
            )
            return
        raw_age = str(self.ooc_age.value).strip()
        if not raw_age.isdigit() or not 10 <= int(raw_age) <= 99:
            await interaction.response.send_message(
                "OOC-возраст нужно указать цифрами от 10 до 99.", ephemeral=True
            )
            return
        draft = ApplicationDraft(
            owner_id=self.owner_id,
            guild_id=self.guild_id,
            answers={
                "game_nickname": str(self.game_nickname.value).strip(),
                "static_id": str(self.static_id.value).strip(),
                "ooc_age": raw_age,
                "join_reason": str(self.join_reason.value).strip(),
                "referral_source": str(self.referral_source.value).strip(),
            },
        )
        await self.controller.finalize_application(interaction, draft)


class ApplicationConfirmView(_OwnedView):
    """Ephemeral warning/confirm step used before the single MIKI modal."""

    def __init__(self, controller: ApplicationController, *, owner_id: int, guild_id: int) -> None:
        super().__init__(owner_id, timeout=180)
        self.controller = controller
        self.guild_id = int(guild_id)

    @discord.ui.button(label="Понимаю, подать заявку", style=discord.ButtonStyle.success)
    async def submit(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.send_modal(
            GodApplicationModal(
                self.controller,
                owner_id=self.owner_id,
                guild_id=self.guild_id,
            )
        )

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Подача заявки отменена.", embed=None, view=None)


class ApplicationActionReasonModal(discord.ui.Modal):
    def __init__(
        self,
        controller: ApplicationController,
        *,
        action: str,
        application_id: str,
        owner_id: int,
        guild_id: int,
        source_message_id: int,
        expected_version: int,
        title: str,
    ) -> None:
        custom_id = f"{_APPLICATION_REJECT_MODAL_PREFIX}{owner_id}:{source_message_id}:{secrets.token_hex(8)}"
        super().__init__(title=title, timeout=600, custom_id=custom_id)
        self.controller = controller
        self.action = action
        self.application_id = application_id
        self.owner_id = owner_id
        self.guild_id = guild_id
        self.source_message_id = source_message_id
        self.expected_version = expected_version
        self.reason = discord.ui.TextInput(
            label="Причина отказа",
            style=discord.TextStyle.paragraph,
            max_length=1000,
            required=True,
            placeholder="Кратко и по делу",
        )
        self.add_item(self.reason)
        _LIVE_APPLICATION_REJECT_MODALS[self.custom_id] = self

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if (interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id
                or (interaction.message is not None and interaction.message.id != self.source_message_id)):
            await interaction.response.send_message("Откройте форму в актуальной карточке заявки.", ephemeral=True)
            return
        await self.controller.handle_application_review(
            interaction,
            action=self.action,
            application_id=self.application_id,
            source_message_id=self.source_message_id,
            reason=str(self.reason.value).strip(),
            expected_version=self.expected_version,
        )


class ApplicationInterviewSelect(discord.ui.Select):
    def __init__(
        self,
        controller: ApplicationController,
        *,
        application_id: str,
        owner_id: int,
        guild_id: int,
        source_message_id: int,
        expected_version: int,
        channels: Sequence[object],
    ) -> None:
        options = [
            discord.SelectOption(
                label=_clip(getattr(channel, "name", "Собеседование"), 100),
                value=str(int(getattr(channel, "id"))),
            )
            for channel in channels[:25]
        ]
        super().__init__(
            placeholder="Выберите голосовой канал",
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"{_APPLICATION_INTERVIEW_SELECT_PREFIX}{owner_id}:{secrets.token_hex(8)}",
        )
        self.controller = controller
        self.application_id = application_id
        self.owner_id = owner_id
        self.guild_id = guild_id
        self.source_message_id = source_message_id
        self.expected_version = expected_version

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is not None and self.view.is_finished():
            return
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message("Откройте свой список каналов обзвона.", ephemeral=True)
            return
        values = self.values
        if len(values) != 1 or all(option.value != values[0] for option in self.options):
            await interaction.response.send_message("Выберите канал из списка обзвона.", ephemeral=True)
            return
        await self.controller.handle_application_interview(
            interaction,
            application_id=self.application_id,
            voice_channel_id=int(values[0]),
            source_message_id=self.source_message_id,
            expected_version=self.expected_version,
        )


class ApplicationInterviewSelectView(discord.ui.View):
    def __init__(
        self,
        controller: ApplicationController,
        *,
        application_id: str,
        owner_id: int,
        guild_id: int,
        source_message_id: int,
        expected_version: int,
        channels: Sequence[object],
    ) -> None:
        super().__init__(timeout=180)
        select = ApplicationInterviewSelect(
            controller,
            application_id=application_id,
            owner_id=owner_id,
            guild_id=guild_id,
            source_message_id=source_message_id,
            expected_version=expected_version,
            channels=channels,
        )
        self.add_item(select)
        _LIVE_APPLICATION_INTERVIEW_SELECTS[select.custom_id] = self


class ApplicationReviewView(discord.ui.View):
    """Persistent controls; the application id is read from the card footer."""

    def __init__(
        self, controller: ApplicationController, *, public_base_url: str = "", legacy: bool = False,
        guild_id: int | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.controller = controller
        self.guild_id = guild_id
        if legacy:
            self.remove_item(self.other_actions)
            if site := application_site_button(public_base_url, row=3):
                self.add_item(site)
        else:
            self.claim.label = "Взять"
            self.call.label = "Обзвон"
            self.accept.label = "Принять"
            self.reject.label = "Отклонить"
            for item in (self.timeline, self.brief, self.interview_completed, self.check_refused):
                self.remove_item(item)

    async def _run(self, interaction: discord.Interaction, action: str) -> None:
        message = interaction.message
        application_id = parse_application_id(message)
        if message is None or not application_id:
            await interaction.response.send_message("Не удалось определить заявку по карточке.", ephemeral=True)
            return
        await self.controller.handle_application_review(
            interaction, action=action, application_id=application_id, source_message_id=message.id,
        )

    async def _reason(self, interaction: discord.Interaction, action: str, title: str) -> None:
        message = interaction.message
        application_id = parse_application_id(message)
        bot = interaction.client.user
        if (message is None or not application_id or bot is None or message.author.id != bot.id
                or message.webhook_id is not None or interaction.guild_id is None):
            await interaction.response.send_message("Не удалось определить заявку по карточке.", ephemeral=True)
            return
        version = await self.controller.application_review_version(interaction, application_id=application_id)
        if version is None:
            await interaction.response.send_message(
                "Не удалось открыть форму отказа. Откройте актуальную карточку заявки и повторите попытку.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(
            ApplicationActionReasonModal(
                self.controller, action=action, application_id=application_id,
                owner_id=interaction.user.id, guild_id=interaction.guild_id,
                source_message_id=message.id, expected_version=version, title=title,
            )
        )

    async def handle_unavailable_modal(self, interaction: discord.Interaction) -> None:
        """Reply to an expired form after discord.py lost its in-memory callback."""
        if (interaction.type is not discord.InteractionType.modal_submit
                or self.guild_id is None or interaction.guild_id != self.guild_id or interaction.response.is_done()):
            return
        custom_id = str((interaction.data or {}).get("custom_id") or "")
        match = _APPLICATION_REJECT_MODAL_ID.fullmatch(custom_id)
        if match is None or interaction.user.id != int(match["owner"]):
            return
        message = interaction.message
        if message is not None:
            bot = interaction.client.user
            if (message.id != int(match["message"]) or bot is None or message.author.id != bot.id
                    or message.webhook_id is not None):
                return
        modal = _LIVE_APPLICATION_REJECT_MODALS.get(custom_id)
        if modal is not None and not modal.is_finished():
            return
        await interaction.response.send_message(
            "Форма отказа истекла. Нажмите «Отклонить» в карточке заявки и снова укажите причину.",
            ephemeral=True,
        )

    async def handle_unavailable_interview(self, interaction: discord.Interaction) -> None:
        """Give inactive ephemeral selectors a safe way back to the review card."""
        if (interaction.type is not discord.InteractionType.component
                or self.guild_id is None or interaction.guild_id != self.guild_id or interaction.response.is_done()):
            return
        data = interaction.data or {}
        if data.get("component_type") != discord.ComponentType.string_select.value:
            return
        custom_id = str(data.get("custom_id") or "")
        if custom_id != _LEGACY_INTERVIEW_SELECT_ID:
            match = _APPLICATION_INTERVIEW_SELECT_ID.fullmatch(custom_id)
            if match is None or interaction.user.id != int(match["owner"]):
                return
        message = interaction.message
        bot = interaction.client.user
        if message is None or bot is None or not message.flags.ephemeral:
            return
        application_id = getattr(message, "application_id", None)
        if application_id is not None and application_id != interaction.application_id:
            return
        # Older follow-ups can expose only the application-scoped webhook ID.
        if (application_id is None and message.webhook_id != interaction.application_id
                and (message.webhook_id is not None or message.author.id != bot.id)):
            return
        metadata = getattr(message, "interaction_metadata", None)
        if metadata is not None and metadata.user.id != interaction.user.id:
            return
        view = _LIVE_APPLICATION_INTERVIEW_SELECTS.get(custom_id)
        if view is not None and not view.is_finished():
            return
        await interaction.response.send_message(
            "Список каналов обзвона истёк. Нажмите «Обзвон» в карточке заявки и снова выберите канал.",
            ephemeral=True,
        )

    @discord.ui.button(
        label="📝 Взять на рассмотрение",
        style=discord.ButtonStyle.primary,
        custom_id="god:application:claim:v2",
        row=0,
    )
    async def claim(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._run(interaction, "claim")

    @discord.ui.button(
        label="📞 Вызвать на обзвон",
        style=discord.ButtonStyle.secondary,
        custom_id="god:application:call:v2",
        row=0,
    )
    async def call(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._run(interaction, "call")

    @discord.ui.button(
        label="✅ Принять",
        style=discord.ButtonStyle.success,
        custom_id="god:application:accept:v2",
        row=0,
    )
    async def accept(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._run(interaction, "accept")

    @discord.ui.button(
        label="❌ Отклонить",
        style=discord.ButtonStyle.danger,
        custom_id="god:application:reject:v2",
        row=0,
    )
    async def reject(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._reason(interaction, "reject", "Причина отказа")

    @discord.ui.button(
        label="🚫 Отказ от проверки на софт",
        style=discord.ButtonStyle.danger,
        custom_id="god:application:check-refused:v2",
        row=2,
    )
    async def check_refused(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        await self._run(interaction, "check_refused")

    @discord.ui.button(label="История", style=discord.ButtonStyle.secondary,
                       custom_id="god:application:timeline:v1", row=2)
    async def timeline(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._run(interaction, "timeline")

    @discord.ui.button(label="Обзор ИИ", style=discord.ButtonStyle.secondary,
                       custom_id="god:application:brief:v1", row=2)
    async def brief(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._run(interaction, "brief")

    @discord.ui.button(label="Обзвон проведён", style=discord.ButtonStyle.secondary,
                       custom_id="god:application:interview-completed:v1", row=2)
    async def interview_completed(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._run(interaction, "interview_completed")

    @discord.ui.select(
        placeholder="Другие действия",
        custom_id="god:application:review-actions:v1",
        row=1,
        options=[discord.SelectOption(label=label, value=action)
                 for action, label in _APPLICATION_REVIEW_OTHER_ACTIONS.items()],
    )
    async def other_actions(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        if len(select.values) != 1 or select.values[0] not in _APPLICATION_REVIEW_OTHER_ACTIONS:
            await interaction.response.send_message("Выберите действие из списка.", ephemeral=True)
            return
        await self._run(interaction, select.values[0])
