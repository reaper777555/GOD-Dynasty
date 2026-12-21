"""Recover replay submissions from Discord and deliver private review feedback."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord.ext import commands, tasks

from .capture_replay_links import replay_link
from .capture_replay_notices import CaptureReplayNotices
from .capture_replays import ACK_TEXT, CaptureReplayStore, ReplayFeedbackUnavailable, ReplayFormInputError, nickname_static_id
from .community_channels import channel_pair
from .db import Database
from .discord_access import KOLLER_ROLE_ID
from .discord_ui import BRAND_COLOUR

LOG = logging.getLogger(__name__)
_HISTORY_BATCH = 75
_PANEL_MARKER = "GOD DYNASTY · Панель откатов"
_PANEL_BUTTON_ID = "god:capture-replay:submit:v1"
_PANEL_HEADING = "## Откаты с каптов"
PANEL_CHANNEL_ID, PANEL_ID = channel_pair(
    "GOD_CAPTURE_REPLAYS_CHANNEL_ID", "GOD_CAPTURE_REPLAYS_MESSAGE_ID", optional_message=True,
)
PANEL_SHA = os.environ.get("GOD_CAPTURE_REPLAYS_GIF_SHA256", "").strip().lower()
if PANEL_SHA and not re.fullmatch(r"[a-f0-9]{64}", PANEL_SHA):
    raise ValueError("GOD_CAPTURE_REPLAYS_GIF_SHA256 must be a SHA-256 digest")


def _gif_name(digest: str) -> str:
    return f"capture-replays-{digest[:12]}.gif"


def _ignore_component_ids(parts: list[dict[str, Any]]) -> None:
    for part in parts:
        part.pop("id", None)
        _ignore_component_ids(part.get("components", []))


class CaptureReplayModal(discord.ui.Modal, title="Отправить откат"):
    link = discord.ui.TextInput(
        label="Ссылка на видео", placeholder="YouTube, VK Видео, Twitch Clips, Rutube или Streamable",
        required=True, max_length=1_200,
    )
    moment = discord.ui.TextInput(
        label="Таймкод (по желанию)", placeholder="Например, 02:15", required=False, max_length=10,
    )
    static_id = discord.ui.TextInput(
        label="Static ID, если его нет в нике", placeholder="Например, #123456", required=False, max_length=12,
    )

    def __init__(self, cog: CaptureReplayDiscord) -> None:
        super().__init__(timeout=300)
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.submit_form(interaction, str(self.link.value), str(self.moment.value), str(self.static_id.value))


class _SubmitReplay(discord.ui.Button):
    def __init__(self, cog: CaptureReplayDiscord) -> None:
        super().__init__(label="Отправить откат", emoji="🎬", custom_id=_PANEL_BUTTON_ID, style=discord.ButtonStyle.primary)
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.open_form(interaction)


class CaptureReplayPanelView(discord.ui.View):
    def __init__(self, cog: CaptureReplayDiscord) -> None:
        super().__init__(timeout=None)
        self.add_item(_SubmitReplay(cog))


class CaptureReplayDiscord(commands.Cog):
    def __init__(self, bot: Any, database: Database, store: CaptureReplayStore) -> None:
        self.bot = bot
        self.database = database
        self.store = store
        self.guild_id = bot.settings.guild_id
        self.channel_id = bot.settings.capture_replays_channel_id
        self.notices = CaptureReplayNotices(bot, database, store.outbox)
        self._cursor_lock = asyncio.Lock()
        self._panel_lock = asyncio.Lock()
        self._verified_media: tuple[int, str] | None = None
        self.panel = CaptureReplayPanelView(self)

    async def cog_load(self) -> None:
        if self.channel_id is not None and self.bot.settings.discord_enabled and not self.bot.settings.shadow_mode:
            if PANEL_ID is not None and self.channel_id != PANEL_CHANNEL_ID:
                raise ValueError("GOD_CAPTURE_REPLAYS_CHANNEL_ID does not match the configured pin")
            await self.notices.activate()
            self.plan_replay_digest.start()
            self.bot.add_view(self.panel)
            self.reconcile_panel.start()
            self.reconcile_history.start()

    async def cog_unload(self) -> None:
        self.plan_replay_digest.cancel()
        self.reconcile_history.cancel()
        self.reconcile_panel.cancel()
        self.panel.stop()

    def _trusted_channel(self, channel: object) -> bool:
        if not self.channel_id or not isinstance(channel, discord.TextChannel) or channel.id != self.channel_id:
            return False
        guild = channel.guild
        if guild.id != self.guild_id or guild.me is None:
            return False
        member_role = guild.get_role(self.bot.access.member_role_id)
        if member_role is None or channel.overwrites_for(guild.default_role).view_channel is not False:
            return False
        family = channel.overwrites_for(member_role)
        permissions = channel.permissions_for(guild.me)
        if family.view_channel is not True or not permissions.view_channel or not permissions.read_message_history:
            return False
        allowed = {
            self.bot.access.member_role_id, guild.me.id,
            *self.bot.access.recruiter_role_ids, *self.bot.access.leadership_role_ids,
        }
        return not any(
            overwrite.view_channel is True and target.id not in allowed
            for target, overwrite in channel.overwrites.items()
        )

    def _claims(self, guild: discord.Guild) -> dict[int, str]:
        claims: dict[int, str] = {}
        for member in guild.members:
            if self.bot.access.is_member(member) and not member.bot:
                static_id = nickname_static_id(member.display_name)
                if static_id is not None:
                    claims[member.id] = static_id
        return claims

    def _form_allowed(self, interaction: discord.Interaction) -> bool:
        return bool(
            interaction.guild_id == self.guild_id and interaction.channel_id == self.channel_id
            and self._trusted_channel(interaction.channel)
            and not interaction.user.bot and self.bot.access.is_member(interaction.user)
        )

    async def open_form(self, interaction: discord.Interaction) -> None:
        if not self._form_allowed(interaction):
            await interaction.response.send_message("Форма доступна участникам семьи в канале откатов.", ephemeral=True)
            return
        await interaction.response.send_modal(CaptureReplayModal(self))

    async def submit_form(self, interaction: discord.Interaction, link: str, moment: str, static_id: str = "") -> None:
        if not self._form_allowed(interaction) or interaction.guild is None:
            await interaction.response.send_message("Форма доступна участникам семьи в канале откатов.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        guild = interaction.guild
        try:
            member = await guild.fetch_member(interaction.user.id)
            if member.bot or not self.bot.access.is_member(member) or not self._trusted_channel(interaction.channel):
                result = "Приём открыт для участников семьи. Проверь свою роль и попробуй снова."
            else:
                saved = await self.store.submit_message(
                    guild.id, interaction.channel_id, interaction.id, member.id, member.display_name,
                    link, interaction.created_at, claimed_static_ids=self._claims(guild),
                    submission_source="discord_form", moment=moment, static_id_hint=static_id,
                    notify_since=self.notices.since,
                )
                if len(saved) != 1 or saved[0]["submission_source"] != "discord_form" or saved[0]["author_id"] != str(member.id):
                    raise RuntimeError("private replay was not committed")
                result = "Откат принят. Команда увидит его в очереди. Ответ от бота придёт в личные сообщения Discord."
        except ReplayFormInputError as exc:
            result = str(exc)
        except discord.NotFound:
            result = "Не удалось подтвердить твою роль семьи."
        except Exception:
            LOG.warning("GOD replay private intake failed", extra={"interaction_id": interaction.id})
            result = "Не удалось сохранить откат. Открой форму и попробуй снова."
        await interaction.edit_original_response(content=result)

    def panel_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title="Откаты с каптов",
            description=(
                "Нажми кнопку ниже и вставь ссылку на своё видео. Если нужно, укажи таймкод.\n\n"
                "Ссылка попадёт в закрытую очередь на сайте. Когда команда посмотрит видео, бот пришлёт ответ в личку."
            ),
            colour=discord.Colour.from_rgb(149, 35, 56),
        )
        embed.set_footer(text=_PANEL_MARKER)
        return embed

    def _layout(self, media_url: str) -> discord.ui.LayoutView:
        view = discord.ui.LayoutView(timeout=None)
        panel = discord.ui.Container(accent_colour=BRAND_COLOUR)
        panel.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(
            media_url, description="Откаты с каптов GOD Dynasty",
        )))
        panel.add_item(discord.ui.TextDisplay(
            f"{_PANEL_HEADING}\n"
            "**Взял 1 в 3?** Или хочешь разобрать спорный момент?\n"
            "Пришли **ссылку на видео**. Если нужно, добавь таймкод `02:15`."
        ))
        panel.add_item(discord.ui.Separator())
        panel.add_item(discord.ui.TextDisplay(
            "-# 🔒 Ссылка уйдёт в закрытую очередь. Бот пришлёт ответ в личку."
        ))
        panel.add_item(discord.ui.ActionRow(_SubmitReplay(self)))
        view.add_item(panel)
        return view

    def _is_panel(self, message: discord.Message, *, saved: bool = False) -> bool:
        if message.author.id != self.bot.user.id:
            return False
        if not message.flags.components_v2:
            return any(embed.footer.text == _PANEL_MARKER for embed in message.embeds)
        # A partial V2 card must not trigger a replacement legacy message.
        return saved or any(
            (isinstance(row, discord.components.TextDisplay) and row.content.startswith(_PANEL_HEADING))
            or (isinstance(row, discord.components.ActionRow)
                and any(getattr(button, "custom_id", None) == _PANEL_BUTTON_ID for button in row.children))
            for block in message.components if isinstance(block, discord.components.Container)
            for row in block.children
        )

    async def _approved_layout(self, message: discord.Message) -> bool:
        if (not PANEL_SHA or not message.flags.components_v2 or message.author.id != self.bot.user.id
                or message.content or message.embeds or message.channel.id != self.channel_id):
            return False
        name = _gif_name(PANEL_SHA)
        parts = [part.to_dict() for part in message.components]
        try:
            url = parts[0]["components"][0]["items"][0]["media"]["url"]
        except (IndexError, KeyError, TypeError):
            return False
        # Discord resolves the upload to a signed CDN link and may omit the top-level attachment.
        if not isinstance(url, str):
            return False
        expected = url.partition("?")[0]
        match = re.fullmatch(
            rf"https://cdn\.discordapp\.com/attachments/{self.channel_id}/([1-9][0-9]{{0,19}})/{re.escape(name)}",
            expected,
        )
        if not match:
            return False
        uploads = [(a.filename, a.url.partition("?")[0]) for a in message.attachments]
        if uploads and uploads != [(name, expected)]:
            return False
        _ignore_component_ids(parts)
        if parts != self._layout(url).to_components():
            return False
        # A CDN signature rotates. Verify the bytes once per immutable upload, even
        # when Discord returns the file only inside the gallery after a restart.
        identity = (int(match[1]), PANEL_SHA)
        if self._verified_media != identity:
            data = await self.bot.http.get_from_cdn(url)
            if hashlib.sha256(data).hexdigest() != PANEL_SHA:
                return False
            self._verified_media = identity
        return True

    async def ensure_panel(self, channel: discord.TextChannel) -> None:
        if not self._trusted_channel(channel):
            return
        permissions = channel.permissions_for(channel.guild.me)
        if not permissions.send_messages or not permissions.embed_links:
            return
        key = f"god_capture_replay_panel:{self.guild_id}:{channel.id}"
        async with self._panel_lock:
            saved = await self.database.fetchval("SELECT value_json FROM service_settings WHERE setting_key=?", (key,))
            saved_id = json.loads(saved) if saved else None
            if saved_id is not None and (type(saved_id) is not int or saved_id <= 0):
                raise ValueError("invalid GOD replay panel receipt")
            # The approved pin may be older than the entire recent history
            # window. Never recreate the legacy card in its channel.
            fixed = PANEL_ID is not None
            if fixed and channel.id != PANEL_CHANNEL_ID:
                return
            if fixed and saved_id not in (None, PANEL_ID):
                LOG.warning("Unexpected GOD replay panel receipt")
                return
            panel = None
            lookup_id = PANEL_ID if fixed else saved_id
            if lookup_id is not None:
                try:
                    candidate = await channel.fetch_message(lookup_id)
                    if (candidate.id == lookup_id and candidate.channel.id == channel.id
                            and (not fixed or candidate.pinned) and self._is_panel(candidate, saved=True)):
                        panel = candidate
                except discord.NotFound:
                    pass
            if fixed and panel is None:
                LOG.warning("GOD replay pin unavailable. No replacement sent.")
                return
            if panel is None:
                async for candidate in channel.history(limit=100):
                    if self._is_panel(candidate):
                        panel = candidate
                        break
            embed = self.panel_embed()
            if panel is None:
                panel = await channel.send(embed=embed, view=self.panel, allowed_mentions=discord.AllowedMentions.none())
            elif panel.flags.components_v2:
                if not await self._approved_layout(panel):
                    LOG.warning("GOD replay panel does not match the approved layout")
                    return
            elif (
                len(panel.embeds) != 1 or panel.embeds[0].title != embed.title
                or panel.embeds[0].description != embed.description or panel.embeds[0].image.url != embed.image.url
                or [getattr(item, "custom_id", None) for row in panel.components for item in row.children] != [_PANEL_BUTTON_ID]
            ):
                panel = await panel.edit(embed=embed, view=self.panel, allowed_mentions=discord.AllowedMentions.none())
            if panel.id != saved_id:
                await self.database.execute(
                    """
                    INSERT INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES (?,?,?,?)
                    ON CONFLICT(setting_key) DO UPDATE SET value_json=excluded.value_json,
                        updated_by=excluded.updated_by,updated_at=excluded.updated_at
                    """,
                    (key, json.dumps(panel.id), self.bot.user.id, datetime.now(UTC).isoformat()),
                )
            if not panel.pinned:
                await panel.pin(reason="Постоянная панель откатов GOD Dynasty")

    @tasks.loop(minutes=2)
    async def reconcile_panel(self) -> None:
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            return
        try:
            async with asyncio.timeout(25):
                await self.ensure_panel(channel)
        except Exception:
            LOG.warning("GOD replay panel reconciliation deferred")

    @reconcile_panel.before_loop
    async def wait_for_panel_discord(self) -> None:
        await self.bot.wait_until_ready()

    async def _store_message(
        self, message: discord.Message, guild: discord.Guild, claims: dict[int, str],
    ) -> None:
        if message.author.bot or message.webhook_id is not None or "https://" not in message.content:
            return
        member = guild.get_member(message.author.id)
        if member is None:
            try:
                member = await guild.fetch_member(message.author.id)
            except discord.NotFound:
                return
        if not self.bot.access.is_member(member):
            return
        permissions = member.guild_permissions
        trusted_nickname = bool(
            member.nick and member.id != guild.owner_id and not permissions.administrator
            and not permissions.change_nickname
        )
        await self.store.submit_message(
            guild.id, message.channel.id, message.id, member.id, member.display_name,
            message.content, message.created_at, claimed_static_ids=claims,
            trusted_nickname=trusted_nickname, notify_since=self.notices.since,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not self._trusted_channel(message.channel):
            return
        try:
            await self._store_message(message, message.channel.guild, self._claims(message.channel.guild))
        except Exception:
            # The next history pass will retry. No message content or URL enters logs.
            LOG.warning("GOD replay live intake deferred", extra={"discord_message_id": message.id})

    async def reconcile_channel(self, channel: discord.TextChannel) -> int:
        if not self._trusted_channel(channel):
            return 0
        processed = 0
        async with self._cursor_lock:
            saved = await self.database.fetchval(
                """SELECT last_message_id FROM capture_replay_checkpoints
                   WHERE guild_id=? AND channel_id=?""",
                (self.guild_id, self.channel_id),
            )
            lower_bound = channel.id & ~((1 << 22) - 1)
            cursor = max(int(saved or 0), lower_bound)
            claims = self._claims(channel.guild)
            async for message in channel.history(
                after=discord.Object(id=cursor), oldest_first=True, limit=_HISTORY_BATCH,
            ):
                if message.id <= cursor or message.channel.id != self.channel_id:
                    raise RuntimeError("Discord replay history changed scope")
                await self._store_message(message, channel.guild, claims)
                # Commit a checkpoint only after the idempotent submission succeeded.
                await self.database.execute(
                    """INSERT INTO capture_replay_checkpoints(guild_id,channel_id,last_message_id)
                       VALUES (?,?,?) ON CONFLICT(guild_id,channel_id) DO UPDATE SET
                       last_message_id=max(last_message_id,excluded.last_message_id)""",
                    (self.guild_id, self.channel_id, message.id),
                )
                cursor = message.id
                processed += 1
        return processed

    @tasks.loop(seconds=25)
    async def reconcile_history(self) -> None:
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            return
        try:
            async with asyncio.timeout(45):
                await self.reconcile_channel(channel)
        except Exception:
            LOG.warning("GOD replay history reconciliation deferred")

    @reconcile_history.before_loop
    async def wait_for_discord(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=5)
    async def plan_replay_digest(self) -> None:
        guild = self.bot.get_guild(self.guild_id)
        if guild is None or guild.unavailable:
            return
        try:
            async with asyncio.timeout(35):
                await self.notices.plan_digest(guild)
        except Exception as error:
            LOG.warning("GOD replay digest deferred (%s)", type(error).__name__)

    @plan_replay_digest.before_loop
    async def wait_for_digest(self) -> None:
        await self.bot.wait_until_ready()

    def _is_koller(self, member: discord.Member) -> bool:
        return (
            KOLLER_ROLE_ID is not None and KOLLER_ROLE_ID != self.guild_id
            and any(role.id == KOLLER_ROLE_ID for role in getattr(member, "roles", ()))
            and not member.bot and member.guild.id == self.guild_id
        )

    async def deliver_feedback(
        self,
        guild: discord.Guild,
        payload: Mapping[str, object],
        *,
        replay_id: str,
        attempts: int,
    ) -> int:
        feedback_id = payload.get("feedback_id")
        if guild.id != self.guild_id or set(payload) != {"feedback_id"} or not isinstance(feedback_id, str):
            raise ValueError("invalid GOD replay delivery")
        feedback = await self.store.feedback_delivery(feedback_id)
        if (
            feedback is None or feedback["replay_id"] != replay_id
            or feedback["guild_id"] != str(guild.id) or feedback["channel_id"] != str(self.channel_id)
            or feedback["mode"] not in {"review", "direct", "ack"}
        ):
            raise ReplayFeedbackUnavailable("Откат или текст сообщения недоступен")
        if feedback["delivery_receipt"] is not None:
            return int(feedback["delivery_receipt"])
        marker = f"GOD:replay:{feedback_id}"
        try:
            reviewer_id = int(feedback["staff_id"])
            reviewer = await guild.fetch_member(reviewer_id)
            author = await guild.fetch_member(int(feedback["author_id"]))
            koller = self._is_koller(reviewer)
            if (reviewer.id != reviewer_id or not (koller or self.bot.access.is_reviewer(reviewer))
                    or not self.bot.access.is_member(author)):
                raise ReplayFeedbackUnavailable("У проверяющего или участника больше нет доступа")
            channel = await author.create_dm()
            if channel.recipient is None or channel.recipient.id != author.id:
                raise ReplayFeedbackUnavailable("Discord не подтвердил получателя")
            if attempts > 1:
                after = datetime.fromisoformat(feedback["created_at"]) - timedelta(minutes=1)
                async for candidate in channel.history(limit=None, after=after):
                    if candidate.author.id == self.bot.user.id and any(
                        embed.footer.text == marker for embed in candidate.embeds
                    ):
                        await self.store.record_feedback_receipt(feedback_id, candidate.id)
                        return candidate.id
            if koller:
                # Preparing a DM or recovering its history can outlive the reviewer's role.
                reviewer = await guild.fetch_member(reviewer_id)
                if reviewer.id != reviewer_id or not (self._is_koller(reviewer) or self.bot.access.is_reviewer(reviewer)):
                    raise ReplayFeedbackUnavailable("У проверяющего больше нет доступа")
            embed = discord.Embed(colour=discord.Colour.from_rgb(149, 35, 56))
            view = None
            if feedback["mode"] == "ack":
                source = replay_link(feedback["source_url"])
                if source is None:
                    raise ReplayFeedbackUnavailable("Ссылка на откат недоступна")
                embed.title = "Проверка завершена"
                embed.description = f"{ACK_TEXT}\n\nЕсть вопросы? Напиши <@{reviewer.id}> в личные сообщения."
                view = discord.ui.View(timeout=None)
                view.add_item(discord.ui.Button(
                    label="Профиль проверяющего", url=f"https://discord.com/users/{reviewer.id}",
                ))
                view.add_item(discord.ui.Button(label="Открыть откат", url=source.url))
            else:
                review = feedback["mode"] == "review"
                embed.title = "Разбор твоего отката" if review else "Сообщение от рекрутера GOD"
                embed.description = feedback["text"]
                if review:
                    embed.url = feedback["source_url"]
                elif koller:
                    embed.title = "Сообщение от проверяющего GOD"
                embed.set_author(name=reviewer.display_name[:80])
            embed.set_footer(text=marker)
            receipt = await channel.send(
                embed=embed,
                view=view,
                nonce="replay-" + hashlib.sha256(marker.encode()).hexdigest()[:18],
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.NotFound) as exc:
            raise ReplayFeedbackUnavailable("Discord не разрешил отправить личное сообщение") from exc
        await self.store.record_feedback_receipt(feedback_id, receipt.id)
        return receipt.id
