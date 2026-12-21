"""Deliver opt-in giveaways and verify current Discord eligibility."""

from __future__ import annotations

from .community_channels import configured_name

import asyncio
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import aiohttp
import aiosqlite
import discord
from discord.ext import commands, tasks

from .config import Settings
from .db import Database, retry_sqlite_lock
from .discord_access import access_versions, record_access_change
from .giveaways import (
    Giveaway, GiveawayAccessDenied, GiveawayClosed, GiveawayConflict, GiveawayError,
    GiveawayNotFound, GiveawayService,
)
from .outbox import GIVEAWAY_DRAWN_TOPIC, GIVEAWAY_ITEM_AWARDED_TOPIC, GIVEAWAY_PUBLISH_TOPIC, OutboxMessage


LOG = logging.getLogger(__name__)
GIVEAWAY_CHANNEL_NAMES = frozenset({
    configured_name("GOD_GIVEAWAY_CHANNEL_NAME", "🎁┃розыгрыши"),
    configured_name("GOD_GIVEAWAY_CHANNEL_NAME", "🎟️┃розыгрыш"),
})
GIVEAWAY_TOPICS = {
    GIVEAWAY_PUBLISH_TOPIC: "publish",
    GIVEAWAY_DRAWN_TOPIC: "drawn",
    GIVEAWAY_ITEM_AWARDED_TOPIC: "item-awarded",
}
_GIVEAWAY_ID = re.compile(r"[0-9a-f]{32}")
_NO_MENTIONS = discord.AllowedMentions.none()
_HISTORY_LIMIT = 1000
_DISCORD_ERRORS = (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError, OSError)
_SQLITE_RETRY = (0.25, 1.0, 2.0)
_ACCESS_REVISION_SQL = "SELECT COALESCE(SUM(revision),0) FROM discord_access_revisions WHERE guild_id=?"


class GiveawayDeliveryUnavailable(RuntimeError):
    """A verified publication or draw must be retried."""


def _text(value: str) -> str:
    return discord.utils.escape_mentions(discord.utils.escape_markdown(value, ignore_links=False))


def _marker(embed: discord.Embed, icon: str) -> discord.Embed:
    return embed.set_footer(text="GOD Dynasty · Розыгрыши", icon_url=icon)


def _prize(giveaway: Giveaway) -> str:
    title = _text(giveaway.prize_title)
    if giveaway.prize_points is not None:
        amount = f"{giveaway.prize_points:,}".replace(",", "\u202f")
        return f"**{title}**\n{amount} баллов в кошелёк каждому победителю"
    if giveaway.prize_kind == "manual" and giveaway.prize_description:
        return f"**{title}**\n{_text(giveaway.prize_description)}"
    if giveaway.shop_item_name and giveaway.shop_item_name != giveaway.prize_title:
        return f"**{title}**\n{_text(giveaway.shop_item_name)}"
    return f"**{title}**"


def _signup_embed(giveaway: Giveaway, icon: str) -> discord.Embed:
    deadline = datetime.fromisoformat(giveaway.draw_at)
    embed = discord.Embed(
        title="🎁 Розыгрыш GOD", description=_prize(giveaway), color=0x9D344C,
    )
    embed.add_field(
        name="Подведение итогов",
        value=f"{discord.utils.format_dt(deadline, style='F')}\n{discord.utils.format_dt(deadline, style='R')}",
        inline=False,
    )
    embed.add_field(name="Мест", value=str(giveaway.winner_limit))
    embed.add_field(
        name="Как участвовать", value="Нажми «Участвовать» здесь или в кабинете GOD. Нужна действующая роль FQ.",
        inline=False,
    )
    return _marker(embed, icon)


def _result_embed(giveaway: Giveaway, icon: str, *, staff: bool = False) -> discord.Embed:
    embed = discord.Embed(
        title="📦 Выдача призов розыгрыша" if staff else "🏆 Итоги розыгрыша GOD",
        description=_prize(giveaway), color=0x468562 if giveaway.winners else 0x77777E,
    )
    if not giveaway.winners:
        embed.add_field(name="Результат", value="Нет участников с действующей ролью FQ.", inline=False)
        return _marker(embed, icon)

    # The whole list fits one embed, including one hundred full Discord IDs.
    winners = [f"**{winner.position}.** <@{winner.user_id}>" for winner in giveaway.winners]
    for start in range(0, len(winners), 20):
        name = f"Победители · {len(winners)}" if start == 0 else "Победители · продолжение"
        embed.add_field(name=name, value="\n".join(winners[start:start + 20]), inline=False)
    if not staff:
        embed.add_field(name="Участников на момент жеребьёвки", value=str(giveaway.eligible_count or 0))
    if giveaway.prize_points is not None:
        delivery = "Баллы зачислены в кошелёк каждого победителя."
    elif staff:
        delivery = "Отмечайте выдачу отдельно по каждому победителю в кабинете GOD."
    else:
        delivery = "Выдачу каждого приза отмечает руководство в кабинете GOD."
    embed.add_field(name="Выдача", value=delivery, inline=False)
    return _marker(embed, icon)


class GiveawayJoinButton(
    discord.ui.DynamicItem[discord.ui.Button], template=r"god:giveaway:join:(?P<id>[0-9a-f]{32})",
):
    def __init__(self, giveaway_id: str) -> None:
        self.giveaway_id = giveaway_id
        super().__init__(discord.ui.Button(
            label="Участвовать", style=discord.ButtonStyle.success, custom_id=f"god:giveaway:join:{giveaway_id}",
        ))

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item, match: re.Match[str],
    ) -> GiveawayJoinButton:
        return cls(match["id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("GiveawayDiscord")
        if not isinstance(cog, GiveawayDiscord):
            await interaction.response.send_message("Участие временно недоступно.", ephemeral=True)
            return
        await cog.join(interaction, self.giveaway_id)


class GiveawayDiscord(commands.Cog):
    def __init__(
        self, bot: commands.Bot, settings: Settings, database: Database, store: GiveawayService,
        *, default_channel_id: int | None = None, clock: Callable[[], datetime] = discord.utils.utcnow,
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.database = database
        self.store = store
        self.default_channel_id = default_channel_id
        self.clock = clock
        # These are only the captures which have not reached the independent journal yet.
        self._withdrawals: dict[int, tuple[str, datetime]] = {}
        self._withdrawals_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        if not self.settings.shadow_mode:
            self.bot.add_dynamic_items(GiveawayJoinButton)
            self.draw_due.start()
            self.reconcile_entries.start()

    async def cog_unload(self) -> None:
        self.draw_due.cancel()
        self.reconcile_entries.cancel()
        self.bot.remove_dynamic_items(GiveawayJoinButton)

    async def join(self, interaction: discord.Interaction, giveaway_id: str) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild, card = interaction.guild, interaction.message
        if (self.settings.shadow_mode or guild is None or guild.id != self.settings.guild_id or card is None
                or interaction.channel_id != card.channel.id or interaction.user.bot
                or not self._matches(card, card.channel.id, self._icon(giveaway_id, "publish"))):
            await interaction.followup.send("Открой оригинальную карточку розыгрыша в GOD.", ephemeral=True)
            return
        try:
            user_id = str(interaction.user.id)
            if interaction.user.id in self._withdrawals:
                await self._flush_withdrawals()
                if interaction.user.id in self._withdrawals:
                    raise GiveawayDeliveryUnavailable("previous opt-in is being withdrawn")
            version = (await access_versions(self.database, guild.id, (user_id,)))[user_id]
            loss_watermark = await self.store.role_loss_watermark()
            async with asyncio.timeout(8):
                member = await guild.fetch_member(interaction.user.id)
            if member.id != interaction.user.id or not self._family(member):
                await interaction.followup.send("Участвовать могут участники семьи с ролью FQ.", ephemeral=True)
                return
            member_joined_at = self._membership_start(member)
            added = await retry_sqlite_lock(
                self.store.join, giveaway_id, guild_id=guild.id, channel_id=card.channel.id,
                message_id=card.id, user_id=member.id, eligible=True,
                expected_access_version=version, expected_loss_watermark=loss_watermark,
                member_joined_at=member_joined_at, retry_delays=_SQLITE_RETRY,
            )
            reply = "Ты участвуешь в розыгрыше." if added else "Ты уже участвуешь в розыгрыше."
        except discord.NotFound:
            reply = "Участвовать могут участники семьи с ролью FQ."
        except GiveawayClosed:
            reply = "Приём участников уже закрыт."
        except (GiveawayAccessDenied, GiveawayNotFound, GiveawayConflict):
            reply = "Карточка ещё не подтверждена или этот розыгрыш недоступен."
        except (_DISCORD_ERRORS + (GiveawayDeliveryUnavailable, GiveawayError, sqlite3.Error)) as exc:
            LOG.warning("GOD giveaway opt-in deferred (%s)", type(exc).__name__)
            reply = "Не удалось подтвердить участие. Попробуй ещё раз."
        await interaction.followup.send(reply, ephemeral=True)

    def _family(self, member: discord.Member) -> bool:
        return (not member.bot and member.guild.id == self.settings.guild_id
                and any(role.id == self.settings.member_role_id for role in member.roles))

    def _membership_start(self, member: discord.Member) -> datetime:
        joined_at = getattr(member, "joined_at", None)
        if not isinstance(joined_at, datetime) or joined_at.utcoffset() is None or joined_at > self.clock():
            raise GiveawayDeliveryUnavailable("Discord did not confirm when the member joined")
        return joined_at

    async def _access_revision(self, guild_id: int, *, connection: aiosqlite.Connection | None = None) -> int:
        if connection is None:
            return int(await self.database.fetchval(_ACCESS_REVISION_SQL, (guild_id,)))
        async with connection.execute(_ACCESS_REVISION_SQL, (guild_id,)) as cursor:
            row = await cursor.fetchone()
        return int(row[0])

    async def _eligible(self, guild: discord.Guild, entrants: list[int]) -> tuple[dict[int, datetime], int | None]:
        if not entrants:
            return {}, None
        if self.settings.member_role_id == guild.id or guild.get_role(self.settings.member_role_id) is None:
            raise GiveawayDeliveryUnavailable("giveaway family role is unavailable")
        remaining = set(entrants)
        admitted: dict[int, datetime] = {}
        revision = await self._access_revision(guild.id)
        async with asyncio.timeout(12):
            async for member in guild.fetch_members(limit=None):
                if member.id in remaining:
                    if self._family(member):
                        admitted[member.id] = self._membership_start(member)
                    remaining.remove(member.id)
                    if not remaining:
                        break
        if revision != await self._access_revision(guild.id):
            raise GiveawayDeliveryUnavailable("Discord membership changed during drawing")
        return admitted, revision

    async def _persist_withdrawal(self, user_id: int, event: tuple[str, datetime]) -> bool:
        event_id, lost_at = event
        try:
            await self.store.queue_role_loss(self.settings.guild_id, user_id, lost_at=lost_at, event_id=event_id)
        except (GiveawayError, OSError, sqlite3.Error) as exc:
            LOG.warning("GOD giveaway role loss journal write deferred (%s)", type(exc).__name__)
            return False
        if self._withdrawals.get(user_id) == event:
            del self._withdrawals[user_id]
        return True

    async def _flush_withdrawals(self) -> None:
        for user_id, event in tuple(self._withdrawals.items()):
            await self._persist_withdrawal(user_id, event)
        if self._withdrawals_lock.locked():
            return
        async with self._withdrawals_lock:
            try:
                await retry_sqlite_lock(self.store.replay_role_losses, self.settings.guild_id, retry_delays=_SQLITE_RETRY)
            except (GiveawayError, OSError, sqlite3.Error) as exc:
                LOG.warning("GOD giveaway withdrawal deferred (%s)", type(exc).__name__)

    async def _queue_withdrawal(self, user_id: int) -> None:
        event = (uuid4().hex, self.clock())
        self._withdrawals[user_id] = event
        if await self._persist_withdrawal(user_id, event):
            await self._flush_withdrawals()

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if (not self.settings.shadow_mode and after.guild.id == self.settings.guild_id and before.id == after.id
                and self._family(before) and not self._family(after)):
            await self._queue_withdrawal(after.id)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        if not self.settings.shadow_mode and payload.guild_id == self.settings.guild_id and not payload.user.bot:
            await self._queue_withdrawal(payload.user.id)

    @tasks.loop(minutes=1)
    async def reconcile_entries(self) -> None:
        guild = self.bot.get_guild(self.settings.guild_id)
        if self.settings.shadow_mode or guild is None or guild.unavailable:
            return
        await self._flush_withdrawals()
        try:
            observed_at = self.clock()
            entrants = await self.store.open_entrant_user_ids(guild.id)
            eligible, revision = await self._eligible(guild, entrants)
            if not entrants:
                return
            async with self.database.transaction() as connection:
                if revision != await self._access_revision(guild.id, connection=connection):
                    return
                for user_id in entrants:
                    rejoined_at = eligible.get(user_id)
                    removed = await self.store.withdraw_for_role_loss(
                        guild.id, user_id, lost_at=rejoined_at if rejoined_at is not None else observed_at,
                        strictly_before=rejoined_at is not None, connection=connection,
                    )
                    if removed:
                        await record_access_change(self.database, guild.id, user_id, connection=connection)
        except (_DISCORD_ERRORS + (GiveawayDeliveryUnavailable, GiveawayError, sqlite3.Error)) as exc:
            LOG.warning("GOD giveaway entry reconciliation deferred (%s)", type(exc).__name__)

    @reconcile_entries.before_loop
    async def _wait_for_entry_reconciliation(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=20)
    async def draw_due(self) -> None:
        guild = self.bot.get_guild(self.settings.guild_id)
        if self.settings.shadow_mode or guild is None or guild.unavailable:
            return
        await self._flush_withdrawals()
        try:
            due = await self.store.due(guild.id, limit=10)
        except sqlite3.Error as exc:
            LOG.warning("GOD giveaway draw check deferred (%s)", type(exc).__name__)
            return
        for giveaway in due:
            try:
                entrants = await self.store.entrant_user_ids(giveaway.giveaway_id, guild_id=guild.id)
                loss_watermark = await self.store.role_loss_watermark()
                eligible, revision = await self._eligible(guild, entrants)
                if self._withdrawals.keys() & eligible.keys():
                    continue
                await retry_sqlite_lock(
                    self.store.draw, giveaway.giveaway_id, guild_id=guild.id, eligible_user_ids=eligible,
                    expected_access_revision=revision, expected_loss_watermark=loss_watermark,
                    checked_entrant_ids=entrants, member_join_times=eligible, retry_delays=_SQLITE_RETRY,
                )
            except (_DISCORD_ERRORS + (GiveawayDeliveryUnavailable, GiveawayError, sqlite3.Error)) as exc:
                LOG.warning("GOD giveaway draw deferred (%s)", type(exc).__name__)

    @draw_due.before_loop
    async def _wait_for_discord(self) -> None:
        await self.bot.wait_until_ready()

    def _icon(self, giveaway_id: str, kind: str) -> str:
        token = sha256(f"giveaway:{giveaway_id}:{kind}".encode("ascii")).hexdigest()
        return self.settings.public_base_url.rstrip("/") + f"/god-plus-logo.jpg#giveaway-{token[:32]}"

    def _matches(self, message: discord.Message, channel_id: int, icon: str) -> bool:
        return (self.bot.user is not None and message.channel.id == channel_id and message.author.id == self.bot.user.id
                and any(str(embed.footer.icon_url or "") == icon for embed in message.embeds))

    async def _channel(self, guild: discord.Guild, channel_id: int, *, staff: bool) -> discord.TextChannel:
        channel = await guild.fetch_channel(channel_id)
        sender = guild.me
        if (not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id or channel.id != channel_id
                or sender is None or self.bot.user is None or sender.id != self.bot.user.id):
            raise GiveawayDeliveryUnavailable("giveaway destination does not match the selected GOD channel")
        if staff or channel_id == self.default_channel_id:
            key = "orders" if staff else "raffle"
            if not staff and (channel.name not in GIVEAWAY_CHANNEL_NAMES or channel.type != discord.ChannelType.text):
                raise GiveawayDeliveryUnavailable("the configured giveaway channel no longer matches")
            try:
                self.bot._verify_system_channel(guild, key, channel)
            except (PermissionError, RuntimeError) as exc:
                raise GiveawayDeliveryUnavailable("protected giveaway channel permissions changed") from exc
        else:
            role = guild.get_role(self.settings.member_role_id)
            if role is None or role.id == guild.id or not channel.permissions_for(role).view_channel:
                raise GiveawayDeliveryUnavailable("GOD family cannot see the selected giveaway channel")
        access = channel.permissions_for(sender)
        if not (access.view_channel and access.read_message_history and access.send_messages and access.embed_links):
            raise GiveawayDeliveryUnavailable("bot cannot deliver to the selected giveaway channel")
        return channel

    async def _recover_message(
        self, channel: discord.TextChannel, icon: str, timestamp: str,
    ) -> discord.Message | None:
        after = datetime.fromisoformat(timestamp) - timedelta(minutes=1)
        scanned = 0
        async for message in channel.history(limit=_HISTORY_LIMIT + 1, after=after, oldest_first=False):
            if self._matches(message, channel.id, icon):
                return message
            scanned += 1
            if scanned > _HISTORY_LIMIT:
                raise GiveawayDeliveryUnavailable("giveaway Discord history recovery needs review")
        return None

    async def _post_message(
        self, channel: discord.TextChannel, *, icon: str, embed: discord.Embed, view: discord.ui.View | None = None,
    ) -> discord.Message:
        nonce = "gw-" + sha256(icon.encode("utf-8")).hexdigest()[:22]
        message = await channel.send(embed=embed, view=view, allowed_mentions=_NO_MENTIONS, nonce=nonce)
        if not self._matches(message, channel.id, icon):
            raise GiveawayDeliveryUnavailable("Discord did not confirm the giveaway message")
        return message

    async def deliver(self, guild: discord.Guild, event: OutboxMessage) -> int:
        kind = GIVEAWAY_TOPICS.get(event.topic)
        giveaway_id = event.aggregate_id
        if (kind is None or event.aggregate_type != "giveaway" or not _GIVEAWAY_ID.fullmatch(giveaway_id)
                or event.payload != {"giveaway_id": giveaway_id} or event.dedupe_key != f"giveaway:{giveaway_id}:{kind}"):
            raise ValueError("giveaway delivery event does not match its identity")
        if self.settings.shadow_mode or guild.id != self.settings.guild_id or guild.unavailable:
            raise GiveawayDeliveryUnavailable("configured GOD guild is unavailable")
        giveaway = await self.store.get(giveaway_id, guild_id=guild.id)
        if giveaway is None:
            raise ValueError("giveaway delivery has no canonical record")
        async with asyncio.timeout(15):
            if kind == "publish":
                return await self._publish(guild, giveaway, attempts=event.attempts)
            if kind == "drawn":
                return await self._announce_result(guild, giveaway, attempts=event.attempts)
            return await self._notify_fulfillment(guild, giveaway, attempts=event.attempts)

    async def _publish(self, guild: discord.Guild, giveaway: Giveaway, *, attempts: int) -> int:
        if giveaway.discord_message_id is not None:
            if giveaway.status != "open":
                channel = await self._channel(guild, giveaway.channel_id, staff=False)
                await self._close_signup(channel, giveaway)
            return giveaway.discord_message_id
        deadline = datetime.fromisoformat(giveaway.draw_at)
        closed = giveaway.status != "open" or deadline <= self.clock()
        if closed and attempts <= 1:
            return 0
        channel = await self._channel(guild, giveaway.channel_id, staff=False)
        icon = self._icon(giveaway.giveaway_id, "publish")
        sent = await self._recover_message(channel, icon, giveaway.created_at) if attempts > 1 else None
        if sent is None:
            if closed or deadline <= self.clock():
                return 0
            view = discord.ui.View(timeout=None)
            view.add_item(GiveawayJoinButton(giveaway.giveaway_id))
            sent = await self._post_message(
                channel, icon=icon, embed=_signup_embed(giveaway, icon), view=view,
            )
        current = await self.store.record_publication(
            giveaway.giveaway_id, guild_id=guild.id, channel_id=channel.id, message_id=sent.id,
        )
        if current.status != "open":
            await sent.edit(embed=_result_embed(current, icon), view=None, allowed_mentions=_NO_MENTIONS)
        return sent.id

    async def _announce_result(self, guild: discord.Guild, giveaway: Giveaway, *, attempts: int) -> int:
        if giveaway.result_message_id is not None:
            return giveaway.result_message_id
        if giveaway.status not in {"drawn", "empty"} or giveaway.drawn_at is None:
            raise ValueError("giveaway result is not committed")
        channel = await self._channel(guild, giveaway.channel_id, staff=False)
        await self._close_signup(channel, giveaway)
        icon = self._icon(giveaway.giveaway_id, "drawn")
        sent = await self._recover_message(channel, icon, giveaway.drawn_at) if attempts > 1 else None
        if sent is None:
            sent = await self._post_message(channel, icon=icon, embed=_result_embed(giveaway, icon))
        await self.store.record_result_notice(
            giveaway.giveaway_id, guild_id=guild.id, channel_id=channel.id, message_id=sent.id,
        )
        return sent.id

    async def _close_signup(self, channel: discord.TextChannel, giveaway: Giveaway) -> None:
        if giveaway.discord_message_id is None:
            return
        try:
            card = await channel.fetch_message(giveaway.discord_message_id)
        except discord.NotFound as exc:
            if exc.code != 10008:
                raise
            return
        icon = self._icon(giveaway.giveaway_id, "publish")
        if self._matches(card, channel.id, icon):
            await card.edit(embed=_result_embed(giveaway, icon), view=None, allowed_mentions=_NO_MENTIONS)

    async def _notify_fulfillment(self, guild: discord.Guild, giveaway: Giveaway, *, attempts: int) -> int:
        if giveaway.fulfillment_message_id is not None:
            return giveaway.fulfillment_message_id
        if (giveaway.status != "drawn" or giveaway.drawn_at is None or not giveaway.winners
                or giveaway.prize_kind not in {"shop", "manual"}):
            raise ValueError("giveaway does not have a committed staff award")
        # Fulfillment skips a new notice. A retry must still recover any
        # message Discord accepted before the organizer recorded fulfillment.
        if attempts <= 1 and all(winner.fulfilled_at is not None for winner in giveaway.winners):
            return 0
        target = self.bot._configured_system_channel(guild, "orders")
        if target is None:
            raise GiveawayDeliveryUnavailable("GOD giveaway fulfillment channel is unavailable")
        channel = await self._channel(guild, target.id, staff=True)
        icon = self._icon(giveaway.giveaway_id, "item-awarded")
        sent = await self._recover_message(channel, icon, giveaway.drawn_at) if attempts > 1 else None
        if sent is None:
            current = await self.store.get(giveaway.giveaway_id, guild_id=guild.id)
            if current is None:
                raise ValueError("giveaway delivery has no canonical record")
            if current.fulfillment_message_id is not None:
                return current.fulfillment_message_id
            if all(winner.fulfilled_at is not None for winner in current.winners):
                return 0
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label="Открыть розыгрыши", url=self.bot._site_url("/staff/raffle")))
            sent = await self._post_message(
                channel, icon=icon, embed=_result_embed(current, icon, staff=True), view=view,
            )
        await self.store.record_fulfillment_notice(
            giveaway.giveaway_id, guild_id=guild.id, channel_id=channel.id, message_id=sent.id,
        )
        return sent.id
