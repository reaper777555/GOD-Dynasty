"""Revoke Discord family roles when their Majestic roster evidence expires."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from bisect import bisect_right
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import discord
from discord.ext import commands, tasks

from .config import Settings
from .db import Database
from .discord_access import record_access_change
from .guest_nicknames import GuestNicknameCog
from .majestic_departure_review import DepartureReview, DepartureReviewStore
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .majestic_roster_access import RosterWindow, roster_access_decision
from .majestic_roster_characters import resolve_roster_character
from .member_identity import MemberIdentityStore, split_legacy_nickname


LOG = logging.getLogger(__name__)
_MAX_MEMBER_CHECKS = 5
_MAX_ROLES_PER_PASS = 5
_DISCORD_READ_SECONDS = 7
_DISCORD_WRITE_SECONDS = 8
_FULL_SCAN_INTERVAL = timedelta(seconds=25)
_REMOVE_REASON = "GOD Dynasty · игрок отсутствует в подтверждённом составе Majestic"


class MajesticRosterRoles(commands.Cog):
    def __init__(
        self, bot: commands.Bot, settings: Settings, database: Database, identities: MemberIdentityStore,
        *, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.database = database
        self.identities = identities
        self.reviews = DepartureReviewStore(database)
        self._last_balance_review_id = 0
        self._last_historical_role_review_id = 0
        self._next_historical_role_check: datetime | None = None
        self.clock = clock
        self.window = RosterWindow()
        self._scan_lock = asyncio.Lock()
        self._next_full_scan: datetime | None = None
        self._last_capture_mtime: int | None = None
        self._last_checked_user = 0
        self._last_audit_counts: tuple[int, int] | None = None
        self._pending_access_updates: set[int] = set()
        self._pending_partial_receipts: dict[DepartureReview, datetime] = {}

    async def cog_load(self) -> None:
        self.scan.start()

    async def cog_unload(self) -> None:
        self.scan.cancel()

    @tasks.loop(seconds=2.5)
    async def scan(self) -> None:
        try:
            now = self.clock()
            path = self.settings.majestic_family_snapshot_path
            modified = None
            if path is not None:
                try:
                    modified = (await asyncio.to_thread(path.with_name(MEMBERS_FILE_NAME).stat)).st_mtime_ns
                except OSError:
                    pass
            # File changes only schedule work. A touch or incomplete capture can
            # never count as a second observation in RosterWindow.
            if (self._next_full_scan is not None and now < self._next_full_scan
                    and modified == self._last_capture_mtime):
                return
            self._next_full_scan = now + _FULL_SCAN_INTERVAL
            self._last_capture_mtime = modified
            await self.reconcile_once()
        except Exception as error:
            LOG.warning("GOD Majestic roster role check deferred (%s)", type(error).__name__)

    @scan.before_loop
    async def wait_for_discord(self) -> None:
        await self.bot.wait_until_ready()

    async def _observe_roster(self) -> bool:
        path = self.settings.majestic_family_snapshot_path
        if path is None:
            return False
        try:
            async with asyncio.timeout(3):
                snapshot = await asyncio.to_thread(read_current_members, path.with_name(MEMBERS_FILE_NAME))
        except (OSError, TimeoutError):
            snapshot = {"status": "unavailable", "observed_at": None, "members": []}
        now = self.clock()
        self.window.observe(snapshot, now=now)
        return self.window.ready(now=now)

    async def _decide(
        self, member: discord.Member, *, on_departure_authorized: Callable[[DepartureReview], None] | None = None,
    ) -> str:
        return await roster_access_decision(
            self.identities, guild_id=member.guild.id, user_id=member.id, window=self.window, now=self.clock(),
            joined_at=member.joined_at, has_family_role=self.settings.member_role_id in self._role_ids(member),
            reviews=self.reviews if self.settings.majestic_roster_roles_mode == "active" else None,
            display_name=getattr(member, "display_name", None),
            on_departure_authorized=on_departure_authorized,
        )

    async def _has_unresolved_roster_claim(self, member: discord.Member) -> bool:
        # An old nickname can point to a roster member before the separate identity worker links it.
        # Hold that ambiguity without accepting the nickname as proof or trusting a claim owned elsewhere.
        if not member.nick or (claim := split_legacy_nickname(member.nick)[1]) is None:
            return False
        if not any(sample is not None and claim in sample.static_ids
                   for sample in (self.window.previous, self.window.current)):
            return False
        guild_id = member.guild.id
        async with self.database.read_transaction() as connection:
            identity = await self.identities.get(guild_id, member.id, connection=connection)
            if identity is not None and identity.verified:
                return False
            owner = await resolve_roster_character(self.identities, guild_id, claim, connection=connection)
        return owner is None or owner.user_id == member.id

    def _is_protected(self, guild: discord.Guild, member: discord.Member) -> bool:
        return guild.owner_id is None or member.bot or member.id in {
            guild.owner_id, self.settings.majestic_recovery_owner_id, *self.settings.superadmin_user_ids,
        }

    @staticmethod
    def _role_ids(member: discord.Member) -> frozenset[int]:
        return frozenset(role.id for role in member.roles)

    @staticmethod
    def _same_membership(guild: discord.Guild, member: discord.Member, origin: discord.Member) -> bool:
        return (
            member.id == origin.id and member.guild.id == guild.id and origin.guild.id == guild.id
            and member.joined_at is not None and member.joined_at.utcoffset() is not None
            and member.joined_at == origin.joined_at
        )

    @staticmethod
    def _removable(
        guild: discord.Guild, member: discord.Member, operator: discord.Member, family_role_ids: frozenset[int],
    ) -> list[discord.Role]:
        if not operator.guild_permissions.manage_roles or member.top_role >= operator.top_role:
            return []
        return [role for role in member.roles if role.id in family_role_ids and role.guild.id == guild.id
                and not role.managed and role < operator.top_role]

    async def _read_member(self, guild: discord.Guild, member_id: int) -> discord.Member | None:
        try:
            async with asyncio.timeout(_DISCORD_READ_SECONDS):
                return await guild.fetch_member(member_id)
        except discord.NotFound as error:
            if error.code != 10007:  # Unknown Member
                raise
            return None

    async def _invalidate_access(self, guild_id: int, user_id: int) -> None:
        self._pending_access_updates.add(user_id)
        try:
            await record_access_change(self.database, guild_id, user_id)
        except sqlite3.OperationalError:
            LOG.warning("GOD Majestic roster access revision write deferred")
        else:
            self._pending_access_updates.discard(user_id)

    async def _save_role_removal_receipt(
        self, review: DepartureReview, checked_at: datetime, *, family_roles_remaining: bool,
    ) -> bool:
        try:
            await self.reviews.record_roster_role_removal(
                review, checked_at, family_roles_remaining=family_roles_remaining,
            )
        except sqlite3.OperationalError:
            LOG.warning("GOD Majestic roster departure receipt write deferred")
            return False
        return True

    async def _remove_roles(
        self, guild: discord.Guild, candidate: discord.Member, family_role_ids: frozenset[int],
    ) -> int:
        # Serialize against the normal acceptance and roster-link grants and the guest-role worker.
        guest = self.bot.get_cog("GuestNicknameCog")
        lock = guest._lock(candidate.id) if isinstance(guest, GuestNicknameCog) else nullcontext()
        removed = 0
        async with asyncio.timeout(15), lock:
            expected = self._role_ids(candidate)
            for _ in range(_MAX_ROLES_PER_PASS):
                if guild.unavailable or guild.me is None:
                    break
                operator_id = guild.me.id
                operator = await self._read_member(guild, operator_id)
                member = await self._read_member(guild, candidate.id)
                if (operator is None or operator.id != operator_id or operator.guild.id != guild.id
                        or member is None or not self._same_membership(guild, member, candidate)
                        or self._role_ids(member) != expected or self._is_protected(guild, member)):
                    break
                roles = self._removable(guild, member, operator, family_role_ids)
                authorized_reviews = []
                if (not roles or not await self._observe_roster() or await self._has_unresolved_roster_claim(member)
                        or await self._decide(member, on_departure_authorized=authorized_reviews.append) != "remove"
                        or not self.window.ready(now=self.clock())):
                    break
                if authorized_reviews and not await self.reviews.prepare_roster_role_removal(authorized_reviews[0], self.clock()):
                    break
                role = roles[0]
                # An individual Discord DELETE cannot overwrite concurrently assigned unrelated roles.
                try:
                    async with asyncio.timeout(_DISCORD_WRITE_SECONDS):
                        await member.remove_roles(role, reason=_REMOVE_REASON, atomic=True)
                except (discord.HTTPException, OSError, TimeoutError):
                    # A lost response can still mean Discord applied the deletion.
                    pass
                read_started_at = self.clock()
                latest = await self._read_member(guild, member.id)
                if latest is None or not self._same_membership(guild, latest, member):
                    break
                current_ids = self._role_ids(latest)
                observe_voice_role = getattr(self.bot, "observe_voice_family_role", None)
                if observe_voice_role is not None:
                    await observe_voice_role(latest, now=self.clock(), request_started_at=read_started_at)
                if role.id in current_ids:
                    break
                removed += 1
                checked_at = self.clock()
                await self._invalidate_access(guild.id, member.id)
                if authorized_reviews:
                    review = authorized_reviews[0]
                    remaining = bool(current_ids & family_role_ids)
                    saved = await self._save_role_removal_receipt(review, checked_at, family_roles_remaining=remaining)
                    if remaining and not saved:
                        self._pending_partial_receipts.setdefault(review, checked_at)
                    # A failed final receipt is retried from the durable job with fresh evidence.
                expected = expected - {role.id}
                if current_ids != expected or not expected & family_role_ids:
                    break
        return removed

    async def _recover_balance_resets(self, guild: discord.Guild, family_role_ids: frozenset[int]) -> None:
        reviews = await self.reviews.pending_balance_resets(guild.id, after_review_id=self._last_balance_review_id)
        self._last_balance_review_id = reviews[-1].review_id if reviews else 0
        guest = self.bot.get_cog("GuestNicknameCog")
        for review in reviews:
            try:
                lock = guest._lock(review.user_id) if isinstance(guest, GuestNicknameCog) else nullcontext()
                async with asyncio.timeout(12), lock:
                    if not await self._observe_roster():
                        continue
                    read_started_at = self.clock()
                    member = await self._read_member(guild, review.user_id)
                    if member is not None and (
                        member.id != review.user_id or member.guild.id != guild.id
                        or self._is_protected(guild, member) or self._role_ids(member) & family_role_ids
                        or await self._has_unresolved_roster_claim(member)
                    ):
                        continue
                    observe_voice_role = getattr(self.bot, "observe_voice_family_role", None)
                    if member is not None and observe_voice_role is not None:
                        await observe_voice_role(member, now=self.clock(), request_started_at=read_started_at)
                    joined_at = member.joined_at if member else None
                    if member is None and review.discord_joined_at is not None:
                        joined_at = datetime.fromtimestamp(review.discord_joined_at, UTC)
                    authorized: list[DepartureReview] = []
                    decision = await roster_access_decision(
                        self.identities, guild_id=guild.id, user_id=review.user_id,
                        window=self.window, now=self.clock(), joined_at=joined_at,
                        reviews=self.reviews, on_departure_authorized=authorized.append,
                    )
                    if decision == "remove" and authorized == [review]:
                        await self.reviews.record_roster_role_removal(review, self.clock(), family_roles_remaining=False)
            except (discord.HTTPException, OSError, TimeoutError, sqlite3.Error):
                LOG.warning("GOD Majestic departure balance check deferred")

    async def _confirm_historical_role_state(self, guild: discord.Guild, family_role_ids: frozenset[int]) -> None:
        now = self.clock()
        if self._next_historical_role_check is not None and now < self._next_historical_role_check:
            return
        self._next_historical_role_check = now + timedelta(minutes=5)
        reviews = await self.reviews.historical_role_checks(guild.id, after_review_id=self._last_historical_role_review_id)
        self._last_historical_role_review_id = reviews[-1].review_id if reviews else 0
        guest = self.bot.get_cog("GuestNicknameCog")
        for review in reviews:
            try:
                lock = guest._lock(review.user_id) if isinstance(guest, GuestNicknameCog) else nullcontext()
                async with asyncio.timeout(10), lock:
                    if not self.window.ready(now=self.clock()) or self.window.current is None:
                        return
                    if self.window.current.observed_at.timestamp() <= review.updated_at:
                        continue
                    member = await self._read_member(guild, review.user_id)
                    if (member is None or member.id != review.user_id or member.guild.id != guild.id
                            or self._is_protected(guild, member) or member.joined_at is None
                            or member.joined_at.utcoffset() is None
                            or int(member.joined_at.timestamp()) != review.discord_joined_at
                            or self._role_ids(member) & family_role_ids):
                        continue
                    checked_at = self.clock()
                    if await roster_access_decision(
                        self.identities, guild_id=guild.id, user_id=review.user_id,
                        window=self.window, now=checked_at, joined_at=member.joined_at,
                    ) == "remove":
                        await self.reviews.record_historical_role_clear(
                            review, checked_at, identities=self.identities, joined_at=member.joined_at,
                        )
            except (discord.HTTPException, OSError, TimeoutError, sqlite3.Error):
                LOG.warning("GOD Majestic historical Discord role check deferred")

    async def reconcile_once(self) -> int:
        """Return the number of role removals confirmed by Discord in this pass."""
        mode = self.settings.majestic_roster_roles_mode
        if self.settings.shadow_mode or mode not in {"audit", "active"} or self._scan_lock.locked():
            return 0
        async with self._scan_lock:
            guild = self.bot.get_guild(self.settings.guild_id)
            if (not self.bot.is_ready() or guild is None or guild.id != self.settings.guild_id
                    or guild.unavailable or guild.me is None or guild.owner_id is None):
                return 0
            family_role_ids = self.settings.majestic_removable_family_role_ids - {
                guild.id, self.settings.guest_nickname_role_id, *self.settings.tech_support_agent_role_ids,
            }
            if mode == "active":
                for user_id in tuple(self._pending_access_updates):
                    await self._invalidate_access(guild.id, user_id)
                for review, checked_at in tuple(self._pending_partial_receipts.items()):
                    if not await self._save_role_removal_receipt(review, checked_at, family_roles_remaining=True):
                        break
                    del self._pending_partial_receipts[review]
            if not family_role_ids or not await self._observe_roster():
                return 0
            if mode == "active":
                current = self.window.current
                assert current is not None
                await self.reviews.close_pending_returns(
                    guild.id, self.identities, current_at=current.observed_at, current_ids=current.static_ids,
                )
                await self._recover_balance_resets(guild, family_role_ids)
            if not guild.chunked:
                async with asyncio.timeout(10):
                    await guild.chunk(cache=True)
                if not guild.chunked:
                    return 0
            candidates = sorted(
                (member for member in guild.members if not self._is_protected(guild, member)
                 and self._role_ids(member) & family_role_ids),
                key=lambda member: member.id,
            )
            start = bisect_right(candidates, self._last_checked_user, key=lambda member: member.id)
            checks = removed = audit_accounts = audit_roles = 0
            for member in candidates[start:] + candidates[:start]:
                if not self.window.ready(now=self.clock()):
                    break
                if await self._has_unresolved_roster_claim(member) or await self._decide(member) != "remove":
                    continue
                if mode == "audit":
                    roles = self._removable(guild, member, guild.me, family_role_ids)
                    audit_accounts += int(bool(roles))
                    audit_roles += len(roles)
                    continue
                self._last_checked_user = member.id
                checks += 1
                try:
                    removed += await self._remove_roles(guild, member, family_role_ids)
                except (discord.HTTPException, OSError, TimeoutError, sqlite3.Error) as error:
                    LOG.warning("GOD Majestic family role removal needs another check (%s)", type(error).__name__)
                if checks == _MAX_MEMBER_CHECKS:
                    break
            if mode == "audit" and (summary := (audit_accounts, audit_roles)) != self._last_audit_counts:
                self._last_audit_counts = summary
                LOG.info("GOD Majestic role audit: %d members and %d roles eligible", *summary)
            if removed:
                LOG.info("GOD Majestic roster: verified %d family role removals", removed)
            if mode == "active":
                await self._confirm_historical_role_state(guild, family_role_ids)
            return removed
