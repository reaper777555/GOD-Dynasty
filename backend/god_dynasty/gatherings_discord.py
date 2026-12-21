"""Deliver family gathering cards and collect separate Discord observations."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import logging
import re
import sqlite3
from typing import Any
import unicodedata
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .config import Settings
from .db import Database
from .discord_ui import audit_delivery_fragment
from .gathering_reminders import GATHERING_REMINDER_TOPIC, GatheringReminders, parse_reminder_minutes, reminder_key
from .gatherings import (
    GATHERING_ANNOUNCEMENT_TOPIC, Gatherings, GatheringConflict, InvalidGatheringGroupId,
    RosterSnapshot, normalize_group_id,
)
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .outbox import GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC, GATHERING_CAPTURE_PING_TOPIC, OutboxMessage


LOG = logging.getLogger(__name__)
MOSCOW = ZoneInfo("Europe/Moscow")
NO_MENTIONS = discord.AllowedMentions.none()
ANNOUNCEMENT_RECOVERY_LIMIT = 1000
_GATHERING_ID = re.compile(r"[0-9a-f]{32}")
_TEMPLATES = {
    "capture": "Капт", "bank": "Банк", "drop": "Дроп", "meeting": "Общий сбор",
    "box_loading": "Погрузка коробок", "custom": "Сбор",
}
_QUICK_TEMPLATES = tuple(key for key in _TEMPLATES if key != "custom")
_AUTO_CAPTURE_DESCRIPTION = "Участие учитывается автоматически по официальному итогу Majestic."
_ANSWERS = {
    "going": ("Буду", discord.ButtonStyle.success),
    "late": ("Опоздаю", discord.ButtonStyle.secondary),
    "declined": ("Не смогу", discord.ButtonStyle.danger),
}


class GatheringAnnouncementUnavailable(PermissionError):
    """The configured destination or recorded card is no longer safe to use."""


class GatheringReminderAwaitingPublication(ConnectionError):
    """A due reminder is waiting for the Discord card to reflect the current revision."""


class GatheringResultLinkPending(ConnectionError):
    """A saved gathering is waiting for its Discord result link to be verified."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _date(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("gathering timestamp needs a timezone")
    return result


def _text(value: str, maximum: int) -> str:
    return discord.utils.escape_mentions(discord.utils.escape_markdown(value))[:maximum]


class GatheringRSVPButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"god:gathering:(?P<id>[0-9a-f]{32}):(?P<response>going|late|declined)",
):
    def __init__(self, gathering_id: str, response: str) -> None:
        self.gathering_id = gathering_id
        self.response = response
        label, style = _ANSWERS[response]
        super().__init__(discord.ui.Button(
            label=label, style=style, custom_id=f"god:gathering:{gathering_id}:{response}",
        ))

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item, match: re.Match[str],
    ) -> GatheringRSVPButton:
        return cls(match["id"], match["response"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("GatheringDiscord")
        if not isinstance(cog, GatheringDiscord):
            await interaction.response.send_message("Ответы по сбору временно недоступны.", ephemeral=True)
            return
        await cog.answer(interaction, self.gathering_id, self.response)


class GatheringDiscord(commands.Cog):
    def __init__(
        self, bot: commands.Bot, settings: Settings, database: Database,
        *, clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.store = Gatherings(database, settings.guild_id, clock=clock)
        self.reminders = GatheringReminders(database, settings.guild_id)
        self.clock = clock
        self._guild_object = discord.Object(id=settings.guild_id)
        self._slash = app_commands.Command(
            name="сбор", description="Объявить сбор GOD с пингом @FQ и напоминаниями", callback=self.create_gathering,
        )
        self._slash_registered = False
        self._channel_snapshot: tuple[tuple[tuple[int, str], ...], tuple[tuple[int, str], ...], datetime] | None = None

    async def cog_load(self) -> None:
        if not self.settings.shadow_mode:
            if self.settings.gathering_announcement_channel_id is not None:
                self.bot.tree.add_command(self._slash, guild=self._guild_object)
                self._slash_registered = True
            self.bot.add_dynamic_items(GatheringRSVPButton)
            self.sync_presence.start()

    async def cog_unload(self) -> None:
        self.sync_presence.cancel()
        if self._slash_registered and self.bot.tree.get_command(self._slash.name, guild=self._guild_object) is self._slash:
            self.bot.tree.remove_command(self._slash.name, guild=self._guild_object)
        self._slash_registered = False
        self.bot.remove_dynamic_items(GatheringRSVPButton)

    def _announcement_channel(self, guild: discord.Guild, channel_id: int) -> discord.TextChannel | None:
        channel = guild.get_channel(channel_id)
        family = guild.get_role(self.settings.member_role_id)
        if (not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id
                or family is None or guild.me is None or not self._announcement_access(guild, channel, family, guild.me)):
            return None
        return channel

    @staticmethod
    def _announcement_access(
        guild: discord.Guild, channel: discord.TextChannel, family: discord.Role, sender: discord.Member,
    ) -> bool:
        access = channel.permissions_for(sender)
        return (not channel.permissions_for(guild.default_role).view_channel and channel.permissions_for(family).view_channel
                and access.view_channel and access.send_messages and access.embed_links and access.read_message_history)

    def _mentionable_family(self, guild: discord.Guild, channel: discord.TextChannel) -> discord.Role | None:
        family = guild.get_role(self.settings.member_role_id)
        if family is None or family.id == guild.id or guild.me is None:
            return None
        if family.mentionable or channel.permissions_for(guild.me).mention_everyone:
            return family
        return None

    async def _verified_announcement_destination(
        self, guild: discord.Guild, channel_id: int, *, require_ping: bool,
    ) -> tuple[discord.TextChannel, discord.Role]:
        bot = self.bot.user
        if bot is None:
            raise ConnectionError("Discord has not confirmed the gathering sender")
        try:
            channel, family, sender = await asyncio.gather(
                guild.fetch_channel(channel_id), guild.fetch_role(self.settings.member_role_id), guild.fetch_member(bot.id),
            )
        except discord.NotFound as error:
            if error.code in {10003, 10007, 10011}:  # Unknown Channel, Member or Role.
                raise GatheringAnnouncementUnavailable("gathering destination or role was removed") from error
            raise ConnectionError("Discord could not confirm the gathering destination") from error
        if (not isinstance(channel, discord.TextChannel) or channel.id != channel_id or channel.guild.id != guild.id
                or family.id != self.settings.member_role_id or family.id == guild.id or sender.id != bot.id
                or sender.guild.id != guild.id or not self._announcement_access(guild, channel, family, sender)):
            raise GatheringAnnouncementUnavailable("gathering announcement channel is unavailable or unsafe")
        if require_ping and not (family.mentionable or channel.permissions_for(sender).mention_everyone):
            raise GatheringAnnouncementUnavailable("gathering announcement cannot ping the family role safely")
        return channel, family

    def _family_voices(self, guild: discord.Guild) -> dict[int, discord.VoiceChannel]:
        family = guild.get_role(self.settings.member_role_id)
        if family is None or guild.me is None:
            return {}
        excluded = {
            guild.afk_channel.id if guild.afk_channel is not None else None,
            self.settings.afk_channel_id,
            *self.settings.waiting_channel_ids,
            *self.settings.interview_channel_ids,
        }
        channels = {}
        for channel in guild.voice_channels:
            if channel.id in excluded or channel.category_id in self.settings.interview_category_ids:
                continue
            access = channel.permissions_for(family)
            if access.view_channel and access.connect and channel.permissions_for(guild.me).view_channel:
                channels[channel.id] = channel
        return channels

    @tasks.loop(seconds=15)
    async def sync_presence(self) -> None:
        guild = self.bot.get_guild(self.settings.guild_id)
        if guild is None or guild.unavailable or self.settings.shadow_mode:
            return
        if self.settings.gathering_announcement_channel_id is not None:
            try:
                await self.reminders.enqueue_due(self.clock())
            except (sqlite3.OperationalError, OSError, TimeoutError):
                LOG.warning("GOD gathering reminder enqueue deferred", exc_info=True)
        try:
            await self.observe(guild)
        except (sqlite3.OperationalError, OSError, TimeoutError):
            LOG.warning("GOD gathering voice observation deferred", exc_info=True)

    @sync_presence.before_loop
    async def _wait_for_voice_cache(self) -> None:
        await self.bot.wait_until_ready()

    async def observe(self, guild: discord.Guild) -> None:
        if self.settings.shadow_mode or guild.id != self.settings.guild_id or guild.unavailable:
            return
        channels = self._family_voices(guild)
        destination_id = self.settings.gathering_announcement_channel_id
        destination = self._announcement_channel(guild, destination_id) if destination_id else None
        voice_options = tuple(sorted((channel.id, channel.name) for channel in channels.values()))
        text_options = ((destination.id, destination.name),) if destination is not None else ()
        now = self.clock()
        previous = self._channel_snapshot
        if previous is None or previous[:2] != (voice_options, text_options) or now - previous[2] >= timedelta(seconds=45):
            await self.store.replace_voice_channels(voice_options, text_options=text_options)
            self._channel_snapshot = voice_options, text_options, now
        active = await self.store.active_voice_channel_ids()
        observed_at = now.isoformat()
        present = {
            channel_id: [
                member.id for member in channel.members
                if not member.bot and any(role.id == self.settings.member_role_id for role in member.roles)
            ]
            for channel_id, channel in channels.items()
        }
        for channel_id in active:
            if channel_id not in present:
                # A missing/unavailable channel becomes stale evidence, not a fresh empty room.
                continue
            await self.store.record_voice_presence(channel_id, present[channel_id], observed_at)
        if channels:
            await self.store.record_operation_voice_presence(
                sorted({user_id for members in present.values() for user_id in members}), observed_at,
            )

    @app_commands.rename(
        template="тип", location="место", minutes="через_минут", title="название", voice="войс", group_id="groupid",
        reminder_minutes="напоминания",
    )
    @app_commands.describe(
        template="Что собираем", location="Куда подойти в игре", minutes="Через сколько минут начать. 0 означает сейчас",
        title="Заголовок объявления", voice="Голосовой канал семьи", group_id="Код группы, если он уже есть",
        reminder_minutes="За сколько минут напомнить. Например 15, 5, 1",
    )
    @app_commands.choices(template=[app_commands.Choice(name=_TEMPLATES[key], value=key) for key in _QUICK_TEMPLATES])
    async def create_gathering(
        self, interaction: discord.Interaction, template: app_commands.Choice[str], location: app_commands.Range[str, 1, 200],
        minutes: app_commands.Range[int, 0, 180] = 0, group_id: str | None = None,
        title: app_commands.Range[str, 1, 120] | None = None, voice: discord.VoiceChannel | None = None,
        reminder_minutes: app_commands.Range[str, 1, 32] | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        if self.settings.shadow_mode or guild is None or guild.id != self.settings.guild_id or guild.unavailable:
            await interaction.edit_original_response(content="Команда сбора доступна на сервере GOD.")
            return
        try:
            async with asyncio.timeout(8):
                member = await guild.fetch_member(interaction.user.id)
        except discord.NotFound:
            member = None
        except (discord.HTTPException, discord.RateLimited, OSError, TimeoutError):
            await interaction.edit_original_response(content="Discord не подтвердил ваши роли. Попробуйте ещё раз.")
            return
        role_ids = {role.id for role in member.roles} if member is not None else set()
        leadership = self.settings.leadership_role_ids & self.settings.staff_role_ids
        high = self.settings.gathering_high_role_id
        high_allowed = high is not None and high not in {guild.id, self.settings.member_role_id} and high in role_ids
        if (member is None or member.id != interaction.user.id or member.guild.id != guild.id or member.bot
                or not (member.id in self.settings.superadmin_user_ids or role_ids & leadership or high_allowed)):
            await interaction.edit_original_response(content="Запускать сбор могут руководство GOD и участники с ролью High.")
            return

        key = template.value
        if key not in _QUICK_TEMPLATES or type(minutes) is not int or not 0 <= minutes <= 180:
            await interaction.edit_original_response(content="Выберите тип сбора и время от 0 до 180 минут.")
            return
        location = location.strip()
        title = _TEMPLATES[key] if title is None else title.strip()
        if any(not 1 <= len(value) <= limit or any(unicodedata.category(char).startswith("C") for char in value)
               for value, limit in ((location, 200), (title, 120))):
            await interaction.edit_original_response(content="Укажите название и место встречи обычным текстом в одну строку.")
            return
        try:
            group_id = normalize_group_id(group_id)
        except InvalidGatheringGroupId:
            await interaction.edit_original_response(content="В groupID можно указать до 12 латинских букв и цифр.")
            return
        try:
            offsets = parse_reminder_minutes(reminder_minutes)
        except ValueError as error:
            await interaction.edit_original_response(content=str(error))
            return
        destination_id = self.settings.gathering_announcement_channel_id
        destination = self._announcement_channel(guild, destination_id) if destination_id else None
        if destination is None or self._mentionable_family(guild, destination) is None:
            await interaction.edit_original_response(content="Канал объявлений или пинг семьи пока недоступен. Сообщите руководству.")
            return
        if voice is not None and (voice.guild.id != guild.id or voice.id not in self._family_voices(guild)):
            await interaction.edit_original_response(content="Выберите голосовой канал семьи, доступный роли FQ.")
            return

        starts_at = interaction.created_at + timedelta(minutes=minutes)
        try:
            async with asyncio.timeout(15):
                path = self.settings.majestic_family_snapshot_path
                source = (RosterSnapshot.from_members_capture(
                    await asyncio.to_thread(read_current_members, path.with_name(MEMBERS_FILE_NAME))
                ) if path is not None else RosterSnapshot("awaiting_capture", None, {}))
                gathering = await self.store.create(
                    title=title, actor_user_id=member.id, idempotency_key=f"discord:{interaction.id}", source=source,
                    schedule={"template_key": key, "location": location, "group_id": group_id,
                              "starts_at": starts_at.isoformat().replace("+00:00", "Z"),
                              "voice_channel_id": str(voice.id) if voice else None, "reminder_minutes": offsets},
                    publish_channel_id=str(destination.id),
                )
        except GatheringConflict as error:
            await interaction.edit_original_response(content=str(error), allowed_mentions=NO_MENTIONS)
            return
        except (sqlite3.OperationalError, OSError, TimeoutError):
            await interaction.edit_original_response(
                content="Не удалось подтвердить запуск сбора. Проверьте канал объявлений перед повтором.",
            )
            return
        start_label = starts_at.astimezone(MOSCOW).strftime("%d.%m.%Y, %H:%M МСК")
        message = f"Сбор на {start_label} принят. Бот опубликует карточку в <#{destination.id}>."
        expired = ", ".join(str(item["offset_minutes"]) for item in gathering["reminders"]
                            if item["state"] == "expired_unconfirmed")
        remaining = ", ".join(str(item["offset_minutes"]) for item in gathering["reminders"]
                              if item["state"] in {"scheduled", "awaiting_publication", "pending"})
        if remaining:
            message += f"\nВ расписании остаются напоминания за {remaining} мин до начала."
        if expired:
            message += f"\nДля напоминаний за {expired} мин время отправки уже прошло."
        await interaction.edit_original_response(
            content=message,
            allowed_mentions=NO_MENTIONS,
        )

    async def answer(self, interaction: discord.Interaction, gathering_id: str, response: str) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild, message = interaction.guild, interaction.message
        if (self.settings.shadow_mode or guild is None or guild.id != self.settings.guild_id
                or message is None or message.author.id != getattr(self.bot.user, "id", None)
                or message.channel.id != interaction.channel_id or interaction.user.bot
                or not _GATHERING_ID.fullmatch(gathering_id) or response not in _ANSWERS):
            await interaction.edit_original_response(content="Эта карточка сбора недоступна для ответа.")
            return

        try:
            async with asyncio.timeout(8):
                member = await guild.fetch_member(interaction.user.id)
                if (member.id != interaction.user.id or member.guild.id != guild.id or member.bot
                        or not any(role.id == self.settings.member_role_id for role in member.roles)):
                    accepted = None
                else:
                    accepted = await self.store.set_rsvp(
                        gathering_id, member.id, response, channel_id=message.channel.id, message_id=message.id,
                    )
        except discord.NotFound:
            await interaction.edit_original_response(content="Отвечать на сбор могут участники семьи GOD.")
            return
        except (discord.HTTPException, discord.RateLimited, sqlite3.OperationalError, OSError, TimeoutError):
            await interaction.edit_original_response(content="Ответ пока не сохранён. Попробуйте ещё раз.")
            return
        if accepted is None:
            text = "Отвечать на сбор могут участники семьи GOD."
        elif accepted:
            text = f"Ответ сохранён · {_ANSWERS[response][0]}"
        else:
            text = "Сбор уже закрыт или ответ недоступен для этой карточки или учётной записи."
            # Older cards can still carry RSVP buttons. Explain only a verified card's rejection.
            try:
                async with asyncio.timeout(2):
                    row = await self.store.get_announcement(gathering_id)
            except (sqlite3.OperationalError, OSError, TimeoutError):
                row = None
            if (row is not None and row.get("auto_capture", False)
                    and row["discord_channel_id"] == str(message.channel.id)
                    and row["discord_message_id"] == str(message.id)):
                text = _AUTO_CAPTURE_DESCRIPTION
        await interaction.edit_original_response(content=text)

    def _marker(self, gathering_id: str) -> str:
        return audit_delivery_fragment("GOD_GATHERING:" + gathering_id)

    def _is_card(self, message: discord.Message, channel_id: int, marker: str) -> bool:
        return (
            message.channel.id == channel_id
            and message.author.id == getattr(self.bot.user, "id", None)
            and any(str(embed.footer.icon_url or "").endswith("#" + marker) for embed in message.embeds)
        )

    def _card(
        self, row: Mapping[str, Any], guild: discord.Guild, marker: str, *, result_url: str | None = None,
    ) -> tuple[discord.Embed, discord.ui.View | None]:
        closed = row["status"] == "saved"
        auto_capture = row.get("auto_capture", False)
        result = row.get("capture_result")
        if not closed:
            description = _AUTO_CAPTURE_DESCRIPTION if auto_capture else "Выберите свой ответ на сбор."
        elif row["template_key"] == "capture" and result is None:
            description = "Сбор закрыт. Итог Majestic пока не получен."
        else:
            description = "Итоги сбора сохранены."
        embed = discord.Embed(
            title=_text(row["title"], 256),
            description=description,
            color=discord.Color.from_rgb(155, 34, 54),
        )
        embed.add_field(name="Формат", value=_TEMPLATES.get(row["template_key"], "Сбор"))
        starts_at = row["starts_at"]
        schedule = _date(starts_at).astimezone(MOSCOW).strftime("%d.%m.%Y, %H:%M МСК") if starts_at else "Время уточняется"
        embed.add_field(name="Начало", value=schedule)
        if row["location"]:
            embed.add_field(name="Точка встречи", value=_text(row["location"], 1024), inline=False)
        group_tag = row.get("group_tag")
        if group_id := normalize_group_id(row.get("group_id")):
            embed.add_field(name="groupID", value=f"`{group_id}`", inline=bool(group_tag))
        if group_tag:
            embed.add_field(name="Тег", value=_text(group_tag, 1024), inline=True)
        icon = self.settings.public_base_url.rstrip("/") + "/god-plus-logo.jpg#" + marker
        embed.set_footer(text="GOD Dynasty · Сборы", icon_url=icon)
        if closed:
            if result is None:
                return embed, None
            outcome = {"win": "Победа GOD", "loss": "Поражение GOD"}.get(result["outcome"], "Капт завершён")
            embed.add_field(name="Итог капта", value=outcome)
            if result_url is None:
                return embed, None
            view = discord.ui.View(timeout=None)
            view.add_item(discord.ui.Button(label="Итог и урон", url=result_url))
            return embed, view

        if auto_capture:
            return embed, None

        view = discord.ui.View(timeout=None)
        for response in _ANSWERS:
            view.add_item(GatheringRSVPButton(row["id"], response))
        voice_id = row["voice_channel_id"]
        if voice_id is not None and int(voice_id) in self._family_voices(guild):
            view.add_item(discord.ui.Button(
                label="Перейти в войс", url=f"https://discord.com/channels/{guild.id}/{voice_id}",
            ))
        return embed, view

    async def deliver(self, guild: discord.Guild, message: OutboxMessage) -> int:
        payload = message.payload
        gathering_id = message.aggregate_id
        if (message.topic not in {GATHERING_ANNOUNCEMENT_TOPIC, GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC}
                or set(payload) != {"guild_id", "revision"} or payload["guild_id"] != guild.id
                or guild.id != self.settings.guild_id or message.aggregate_type != "gathering"
                or not _GATHERING_ID.fullmatch(gathering_id) or type(payload["revision"]) is not int
                or payload["revision"] < 1 or message.dedupe_key != f"gathering:{gathering_id}:announcement:{payload['revision']}"):
            raise ValueError("invalid gathering announcement")
        if self.settings.shadow_mode:
            raise GatheringAnnouncementUnavailable("gathering delivery is disabled")

        row = await self.store.get_announcement(gathering_id)
        revision = payload["revision"]
        if row is None or row["revision"] != revision:
            return 0
        channel_id = int(row["discord_channel_id"])
        message_id = row["discord_message_id"]
        if message_id is None and channel_id != self.settings.gathering_announcement_channel_id:
            raise GatheringAnnouncementUnavailable("gathering channel is no longer configured")
        channel = self._announcement_channel(guild, channel_id)
        if channel is None:
            raise GatheringAnnouncementUnavailable("gathering announcement channel is unavailable or unsafe")

        marker = self._marker(gathering_id)
        card = None
        if message_id is not None:
            try:
                card = await channel.fetch_message(int(message_id))
            except discord.NotFound as exc:
                raise GatheringAnnouncementUnavailable("gathering announcement was removed from Discord") from exc
            if not self._is_card(card, channel.id, marker):
                raise GatheringAnnouncementUnavailable("gathering announcement no longer matches its Discord message")
        elif message.attempts > 1 or revision > 1:
            # Earlier attempts or revisions may have created the card before Discord replied.
            after = _date(row["publication_requested_at"]) - timedelta(minutes=1)
            scanned = 0
            async for candidate in channel.history(limit=ANNOUNCEMENT_RECOVERY_LIMIT + 1, after=after, oldest_first=False):
                if self._is_card(candidate, channel.id, marker):
                    card = candidate
                    break
                scanned += 1
                if scanned > ANNOUNCEMENT_RECOVERY_LIMIT:
                    raise GatheringAnnouncementUnavailable("gathering recovery requires Discord history review")

        result_url = None
        result_verification_error = None
        result = row.get("capture_result")
        if result is not None and result["discord_message_id"] is not None:
            from .capture_results_discord import CaptureResultsDiscord, CaptureResultsUnavailable

            results = self.bot.get_cog("CaptureResultsDiscord")
            if isinstance(results, CaptureResultsDiscord):
                try:
                    result_url = await results.confirmed_message_url(
                        guild, int(result["discord_channel_id"]), int(result["discord_message_id"]),
                    )
                except (CaptureResultsUnavailable, discord.HTTPException, discord.RateLimited, OSError) as error:
                    result_verification_error = error

        # Verify the current private destination after network reads before sending or editing.
        channel, family = await self._verified_announcement_destination(
            guild, channel_id, require_ping=card is None and row["status"] == "active",
        )
        # Do not write old schedule details if an organizer changed them during a Discord read.
        current = await self.store.get_announcement(gathering_id)
        if current is None or current["revision"] != revision or current["discord_channel_id"] != row["discord_channel_id"]:
            return 0
        if current["discord_message_id"] != message_id:
            raise ConnectionError("gathering announcement receipt changed during delivery")
        if result is not None and card is not None and current["delivered_revision"] == revision:
            return int(card.id)
        starts_at = current.get("starts_at")
        initial_telegram_capture = (
            message_id is None
            and (message.topic == GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC or current.get("publication_requested_by_telegram"))
        )
        future_start = starts_at is not None and _date(starts_at) > self.clock()
        if card is None and initial_telegram_capture and current["status"] == "active" and not future_start:
            raise GatheringAnnouncementUnavailable("the automatic Telegram gathering start has passed")
        embed, view = self._card(current, guild, marker, result_url=result_url)
        if result_verification_error is not None:
            if card is not None and current["status"] == "saved":
                if card.components or not any(existing.description == embed.description for existing in card.embeds):
                    await card.edit(embed=embed, view=None, allowed_mentions=NO_MENTIONS)
            # Leave the revision pending so a later attempt can add the verified link.
            raise GatheringResultLinkPending("capture result destination needs verification") from result_verification_error
        if card is None:
            nonce = "gd-" + sha256(f"{guild.id}:{gathering_id}".encode("ascii")).hexdigest()[:22]
            content = None
            allowed_mentions = NO_MENTIONS
            if current["status"] == "active":
                content = family.mention
                allowed_mentions = discord.AllowedMentions(everyone=False, users=False, roles=[family], replied_user=False)
            card = await channel.send(content=content, embed=embed, view=view, allowed_mentions=allowed_mentions, nonce=nonce)
        else:
            await card.edit(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
        receipt = {}
        if initial_telegram_capture and current["status"] == "active" and future_start:
            receipt = {"capture_ping_at": card.created_at, "capture_starts_at": starts_at}
        if not await self.store.save_announcement_receipt(gathering_id, revision, channel.id, card.id, **receipt):
            latest = await self.store.get_announcement(gathering_id)
            if latest is not None and latest["revision"] == revision:
                raise GatheringAnnouncementUnavailable("gathering announcement receipt conflicts with the active card")
        return int(card.id)

    async def _current_capture_ping(
        self, gathering_id: str, starts_at: str, start: datetime,
    ) -> Mapping[str, Any] | None:
        row = await self.store.get_announcement(gathering_id)
        if (start <= self.clock() or row is None or row["status"] != "active"
                or row["template_key"] != "capture" or row["starts_at"] != starts_at):
            return None
        if row["discord_message_id"] is None or row["delivered_revision"] != row["revision"]:
            raise GatheringReminderAwaitingPublication("the current capture card has not been confirmed")
        return row

    async def deliver_capture_ping(self, guild: discord.Guild, message: OutboxMessage) -> int:
        payload = message.payload
        gathering_id = message.aggregate_id
        number = payload.get("number")
        starts_at = payload.get("starts_at")
        if (message.topic != GATHERING_CAPTURE_PING_TOPIC or message.aggregate_type != "gathering"
                or set(payload) != {"guild_id", "number", "starts_at"} or type(payload["guild_id"]) is not int
                or payload["guild_id"] != guild.id or guild.id != self.settings.guild_id
                or not _GATHERING_ID.fullmatch(gathering_id) or type(number) is not int or not 2 <= number <= 5
                or not isinstance(starts_at, str) or not starts_at.isascii() or not starts_at.endswith("Z")
                or message.dedupe_key != f"gathering:{gathering_id}:capture_ping:{number}"):
            raise ValueError("invalid gathering capture ping")
        start = _date(starts_at)
        if starts_at != start.isoformat().replace("+00:00", "Z"):
            raise ValueError("invalid gathering capture start")
        if self.settings.shadow_mode:
            raise GatheringAnnouncementUnavailable("gathering delivery is disabled")
        confirmed = await self.store.confirmed_capture_ping(gathering_id, number)
        if confirmed is not None:
            return confirmed
        if start <= self.clock():
            return 0
        row = await self._current_capture_ping(gathering_id, starts_at, start)
        if row is None:
            return 0
        channel_id, announcement_id = int(row["discord_channel_id"]), int(row["discord_message_id"])
        if channel_id != self.settings.gathering_announcement_channel_id or self.bot.user is None:
            raise GatheringAnnouncementUnavailable("gathering capture destination is no longer configured")

        bot_id = self.bot.user.id
        channel, _ = await self._verified_announcement_destination(guild, channel_id, require_ping=False)
        try:
            announcement = await channel.fetch_message(announcement_id)
        except discord.NotFound as error:
            raise GatheringAnnouncementUnavailable("gathering announcement was removed from Discord") from error
        if not self._is_card(announcement, channel_id, self._marker(gathering_id)):
            raise GatheringAnnouncementUnavailable("gathering capture ping does not match the existing announcement")

        marker = audit_delivery_fragment(f"GOD_GATHERING_CAPTURE_PING:{guild.id}:{gathering_id}:{number}")
        jump_url = f"https://discord.com/channels/{guild.id}/{channel_id}/{announcement_id}"
        link = f"[Открыть сбор]({jump_url}#{marker})"
        after = announcement.created_at - timedelta(minutes=1)
        scanned = 0
        async for candidate in channel.history(limit=ANNOUNCEMENT_RECOVERY_LIMIT + 1, after=after, oldest_first=False):
            if candidate.author.id == bot_id and candidate.channel.id == channel_id and candidate.content.endswith(link):
                sent = candidate
                break
            scanned += 1
            if scanned > ANNOUNCEMENT_RECOVERY_LIMIT:
                raise GatheringAnnouncementUnavailable("gathering capture ping recovery requires Discord history review")
        else:
            channel, family = await self._verified_announcement_destination(guild, channel_id, require_ping=True)
            current = await self._current_capture_ping(gathering_id, starts_at, start)
            if current is None or (int(current["discord_channel_id"]), int(current["discord_message_id"])) != (channel_id, announcement_id):
                return 0
            allowed = discord.AllowedMentions(everyone=False, users=False, roles=[family], replied_user=False)
            content = f"{family.mention} {_text(current['title'], 180)} начнётся <t:{int(start.timestamp())}:R>. {link}"
            nonce = "gc-" + sha256(marker.encode("ascii")).hexdigest()[:22]
            sent = await channel.send(content, allowed_mentions=allowed, nonce=nonce, suppress_embeds=True)
        if not await self.store.save_capture_ping_receipt(
            gathering_id, number, channel_id, announcement_id, sent.id, sent.created_at,
        ):
            raise ConnectionError("the capture ping receipt no longer matches the gathering card")
        return int(sent.id)

    async def deliver_reminder(self, guild: discord.Guild, message: OutboxMessage) -> int:
        payload = message.payload
        gathering_id = message.aggregate_id
        offset = payload.get("offset_minutes")
        starts_at = payload.get("starts_at")
        if (message.topic != GATHERING_REMINDER_TOPIC or message.aggregate_type != "gathering"
                or set(payload) != {"guild_id", "offset_minutes", "starts_at"} or type(payload["guild_id"]) is not int
                or payload["guild_id"] != guild.id or guild.id != self.settings.guild_id or not _GATHERING_ID.fullmatch(gathering_id)
                or type(offset) is not int or not 1 <= offset <= 180 or not isinstance(starts_at, str)
                or not starts_at.isascii() or not starts_at.endswith("Z")
                or message.dedupe_key != reminder_key(gathering_id, offset, starts_at)):
            raise ValueError("invalid gathering reminder")
        start = _date(starts_at)
        if self.settings.shadow_mode:
            raise GatheringAnnouncementUnavailable("gathering delivery is disabled")

        row = await self.reminders.get_delivery(gathering_id, offset, starts_at, self.clock())
        # A previous attempt may have posted the ping before its receipt was saved.
        recovery_only = row is None and message.attempts > 1
        if recovery_only:
            row = await self.reminders.get_delivery(gathering_id, offset, starts_at, self.clock(), for_recovery=True)
        if row is None:
            return 0
        channel_id, announcement_id = int(row["discord_channel_id"]), int(row["discord_message_id"])
        if channel_id != self.settings.gathering_announcement_channel_id or self.bot.user is None:
            raise GatheringAnnouncementUnavailable("gathering reminder destination is no longer configured")

        bot_id = self.bot.user.id
        channel, _ = await self._verified_announcement_destination(guild, channel_id, require_ping=False)
        try:
            announcement = await channel.fetch_message(announcement_id)
        except discord.NotFound as error:
            raise GatheringAnnouncementUnavailable("gathering announcement was removed from Discord") from error
        if not self._is_card(announcement, channel_id, self._marker(gathering_id)):
            raise GatheringAnnouncementUnavailable("gathering reminder does not match the existing announcement")

        marker = audit_delivery_fragment(f"GOD_GATHERING_REMINDER:{guild.id}:{gathering_id}:{offset}")
        jump_url = f"https://discord.com/channels/{guild.id}/{channel_id}/{announcement_id}"
        link = f"[Открыть сбор]({jump_url}#{marker})"
        after = _date(row["publication_requested_at"]) - timedelta(minutes=1)
        scanned = 0
        # The marker is independent of the planned time. A previous claim may have sent this offset before a reschedule.
        async for candidate in channel.history(limit=ANNOUNCEMENT_RECOVERY_LIMIT + 1, after=after, oldest_first=False):
            if candidate.author.id == bot_id and candidate.channel.id == channel_id and candidate.content.endswith(link):
                await self.reminders.record_sent(gathering_id, offset, channel_id, candidate.id, candidate.created_at)
                return int(candidate.id)
            scanned += 1
            if scanned > ANNOUNCEMENT_RECOVERY_LIMIT:
                raise GatheringAnnouncementUnavailable("gathering reminder recovery requires Discord history review")

        if recovery_only:
            return 0
        channel, family = await self._verified_announcement_destination(guild, channel_id, require_ping=True)
        current = await self.reminders.get_delivery(gathering_id, offset, starts_at, self.clock())
        if current is None or (int(current["discord_channel_id"]), int(current["discord_message_id"])) != (channel_id, announcement_id):
            return 0
        if current["delivered_revision"] != current["publication_revision"]:
            raise GatheringReminderAwaitingPublication("the current gathering card has not been confirmed")
        allowed = discord.AllowedMentions(everyone=False, users=False, roles=[family], replied_user=False)
        content = f"{family.mention} {_text(current['title'], 180)} начнётся <t:{int(start.timestamp())}:R>. {link}"
        nonce = "gr-" + sha256(marker.encode("ascii")).hexdigest()[:22]
        sent = await channel.send(content, allowed_mentions=allowed, nonce=nonce, suppress_embeds=True)
        await self.reminders.record_sent(gathering_id, offset, channel_id, sent.id, sent.created_at)
        return int(sent.id)
