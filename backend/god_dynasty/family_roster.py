from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import sqlite3
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite
import discord
from discord.ext import commands, tasks

from .config import Settings
from .db import Database, sqlite_lock_contention
from .discord_ui import BRAND_COLOUR, GOD_LOGO_URL, audit_delivery_fragment
from .security import PersonalDataCipher, PersonalDataError


LOG = logging.getLogger(__name__)
ROSTER_MARKER = "Состав семьи • GOD Dynasty"
ROSTER_FILE = "GOD-Dynasty-sostav.txt"
NO_MENTIONS = discord.AllowedMentions.none()
GROUPS = {"leadership": "Руководство", "senior": "Старший состав", "recruiter": "Рекрутеры", "member": "Участники"}
RANKS = {"leader": "Лидер", "deputy": "Заместитель", "senior": "Старший состав", "recruiter": "Рекрутер", "member": "Участник"}
PAGE_SIZE = 7
SNAPSHOT_SQL = """
    INSERT INTO family_roster_snapshots(user_id,membership_key,encrypted_details) VALUES(?,?,?)
    ON CONFLICT(user_id) DO UPDATE SET membership_key=excluded.membership_key,
                                      encrypted_details=excluded.encrypted_details
"""


def _joined(member: discord.Member) -> str | None:
    return member.joined_at.isoformat() if member.joined_at else None


def _plain(value: str) -> str:
    return " ".join(value.split())[:100]


def _safe(value: str) -> str:
    return discord.utils.escape_mentions(discord.utils.escape_markdown(_plain(value)))


def _nickname(value: str, static_id: str | None, fallback: str = "Участник GOD") -> str:
    name = _plain("".join(char for char in value if unicodedata.category(char) not in {"Cc", "Cf"} or char.isspace()))
    if not static_id:
        return name or fallback
    number = re.escape(static_id)
    decorated = rf"(?:\[\s*{number}\s*\]|\(\s*{number}\s*\)|{number})"
    number_suffix = rf"(?:^|\s+|\s*[|/#·—–-]\s*|(?=[\[(]))(?:static\s*id\s*[:#]?\s*)?[#№]?\s*{decorated}\s*$"
    return re.sub(number_suffix, "", name, flags=re.IGNORECASE).rstrip(" |/#·—–-") or fallback


def _local_date(value: str | datetime | None, zone: ZoneInfo) -> date | None:
    if not value:
        return None
    try:
        timestamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    except ValueError:
        return None
    return timestamp.astimezone(zone).date() if timestamp.tzinfo is not None else timestamp.date()


@dataclass(frozen=True, slots=True)
class RosterEntry:
    user_id: int
    rank: str
    nickname: str
    static_id: str | None
    server_since: date | None
    family_since: date | None

    @property
    def group(self) -> str:
        return "leadership" if self.rank in {"leader", "deputy"} else self.rank

    def details(self) -> list[str]:
        lines = [RANKS[self.rank]]
        if self.static_id:
            lines.append(f"Static ID: {self.static_id}")
        if self.family_since:
            lines.append(f"В составе с {self.family_since:%d.%m.%Y}")
        if self.server_since:
            lines.append(f"На сервере с {self.server_since:%d.%m.%Y}")
        return lines


def _roster_content(entries: list[RosterEntry]) -> tuple[discord.Embed, bytes]:
    embed = discord.Embed(
        title="Состав семьи",
        colour=BRAND_COLOUR,
        description=(
            f"Всего участников **{len(entries)}**\n"
            "Открой состав по ролям или найди человека по нику и Static ID."
        ),
    )
    embed.set_thumbnail(url=GOD_LOGO_URL)
    embed.set_footer(text=ROSTER_MARKER)
    groups: dict[str, list[RosterEntry]] = {group: [] for group in GROUPS}
    for entry in entries:
        groups[entry.group].append(entry)
    full = ["Состав GOD Dynasty", f"Всего участников: {len(entries)}"]
    for group, title in GROUPS.items():
        rows = groups[group]
        value = f"**{len(rows)}**"
        if group == "leadership" and rows:
            leaders = sum(entry.rank == "leader" for entry in rows)
            value += f"\nЛидер {leaders} · Заместители {len(rows) - leaders}"
        embed.add_field(name=title, value=value, inline=True)
        if rows:
            full.extend(("", f"{title} · {len(rows)}"))
            for entry in rows:
                full.append(f"{entry.nickname} | {' · '.join(entry.details())} · Discord ID: {entry.user_id}")
    # The attachment CDN can otherwise misidentify Cyrillic text as TIS-620.
    return embed, "\n".join(full).encode("utf-8-sig")


def _search(entries: list[RosterEntry], query: str) -> list[RosterEntry]:
    needle = " ".join(query.casefold().split())
    mention = re.fullmatch(r"<@!?([0-9]+)>", needle)
    if mention:
        return [entry for entry in entries if str(entry.user_id) == mention.group(1)]
    if re.fullmatch(r"[0-9]+", needle):
        return [entry for entry in entries if str(entry.user_id) == needle or entry.static_id == needle
                or needle in re.findall(r"[0-9]+", entry.nickname)]
    return [entry for entry in entries if needle in entry.nickname.casefold()]


class RosterPanelView(discord.ui.View):
    def __init__(self, cog: FamilyRosterCog) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.cog.check_roster_access(interaction)

    @discord.ui.button(label="Открыть состав", style=discord.ButtonStyle.primary, custom_id="god:roster:open:v1")
    async def open_roster(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        view = RosterBrowseView(self.cog, interaction.user.id)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await view.show(interaction)

    @discord.ui.button(label="Найти участника", style=discord.ButtonStyle.secondary, custom_id="god:roster:search:v1")
    async def open_search(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.send_modal(RosterSearchModal(self.cog, interaction.user.id))


class RosterSearchModal(discord.ui.Modal, title="Найти участника GOD"):
    def __init__(self, cog: FamilyRosterCog, user_id: int) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.query = discord.ui.TextInput(max_length=80, placeholder="Часть ника или номер")
        self.add_item(discord.ui.Label(text="Ник, Static ID или Discord ID", component=self.query))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.cog.check_roster_access(interaction, owner_id=self.user_id):
            return
        query = " ".join(self.query.value.split())
        if not query:
            await interaction.response.send_message("Введи ник или номер для поиска.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await RosterBrowseView(self.cog, self.user_id, query=query).show(interaction)


class RosterBrowseView(discord.ui.View):
    def __init__(self, cog: FamilyRosterCog, user_id: int, *, query: str = "") -> None:
        super().__init__(timeout=600)
        self.cog = cog
        self.user_id = user_id
        self.query = query
        self.group = "all"
        self.page = 0
        self._page_lock = asyncio.Lock()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.cog.check_roster_access(interaction, owner_id=self.user_id)

    async def show(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or not self.cog.can_view_roster(interaction, owner_id=self.user_id):
            await interaction.edit_original_response(content="Доступ к составу закрыт.", embed=None, view=None)
            return
        entries = await self.cog.roster_entries(guild)
        if not self.cog.can_view_roster(interaction, owner_id=self.user_id):
            await interaction.edit_original_response(content="Доступ к составу закрыт.", embed=None, view=None)
            return
        if self.query:
            entries = _search(entries, self.query)
        if self.group != "all":
            entries = [entry for entry in entries if entry.group == self.group]
        page_count = max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)
        self.page = min(max(self.page, 0), page_count - 1)
        title = "Результаты поиска" if self.query else GROUPS.get(self.group, "Состав GOD Dynasty")
        embed = discord.Embed(
            title=title,
            colour=BRAND_COLOUR,
            description=f"Участников **{len(entries)}**" if entries else "Попробуй другой ник или номер.",
        )
        embed.set_thumbnail(url=GOD_LOGO_URL)
        for entry in entries[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE]:
            identity = " · ".join(
                (RANKS[entry.rank], f"Static ID `{entry.static_id}`") if entry.static_id else (RANKS[entry.rank],)
            )
            since = []
            if entry.family_since:
                since.append(f"В составе с {entry.family_since:%d.%m.%Y}")
            if entry.server_since:
                since.append(f"В Discord с {entry.server_since:%d.%m.%Y}")
            lines = [identity, " · ".join(since)] if since else [identity]
            embed.add_field(name=_safe(entry.nickname), value="\n".join(lines), inline=False)
        embed.set_footer(text=f"Страница {self.page + 1} из {page_count}")
        self.previous.disabled = self.page == 0
        self.next_page.disabled = self.page >= page_count - 1
        for option in self.select_group.options:
            option.default = option.value == self.group
        await interaction.edit_original_response(embed=embed, view=self, allowed_mentions=NO_MENTIONS)

    @discord.ui.select(placeholder="Выбрать раздел", row=0, options=[
        discord.SelectOption(label="Весь состав", value="all", default=True),
        *(discord.SelectOption(label=name, value=key) for key, name in GROUPS.items()),
    ])
    async def select_group(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        await interaction.response.defer()
        async with self._page_lock:
            self.group, self.page = select.values[0], 0
            await self.show(interaction)

    @discord.ui.button(label="Назад", style=discord.ButtonStyle.secondary, row=1)
    async def previous(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.defer()
        async with self._page_lock:
            self.page -= 1
            await self.show(interaction)

    @discord.ui.button(label="Далее", style=discord.ButtonStyle.secondary, row=1)
    async def next_page(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.defer()
        async with self._page_lock:
            self.page += 1
            await self.show(interaction)


class FamilyRosterCog(commands.Cog):
    def __init__(self, bot: commands.Bot, database: Database, cipher: PersonalDataCipher, settings: Settings) -> None:
        self.bot = bot
        self.database = database
        self.cipher = cipher
        self.settings = settings
        self.roster_view = RosterPanelView(self)
        self.zone = ZoneInfo(settings.timezone)
        self._snapshot_lock = asyncio.Lock()
        self._snapshot_pending = False
        self._pending_checkpoint: tuple[str, tuple[Any, ...]] | None = None
        self._ready = False
        self._roster_dirty = True
        self._next_roster_check = 0.0

    async def cog_load(self) -> None:
        if self.settings.family_roster_channel_id:
            self.bot.add_view(self.roster_view)
        self.worker.start()

    async def cog_unload(self) -> None:
        self.worker.cancel()
        self.roster_view.stop()

    def _family(self, member: discord.Member) -> bool:
        return not member.bot and any(role.id == self.settings.member_role_id for role in member.roles)

    def can_view_roster(self, interaction: discord.Interaction, *, owner_id: int | None = None) -> bool:
        guild = interaction.guild
        if (guild is None or guild.id != self.settings.guild_id
            or interaction.channel_id != self.settings.family_roster_channel_id
            or not isinstance(interaction.user, discord.Member)
            or (owner_id is not None and interaction.user.id != owner_id)):
            return False
        member = guild.get_member(interaction.user.id) or interaction.user
        if member.bot:
            return False
        return (member.id in self.settings.superadmin_user_ids or self._family(member)
                or any(role.id in {self.settings.recruiter_role_id, *self.settings.leadership_role_ids}
                       for role in member.roles))

    async def check_roster_access(self, interaction: discord.Interaction, *, owner_id: int | None = None) -> bool:
        if self.can_view_roster(interaction, owner_id=owner_id):
            return True
        await interaction.response.send_message("Состав доступен участникам семьи и рекрутерам.", ephemeral=True)
        return False

    def _snapshot(self, member: discord.Member) -> dict[str, Any]:
        return {
            "nickname": member.nick,
            "display_name": member.display_name,
            "joined_at": _joined(member),
            "roles": [[role.id, role.name] for role in reversed(member.roles) if role.id != member.guild.id],
        }

    async def _store_snapshot(self, connection: aiosqlite.Connection, member: discord.Member) -> None:
        if not self.settings.family_blacklist_channel_id:
            return
        membership = _joined(member)
        if membership is None:
            async with connection.execute("SELECT membership_key FROM family_roster_snapshots WHERE user_id=?",
                                          (member.id,)) as cursor:
                row = await cursor.fetchone()
            membership = row["membership_key"] if row else uuid.uuid4().hex
        await connection.execute(SNAPSHOT_SQL, (member.id, membership, self.cipher.encrypt_mapping(self._snapshot(member))))

    async def _queue(self, connection: aiosqlite.Connection, key: str, kind: str, user_id: int,
                     details: dict[str, Any]) -> None:
        await connection.execute(
            "INSERT OR IGNORE INTO family_roster_actions(action_key,action_kind,user_id,created_at,encrypted_details) "
            "VALUES(?,?,?,?,?)", (key, kind, user_id, int(datetime.now(UTC).timestamp()), self.cipher.encrypt_mapping(details)),
        )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        guild = self.bot.get_guild(self.settings.guild_id)
        if guild is None or guild.unavailable:
            return
        if not guild.chunked:
            await guild.chunk(cache=True)
        if self.settings.family_blacklist_channel_id:
            try:
                await self._sync_snapshots(guild)
            except sqlite3.OperationalError as error:
                if not sqlite_lock_contention(error):
                    raise
                self._snapshot_pending = True
                LOG.warning("GOD family roster startup snapshot deferred by SQLite contention")
        self._roster_dirty = self._ready = True

    async def _sync_snapshots(self, guild: discord.Guild) -> None:
        async with self._snapshot_lock, self.database.transaction() as connection:
            family = [member for member in guild.members if self._family(member)]
            await connection.execute(
                "DELETE FROM family_roster_snapshots WHERE user_id NOT IN (SELECT value FROM json_each(?))",
                (json.dumps([member.id for member in family]),),
            )
            for member in family:
                await self._store_snapshot(connection, member)
        self._snapshot_pending = False

    @commands.Cog.listener()
    async def on_disconnect(self) -> None:
        self._ready = False

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        self._roster_dirty = self._ready = True

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.guild.id != self.settings.guild_id or not self._family(member):
            return
        self._roster_dirty = True
        async with self._snapshot_lock, self.database.transaction() as connection:
            await self._store_snapshot(connection, member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if after.guild.id != self.settings.guild_id or after.bot:
            return
        was_family, is_family = self._family(before), self._family(after)
        if not (was_family or is_family):
            return
        if was_family != is_family or before.display_name != after.display_name:
            self._roster_dirty = True
        if was_family == is_family and before.nick == after.nick and before.roles == after.roles:
            return
        async with self._snapshot_lock, self.database.transaction() as connection:
            if is_family:
                await self._store_snapshot(connection, after)
                return
            await connection.execute("DELETE FROM family_roster_snapshots WHERE user_id=?", (after.id,))
            if after.nick and _joined(after):
                await self._queue(connection, uuid.uuid4().hex, "reset_nick", after.id,
                                  {"nickname": after.nick, "joined_at": _joined(after)})

    @commands.Cog.listener()
    async def on_raw_member_remove(self, event: discord.RawMemberRemoveEvent) -> None:
        if event.guild_id != self.settings.guild_id:
            return
        self._roster_dirty = True
        user = event.user
        if user.bot or not self.settings.family_blacklist_channel_id:
            return
        async with self._snapshot_lock, self.database.transaction() as connection:
            async with connection.execute("SELECT * FROM family_roster_snapshots WHERE user_id=?", (user.id,)) as cursor:
                saved = await cursor.fetchone()
            if isinstance(user, discord.Member):
                details = self._snapshot(user) if self._family(user) else None
                membership = _joined(user) or (saved["membership_key"] if saved else None)
                if details and membership is None:
                    LOG.warning("GOD family departure lacked a stable membership snapshot")
            else:
                details = self.cipher.decrypt_mapping(saved["encrypted_details"]) if saved else None
                membership = saved["membership_key"] if saved else None
            if details and membership:
                await self._queue(connection, f"departure:{user.id}:{membership}", "departure", user.id, details)
            if saved and (membership is None or saved["membership_key"] == membership):
                await connection.execute("DELETE FROM family_roster_snapshots WHERE user_id=?", (user.id,))

    def _channel(self, guild: discord.Guild, *, roster: bool) -> discord.TextChannel | None:
        primary = self.settings.family_roster_channel_id
        blacklist = self.settings.family_blacklist_channel_id
        channel_id = primary if roster else blacklist
        if not channel_id or primary == blacklist or guild.me is None:
            return None
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.permissions_for(guild.default_role).view_channel:
            return None
        reader_role = guild.get_role(self.settings.member_role_id if roster else self.settings.recruiter_role_id)
        if reader_role is None or not channel.permissions_for(reader_role).view_channel:
            return None
        bot_roles = {role.id for role in guild.me.roles if role.tags and role.tags.bot_id == guild.me.id}
        approved = {guild.me.id, reader_role.id, self.settings.recruiter_role_id, *self.settings.leadership_role_ids,
                    *self.settings.superadmin_user_ids, *bot_roles}
        if not roster:
            approved.update(self.settings.family_blacklist_reader_role_ids)
        if any(overwrite.view_channel is True and target.id not in approved for target, overwrite in channel.overwrites.items()):
            return None
        permissions = channel.permissions_for(guild.me)
        if not all((permissions.view_channel, permissions.read_message_history, permissions.send_messages,
                    permissions.embed_links, permissions.attach_files)):
            return None
        if roster and not getattr(permissions, "pin_messages", permissions.manage_messages):
            return None
        if not roster and not (reader_role.mentionable or permissions.mention_everyone):
            return None
        return channel

    def _managed(self, message: discord.Message, marker: str) -> bool:
        return message.author.id == getattr(self.bot.user, "id", None) and any(
            embed.footer.text == marker
            or str(embed.footer.icon_url or "") == f"{GOD_LOGO_URL}#{audit_delivery_fragment(marker)}"
            for embed in message.embeds
        )

    async def _static_ids(self, members: list[discord.Member]) -> dict[int, str]:
        user_ids = json.dumps([member.id for member in members])
        canonical = await self.database.fetchall(
            "SELECT user_id,static_id FROM member_identities WHERE guild_id=? AND proof<>'submitted' "
            "AND user_id IN (SELECT value FROM json_each(?))", (self.settings.guild_id, user_ids),
        )
        values = {row["user_id"]: row["static_id"] for row in canonical}
        unresolved_ids = [member.id for member in members if member.id not in values]
        if not unresolved_ids:
            return values
        rows = await self.database.fetchall(
            "SELECT applicant_user_id,encrypted_personal_blob FROM applications "
            "WHERE status='accepted' AND redacted_at IS NULL AND encrypted_personal_blob IS NOT NULL "
            "AND applicant_user_id IN (SELECT value FROM json_each(?)) ORDER BY updated_at DESC, application_id DESC",
            (json.dumps(unresolved_ids),),
        )
        for row in rows:
            user_id = int(row["applicant_user_id"])
            if user_id in values:
                continue
            try:
                payload = self.cipher.decrypt_mapping(row["encrypted_personal_blob"])
            except PersonalDataError:
                continue
            answers = payload.get("answers", payload)
            static_id = str(answers.get("static_id", "")) if isinstance(answers, dict) else ""
            if re.fullmatch(r"[0-9]{1,9}", static_id):
                values[user_id] = static_id
        return values

    async def roster_entries(self, guild: discord.Guild) -> list[RosterEntry]:
        members = [member for member in guild.members if self._family(member)]
        if not members:
            return []
        static_ids = await self._static_ids(members)
        rows = await self.database.fetchall(
            """
            WITH roster AS (SELECT value AS user_id FROM json_each(?)), accepted AS (
                SELECT a.applicant_user_id AS user_id, max(e.created_at) AS accepted_at
                FROM applications a JOIN application_events e USING(application_id)
                JOIN roster r ON r.user_id=a.applicant_user_id
                WHERE a.status='accepted' AND e.event_type='status_changed' AND e.to_status='accepted'
                GROUP BY a.applicant_user_id
            )
            SELECT r.user_id, coalesce(o.assigned_at, a.accepted_at) AS family_since
            FROM roster r LEFT JOIN family_member_observations o USING(user_id) LEFT JOIN accepted a USING(user_id)
            """, (json.dumps([member.id for member in members]),),
        )
        family_dates = {row["user_id"]: _local_date(row["family_since"], self.zone) for row in rows}
        ranks = {self.settings.leader_role_id: "leader", self.settings.deputy_role_id: "deputy",
                 self.settings.senior_role_id: "senior", self.settings.recruiter_role_id: "recruiter",
                 self.settings.member_role_id: "member"}
        entries = []
        for member in members:
            if not self._family(member):
                continue
            roles = {role.id for role in member.roles}
            rank = next(name for role_id, name in ranks.items() if role_id in roles)
            static_id = static_ids.get(member.id)
            nickname = _nickname(member.display_name, static_id, fallback="Ник не указан")
            server_since = _local_date(member.joined_at, self.zone)
            family_since = family_dates.get(member.id)
            if server_since and family_since and family_since < server_since:
                family_since = None
            entries.append(RosterEntry(member.id, rank, nickname, static_id, server_since, family_since))
        rank_order = {key: order for order, key in enumerate(RANKS)}
        return sorted(entries, key=lambda entry: (rank_order[entry.rank], entry.nickname.casefold(), entry.user_id))

    async def _refresh_roster(self, guild: discord.Guild) -> None:
        channel = self._channel(guild, roster=True)
        if channel is None:
            return
        embed, attachment = _roster_content(await self.roster_entries(guild))
        components = self.roster_view.to_components()
        payload = json.dumps((embed.to_dict(), components), sort_keys=True).encode()
        digest = hashlib.sha256(payload + attachment).hexdigest()
        saved = await self.database.fetchone("SELECT * FROM family_roster_panel WHERE guild_id=?", (guild.id,))
        message = None
        if saved and saved["channel_id"] == channel.id:
            try:
                existing = await channel.fetch_message(saved["message_id"])
                if self._managed(existing, ROSTER_MARKER):
                    message = existing
            except discord.NotFound:
                pass
        if message is None:
            async for candidate in channel.history(limit=100):
                if self._managed(candidate, ROSTER_MARKER):
                    message = candidate
                    break
        matches = (message is not None and saved and message.id == saved["message_id"]
                   and digest == saved["content_sha256"] and len(message.attachments) == 1
                   and message.attachments[0].filename == ROSTER_FILE
                   and {component.custom_id for row in message.components for component in row.children}
                   == {item.custom_id for item in self.roster_view.children})
        if not matches:
            file = discord.File(io.BytesIO(attachment), filename=ROSTER_FILE)
            try:
                if message is None:
                    message = await channel.send(embed=embed, view=self.roster_view, file=file, allowed_mentions=NO_MENTIONS)
                else:
                    message = await message.edit(embed=embed, view=self.roster_view, attachments=[file], allowed_mentions=NO_MENTIONS)
            finally:
                file.close()
            await self._save_checkpoint(
                "INSERT INTO family_roster_panel VALUES(?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET "
                "channel_id=excluded.channel_id,message_id=excluded.message_id,content_sha256=excluded.content_sha256",
                (guild.id, channel.id, message.id, digest),
            )
        if not message.pinned:
            await message.pin(reason="Актуальный состав GOD Dynasty")

    async def _reset_nick(self, guild: discord.Guild, user_id: int, details: dict[str, Any]) -> bool:
        try:
            member = await guild.fetch_member(user_id)
        except discord.NotFound:
            return True
        if self._family(member) or _joined(member) != details["joined_at"] or member.nick != details["nickname"]:
            return True
        if (guild.me is None or not guild.me.guild_permissions.manage_nicknames or member.id == guild.owner_id
            or guild.me.top_role <= member.top_role):
            return False
        await member.edit(nick=None, reason="Основная роль семьи GOD снята")
        return True

    async def _publish_departure(self, guild: discord.Guild, row: aiosqlite.Row, details: dict[str, Any]) -> bool:
        channel = self._channel(guild, roster=False)
        recruiter = guild.get_role(self.settings.recruiter_role_id)
        if channel is None or recruiter is None:
            return False
        marker = "Запись #" + hashlib.sha256(row["action_key"].encode()).hexdigest()[:16]
        when = datetime.fromtimestamp(row["created_at"], UTC)
        async for existing in channel.history(limit=None, after=when - timedelta(seconds=1)):
            if self._managed(existing, marker):
                return True
        roles = [f"{_safe(name)} · `{role_id}`" for role_id, name in details["roles"]]
        summary = "\n".join(roles)
        overflow = len(summary.encode("utf-16-le")) > 1900
        if overflow:
            displayed = []
            for role in roles:
                if len("\n".join([*displayed, role]).encode("utf-16-le")) > 1700:
                    break
                displayed.append(role)
            summary = "\n".join(displayed) + f"\nОстальные роли ({len(roles) - len(displayed)}) в файле."
        embed = discord.Embed(title="Выход с сервера", colour=BRAND_COLOUR, timestamp=when)
        embed.add_field(name="Ник на сервере", value=_safe(details["nickname"] or details["display_name"]), inline=True)
        embed.add_field(name="Discord ID", value=f"`{row['user_id']}`", inline=True)
        embed.add_field(name="Роли на момент выхода", value=summary or "—", inline=False)
        embed.set_footer(text="GOD Dynasty · Состав семьи", icon_url=f"{GOD_LOGO_URL}#{audit_delivery_fragment(marker)}")
        file = None
        if overflow:
            plain = "\n".join(f"{_plain(name)} · {role_id}" for role_id, name in details["roles"])
            file = discord.File(io.BytesIO(plain.encode("utf-8")), filename="god-роли.txt")
        try:
            kwargs = {"file": file} if file else {}
            await channel.send(recruiter.mention, embed=embed, nonce=marker[8:], **kwargs,
                               allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=[recruiter], replied_user=False))
        finally:
            if file:
                file.close()
        return True

    async def _run_actions(self, guild: discord.Guild, now: int) -> None:
        pending = await self.database.fetchall(
            "SELECT * FROM family_roster_actions WHERE encrypted_details IS NOT NULL AND retry_after<=? "
            "ORDER BY created_at,action_key LIMIT 20", (now,),
        )
        for row in pending:
            delay = 300
            try:
                details = self.cipher.decrypt_mapping(row["encrypted_details"])
                if row["action_kind"] == "departure":
                    done = await self._publish_departure(guild, row, details)
                else:
                    done = await self._reset_nick(guild, row["user_id"], details)
            except PersonalDataError:
                LOG.error("GOD family roster action has unreadable encrypted data")
                done = False
                delay = 3600
            except discord.HTTPException as exc:
                LOG.warning("GOD family roster action delayed by Discord HTTP %d", exc.status)
                done = False
                delay = 300 if isinstance(exc, discord.Forbidden) else 40
            if done:
                await self._save_checkpoint(
                    "UPDATE family_roster_actions SET encrypted_details=NULL WHERE action_key=?", (row["action_key"],),
                )
            else:
                await self._save_checkpoint(
                    "UPDATE family_roster_actions SET retry_after=? WHERE action_key=?", (now + delay, row["action_key"]),
                )

    async def _save_checkpoint(self, sql: str, params: tuple[Any, ...]) -> None:
        # The worker is serial. On contention retain only the uncommitted SQL,
        # never the Discord operation, decrypted member details or attachment.
        self._pending_checkpoint = (sql, params)
        await self.database.execute(sql, params)
        self._pending_checkpoint = None

    @tasks.loop(seconds=20)
    async def worker(self) -> None:
        guild = self.bot.get_guild(self.settings.guild_id)
        if not self._ready or guild is None or guild.unavailable:
            return
        try:
            if self._pending_checkpoint is not None:
                await self._save_checkpoint(*self._pending_checkpoint)
            if self._snapshot_pending:
                if not guild.chunked:
                    return
                await self._sync_snapshots(guild)
            now = datetime.now(UTC).timestamp()
            if self.settings.family_roster_channel_id and (self._roster_dirty or now >= self._next_roster_check):
                self._roster_dirty = False
                self._next_roster_check = 0.0
                try:
                    await self._refresh_roster(guild)
                except discord.HTTPException as exc:
                    self._next_roster_check = now + 40
                    LOG.warning("GOD family roster panel delayed by Discord HTTP %d", exc.status)
                else:
                    self._next_roster_check = now + 300
            await self._run_actions(guild, int(now))
        except sqlite3.OperationalError as error:
            if not sqlite_lock_contention(error):
                raise
            LOG.warning("GOD family roster update deferred by SQLite contention")

    @worker.before_loop
    async def before_worker(self) -> None:
        await self.bot.wait_until_ready()
