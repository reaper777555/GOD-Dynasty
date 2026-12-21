"""Private Discord cards for family departures and warning review."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .config import Settings
from .db import Database
from .discord_access import can_review_family_departure
from .majestic_departure_review import DEPARTURE_REVIEW_WEB_PATH, DepartureReview, DepartureReviewStore
from .member_identity import MemberIdentityStore
from .outbox import MAJESTIC_DEPARTURE_NOTICE_TOPIC, OutboxMessage, OutboxService
from .security import PersonalDataCipher


LOG = logging.getLogger(__name__)
_INITIAL = "initial"
_REMINDER = "reminder"
_CONFIRMED = "confirmed"
_RETURNED = "returned"
_NOTICE_KINDS = (_INITIAL, _REMINDER, _CONFIRMED, _RETURNED)
_ARCHIVE_NOTICE_AGE = 86400
_MAX_QUEUE = 10
_NO_MENTIONS = discord.AllowedMentions.none()
_SOURCE_LABELS = {
    "admin_removed": "В журнале Majestic отмечено исключение администратором игры.",
    "left": "В журнале Majestic появилась запись «Покинул семью».",
    "family_removed": "В журнале Majestic появилось событие об увольнении.",
    "journal_removed": "В журнале Majestic появилось событие об увольнении.",
    "roster_missing": "Участник пропал из актуального состава Majestic.",
}
_STATUS_LABELS = {
    "pending": "Причина не подтверждена",
    "warn": "Варн подтверждён · роли сохранены",
    "departure": "Выход подтверждён",
    "returned": "Участник снова в составе",
    "superseded": "Карточка закрыта · данные изменились",
}
_BUTTONS = {
    "open": ("Открыть проверку", discord.ButtonStyle.primary),
    "warn": ("Это варн — сохранить роли", discord.ButtonStyle.success),
    "ask": ("Подтвердить выход", discord.ButtonStyle.secondary),
    "confirm": ("Да, подтвердить выход", discord.ButtonStyle.danger),
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _aggregate_type(kind: str) -> str:
    return f"departure_review:{kind}"


def _dedupe_key(guild_id: int, review_id: int, kind: str, recipient_id: int) -> str:
    return f"{MAJESTIC_DEPARTURE_NOTICE_TOPIC}:{guild_id}:{review_id}:{kind}:{recipient_id}"


def _label(review: DepartureReview) -> str:
    name = ((review.display_name or "").strip() or "Участник GOD")[:100]
    return discord.utils.escape_mentions(discord.utils.escape_markdown(name))


def _notice_footer(review_id: int, kind: str | None = None) -> str:
    title = f"Проверка № {review_id}"
    if kind == _REMINDER:
        return title + " · Напоминание"
    if kind == _CONFIRMED:
        return title + " · Решение"
    if kind == _RETURNED:
        return title + " · Возвращение"
    return title + " · Уведомление" if kind == _INITIAL else title


def _embed(review: DepartureReview, *, kind: str | None = None) -> discord.Embed:
    title = {
        "pending": "Проверьте выход участника",
        "warn": "Семейные роли сохранены",
        "departure": "Выход участника подтверждён",
        "returned": "Участник вернулся в состав",
        "superseded": "Эта проверка закрыта",
    }[review.status]
    if kind == _REMINDER:
        title = "Напоминание · выход ещё не проверен"
    if kind == _RETURNED:
        title = "Участник вернулся — действий не требуется"
    descriptions = {
        "pending": (
            f"{_SOURCE_LABELS.get(review.source, _SOURCE_LABELS['roster_missing'])}\n"
            "Запись в игре может появиться и после варна. Семейные роли сохранены. "
            "Проверьте причину и выберите решение."
        ),
        "warn": "Бот сохраняет семейные роли, пока участник ждёт возвращения в состав.",
        "departure": "Бот проверит актуальный состав и снимет семейные роли, если в семье не осталось "
                     "подтверждённых персонажей этого участника.",
        "returned": "Персонаж снова есть в подтверждённом составе. Проверка закрыта.",
        "superseded": "Данные участника изменились. Текущие проверки можно открыть командой /выходы.",
    }
    color = {
        "pending": discord.Color.gold(),
        "returned": discord.Color.green(),
    }.get(review.status, discord.Color.from_rgb(155, 34, 54))
    embed = discord.Embed(title=title, description=descriptions[review.status], color=color)
    embed.add_field(name="Участник", value=f"{_label(review)}\n<@{review.user_id}>", inline=True)
    if review.static_id:
        embed.add_field(name="Static ID", value=f"#{review.static_id}", inline=True)
    embed.add_field(name="Обнаружено", value=f"<t:{review.first_missing_at}:f>", inline=True)
    if kind == _RETURNED:
        embed.add_field(name="Возврат подтверждён", value=f"<t:{review.updated_at}:f>", inline=True)
    embed.add_field(name="Статус", value=_STATUS_LABELS[review.status], inline=True)
    if review.resolved_by is not None:
        embed.add_field(name="Решение принял", value=f"<@{review.resolved_by}>", inline=True)
    embed.set_footer(text=_notice_footer(review.review_id, kind))
    return embed


class DepartureReviewButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"god:family-exit:(?P<action>open|warn|ask|confirm):(?P<id>[1-9][0-9]{0,18}):(?P<revision>[0-9]{1,19})",
):
    def __init__(
        self, action: str, review_id: int, revision: int = 0, *, label: str | None = None,
    ) -> None:
        self.action = action
        self.review_id = review_id
        self.revision = revision
        default_label, style = _BUTTONS[action]
        super().__init__(discord.ui.Button(
            label=label or default_label, style=style, custom_id=f"god:family-exit:{action}:{review_id}:{revision}",
        ))

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item, match: re.Match[str],
    ) -> DepartureReviewButton:
        return cls(match["action"], int(match["id"]), int(match["revision"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        get_cog = getattr(interaction.client, "get_cog", None)
        cog = get_cog("DepartureReviewDiscord") if get_cog is not None else None
        if not isinstance(cog, DepartureReviewDiscord):
            await interaction.response.send_message("Проверка временно недоступна.", ephemeral=True)
            return
        await cog.handle_button(interaction, self.action, self.review_id, self.revision)


def _review_view(review: DepartureReview) -> discord.ui.View | None:
    if review.status not in {"pending", "warn"}:
        return None
    view = discord.ui.View(timeout=None)
    if review.status == "pending":
        view.add_item(DepartureReviewButton("warn", review.review_id, review.revision))
    view.add_item(DepartureReviewButton("ask", review.review_id, review.revision))
    return view


class DepartureReviewDiscord(commands.Cog):
    """Send each review notice to each authorized leader through the outbox."""

    def __init__(
        self, bot: commands.Bot, settings: Settings, database: Database, outbox: OutboxService,
        *, clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.database = database
        self.outbox = outbox
        self.store = DepartureReviewStore(
            database, snapshot_path=settings.majestic_family_snapshot_path,
            identities=MemberIdentityStore(database, PersonalDataCipher(settings.pii_encryption_key)),
        )
        self.clock = clock

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(DepartureReviewButton)
        self.plan.start()

    async def cog_unload(self) -> None:
        self.plan.cancel()
        self.bot.remove_dynamic_items(DepartureReviewButton)

    @tasks.loop(seconds=15)
    async def plan(self) -> None:
        guild = self.bot.get_guild(self.settings.guild_id)
        if self.settings.shadow_mode or guild is None or guild.unavailable:
            return
        try:
            await self.plan_notices(guild)
        except (sqlite3.OperationalError, discord.HTTPException, OSError, TimeoutError):
            LOG.warning("GOD departure review notifications are temporarily deferred", exc_info=True)

    @plan.before_loop
    async def wait_for_discord(self) -> None:
        await self.bot.wait_until_ready()

    def _candidate_recipients(self, guild: discord.Guild) -> set[int]:
        recipients = set(self.settings.superadmin_user_ids)
        if guild.owner_id is not None:
            recipients.add(guild.owner_id)
        for role_id in self.settings.leadership_role_ids:
            role = guild.get_role(role_id)
            if role is not None:
                recipients.update(member.id for member in role.members if not member.bot)
        return recipients

    async def _leader(self, guild: discord.Guild, user_id: int) -> discord.Member | None:
        try:
            async with asyncio.timeout(7):
                member = await guild.fetch_member(user_id)
        except (discord.Forbidden, discord.NotFound) as error:
            if isinstance(error, discord.NotFound) and error.code == 10007:  # Unknown Member
                return None
            raise ConnectionError("Discord could not verify the departure review recipient") from error
        if member.id != user_id or member.guild.id != guild.id or member.bot:
            return None
        roles = frozenset(role.id for role in member.roles)
        return member if (
            member.id == guild.owner_id
            or can_review_family_departure(self.settings, member.id, roles)
        ) else None

    async def plan_notices(self, guild: discord.Guild) -> int:
        if guild.id != self.settings.guild_id:
            return 0
        now = self.clock()
        work = [
            (kind, await self.store.list_alerts(guild.id, now=now, notice_kind=kind, limit=25))
            for kind in _NOTICE_KINDS
        ]
        if not any(reviews for _, reviews in work):
            return 0
        if not getattr(guild, "chunked", True):
            # Do not close an alert cohort on an incomplete leadership member cache.
            async with asyncio.timeout(12):
                await guild.chunk()
            if not guild.chunked:
                return 0
        recipients = self._candidate_recipients(guild)
        planned = 0
        for kind, reviews in work:
            aggregate_type = _aggregate_type(kind)
            for review in reviews:
                targets = recipients - {review.user_id}
                if kind == _CONFIRMED:
                    targets.discard(review.resolved_by)
                if not targets:
                    continue
                aggregate_id = str(review.review_id)
                async with self.database.transaction() as connection:
                    exists = await (await connection.execute(
                        "SELECT 1 FROM outbox WHERE topic=? AND aggregate_type=? AND aggregate_id=? LIMIT 1",
                        (MAJESTIC_DEPARTURE_NOTICE_TOPIC, aggregate_type, aggregate_id),
                    )).fetchone()
                    if exists is not None:
                        continue
                    for recipient_id in sorted(targets):
                        await self.outbox.enqueue(
                            MAJESTIC_DEPARTURE_NOTICE_TOPIC, aggregate_type, aggregate_id,
                            {"guild_id": guild.id, "kind": kind, "recipient_id": recipient_id},
                            dedupe_key=_dedupe_key(guild.id, review.review_id, kind, recipient_id),
                            connection=connection,
                        )
                        planned += 1
        return planned

    async def deliver(self, guild: discord.Guild, message: OutboxMessage) -> int:
        payload = message.payload
        if set(payload) != {"guild_id", "kind", "recipient_id"} or (
            guild.id != self.settings.guild_id or payload["guild_id"] != guild.id
            or not isinstance(payload["kind"], str) or payload["kind"] not in _NOTICE_KINDS
            or type(payload["recipient_id"]) is not int or payload["recipient_id"] <= 0
            or not re.fullmatch(r"[1-9][0-9]{0,18}", message.aggregate_id)
            or message.aggregate_type != _aggregate_type(payload["kind"])
        ):
            raise ValueError("invalid departure review notice")
        kind, recipient = payload["kind"], payload["recipient_id"]
        review_id = int(message.aggregate_id)
        if message.dedupe_key != _dedupe_key(guild.id, review_id, kind, recipient):
            raise ValueError("invalid departure review notice binding")
        if await self._notice_review(guild.id, review_id, kind, recipient) is None:
            return 0
        member = await self._leader(guild, recipient)
        if member is None:
            return 0
        digest = sha256(message.dedupe_key.encode()).hexdigest()[:24]
        # A retry after Discord accepted the send but before SQLite recorded it
        # adopts the existing bot message, including after a worker restart.
        footer = _notice_footer(review_id, kind)
        try:
            async with asyncio.timeout(30):
                channel = await member.create_dm()
                if message.attempts > 1:
                    existing = await self.bot._find_marker_message(channel, footer, bot_authored=True, history_limit=100)
                    if existing is not None:
                        return int(existing.id)
                if await self._leader(guild, recipient) is None:
                    return 0
                review = await self._notice_review(guild.id, review_id, kind, recipient)
                if review is None:
                    return 0
                view = discord.ui.View(timeout=None)
                view.add_item(discord.ui.Button(
                    label="Посмотреть закрытую проверку" if kind == _RETURNED else "Открыть проверку",
                    url=f"{self.settings.public_base_url}{DEPARTURE_REVIEW_WEB_PATH}/{review.review_id}",
                ))
                sent = await channel.send(
                    embed=_embed(review, kind=kind), view=view, nonce=digest,
                    allowed_mentions=_NO_MENTIONS,
                )
        except (discord.Forbidden, discord.NotFound) as error:
            recipient_unavailable = (
                isinstance(error, discord.Forbidden) and error.code in {50007, 50278}
                or isinstance(error, discord.NotFound) and error.code == 10013  # Unknown User
            )
            if not recipient_unavailable:
                raise ConnectionError("Discord could not confirm the departure notice delivery") from error
            # A blocked DM never changes the case. Leaders can still use /выходы.
            LOG.info("GOD departure review DM unavailable, review remains accessible with /выходы")
            return 0
        return int(sent.id)

    async def _notice_review(self, guild_id: int, review_id: int, kind: str, recipient: int) -> DepartureReview | None:
        review = (await self.store.get_return_notice(guild_id, review_id, now=self.clock()) if kind == _RETURNED
                  else await self.store.get(guild_id, review_id))
        if review is None or review.user_id == recipient:
            return None
        if kind == _RETURNED:
            return review
        if kind in {_INITIAL, _REMINDER}:
            return review if review.status == "pending" else None
        cutoff = int(self.clock().timestamp()) - _ARCHIVE_NOTICE_AGE
        return review if review.status == "departure" and review.updated_at >= cutoff and review.resolved_by != recipient else None

    async def _interaction_actor(self, interaction: discord.Interaction) -> discord.Member | None:
        if self.settings.shadow_mode or interaction.guild_id not in {None, self.settings.guild_id}:
            return None
        guild = self.bot.get_guild(self.settings.guild_id)
        if guild is None or guild.unavailable:
            return None
        return await self._leader(guild, interaction.user.id)

    async def handle_button(
        self, interaction: discord.Interaction, action: str, review_id: int, revision: int,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            actor = await self._interaction_actor(interaction)
            if actor is None:
                await interaction.edit_original_response(content="Эта проверка доступна руководству семьи.")
                return
            review = await self.store.get(self.settings.guild_id, review_id)
            if review is None:
                await interaction.edit_original_response(content="Карточка проверки недоступна.")
                return
            await self._apply_button(interaction, actor, review, action, revision)
        except (sqlite3.OperationalError, discord.HTTPException, OSError, TimeoutError):
            await interaction.edit_original_response(content="Проверка временно недоступна. Откройте карточку ещё раз.")

    async def _apply_button(
        self, interaction: discord.Interaction, actor: discord.Member, review: DepartureReview, action: str, revision: int,
    ) -> None:
        if action == "open" or review.status not in {"pending", "warn"} or review.revision != revision:
            changed = "Карточка обновилась. Проверьте текущий статус." if action != "open" else None
            await interaction.edit_original_response(
                content=changed, embed=_embed(review),
                view=None if actor.id == review.user_id else _review_view(review), allowed_mentions=_NO_MENTIONS,
            )
            return
        if actor.id == review.user_id:
            await interaction.edit_original_response(content="Попросите другого руководителя принять решение по вашей карточке.")
            return
        if action == "ask":
            confirm = discord.ui.View(timeout=120)
            confirm.add_item(DepartureReviewButton("confirm", review.review_id, review.revision))
            confirm.add_item(DepartureReviewButton("open", review.review_id, label="Вернуться к карточке"))
            await interaction.edit_original_response(
                content="Подтверждайте выход только после проверки причины. Бот сверит свежий состав перед снятием ролей.",
                embed=_embed(review), view=confirm, allowed_mentions=_NO_MENTIONS,
            )
            return
        result = await self.store.resolve(
            self.settings.guild_id, review.review_id, expected_revision=revision, actor_id=actor.id,
            decision="warn" if action == "warn" else "departure", now=self.clock(),
        )
        if result is None:
            await interaction.edit_original_response(content="Карточка обновилась. Откройте проверку ещё раз.")
            return
        await interaction.edit_original_response(
            content="Решение записано.",
            embed=_embed(result), view=_review_view(result), allowed_mentions=_NO_MENTIONS,
        )

    @app_commands.command(name="выходы", description="Показать проверки выходов из семьи для руководства")
    async def review_queue(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if await self._interaction_actor(interaction) is None:
                await interaction.edit_original_response(content="Очередь доступна руководству семьи.")
                return
            reviews = await self.store.list_open(self.settings.guild_id, limit=_MAX_QUEUE)
        except (sqlite3.OperationalError, discord.HTTPException, OSError, TimeoutError):
            await interaction.edit_original_response(content="Очередь временно недоступна. Попробуйте ещё раз.")
            return
        if not reviews:
            await interaction.edit_original_response(content="Открытых проверок выхода нет.")
            return
        embed = discord.Embed(title="Проверки выхода из семьи", color=discord.Color.gold())
        view = discord.ui.View(timeout=None)
        for review in reviews:
            detail = f" · #{review.static_id}" if review.static_id else ""
            embed.add_field(
                name=f"№ {review.review_id} · {_label(review)}{detail}",
                value=f"{_STATUS_LABELS[review.status]} · <t:{review.first_missing_at}:R>",
                inline=False,
            )
            view.add_item(DepartureReviewButton("open", review.review_id, label=f"Открыть № {review.review_id}"))
        await interaction.edit_original_response(embed=embed, view=view, allowed_mentions=_NO_MENTIONS)
