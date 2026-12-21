"""GOD Discord entry points for Static ID and nickname synchronization."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import datetime

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from .application_nickname_cleanup import ApplicationNicknameReceipt, ApplicationNicknameStore
from .config import Settings
from .family_leave import active_leaves
from .leave_nickname import current_family_nickname, family_nickname, has_leave_marker
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .member_identity import MemberIdentity, MemberIdentityStore, split_identity_nickname, split_legacy_nickname
from .member_return import joined_key
from .security import PersonalDataError


LOG = logging.getLogger(__name__)
_DISCORD_MEMBER_LOOKUP_SECONDS = 8
_ROSTER_RETRY_SECONDS = 30


class MemberIdentityCog(commands.Cog):
    def __init__(self, bot: commands.Bot, store: MemberIdentityStore, settings: Settings) -> None:
        self.bot = bot
        self.store = store
        self.settings = settings
        self.application_nicknames = ApplicationNicknameStore(store.database, store.cipher)
        self._next_roster_check = 0.0
        self._leave_ends: dict[int, int | None] = {}
        self._worker_member_lookup: asyncio.Task[discord.Member] | None = None

    async def cog_load(self) -> None:
        self.worker.start()

    async def cog_unload(self) -> None:
        self.worker.cancel()

    def _family(self, member: discord.Member) -> bool:
        return any(role.id == self.settings.member_role_id for role in member.roles)

    def _nickname_is_current(
        self, guild: discord.Guild, member: discord.Member, identity: MemberIdentity, expected: str,
    ) -> bool:
        if member.nick == expected:
            return True
        if expected != identity.nickname or not member.nick or not identity.verified or not self._family(member):
            return False
        name, static_id = split_identity_nickname(member.nick)
        if static_id != identity.static_id or not identity.display_name:
            return False
        if name != identity.display_name:
            alias, _, personal_name = name.partition(" | ")
            if alias != identity.display_name or not personal_name.replace(" ", "").isalpha():
                return False
        # A verified binding can retain its legacy separators when Discord locks the nickname.
        bot_member = guild.me
        return member.id == guild.owner_id or (bot_member is not None and bot_member.top_role <= member.top_role)

    @app_commands.command(name="сменить-ник", description="Узнать, как обновляется имя и Static ID на сервере GOD")
    @app_commands.guild_only()
    async def change_nickname(self, interaction: discord.Interaction) -> None:
        if self.settings.shadow_mode or interaction.guild_id != self.settings.guild_id:
            await interaction.response.send_message("Смена ника сейчас недоступна.", ephemeral=True)
            return
        view = discord.ui.View()
        view.add_item(discord.ui.Button(
            label="Открыть личный кабинет", url=f"{self.settings.public_base_url}/dashboard",
        ))
        await interaction.response.send_message(
            "Бот обновляет имя по составу Majestic и сохраняет закреплённый Static ID.", view=view, ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        guild, user_id = after.guild, after.id
        if (guild.id != self.settings.guild_id or before.guild.id != guild.id or before.id != user_id
                or after.bot or self.settings.shadow_mode):
            return
        old_nick, nickname = before.nick, after.nick
        old_roles = frozenset(role.id for role in before.roles)
        roles = frozenset(role.id for role in after.roles)
        old_joined, joined = before.joined_at, after.joined_at
        family_role = self.settings.member_role_id
        family = family_role in roles
        if old_nick == nickname and family == (family_role in old_roles):
            return
        identity = await self.store.get(guild.id, user_id)
        if identity is None:
            if family:
                self._next_roster_check = 0.0
            return
        if family and family_role not in old_roles and identity.sync_status == "blocked":
            await self.store.repair_nickname(identity, resumed=True)
            return
        if identity.applied_revision != identity.revision:
            return
        expected = await current_family_nickname(self.store.database, identity) if family else identity.nickname
        if self._nickname_is_current(guild, after, identity, expected):
            return
        if not family or not identity.verified:
            if family or await self.store.application_identity_context(guild.id, user_id):
                await self.store.repair_nickname(identity)
            return

        def matches(member: discord.Member) -> bool:
            return (member.guild.id == guild.id and member.id == user_id and not member.bot and member.nick == nickname
                    and member.joined_at == joined and frozenset(role.id for role in member.roles) == roles)

        try:
            current = await guild.fetch_member(user_id)
        except discord.NotFound:
            return
        except discord.HTTPException:
            if matches(guild.get_member(user_id) or after):
                await self.store.repair_nickname(identity)
            return
        cached = guild.get_member(user_id)
        if not matches(current) or (cached is not None and not matches(cached)):
            return
        if (not getattr(self.settings, "managed_guest_nickname_policy", False)
                and not has_leave_marker(nickname)
                and old_nick == identity.nickname and old_roles == roles and joined is not None and old_joined == joined
                and await self.store.accept_discord_alias(identity, nickname)):
            return
        await self.store.repair_nickname(identity)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.guild.id != self.settings.guild_id or member.bot or self.settings.shadow_mode:
            return
        identity = await self.store.get(member.guild.id, member.id)
        family = self._family(member)
        if identity is None:
            if family:
                self._next_roster_check = 0.0
            return
        expected = await current_family_nickname(self.store.database, identity) if family else identity.nickname
        if ((identity.sync_status == "blocked" or not self._nickname_is_current(member.guild, member, identity, expected))
                and (family or await self.store.application_identity_context(member.guild.id, member.id))):
            await self.store.repair_nickname(identity, resumed=True)

    async def _refresh_family(self, guild: discord.Guild) -> list[int]:
        self._next_roster_check = time.monotonic() + 300
        snapshot = self.settings.majestic_family_snapshot_path
        roster_names = None
        observed_at = None
        if snapshot is not None:
            roster = await asyncio.to_thread(read_current_members, snapshot.with_name(MEMBERS_FILE_NAME))
            if roster["status"] == "ready":
                roster_names = {entry["static_id"]: entry["name"] for entry in roster["members"]}
                observed_at = int(datetime.fromisoformat(roster["observed_at"]).timestamp() * 1000)
            else:
                self._next_roster_check = time.monotonic() + 60
        family_names = {}
        claims = {}
        for member in guild.members:
            if member.bot:
                continue
            if self._family(member):
                family_names[member.id] = member.display_name
            if member.nick and (claim := split_legacy_nickname(member.nick)[1]):
                claims[member.id] = claim
        # Keep claims for duplicate detection, but never seed a binding with a temporary alias.
        permanent_names = {uid: name for uid, name in family_names.items() if not has_leave_marker(name)}
        count = await self.store.reconcile_roster(guild.id, permanent_names, claims, roster_names)
        if count:
            LOG.info("Reconciled GOD member identities with the roster", extra={"identity_count": count})
        if roster_names is not None and observed_at is not None:
            renamed = await self.store.observe_majestic_names(guild.id, list(family_names), roster_names, observed_at=observed_at)
            if renamed:
                LOG.info("Queued GOD nicknames after Majestic name changes", extra={"identity_count": renamed})
        return list(family_names)

    async def _reconcile_roster(self, guild: discord.Guild) -> None:
        leaves = await active_leaves(self.store.database, guild.id)
        ends = {uid: row["ends_at"] for uid, row in leaves.items() if row["kind"] == "leave"}
        if time.monotonic() >= self._next_roster_check and guild.chunked:
            user_ids = await self._refresh_family(guild)
        else:
            # Between full scans, only revisit leave starts, extensions and returns.
            user_ids = list({uid for uid, _ in self._leave_ends.items() ^ ends.items()})
        for identity in await self.store.guild_bindings(guild.id, user_ids):
            member = guild.get_member(identity.user_id)
            if member is None or member.bot or not self._family(member):
                continue
            expected = family_nickname(identity, leaves.get(identity.user_id))
            if identity.verified and identity.user_id in self._leave_ends and identity.user_id not in ends:
                # The gateway may still show the permanent name after a successful REST edit.
                await self.store.repair_nickname(identity, resumed=True)
            elif not self._nickname_is_current(guild, member, identity, expected):
                await self.store.repair_nickname(identity)
            elif identity.sync_status == "blocked":
                # Retry once with a fresh Discord member read before closing the exception.
                await self.store.repair_nickname(identity, resumed=True)
        self._leave_ends = ends

    def _finish_worker_member_lookup(self, lookup: asyncio.Task[discord.Member]) -> None:
        self._worker_member_lookup = None
        if not lookup.cancelled():
            lookup.exception()

    async def _fetch_worker_member(self, guild: discord.Guild, user_id: int) -> discord.Member:
        if self._worker_member_lookup is not None:
            raise TimeoutError("GOD nickname worker is waiting for its last Discord member lookup")
        lookup = asyncio.create_task(guild.fetch_member(user_id))
        self._worker_member_lookup = lookup
        lookup.add_done_callback(self._finish_worker_member_lookup)
        # A cancelled Discord global rate-limit sleep can block unrelated REST requests.
        async with asyncio.timeout(_DISCORD_MEMBER_LOOKUP_SECONDS):
            return await asyncio.shield(lookup)

    async def _apply_nickname(self, guild: discord.Guild, identity: MemberIdentity) -> None:
        member = await self._fetch_worker_member(guild, identity.user_id)
        if member.bot or member.id != identity.user_id or guild.id != identity.guild_id:
            await self.store.retry(identity, blocked=True)
            return
        application_id = None
        if not self._family(member):
            application_id = await self.store.application_identity_context(guild.id, member.id)
            if application_id is None:
                await self.store.retry(identity, blocked=True)
                return
        expected = (await current_family_nickname(self.store.database, identity)
                    if application_id is None else identity.nickname)
        # Skip a superseded revision or an identity that cannot still be applied.
        if not await self.store.current_nickname(identity, application_id=application_id):
            await self.store.retry(identity, blocked=True)
            return
        if self._nickname_is_current(guild, member, identity, expected):
            await self.store.mark_applied(identity)
            return
        if application_id is None and (expected != identity.nickname or has_leave_marker(member.nick)):
            # A role loss or rejoin could have arrived while the REST read was in flight.
            cached = guild.get_member(member.id)
            if cached is None or not self._family(cached) or cached.joined_at != member.joined_at:
                await self.store.retry(identity, blocked=True)
                return
        if (not identity.display_name and not has_leave_marker(member.display_name)
                and await self.store.seed_display_name(identity, member.display_name)):
            return
        bot_member = guild.me
        if (member.id == guild.owner_id or bot_member is None or not bot_member.guild_permissions.manage_nicknames
                or bot_member.top_role <= member.top_role):
            if identity.failure_count == 0:
                LOG.warning("Cannot synchronize GOD nickname due to Discord role hierarchy or permissions", extra={"user_id": member.id})
            await self.store.retry(identity, blocked=True)
            return
        joined_at = joined_key(getattr(member, "joined_at", None)) if application_id else None
        before = member.nick
        await member.edit(nick=expected, reason="GOD Dynasty · закреплённый Static ID")
        if application_id is not None and joined_at is not None:
            try:
                await self.application_nicknames.record(
                    guild.id, member.id, application_id, joined_at=joined_at, before=before, applied=expected,
                )
            except PersonalDataError:
                LOG.error("GOD candidate nickname receipt could not be preserved")
        await self.store.mark_applied(identity)

    async def _restore_application_nickname(self, guild: discord.Guild, receipt: ApplicationNicknameReceipt) -> bool:
        if receipt.admitted_since:
            return True
        try:
            member = await self._fetch_worker_member(guild, receipt.user_id)
        except discord.NotFound as error:
            if error.code == 10007:  # Discord confirmed that the member left.
                return True
            raise
        joined_at = joined_key(member.joined_at)
        if member.id != receipt.user_id or member.guild.id != receipt.guild_id or joined_at is None:
            return False
        if member.bot or joined_at != receipt.discord_joined_at or self._family(member):
            return True
        before, applied = self.application_nicknames.nicknames(receipt.encrypted_nicknames)
        if member.nick != applied or member.nick == before:
            return True
        bot_member = guild.me
        if (guild.get_role(self.settings.member_role_id) is None or member.id == guild.owner_id or bot_member is None
                or not bot_member.guild_permissions.manage_nicknames or bot_member.top_role <= member.top_role):
            return False
        if not await self.application_nicknames.can_restore(receipt):
            return False
        await member.edit(nick=before, reason="GOD Dynasty · восстановление ника после закрытия заявки")
        return True

    async def _restore_closed_application_nicknames(self, guild: discord.Guild) -> None:
        for receipt in await self.application_nicknames.due(guild.id):
            if self._worker_member_lookup is not None:
                break
            try:
                done = await self._restore_application_nickname(guild, receipt)
            except (discord.HTTPException, discord.RateLimited, OSError, aiohttp.ClientError, PersonalDataError) as error:
                LOG.warning("GOD candidate nickname restoration deferred (%s)", type(error).__name__)
                done = False
            if done:
                await self.application_nicknames.forget(receipt)
            else:
                await self.application_nicknames.defer(receipt)

    @tasks.loop(seconds=12)
    async def worker(self) -> None:
        if self.settings.shadow_mode or not self.bot.is_ready():
            return
        guild = self.bot.get_guild(self.settings.guild_id)
        if guild is None or guild.unavailable:
            return
        try:
            await self._reconcile_roster(guild)
        except (OSError, sqlite3.Error):
            self._next_roster_check = min(self._next_roster_check, time.monotonic() + _ROSTER_RETRY_SECONDS)
            LOG.exception("Could not reconcile GOD nickname roster")
        try:
            await self._restore_closed_application_nicknames(guild)
        except (OSError, sqlite3.Error):
            LOG.exception("Could not restore GOD candidate nicknames")
        try:
            pending = await self.store.pending(guild.id)
        except (OSError, sqlite3.Error):
            LOG.exception("Could not load pending GOD nicknames")
            return
        for identity in pending:
            if self._worker_member_lookup is not None:
                break
            try:
                await self._run_pending_nickname(guild, identity)
            except (OSError, sqlite3.Error):
                LOG.exception("Could not persist GOD nickname sync", extra={"user_id": identity.user_id})

    async def _run_pending_nickname(self, guild: discord.Guild, identity: MemberIdentity) -> None:
        try:
            await self._apply_nickname(guild, identity)
        except (discord.HTTPException, discord.RateLimited, OSError, aiohttp.ClientError) as error:
            if identity.failure_count == 0:
                LOG.warning("GOD Discord nickname update deferred (%s)", type(error).__name__, extra={
                    "user_id": identity.user_id, "discord_status": getattr(error, "status", None),
                })
            blocked = isinstance(error, discord.Forbidden) or (isinstance(error, discord.NotFound) and error.code == 10007)
            await self.store.retry(identity, blocked=blocked)
