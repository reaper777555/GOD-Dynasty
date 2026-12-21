"""Private event cards for the configured Discord server."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from hashlib import blake2s
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

import discord
from aiohttp import ClientError
from discord.ext import commands

from .community_channels import optional_id
from .db import retry_sqlite_lock
from .outbox import COMMUNITY_LOG_TOPIC, OutboxService

LOG = logging.getLogger(__name__)

DEFAULT_CATEGORIES = frozenset({"members", "voice"})
_CATEGORIES = DEFAULT_CATEGORIES | {"audit", "messages", "interactions"}
_SEEN_LIMIT = 2048
_HISTORY_CLOCK_MARGIN = timedelta(seconds=30)
_AUDIT_FRESH_SECONDS = 10.0
_KICK_MATCH_SECONDS = 2.0
LEGACY_LOGGER_ID = optional_id("GOD_LEGACY_LOGGER_ID")
_LEGACY_ACTIONS = frozenset({
    "member_role_update", "role_create", "role_update", "role_delete",
    "kick", "ban", "unban", "member_update", "member_prune",
})
_NEW_DISCORD_AUDIT_ACTIONS = {
    16: "channel_position_update",
    33: "role_position_update",
    192: "voice_channel_status_create",
    193: "voice_channel_status_delete",
}
_POSITION_UPDATES = frozenset({"channel_position_update", "role_position_update"})
_MODERATION_COUNT_FIELD = "Сообщений в записи Discord"
_AUDIT_ACTIONS = {
    "guild_update": ("🏛️", "Настройки сервера изменены"),
    "channel_create": ("➕", "Создан канал"),
    "channel_update": ("🛠️", "Изменён канал"),
    "channel_delete": ("🗑️", "Удалён канал"),
    "channel_position_update": ("↕️", "Изменён порядок каналов"),
    "overwrite_create": ("🔐", "Добавлено правило доступа"),
    "overwrite_update": ("🔐", "Изменено правило доступа"),
    "overwrite_delete": ("🔐", "Удалено правило доступа"),
    "kick": ("👢", "Участник исключён"),
    "member_prune": ("🧹", "Удалены неактивные участники"),
    "ban": ("⛔", "Участник заблокирован"),
    "unban": ("✅", "Участник разблокирован"),
    "member_update": ("🛠️", "Изменены настройки участника"),
    "member_role_update": ("🎭", "Изменены роли участника"),
    "member_move": ("🔁", "Модератор переместил участников"),
    "member_disconnect": ("🔇", "Модератор отключил участников от голоса"),
    "bot_add": ("🤖", "Добавлен бот"),
    "role_create": ("➕", "Создана роль"),
    "role_update": ("🛠️", "Изменена роль"),
    "role_delete": ("🗑️", "Удалена роль"),
    "role_position_update": ("↕️", "Изменён порядок ролей"),
    "invite_create": ("🔗", "Создано приглашение"),
    "invite_update": ("🔗", "Изменено приглашение"),
    "invite_delete": ("🧹", "Удалено приглашение"),
    "webhook_create": ("🔌", "Создан вебхук"),
    "webhook_update": ("🔌", "Изменён вебхук"),
    "webhook_delete": ("🔌", "Удалён вебхук"),
    "emoji_create": ("😀", "Добавлен эмодзи"),
    "emoji_update": ("😀", "Изменён эмодзи"),
    "emoji_delete": ("😀", "Удалён эмодзи"),
    "message_pin": ("📌", "Сообщение закреплено"),
    "message_unpin": ("📌", "Сообщение откреплено"),
    "integration_create": ("🔌", "Добавлена интеграция"),
    "integration_update": ("🔌", "Изменена интеграция"),
    "integration_delete": ("🔌", "Удалена интеграция"),
    "stage_instance_create": ("🎙️", "Открыта трибуна"),
    "stage_instance_update": ("🎙️", "Изменена трибуна"),
    "stage_instance_delete": ("🎙️", "Закрыта трибуна"),
    "sticker_create": ("🖼️", "Добавлен стикер"),
    "sticker_update": ("🖼️", "Изменён стикер"),
    "sticker_delete": ("🖼️", "Удалён стикер"),
    "scheduled_event_create": ("📅", "Создано мероприятие"),
    "scheduled_event_update": ("📅", "Изменено мероприятие"),
    "scheduled_event_delete": ("📅", "Удалено мероприятие"),
    "thread_create": ("🧵", "Создана ветка"),
    "thread_update": ("🧵", "Изменена ветка"),
    "thread_delete": ("🧵", "Удалена ветка"),
    "app_command_permission_update": ("🔐", "Изменены права команд"),
    "soundboard_sound_create": ("🔊", "Добавлен звук"),
    "soundboard_sound_update": ("🔊", "Изменён звук"),
    "soundboard_sound_delete": ("🔊", "Удалён звук"),
    "automod_rule_create": ("🛡️", "Создано правило автомодерации"),
    "automod_rule_update": ("🛡️", "Изменено правило автомодерации"),
    "automod_rule_delete": ("🛡️", "Удалено правило автомодерации"),
    "automod_block_message": ("🛡️", "Автомодерация заблокировала сообщение"),
    "automod_flag_message": ("🛡️", "Автомодерация отметила сообщение"),
    "automod_timeout_member": ("🛡️", "Автомодерация выдала таймаут"),
    "automod_quarantine_user": ("🛡️", "Автомодерация ограничила участника"),
    "creator_monetization_request_created": ("💼", "Отправлен запрос на монетизацию"),
    "creator_monetization_terms_accepted": ("💼", "Приняты условия монетизации"),
    "onboarding_prompt_create": ("📋", "Добавлен вопрос для новичков"),
    "onboarding_prompt_update": ("📋", "Изменён вопрос для новичков"),
    "onboarding_prompt_delete": ("📋", "Удалён вопрос для новичков"),
    "onboarding_create": ("👋", "Настроен приём новичков"),
    "onboarding_update": ("👋", "Изменён приём новичков"),
    "home_settings_create": ("🏠", "Настроена главная страница сервера"),
    "home_settings_update": ("🏠", "Изменена главная страница сервера"),
    "voice_channel_status_create": ("🎙️", "Установлен статус голосового канала"),
    "voice_channel_status_delete": ("🎙️", "Снят статус голосового канала"),
}
_CHANGE_LABELS = {
    "name": "Название", "nick": "Ник", "type": "Тип", "position": "Позиция",
    "category_id": "Категория", "parent_id": "Категория", "channel": "Канал",
    "slowmode_delay": "Медленный режим, с", "default_thread_slowmode_delay": "Пауза веток, с",
    "user_limit": "Лимит участников", "bitrate": "Битрейт", "nsfw": "Возрастной канал",
    "archived": "Архив", "locked": "Закрыта", "auto_archive_duration": "Автоархив, мин",
    "hoist": "Отдельная группа", "mentionable": "Можно упоминать", "colour": "Цвет",
    "mute": "Микрофон заблокирован", "deaf": "Звук заблокирован",
    "timed_out_until": "Таймаут до", "temporary": "Временное приглашение",
    "max_age": "Срок, с", "max_uses": "Лимит использований", "uses": "Использовано",
    "enabled": "Включено", "verification_level": "Проверка участников",
    "default_notifications": "Уведомления", "explicit_content_filter": "Фильтр контента",
    "system_channel": "Системный канал", "rules_channel": "Канал правил", "afk_channel": "AFK-канал",
}
_PERMISSIONS = {
    "view_channel": "Читать канал", "read_message_history": "Читать историю",
    "send_messages": "Писать", "send_messages_in_threads": "Писать в ветках",
    "manage_messages": "Управлять сообщениями", "pin_messages": "Закреплять сообщения",
    "manage_channels": "Управлять каналами", "manage_roles": "Управлять ролями",
    "administrator": "Администратор", "view_audit_log": "Видеть аудит",
    "connect": "Подключаться к голосу", "speak": "Говорить", "stream": "Демонстрировать экран",
    "mention_everyone": "Упоминать всех", "attach_files": "Прикреплять файлы",
    "kick_members": "Исключать", "ban_members": "Блокировать", "moderate_members": "Выдавать таймаут",
    "mute_members": "Отключать микрофон", "deafen_members": "Отключать звук", "move_members": "Перемещать",
    "embed_links": "Вставлять карточки", "create_instant_invite": "Создавать приглашения",
    "manage_webhooks": "Управлять вебхуками", "manage_guild": "Управлять сервером",
}
_VOICE_FLAGS = {
    "self_mute": "Микрофон выключен", "self_deaf": "Звук выключен",
    "mute": "Микрофон заблокирован", "deaf": "Звук заблокирован",
    "self_stream": "Демонстрация экрана", "self_video": "Камера", "suppress": "Микрофон подавлен",
}
_COMPONENT_LABELS = {
    ("panel", "activity"): "Панель активности", ("panel", "shop"): "Панель бонусов",
    ("panel", "raffle"): "Розыгрыш", ("panel", "status"): "Статус серверов",
    ("birthday", "start"): "Профиль участника",
}
# Titles and nicknames are the only user-authored audit strings copied. Reject
# URLs, user-pasted credentials, and hidden markdown links in those labels.
_UNSAFE_LABEL = re.compile(
    r"(?i)://|(?:discord\.gg|discordapp\.com/invite|discord\.com/invite)[/\\]|"
    r"\b(?:token|secret|password|authorization|bearer|ключ|пароль)\s*[:= ]|"
    r"[a-z0-9_~+/-]{28,}|[a-z0-9_-]{14,}\.[a-z0-9_-]{4,}\.[a-z0-9_-]{12,}|[\[\]<>]"
)


def _safe_label(value: str) -> str:
    text = " ".join(value.split())
    if not text:
        return "—"
    if _UNSAFE_LABEL.search(text):
        return "Скрыто"
    return discord.utils.escape_mentions(discord.utils.escape_markdown(text[:80]))


def _id(value: object) -> int | None:
    raw = getattr(value, "id", value)
    if isinstance(raw, str) and raw.isascii() and raw.isdecimal():
        raw = int(raw) if len(raw) <= 20 else None
    return raw if type(raw) is int and 0 < raw < 2**64 else None


def _target_line(value: object, kind: str) -> str:
    ident = _id(value)
    if ident is None:
        return "—"
    mention = f"<{kind}{ident}>" if kind else ""
    return f"{mention} · `{ident}`" if mention else f"`{ident}`"


def _timestamp(value: object) -> str:
    return discord.utils.format_dt(value, "f") if isinstance(value, datetime) else "—"


def _yes(value: bool) -> str:
    return "Да" if value else "Нет"


def _role_list(values: Iterable[object], *, exclude: int | None = None) -> str:
    ids = [ident for value in values if (ident := _id(value)) is not None and ident != exclude]
    result = ", ".join(f"<@&{ident}>" for ident in ids[:12])
    if len(ids) > 12:
        result += f" +{len(ids) - 12}"
    return result or "—"


def _avatar(actor: object) -> str | None:
    value = getattr(getattr(actor, "display_avatar", None), "url", None)
    if not isinstance(value, str):
        return None
    url = urlsplit(value)
    if url.scheme == "https" and url.netloc in {"cdn.discordapp.com", "media.discordapp.net"}:
        return value
    return None


def _card(
    icon: str, title: str, colour: discord.Colour, *, actor: object = None,
    timestamp: datetime | None = None,
) -> discord.Embed:
    embed = discord.Embed(title=f"{icon} {title}", colour=colour, timestamp=timestamp or discord.utils.utcnow())
    embed.set_footer(text="GOD · Журнал сервера")
    avatar = _avatar(actor)
    if avatar:
        embed.set_thumbnail(url=avatar)
    return embed


def _audit_colour(action: str) -> discord.Colour:
    if action.endswith("_create") or action in {"unban", "bot_add"}:
        return discord.Colour.green()
    if action.endswith("_delete") or action in {"ban", "kick"}:
        return discord.Colour.red()
    return discord.Colour.gold()


def _audit_target(entry: discord.AuditLogEntry) -> object | None:
    try:
        return entry.target
    except (TypeError, ValueError):
        # Discord may omit the target for a guild-wide audit action.
        return None


def _change_value(value: object, key: str) -> str:
    if isinstance(value, bool):
        return _yes(value)
    if isinstance(value, datetime):
        return _timestamp(value)
    if isinstance(value, discord.Colour):
        return f"`{value}`"
    if key in {"category_id", "parent_id", "channel", "system_channel", "rules_channel", "afk_channel"}:
        return _target_line(value, "#")
    if isinstance(value, str):
        return _safe_label(value)
    if type(value) is int:
        return str(value)
    if value is not None and type(value).__module__ == "discord.enums":
        return _safe_label(str(value))
    return "—"


def _permission_diffs(before: object, after: object) -> list[str]:
    lines: list[str] = []
    def mask(obj: object, field: str) -> int | None:
        val = getattr(obj, field, None)
        return val.value if isinstance(val, discord.Permissions) else None

    for field, label in (("permissions", "Права"), ("allow", "Разрешения"), ("deny", "Запреты")):
        old, new = mask(before, field), mask(after, field)
        if old == new:
            continue
        changed = (old or 0) ^ (new or 0)
        old_perms, new_perms = discord.Permissions(old or 0), discord.Permissions(new or 0)
        visible = [f"{label} · {caption}: {_yes(getattr(old_perms, name))} → {_yes(getattr(new_perms, name))}"
                   for name, caption in _PERMISSIONS.items()
                   if name in discord.Permissions.VALID_FLAGS and changed & discord.Permissions.VALID_FLAGS[name]]
        lines.extend(visible or [f"{label}: `{old or 0}` → `{new or 0}`"])
    if getattr(before, "overwrites", None) != getattr(after, "overwrites", None):
        lines.append("Обновлены правила доступа канала")
    return lines


def _add_audit_changes(embed: discord.Embed, before: object, after: object) -> None:
    left = getattr(before, "roles", None) or ()
    right = getattr(after, "roles", None) or ()
    # discord.py puts $remove in before.roles and $add in after.roles.
    added = {_id(role) for role in right} - {_id(role) for role in left}
    removed = {_id(role) for role in left} - {_id(role) for role in right}
    if added - {None}:
        embed.add_field(name="Роли добавлены", value=_role_list(sorted(added - {None})), inline=False)
    if removed - {None}:
        embed.add_field(name="Роли сняты", value=_role_list(sorted(removed - {None})), inline=False)
    changes: list[str] = []
    for key, name in _CHANGE_LABELS.items():
        previous, current = getattr(before, key, None), getattr(after, key, None)
        if previous != current:
            changes.append(f"{name}: {_change_value(previous, key)} → {_change_value(current, key)}")
    changes.extend(_permission_diffs(before, after))
    for key, title in (("topic", "Тема канала"), ("description", "Описание"), ("trigger", "Условия автомодерации")):
        if getattr(before, key, None) != getattr(after, key, None):
            changes.append(f"{title}: изменено")
    if changes:
        # Responsive cards, constrained to Discord's 1024 characters per field.
        summary = "\n".join(f"• {line}" for line in changes[:13])
        if len(summary) > 1010:
            summary = summary[:1010].rsplit("\n", 1)[0] + "\n…"
        elif len(changes) > 13:
            summary += f"\n… и ещё {len(changes) - 13}"
        embed.add_field(name="Изменения", value=summary, inline=False)


class CommunityLog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        *,
        outbox: OutboxService,
        logo_url: str,
        guild_id: int,
        channel_id: int,
        family_role_id: int,
        reader_ids: Iterable[int] = (),
        categories: Iterable[str] = DEFAULT_CATEGORIES,
        excluded_channel_ids: Iterable[int] = (),
        audit_actions: Iterable[discord.AuditLogAction] | None = None,
        log_message_deletes: bool = True,
        legacy_logger_id: int | None = None,
        timeline=None,
    ) -> None:
        self.bot = bot
        self.outbox = outbox
        self.logo_url = logo_url
        self.guild_id = int(guild_id)
        self.channel_id = int(channel_id)
        self.family_role_id = int(family_role_id)
        self.reader_ids = frozenset(reader_ids)
        self.categories = frozenset(categories)
        if not self.categories <= _CATEGORIES:
            raise ValueError("unknown community log category")
        self.excluded_channel_ids = frozenset(excluded_channel_ids) | {self.channel_id}
        self.audit_actions = frozenset(audit_actions) if audit_actions is not None else None
        self.log_message_deletes = log_message_deletes
        self.legacy_logger_id = legacy_logger_id
        self.timeline = timeline
        self._recent: OrderedDict[str, None] = OrderedDict()
        self._sending: set[str] = set()
        self._recent_kicks: OrderedDict[int, float] = OrderedDict()

    async def _record_timeline(self, kind: str, event_id: str, occurred_at: datetime, *,
                               subject_id: int | None = None, actor_id: int | None = None,
                               channel_id: int | None = None) -> None:
        if self.timeline is None:
            return
        try:
            await self.timeline.record(guild_id=self.guild_id, source="discord", source_id=event_id,
                                       kind=kind, occurred_at=occurred_at, subject_user_id=subject_id,
                                       actor_user_id=actor_id, channel_id=channel_id)
        except Exception:
            LOG.exception("failed to index GOD community event")

    def _legacy_active(self, guild: discord.Guild) -> bool:
        return self.legacy_logger_id is not None and guild.get_member(self.legacy_logger_id) is not None

    def _is_excluded(self, guild: discord.Guild, target: object) -> bool:
        for _ in range(3):  # thread → channel → category
            ident = _id(target)
            if ident is None:
                break
            if ident in self.excluded_channel_ids:
                return True
            if isinstance(target, int):
                getter = getattr(guild, "get_channel_or_thread", guild.get_channel)
                target = getter(target)
            target = getattr(target, "parent_id", None) or getattr(target, "category_id", None)
        return False

    async def _log_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        if guild.id != self.guild_id or guild.me is None:
            return None
        channel = await guild.fetch_channel(self.channel_id)
        family = guild.get_role(self.family_role_id)
        if (not isinstance(channel, discord.TextChannel) or channel.id != self.channel_id
                or channel.guild.id != guild.id or family is None):
            return None
        if channel.overwrites_for(guild.default_role).view_channel is not False:
            return None
        if channel.permissions_for(guild.default_role).view_channel or channel.permissions_for(family).view_channel:
            return None
        allowed = self.reader_ids | {guild.me.id}
        if any(rule.view_channel is True and target.id not in allowed
               for target, rule in channel.overwrites.items()):
            return None
        bot_permissions = channel.permissions_for(guild.me)
        if not all((bot_permissions.view_channel, bot_permissions.send_messages,
                    bot_permissions.embed_links, bot_permissions.read_message_history)):
            return None
        return channel

    async def _enqueue(
        self, guild: discord.Guild, embed: discord.Embed, *, event_id: str | None = None,
        moderation: Mapping[str, int] | None = None,
    ) -> None:
        if guild.id != self.guild_id:
            return
        event_id = event_id or uuid4().hex
        if event_id in self._recent or event_id in self._sending:
            return
        payload = {
            "guild_id": self.guild_id,
            "channel_id": self.channel_id,
            "queued_at": discord.utils.utcnow().isoformat(),
            "embed": embed.to_dict(),
        }
        if moderation is not None:
            payload["moderation"] = dict(moderation)
        self._sending.add(event_id)
        try:
            await retry_sqlite_lock(
                self.outbox.enqueue,
                COMMUNITY_LOG_TOPIC, "discord_event", f"{self.guild_id}:{event_id}", payload,
                dedupe_key=f"community:{self.guild_id}:{event_id}",
                # A reconnect can replay the same source event with different
                # cache metadata. Delivery uses the first persisted card.
                retain_existing_payload=True, retry_delays=(0.2, 0.8, 2.0),
            )
        finally:
            self._sending.discard(event_id)
        self._recent[event_id] = None
        if len(self._recent) > _SEEN_LIMIT:
            self._recent.popitem(last=False)

    async def deliver_queued(
        self, guild: discord.Guild, payload: Mapping[str, object], *, message_id: str, attempts: int,
    ) -> int:
        if (guild.id != self.guild_id or payload.get("guild_id") != self.guild_id
                or payload.get("channel_id") != self.channel_id):
            raise ValueError("queued community log destination does not match configuration")
        channel = await self._log_channel(guild)
        if channel is None:
            raise PermissionError("private community log channel is unavailable")
        data = payload.get("embed")
        if not message_id or not isinstance(data, dict):
            raise ValueError("invalid queued community log card")
        nonce = blake2s(message_id.encode(), digest_size=12).hexdigest()
        icon_url = f"{self.logo_url}#record-{nonce}"
        if attempts > 1:
            queued_at = datetime.fromisoformat(str(payload["queued_at"]))
            after = queued_at - _HISTORY_CLOCK_MARGIN
            async for posted in channel.history(limit=None, after=after):
                if posted.author.id == guild.me.id and any(
                    str(embed.footer.icon_url or "") == icon_url for embed in posted.embeds
                ):
                    return int(posted.id)
        embed = discord.Embed.from_dict(data)
        moderation = payload.get("moderation")
        if isinstance(moderation, Mapping):
            source_channel_id = _id(moderation.get("channel_id"))
            if source_channel_id is None or self._message_guild(guild.id, source_channel_id) is None:
                raise PermissionError("moderation source channel no longer passes the log scope")
            for index, field in enumerate(embed.fields):
                if field.name == _MODERATION_COUNT_FIELD:
                    count = await self._moderation_group_count(guild, moderation, int(field.value))
                    embed.set_field_at(index, name=field.name, value=str(count), inline=field.inline)
                    break
        if attempts > 1 or isinstance(moderation, Mapping):
            # History and moderation lookups can outlive a permission change.
            channel = await self._log_channel(guild)
            if channel is None:
                raise PermissionError("private community log channel is unavailable")
        embed.set_footer(text=embed.footer.text, icon_url=icon_url)
        posted = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), nonce=nonce)
        return int(posted.id)

    async def _record_moderator_delete(self, entry: discord.AuditLogEntry) -> None:
        if not self.log_message_deletes or self._legacy_active(entry.guild):
            return
        bulk = entry.action is discord.AuditLogAction.message_bulk_delete
        target_id = _id(_audit_target(entry))
        channel_id = target_id if bulk else _id(getattr(entry.extra, "channel", None))
        actor_id = _id(entry.user_id)
        count = getattr(entry.extra, "count", None)
        if channel_id is None or actor_id is None or type(count) is not int or count < 1:
            return
        if self._message_guild(entry.guild.id, channel_id) is None:
            return
        embed = _card("🛡️", "Удаление сообщений модератором", discord.Colour.red(),
                      actor=getattr(entry, "user", None), timestamp=entry.created_at)
        embed.add_field(name="Модератор", value=_target_line(actor_id, "@"), inline=False)
        embed.add_field(name="Канал", value=_target_line(channel_id, "#"), inline=False)
        embed.add_field(name=_MODERATION_COUNT_FIELD, value=str(count))
        if not bulk and target_id is not None:
            embed.add_field(name="Автор по журналу Discord", value=_target_line(target_id, "@"))
        await self._enqueue(
            entry.guild, embed, event_id=f"audit:{entry.id}",
            moderation={"id": entry.id, "action": entry.action.value, "channel_id": channel_id},
        )

    async def _moderation_group_count(
        self, guild: discord.Guild, moderation: Mapping[str, object], count: int,
    ) -> int:
        # Discord can increment a deletion row during a burst without emitting
        # a new audit Gateway event. Recheck only the same authoritative row.
        audit_logs = getattr(guild, "audit_logs", None)
        entry_id = _id(moderation.get("id"))
        raw_action = moderation.get("action")
        if (
            audit_logs is None or entry_id is None or entry_id < 2
            or raw_action not in (discord.AuditLogAction.message_delete.value, discord.AuditLogAction.message_bulk_delete.value)
        ):
            return count
        action = discord.AuditLogAction(raw_action)
        try:
            async with asyncio.timeout(2):
                async for current in audit_logs(
                    action=action, after=discord.Object(id=entry_id - 1), limit=1, oldest_first=True,
                ):
                    updated = getattr(current.extra, "count", None)
                    if current.id == entry_id and type(updated) is int:
                        return max(count, updated)
        except (discord.HTTPException, ClientError, TimeoutError):
            pass
        return count

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if "members" not in self.categories or member.bot or member.guild.id != self.guild_id:
            return
        stamp = member.joined_at
        embed = _card("👋", "Участник зашёл на сервер", discord.Colour.green(), actor=member, timestamp=stamp)
        embed.add_field(name="Участник", value=_target_line(member, "@"), inline=False)
        created = getattr(member, "created_at", None)
        if isinstance(created, datetime):
            embed.add_field(name="Аккаунт создан", value=_timestamp(created))
            embed.add_field(name="Возраст аккаунта", value=f"{max(0, (discord.utils.utcnow() - created).days)} дн.")
        embed.add_field(name="Роли при входе", value=_role_list(getattr(member, "roles", ()), exclude=self.guild_id), inline=False)
        key = f"join:{member.id}:{stamp.isoformat()}" if stamp else None
        if key:
            await self._record_timeline("member_joined", key, stamp, subject_id=member.id)
        await self._enqueue(member.guild, embed, event_id=key)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, event: discord.RawMemberRemoveEvent) -> None:
        if "members" not in self.categories or event.guild_id != self.guild_id or event.user.bot:
            return
        guild = self.bot.get_guild(event.guild_id)
        if guild is None:
            return
        member = event.user
        permissions = getattr(guild.me, "guild_permissions", None)
        if (
            "audit" in self.categories and not self._legacy_active(guild)
            and getattr(permissions, "view_audit_log", False)
            and (self.audit_actions is None or discord.AuditLogAction.kick in self.audit_actions)
        ):
            seen_at = monotonic()
            await asyncio.sleep(_KICK_MATCH_SECONDS)
            kick_seen_at = self._recent_kicks.get(member.id)
            if kick_seen_at is not None and abs(seen_at - kick_seen_at) <= _KICK_MATCH_SECONDS:
                return
        joined_at = getattr(member, "joined_at", None)
        embed = _card("🚪", "Участник покинул сервер", discord.Colour.dark_orange(), actor=member)
        embed.add_field(name="Участник", value=_target_line(member, "@"), inline=False)
        if joined_at:
            embed.add_field(name="Вступил", value=_timestamp(joined_at))
        if getattr(member, "roles", None):
            embed.add_field(name="Роли при выходе", value=_role_list(member.roles, exclude=self.guild_id), inline=False)
        key = f"leave:{member.id}:{joined_at.isoformat()}" if joined_at else None
        observed = discord.utils.utcnow()
        await self._record_timeline("member_left", key or f"leave:{member.id}:{int(observed.timestamp())}",
                                    observed, subject_id=member.id)
        await self._enqueue(guild, embed, event_id=key)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if "voice" not in self.categories or member.bot or member.guild.id != self.guild_id:
            return
        old, new = before.channel, after.channel
        if self._is_excluded(member.guild, old) or self._is_excluded(member.guild, new):
            return
        old_id, new_id = _id(old), _id(new)
        status = [(label, bool(getattr(before, attr, False)), bool(getattr(after, attr, False)))
                  for attr, label in _VOICE_FLAGS.items()]
        changes = [f"• {label}: {_yes(previous)} → {_yes(current)}" for label, previous, current in status
                   if previous != current]
        if old_id != new_id:
            if old_id is None:
                embed = _card("🔊", "Подключение к голосовому каналу", discord.Colour.blue(), actor=member)
            elif new_id is None:
                embed = _card("🔇", "Отключение от голосового канала", discord.Colour.orange(), actor=member)
            else:
                embed = _card("🔁", "Переход между голосовыми каналами", discord.Colour.blurple(), actor=member)
        elif old_id is not None and changes:
            embed = _card("🎛️", "Состояние в голосе изменено", discord.Colour.dark_teal(), actor=member)
        else:
            return
        embed.add_field(name="Участник", value=_target_line(member, "@"), inline=False)
        if old_id != new_id and old_id and new_id:
            embed.add_field(name="Из", value=_target_line(old_id, "#"))
            embed.add_field(name="В", value=_target_line(new_id, "#"))
        else:
            embed.add_field(name="Канал", value=_target_line(new_id or old_id, "#"), inline=False)
        if new_id and new_id != old_id:
            embed.add_field(name="В канале", value=str(len(getattr(new, "members", ()))))
        if old_id != new_id:
            state = after if new_id is not None else before
            embed.add_field(name="Микрофон", value="Выключен" if getattr(state, "self_mute", False) or getattr(state, "mute", False) else "Включён")
            embed.add_field(name="Звук", value="Выключен" if getattr(state, "self_deaf", False) or getattr(state, "deaf", False) else "Включён")
            if getattr(state, "self_stream", False) or getattr(state, "self_video", False):
                embed.add_field(name="Стрим · камера", value=f"{_yes(bool(getattr(state, 'self_stream', False)))} · {_yes(bool(getattr(state, 'self_video', False)))}")
        elif changes:
            embed.add_field(name="Изменения", value="\n".join(changes), inline=False)
        roles = getattr(member, "roles", ())
        if roles:
            embed.add_field(name="Роли", value=_role_list(roles, exclude=self.guild_id), inline=False)
        await self._enqueue(member.guild, embed)

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        if "audit" not in self.categories or entry.guild.id != self.guild_id:
            return
        action = _NEW_DISCORD_AUDIT_ACTIONS.get(entry.action.value, entry.action.name)
        if self.audit_actions is not None and entry.action not in self.audit_actions:
            return
        if action in _LEGACY_ACTIONS and self._legacy_active(entry.guild):
            return
        if entry.user_id == _id(entry.guild.me):
            return
        if action in {"message_delete", "message_bulk_delete"}:
            await self._record_moderator_delete(entry)
            return
        icon, title = _AUDIT_ACTIONS.get(action, ("🛡️", "Действие в журнале Discord"))
        extra = getattr(entry, "extra", None)
        before, after = (None, None) if action in _POSITION_UPDATES else (
            getattr(entry, "before", None), getattr(entry, "after", None),
        )
        invite_action = action.startswith("invite_")
        # discord.py reconstructs Invite targets from changes that can be
        # partial. The metadata we want is already on the before/after diff.
        entry_target = None if invite_action or action in _POSITION_UPDATES else _audit_target(entry)
        target_id = _id(entry_target)
        channel = (getattr(extra, "channel", None) or getattr(entry_target, "channel", None)
                   or getattr(after, "channel", None) or getattr(before, "channel", None))
        voice_status = action.startswith("voice_channel_status_")
        channel_target = voice_status or action.startswith(("channel_", "thread_", "overwrite_"))
        getter = getattr(entry.guild, "get_channel_or_thread", entry.guild.get_channel)
        if voice_status:
            voice_channel_id = _id(channel) or target_id
            if voice_channel_id is None or getter(voice_channel_id) is None:
                return  # Private and public status changes cannot be separated without the channel.
            channel = getter(voice_channel_id)
        denied = (channel, getattr(before, "parent_id", None), getattr(after, "parent_id", None))
        if channel_target:
            denied += (entry_target, target_id)
        if any(self._is_excluded(entry.guild, target) for target in denied):
            return
        timeline_kind = {
            "kick": "member_kicked", "ban": "member_banned", "unban": "member_unbanned",
            "member_role_update": "member_roles_changed", "overwrite_create": "channel_permissions_changed",
            "overwrite_update": "channel_permissions_changed", "overwrite_delete": "channel_permissions_changed",
        }.get(action)
        if timeline_kind and self.timeline is not None:
            await self._record_timeline(
                timeline_kind, str(entry.id), getattr(entry, "created_at", None) or discord.utils.snowflake_time(entry.id),
                subject_id=None if channel_target else target_id, actor_id=entry.user_id,
                channel_id=(_id(channel) or target_id) if channel_target else None,
            )
        actor = getattr(entry, "user", None)
        embed = _card(icon, title, _audit_colour(action), actor=actor, timestamp=getattr(entry, "created_at", None))
        embed.add_field(name="Исполнитель", value=_target_line(entry.user_id, "@"), inline=False)
        if target_id is not None:
            if channel_target:
                embed.add_field(name="Канал", value=_target_line(target_id, "#"), inline=False)
            elif action.startswith("role_"):
                embed.add_field(name="Роль", value=_target_line(target_id, "@&"), inline=False)
            elif action in {"member_update", "member_role_update", "kick", "ban", "unban", "bot_add"}:
                embed.add_field(name="Участник", value=_target_line(target_id, "@"), inline=False)
            elif action in {"message_pin", "message_unpin"}:
                embed.add_field(name="Автор сообщения", value=_target_line(target_id, "@"), inline=False)
            else:
                embed.add_field(name="Объект", value=_target_line(target_id, ""), inline=False)
        if _id(channel) and _id(channel) != target_id:
            embed.add_field(name="Канал", value=_target_line(channel, "#"), inline=False)
        if action.startswith("overwrite_") and _id(extra):
            subject_type = "@" if isinstance(extra, (discord.User, discord.Member)) else "@&" if isinstance(extra, discord.Role) else ""
            embed.add_field(name="Правило для", value=_target_line(extra, subject_type), inline=False)
        if type(getattr(extra, "count", None)) is int:
            embed.add_field(name="Количество", value=str(extra.count))
        if _id(getattr(extra, "message_id", None)):
            embed.add_field(name="Сообщение", value=_target_line(extra.message_id, ""))
        # An inaccessible deleted channel can have belonged to a private ticket.
        if not invite_action and (not channel_target or (target_id is not None and getter(target_id) is not None)):
            _add_audit_changes(embed, before, after)
        if invite_action:
            # Invitation codes, URLs and target object names are excluded.
            for key in ("uses", "max_uses", "max_age", "temporary"):
                value = getattr(after, key, None)
                if type(value) in {bool, int}:
                    embed.add_field(name=_CHANGE_LABELS[key], value=_change_value(value, key))
        embed.add_field(name="ID записи Discord", value=f"`{entry.id}`")
        kick_observed_at = monotonic()
        await self._enqueue(entry.guild, embed, event_id=f"audit:{entry.id}")
        if action == "kick" and target_id is not None:
            if abs((discord.utils.utcnow() - entry.created_at).total_seconds()) <= _AUDIT_FRESH_SECONDS:
                self._recent_kicks[target_id] = kick_observed_at
                if len(self._recent_kicks) > _SEEN_LIMIT:
                    self._recent_kicks.popitem(last=False)

    def _message_guild(self, guild_id: int | None, channel_id: int) -> discord.Guild | None:
        if "messages" not in self.categories or guild_id != self.guild_id:
            return None
        guild = self.bot.get_guild(guild_id)
        if guild is None or self._is_excluded(guild, channel_id):
            return None
        getter = getattr(guild, "get_channel_or_thread", guild.get_channel)
        if getter(channel_id) is None:
            return None
        return guild

    @commands.Cog.listener()
    async def on_raw_message_edit(self, event: discord.RawMessageUpdateEvent) -> None:
        guild = self._message_guild(event.guild_id, event.channel_id)
        edited = event.data.get("edited_timestamp")
        message = event.message
        cached = event.cached_message
        author = getattr(message, "author", None) or getattr(cached, "author", None)
        if guild is None or not isinstance(edited, str) or not edited or author is None or author.bot:
            return
        embed = _card("✏️", "Редактирование сообщения", discord.Colour.blurple(), actor=author)
        embed.add_field(name="Автор", value=_target_line(author, "@"), inline=False)
        embed.add_field(name="Канал", value=_target_line(event.channel_id, "#"), inline=False)
        embed.add_field(name="Сообщение", value=f"[`{event.message_id}`](https://discord.com/channels/{guild.id}/{event.channel_id}/{event.message_id})")
        if "attachments" in event.data:
            updated = len(getattr(message, "attachments", ()))
            count = f"{len(getattr(cached, 'attachments', ()))} → {updated}" if cached else str(updated)
            embed.add_field(name="Вложения", value=count)
        await self._enqueue(guild, embed, event_id=f"edit:{event.message_id}:{edited}")

    @commands.Cog.listener()
    async def on_raw_message_delete(self, event: discord.RawMessageDeleteEvent) -> None:
        if not self.log_message_deletes:
            return
        guild = self._message_guild(event.guild_id, event.channel_id)
        message = event.cached_message
        author = getattr(message, "author", None)
        if guild is None or self._legacy_active(guild) or getattr(author, "bot", False):
            return
        embed = _card("🗑️", "Удалено сообщение", discord.Colour.red(), actor=author)
        embed.add_field(name="Автор", value=_target_line(author, "@") if author else "Не удалось определить", inline=False)
        embed.add_field(name="Канал", value=_target_line(event.channel_id, "#"), inline=False)
        embed.add_field(name="ID сообщения", value=f"`{event.message_id}`")
        embed.add_field(name="Создано", value=_timestamp(discord.utils.snowflake_time(event.message_id)))
        if message and getattr(message, "attachments", ()):
            embed.add_field(name="Вложения", value=str(len(message.attachments)))
        event_id = f"delete:{event.message_id}"
        await self._enqueue(guild, embed, event_id=event_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, event: discord.RawBulkMessageDeleteEvent) -> None:
        if not self.log_message_deletes:
            return
        guild = self._message_guild(event.guild_id, event.channel_id)
        if guild is None or self._legacy_active(guild) or not event.message_ids:
            return
        ids = sorted(event.message_ids)
        embed = _card("🧨", "Массовое удаление сообщений", discord.Colour.orange())
        embed.add_field(name="Канал", value=_target_line(event.channel_id, "#"), inline=False)
        embed.add_field(name="Удалено", value=str(len(ids)))
        embed.add_field(name="ID сообщений", value=", ".join(f"`{value}`" for value in ids[:10]), inline=False)
        event_id = f"bulk-delete:{event.channel_id}:{','.join(map(str, ids))}"
        await self._enqueue(guild, embed, event_id=event_id)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if "interactions" not in self.categories or interaction.guild_id != self.guild_id:
            return
        guild = interaction.guild
        if guild is None or interaction.user.bot or self._is_excluded(guild, interaction.channel_id):
            return
        if interaction.type is discord.InteractionType.application_command:
            name = getattr(interaction.command, "qualified_name", "") or (interaction.data or {}).get("name", "")
            if not isinstance(name, str) or not name or name == "заявка":
                return
            label = f"/{_safe_label(name)}"
            embed = _card("⚡", "Вызвана команда", discord.Colour.blurple(), actor=interaction.user)
        elif interaction.type in {discord.InteractionType.component, discord.InteractionType.modal_submit}:
            raw = (interaction.data or {}).get("custom_id", "")
            if not isinstance(raw, str) or not raw.startswith("god:"):
                return
            parts = raw.split(":", 3)
            if len(parts) < 3 or parts[1] == "application":
                return
            label = _COMPONENT_LABELS.get((parts[1], parts[2]), "Элемент GOD")
            title = "Отправлена форма" if interaction.type is discord.InteractionType.modal_submit else "Использован элемент панели"
            embed = _card("🖱️", title, discord.Colour.dark_blue(), actor=interaction.user)
        else:
            return
        embed.add_field(name="Действие", value=label, inline=False)
        embed.add_field(name="Участник", value=_target_line(interaction.user, "@"), inline=False)
        embed.add_field(name="Канал", value=_target_line(interaction.channel_id, "#"), inline=False)
        if interaction.message is not None:
            embed.add_field(name="ID сообщения", value=_target_line(interaction.message, ""))
        await self._enqueue(guild, embed, event_id=f"interaction:{interaction.id}")
