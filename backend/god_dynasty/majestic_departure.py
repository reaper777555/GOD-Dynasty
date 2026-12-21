"""Revoke Discord roles only after a verified Majestic family departure."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord.ext import commands, tasks

from .config import Settings
from .db import Database
from .discord_access import record_access_change
from .event_timeline import EventTimeline
from .guest_nicknames import GuestNicknameCog
from .majestic_departure_review import DepartureReviewStore, binding_key
from .majestic_family import SNAPSHOT_STALE_AFTER, majestic_occurrence_utc
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .majestic_history import MajesticHistoryStore, normalize_journal_search
from .majestic_roster_access import application_grace_deadline, has_pending_roster_approval
from .majestic_roster_characters import RosterCharacter, list_roster_characters, resolve_roster_character
from .member_identity import MemberIdentityStore, normalize_static_id
from .member_return import record_return_exit
from .outbox import MAJESTIC_DEPARTURE_TOPIC, OutboxService
from .security import PersonalDataError


LOG = logging.getLogger(__name__)
_ARCHIVE_BATCH = 200
_MAX_AGE = timedelta(hours=24)
_CHECKPOINT_MAX_AGE = timedelta(minutes=3)
_ROSTER_WATCH_WINDOW = timedelta(minutes=15)
_LAST_OUTBOX_ATTEMPT = 8

# Source labels are matched exactly after Unicode and case normalization.
_ACTION_TYPES = {
    "покинул семью": "left",
    "уволен из семьи": "removed",
    "исключен администратором": "admin_removed",
    "приглашен в семью": "joined",
}
_REVIEW_SOURCE = {"left": "left", "removed": "family_removed", "admin_removed": "admin_removed"}


@dataclass(frozen=True, slots=True)
class FamilyChange:
    action: str
    static_id: str | None
    occurred: datetime


def source_change(entry: Mapping[str, Any], *, source_timezone: str | None) -> FamilyChange | None:
    operation = entry.get("operation")
    if not isinstance(operation, str):
        return None
    action = _ACTION_TYPES.get(normalize_journal_search(operation).replace("ё", "е"))
    occurred = majestic_occurrence_utc(entry.get("occurred_local"), source_timezone=source_timezone)
    if action is None or occurred is None:
        return None

    def static_from(field: str) -> str | None:
        participant = entry.get(field)
        return normalize_static_id(participant.get("static_id")) if isinstance(participant, Mapping) else None

    target = static_from("target")
    actor = static_from("actor")
    # Exit labels are evidence for review, not a removal authorization. Retain an
    # explicit target even when Majestic omits or reuses the initiator ID.
    if action == "joined" and (actor is None or actor == target):
        target = None
    return FamilyChange(action, target, occurred)


def _character_set(characters: tuple[RosterCharacter, ...]) -> str | None:
    if len(characters) <= 1:
        return None
    bindings = [(character.static_id, character.binding_revision, character.link_id)
                for character in sorted(characters, key=lambda character: character.static_id)]
    return json.dumps(bindings, separators=(",", ":"))


class DepartureEvidenceUnavailable(RuntimeError):
    """Used for transient prerequisites currently missing or stale."""


class DepartureSnapshotPending(DepartureEvidenceUnavailable):
    """Only collector readiness may bring forward the next outbox attempt."""


class DepartureRosterConflict(DepartureEvidenceUnavailable):
    """A fresh family roster still contains the character from the archived departure."""

    def __init__(self, observed_at: int) -> None:
        super().__init__("fresh Majestic roster still includes the departed character")
        self.observed_at = observed_at


class MajesticFamilyDeparture(commands.Cog):
    def __init__(
        self, bot: commands.Bot, settings: Settings, database: Database,
        identities: MemberIdentityStore, history: MajesticHistoryStore, outbox: OutboxService,
        *, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.database = database
        self.identities = identities
        self.history = history
        self.outbox = outbox
        self.timeline = EventTimeline(database)
        self.reviews = DepartureReviewStore(database)
        self.clock = clock

    async def cog_load(self) -> None:
        self.scan.start()

    async def cog_unload(self) -> None:
        self.scan.cancel()

    @tasks.loop(seconds=10)
    async def scan(self) -> None:
        if self.bot.get_guild(self.settings.guild_id) is None:
            return
        try:
            await self.scan_archive()
            await self.wake_confirmed_departures()
        except (PersonalDataError, sqlite3.OperationalError, OSError):
            LOG.warning("GOD Majestic departure scan temporarily blocked", exc_info=True)

    @scan.before_loop
    async def wait_for_discord(self) -> None:
        await self.bot.wait_until_ready()

    async def wake_confirmed_departures(self) -> int:
        """Shorten a collector wait, never a Discord retry or a conflicting-roster watch."""
        path = self.settings.majestic_family_snapshot_path
        if self.settings.shadow_mode or self.settings.majestic_departure_mode != "active" or path is None:
            return 0
        # _safe_error records the exception type. A match affects scheduling only.
        # The normal claim, per-member lock and both _evidence checks still apply.
        waiting = """
            status='pending' AND next_attempt_at > :now AND lock_token IS NULL
            AND topic=:topic AND last_error GLOB 'DepartureSnapshotPending:*'
            AND aggregate_type='majestic_family_departure'
            AND dedupe_key=:topic || ':' || :guild || ':' || aggregate_id
        """
        now = self.clock()
        args = {"topic": MAJESTIC_DEPARTURE_TOPIC, "guild": self.settings.guild_id,
                "now": now.astimezone(UTC).isoformat().replace("+00:00", "Z")}
        if not await self.database.fetchval(f"SELECT 1 FROM outbox WHERE {waiting} LIMIT 1", args):
            return 0
        roster = await asyncio.to_thread(read_current_members, path.with_name(MEMBERS_FILE_NAME))
        if roster["status"] != "ready" or not roster["observed_at"] or not roster["members"]:
            return 0
        observed = datetime.fromisoformat(roster["observed_at"])
        if not timedelta(0) <= now - observed <= SNAPSHOT_STALE_AFTER:
            return 0
        args.update(observed=int(observed.timestamp()), floor=(now - _CHECKPOINT_MAX_AGE).timestamp())
        eligible = waiting + """
            AND EXISTS (
                SELECT 1 FROM majestic_membership_events e
                JOIN majestic_departure_reviews r ON r.guild_id=e.guild_id AND r.user_id=e.user_id
                JOIN majestic_departure_checkpoints d ON d.guild_id=e.guild_id
                JOIN majestic_journal_checkpoints j ON j.section='journal'
                WHERE e.guild_id=:guild AND e.source_ordinal=CAST(outbox.aggregate_id AS INTEGER)
                  AND e.result='pending' AND e.roster_watch_until IS NULL AND e.planned_roles_json IS NULL
                  AND r.source_ordinal=e.source_ordinal AND r.status='departure' AND r.resolved_by IS NOT NULL
                  AND :observed > r.updated_at AND :observed > e.occurred_at+60
                  AND j.status IN ('repeat','new') AND unixepoch(j.checkpoint_observed_at) > e.occurred_at+60
                  AND unixepoch(j.checkpoint_observed_at) >= :floor
                  AND julianday(j.checkpoint_observed_at) <= julianday(:now)
                  AND d.last_ordinal=(SELECT max(ordinal) FROM majestic_history_entries WHERE section='journal')
            )
        """
        if not await self.database.fetchval(f"SELECT 1 FROM outbox WHERE {eligible} LIMIT 1", args):
            return 0
        return await self.database.execute(f"UPDATE outbox SET next_attempt_at=:now WHERE {eligible}", args)

    async def _audit(self, connection, row: Mapping[str, Any], result: str, *, removed: int = 0, blocked: int = 0) -> None:
        successful = result in {"applied", "already_clear", "partial"}
        completed = successful or result in {"other_character_remains", "newer_character_departure"}
        role_count_key = "expected_roles" if result == "audit" else "removed_roles"
        await self.timeline.record(
            guild_id=self.settings.guild_id,
            source="discord",
            source_id=f"majestic-family-departure:{row['source_ordinal']}",
            kind="family_roles_revoked" if successful else "family_departure_review",
            occurred_at=self.clock(),
            subject_user_id=row["user_id"],
            facts={"operation": "majestic_departure", "reason_code": result,
                   role_count_key: removed, "blocked_roles": blocked,
                   "result": "completed" if completed else "uncertain"},
            connection=connection,
        )

    async def _enqueue(self, connection, guild: int, ordinal: int, suffix: str = "") -> None:
        aggregate = str(ordinal)
        await self.outbox.enqueue(
            MAJESTIC_DEPARTURE_TOPIC, "majestic_family_departure", aggregate,
            {"guild_id": guild, "ordinal": ordinal},
            dedupe_key=f"{MAJESTIC_DEPARTURE_TOPIC}:{guild}:{aggregate}{suffix}", connection=connection,
        )

    @staticmethod
    async def _duplicate(connection, guild: int, ordinal: int, static_id: str, action: str, stamp: int) -> bool:
        async with connection.execute(
            """
            SELECT 1 FROM majestic_membership_events p
            WHERE p.guild_id=? AND p.static_id=? AND p.action=? AND p.occurred_at=? AND p.source_ordinal<?
              AND NOT EXISTS(SELECT 1 FROM majestic_membership_events j WHERE j.guild_id=p.guild_id
                AND j.static_id=p.static_id AND j.action='joined' AND j.source_ordinal>p.source_ordinal AND j.source_ordinal<?)
            LIMIT 1
            """, (guild, static_id, action, stamp, ordinal, ordinal),
        ) as cursor:
            return await cursor.fetchone() is not None

    def _watch_deadline(self, now: datetime, occurred: datetime) -> int:
        return int(min(now + _ROSTER_WATCH_WINDOW, occurred + _MAX_AGE).timestamp())

    async def _start_roster_watch(self, row: Mapping[str, Any], occurred: datetime, seen_at: int) -> int:
        now = self.clock()
        deadline = self._watch_deadline(now, occurred)
        async with self.database.transaction() as connection:
            guild, ordinal = self.settings.guild_id, row["source_ordinal"]
            update = await connection.execute(
                "UPDATE majestic_membership_events SET roster_watch_until=?,roster_watch_seen_at=? WHERE guild_id=? AND source_ordinal=? "
                "AND result='pending' AND roster_watch_until IS NULL",
                (deadline, seen_at, guild, ordinal),
            )
            if update.rowcount:
                await self._enqueue(connection, guild, ordinal, ":roster-watch")
                await self.timeline.record(
                    guild_id=guild, source="discord", source_id=f"majestic-family-departure:{ordinal}:roster-watch",
                    kind="family_departure_review", occurred_at=now, subject_user_id=row["user_id"],
                    facts={"operation": "majestic_departure", "reason_code": "roster_wait",
                           "result": "pending", "recheck_until": deadline}, connection=connection,
                )
        return 0

    async def scan_archive(self) -> int:
        if self.settings.shadow_mode or self.settings.majestic_departure_mode == "disabled":
            return 0
        now = self.clock()
        guild = self.settings.guild_id
        positions = await self.database.fetchone(
            """
            SELECT (SELECT max(ordinal) FROM majestic_history_entries WHERE section='journal') AS head,
                   (SELECT last_ordinal FROM majestic_departure_checkpoints WHERE guild_id=?) AS last_ordinal
            """, (guild,),
        )
        if positions["head"] is None or positions["head"] == positions["last_ordinal"]:
            return 0
        async with self.database.transaction() as connection:
            head = await (await connection.execute(
                "SELECT max(ordinal) AS head FROM majestic_history_entries WHERE section='journal'"
            )).fetchone()
            if head is None or head["head"] is None:
                return 0
            previous = await (await connection.execute(
                "SELECT last_ordinal FROM majestic_departure_checkpoints WHERE guild_id=?", (guild,),
            )).fetchone()
            if previous is None:
                await connection.execute("INSERT INTO majestic_departure_checkpoints VALUES (?,?)", (guild, head["head"]))
                return 0
            entries = await self.history.journal_after(connection, previous["last_ordinal"], limit=_ARCHIVE_BATCH)
            for entry in entries:
                source = source_change(entry, source_timezone=self.settings.majestic_collector_timezone)
                if source is None:
                    continue
                user_id = revision = None
                character_set = None
                stored_action = "removed" if source.action == "admin_removed" else source.action
                stamp = int(source.occurred.timestamp())
                if source.action == "joined":
                    result = "recorded"
                elif source.occurred < now - _MAX_AGE:
                    result = "expired"
                elif source.static_id is None:
                    result = "missing_static_id"
                else:
                    identity = await resolve_roster_character(self.identities, guild, source.static_id, connection=connection)
                    if identity is None or not identity.verified:
                        result = "missing_binding"
                    else:
                        user_id, revision = identity.user_id, identity.binding_revision
                        if identity.binding_changed_at >= stamp:
                            result = "binding_newer_than_log"
                        elif await self._duplicate(connection, guild, entry["ordinal"], source.static_id, stored_action, stamp):
                            result = "duplicate"
                        elif await self.identities._legacy_conflict(connection, guild, user_id):
                            result = "legacy_conflict"
                        else:
                            characters = await list_roster_characters(self.identities, guild, user_id, connection=connection)
                            if any(character.static_id == source.static_id for character in characters):
                                result = "pending"
                                character_set = _character_set(characters)
                                if self.settings.majestic_departure_mode == "active":
                                    target = entry.get("target")
                                    name = target.get("name") if isinstance(target, Mapping) else None
                                    await self.reviews.record_journal(
                                        connection, guild_id=guild, user_id=user_id, source=_REVIEW_SOURCE[source.action],
                                        static_id=source.static_id, display_name=name if isinstance(name, str) else None,
                                        ordinal=entry["ordinal"], occurred=source.occurred, now=now,
                                        scope=binding_key(characters),
                                    )
                            else:
                                result = "binding_changed"
                await connection.execute(
                    """
                    INSERT INTO majestic_membership_events(
                        guild_id,source_ordinal,static_id,action,occurred_at,user_id,identity_revision,result,character_set_json
                    ) VALUES (?,?,?,?,?,?,?,?,?)
                    """, (guild, entry["ordinal"], source.static_id, stored_action, stamp, user_id, revision, result,
                          character_set),
                )
                if result == "pending":
                    await self._enqueue(connection, guild, entry["ordinal"])
                elif result not in {"recorded", "expired"}:
                    await self._audit(connection, {"source_ordinal": entry["ordinal"], "user_id": user_id}, result)
            if entries:
                await connection.execute(
                    "UPDATE majestic_departure_checkpoints SET last_ordinal=? WHERE guild_id=?",
                    (entries[-1]["ordinal"], guild),
                )
            return len(entries)

    async def _finish(self, row: Mapping[str, Any], result: str, *, removed: int = 0, blocked: int = 0) -> int:
        async with self.database.transaction() as connection:
            outcome = await connection.execute(
                "UPDATE majestic_membership_events SET result=?, blocked_roles=? "
                "WHERE guild_id=? AND source_ordinal=? AND result='pending'",
                (result, blocked, self.settings.guild_id, row["source_ordinal"]),
            )
            if outcome.rowcount:
                if result in {"applied", "already_clear"} and self.settings.majestic_departure_mode == "active":
                    await record_return_exit(
                        connection, guild_id=self.settings.guild_id, user_id=row["user_id"],
                        source_key=f"majestic-journal:{row['source_ordinal']}",
                        kind="majestic_expulsion" if row["action"] == "removed" else "majestic_departure",
                        exit_at=datetime.fromtimestamp(row["occurred_at"], UTC),
                    )
                    await self.reviews.clear_confirmed_journal_departure(
                        connection, guild_id=self.settings.guild_id, user_id=row["user_id"],
                        occurred_at=row["occurred_at"], checked_at=self.clock(),
                    )
                await self._audit(connection, row, result, removed=removed, blocked=blocked)
        return 0

    async def _other_character_evidence(
        self, connection, row: Mapping[str, Any], characters: tuple[RosterCharacter, ...], *,
        present_ids: set[str], roster_time: datetime, journal_time: datetime, head: int,
    ) -> str | None:
        unconfirmed = False
        newer_departure = False
        for character in characters:
            async with connection.execute(
                """
                SELECT source_ordinal,action,occurred_at,result FROM majestic_membership_events
                WHERE guild_id=? AND static_id=? AND source_ordinal<=? AND occurred_at>?
                  AND result!='duplicate'
                ORDER BY source_ordinal DESC LIMIT 1
                """,
                (character.guild_id, character.static_id, head, character.binding_changed_at),
            ) as cursor:
                latest = await cursor.fetchone()
            if character.static_id == row["static_id"]:
                if latest is not None and latest["source_ordinal"] > row["source_ordinal"]:
                    newer_departure = True
                continue
            present = character.static_id in present_ids
            if latest is None:
                if present:
                    return "other_character_remains"
                unconfirmed = True
                continue
            minute_end = datetime.fromtimestamp(latest["occurred_at"], UTC) + timedelta(minutes=1)
            if minute_end >= min(roster_time, journal_time):
                unconfirmed = True
                continue
            joined = latest["action"] == "joined"
            if present and joined and latest["result"] == "recorded":
                return "other_character_remains"
            if present or joined:
                unconfirmed = True
            elif latest["source_ordinal"] > row["source_ordinal"]:
                newer_departure = True
        if unconfirmed:
            raise DepartureEvidenceUnavailable("another approved character has unconfirmed membership")
        return "newer_character_departure" if newer_departure else None

    async def _evidence(
        self, row: Mapping[str, Any], occurred: datetime, *, current_family_role: bool = False,
        discord_fetch_started_at: datetime | None = None, verified_joined_at: datetime | None = None,
    ) -> str | None:
        minute_end = occurred + timedelta(minutes=1)
        path = self.settings.majestic_family_snapshot_path
        if path is None:
            raise DepartureEvidenceUnavailable("family roster source is not configured")
        roster = await asyncio.to_thread(read_current_members, path.with_name(MEMBERS_FILE_NAME))
        if roster["status"] != "ready" or not roster["observed_at"] or not roster["members"]:
            raise DepartureSnapshotPending("family roster needs a complete confirmation")
        observed_at = datetime.fromisoformat(roster["observed_at"])
        if observed_at <= minute_end:
            raise DepartureSnapshotPending("family roster predates the event")
        guild = self.settings.guild_id
        present_ids = {static_id for value in roster["members"]
                       if (static_id := normalize_static_id(value["static_id"])) is not None}
        transaction = self.database.transaction() if verified_joined_at is not None else self.database.read_transaction()
        async with transaction as connection:
            evidence = await (await connection.execute(
                """
                SELECT c.status, c.checkpoint_observed_at, d.last_ordinal,
                    (SELECT max(ordinal) FROM majestic_history_entries WHERE section='journal') AS head,
                    EXISTS(SELECT 1 FROM majestic_membership_events WHERE guild_id=d.guild_id
                        AND static_id=? AND source_ordinal>? AND action='joined') AS newer_join,
                    CASE WHEN ? THEN
                        (SELECT assigned_at FROM family_member_observations
                         WHERE user_id=? AND (? OR has_family_role=1))
                    END AS role_assigned_at
                FROM majestic_departure_checkpoints AS d CROSS JOIN majestic_journal_checkpoints AS c
                WHERE d.guild_id=? AND c.section='journal'
                """, (row["static_id"], row["source_ordinal"], discord_fetch_started_at is not None,
                      row["user_id"], current_family_role, guild),
            )).fetchone()
            # Without FQ in the REST snapshot, only a live assignment observed since that request can supersede it.
            assignment_floor = None if current_family_role else discord_fetch_started_at
            if evidence is not None and self._newer_family_role_assignment(
                evidence["role_assigned_at"], occurred, not_before=assignment_floor,
            ):
                return "new_discord_family_role"
            if evidence is None or evidence["status"] not in {"repeat", "new"} or not evidence["checkpoint_observed_at"]:
                raise DepartureSnapshotPending("family journal is not continuous")
            journal_time = datetime.fromisoformat(evidence["checkpoint_observed_at"])
            if not minute_end < journal_time or not timedelta(0) <= self.clock() - journal_time <= _CHECKPOINT_MAX_AGE:
                raise DepartureSnapshotPending("family journal needs a newer confirmation")
            if evidence["last_ordinal"] != evidence["head"]:
                raise DepartureSnapshotPending("family journal has unprocessed events")
            if evidence["newer_join"]:
                return "newer_join_event"
            identity = await resolve_roster_character(self.identities, guild, row["static_id"], connection=connection)
            if (identity is None or identity.user_id != row["user_id"]
                    or identity.binding_revision != row["identity_revision"]
                    or identity.binding_changed_at >= row["occurred_at"]):
                return "binding_changed"
            if await self.identities._legacy_conflict(connection, guild, identity.user_id):
                return "legacy_conflict"
            characters = await list_roster_characters(self.identities, guild, row["user_id"], connection=connection)
            character_set = _character_set(characters)
            if (character_set != row["character_set_json"]
                    or not any(character.static_id == row["static_id"] for character in characters)):
                return "binding_changed"
            if character_set is not None:
                result = await self._other_character_evidence(
                    connection, row, characters, present_ids=present_ids,
                    roster_time=observed_at, journal_time=journal_time, head=evidence["head"],
                )
                if result is not None:
                    return result
            if await has_pending_roster_approval(connection, guild_id=guild, user_id=identity.user_id):
                raise DepartureEvidenceUnavailable("a character approval is in progress")
            try:
                accepted_grace_until = await application_grace_deadline(connection, identity.user_id)
            except ValueError as exc:
                raise DepartureEvidenceUnavailable("accepted application time is unconfirmed") from exc
            if accepted_grace_until is not None and (
                self.clock() < accepted_grace_until or observed_at <= accepted_grace_until
            ):
                return "recent_accepted_grace"
            scope = binding_key(characters)
            if self.settings.majestic_departure_mode == "active" and not await self.reviews.permits_journal_removal(
                connection, guild_id=guild, user_id=row["user_id"], scope=scope,
                occurred_at=row["occurred_at"], roster_at=observed_at,
            ):
                return "departure_review_required"
            now = self.clock()
            deadline = row["roster_watch_until"]
            if deadline is not None and now.timestamp() >= deadline:
                return "roster_unconfirmed"
            if not timedelta(0) <= now - observed_at <= SNAPSHOT_STALE_AFTER:
                raise DepartureSnapshotPending("family roster needs a fresh confirmation")
            seen_at = int(observed_at.timestamp() * 1000)
            if row["static_id"] in present_ids:
                raise DepartureRosterConflict(seen_at)
            if row["roster_watch_seen_at"] is not None and seen_at <= row["roster_watch_seen_at"]:
                raise DepartureEvidenceUnavailable("family roster does not supersede the conflicting observation")
            if verified_joined_at is not None and not await self.reviews.permits_journal_removal(
                connection, guild_id=guild, user_id=row["user_id"], scope=scope,
                occurred_at=row["occurred_at"], roster_at=observed_at, verified_joined_at=verified_joined_at,
            ):
                return "new_discord_membership"
        return None

    async def _has_newer_discord_family_role(self, member: discord.Member, occurred: datetime) -> bool:
        if not any(role.id == self.settings.member_role_id for role in member.roles):
            return False
        observed = await self.database.fetchval(
            "SELECT assigned_at FROM family_member_observations WHERE user_id=?", (member.id,),
        )
        return self._newer_family_role_assignment(observed, occurred)

    def _newer_family_role_assignment(
        self, observed: object, occurred: datetime, *, not_before: datetime | None = None,
    ) -> bool:
        if not isinstance(observed, str):
            return False
        try:
            assigned_at = datetime.fromisoformat(observed)
        except ValueError:
            return False
        # The Majestic journal supplies only minute precision. A cached role alone proves no assignment time.
        earliest = occurred + timedelta(minutes=1)
        if not_before is not None:
            earliest = max(earliest, not_before)
        return assigned_at.utcoffset() is not None and earliest <= assigned_at <= self.clock()

    async def _apply(self, guild: discord.Guild, row: Mapping[str, Any], occurred: datetime) -> int:
        if (issue := await self._evidence(row, occurred)) is not None:
            return await self._finish(row, issue)
        read_started_at = self.clock()
        try:
            member = await guild.fetch_member(row["user_id"])
        except discord.NotFound as error:
            if error.code != 10007:  # Unknown Member
                raise
            return await self._finish(row, "already_clear")
        if member.id != row["user_id"] or member.guild.id != guild.id or guild.owner_id is None:
            raise DepartureEvidenceUnavailable("Discord member verification is unavailable")
        owner = self.settings.majestic_recovery_owner_id
        if member.bot or member.id in {guild.owner_id, owner, *self.settings.superadmin_user_ids}:
            return await self._finish(row, "protected_account")
        if member.joined_at is None or member.joined_at > occurred:
            return await self._finish(row, "new_discord_membership")
        if await self._has_newer_discord_family_role(member, occurred):
            return await self._finish(row, "new_discord_family_role")
        family_role_ids = self.settings.majestic_removable_family_role_ids
        current = [role for role in member.roles if role.id in family_role_ids]
        saved_plan = row["planned_roles_json"]
        planned = set(json.loads(saved_plan)) & family_role_ids if saved_plan is not None else None
        observe_voice_role = getattr(self.bot, "observe_voice_family_role", None)
        if not current:
            if self.settings.majestic_departure_mode == "active" and observe_voice_role is not None:
                await observe_voice_role(member, now=self.clock(), request_started_at=read_started_at)
            if planned:
                await record_access_change(self.database, guild.id, member.id)
                return await self._finish(row, "applied", removed=len(planned))
            return await self._finish(row, "already_clear")
        if guild.me is None:
            raise DepartureEvidenceUnavailable("Discord bot member not cached yet")
        bot_member = await guild.fetch_member(guild.me.id)
        if not bot_member.guild_permissions.manage_roles or member.top_role >= bot_member.top_role:
            return await self._finish(row, "discord_hierarchy", blocked=len(current))
        removable = [role for role in current if not role.managed and role < bot_member.top_role]
        blocked = len(current) - len(removable)
        if self.settings.majestic_departure_mode == "audit":
            return await self._finish(row, "audit" if removable else "discord_hierarchy",
                                      removed=len(removable), blocked=blocked)
        if not removable and not planned:
            return await self._finish(row, "discord_hierarchy", blocked=blocked)
        if planned is None:
            planned = {role.id for role in removable}
            update = await self.database.execute(
                "UPDATE majestic_membership_events SET planned_roles_json=?, blocked_roles=? "
                "WHERE guild_id=? AND source_ordinal=? AND result='pending' AND planned_roles_json IS NULL",
                (json.dumps(sorted(planned)), blocked, guild.id, row["source_ordinal"]),
            )
            if update != 1:
                raise DepartureEvidenceUnavailable("Discord role plan changed")
        elif any(role.id not in planned for role in removable):
            return await self._finish(row, "discord_roles_changed", blocked=blocked)

        discord_fetch_started_at = self.clock()
        latest = await guild.fetch_member(member.id)
        latest_ids = {role.id for role in latest.roles if role.id in family_role_ids}
        if (latest.id != member.id or latest.guild.id != guild.id or latest.joined_at != member.joined_at
                or latest_ids - {role.id for role in current}):
            return await self._finish(row, "discord_roles_changed", blocked=blocked)
        if latest.top_role >= bot_member.top_role:
            return await self._finish(row, "discord_hierarchy", blocked=len(latest_ids))
        if (issue := await self._evidence(
            row, occurred, current_family_role=self.settings.member_role_id in latest_ids,
            discord_fetch_started_at=discord_fetch_started_at, verified_joined_at=latest.joined_at,
        )) is not None:
            return await self._finish(row, issue)
        candidates = [role for role in removable if role.id in planned and role.id in latest_ids]
        joined_at = latest.joined_at
        if candidates:
            await member.remove_roles(*candidates, reason=f"GOD · Majestic departure #{row['source_ordinal']}", atomic=True)
        read_started_at = self.clock()
        readback = await guild.fetch_member(member.id)
        if readback.id != member.id or readback.guild.id != guild.id:
            raise DepartureEvidenceUnavailable("Discord role removal could not be verified for this member")
        if readback.joined_at != joined_at:
            return await self._finish(row, "new_discord_membership")
        remaining = {role.id for role in readback.roles if role.id in family_role_ids}
        if observe_voice_role is not None:
            await observe_voice_role(readback, now=self.clock(), request_started_at=read_started_at)
        if planned & remaining:
            raise DepartureEvidenceUnavailable("Discord still reports roles scheduled for removal")
        await record_access_change(self.database, guild.id, member.id)
        if remaining - latest_ids:
            return await self._finish(row, "discord_roles_changed", removed=len(planned), blocked=len(remaining))
        return await self._finish(row, "partial" if remaining else "applied", removed=len(planned), blocked=len(remaining))

    async def deliver_queued(self, guild: discord.Guild, payload: Mapping[str, Any], *, attempts: int) -> int:
        ordinal = payload.get("ordinal")
        if guild.id != self.settings.guild_id or payload.get("guild_id") != guild.id or type(ordinal) is not int:
            raise ValueError("invalid GOD Majestic departure scope")
        query = "SELECT * FROM majestic_membership_events WHERE guild_id=? AND source_ordinal=?"
        row = await self.database.fetchone(query, (guild.id, ordinal))
        if row is None or row["result"] != "pending" or row["action"] == "joined":
            return 0
        if self.settings.shadow_mode or self.settings.majestic_departure_mode not in {"active", "audit"}:
            return await self._finish(row, "disabled")
        user_id = row["user_id"]
        if type(user_id) is not int or user_id <= 0:
            return await self._finish(row, "binding_changed")
        guest = self.bot.get_cog("GuestNicknameCog") if self.bot is not None else None
        lock = guest._lock(user_id) if isinstance(guest, GuestNicknameCog) else nullcontext()
        try:
            # Recheck departure evidence inside the same lock used for family grants and roster reconciliation.
            async with asyncio.timeout(40), lock:
                current = await self.database.fetchone(query, (guild.id, ordinal))
                if current is None or current["result"] != "pending" or current["action"] == "joined":
                    return 0
                if current["user_id"] != user_id:
                    raise DepartureEvidenceUnavailable("departure account changed before role reconciliation")
                row = current
                occurred = datetime.fromtimestamp(row["occurred_at"], UTC)
                if occurred < self.clock() - _MAX_AGE:
                    return await self._finish(row, "expired")
                deadline = row["roster_watch_until"]
                if deadline is not None and self.clock().timestamp() >= deadline:
                    return await self._finish(row, "roster_unconfirmed", blocked=row["blocked_roles"])
                return await self._apply(guild, row, occurred)
        except DepartureRosterConflict as exc:
            if deadline is None:
                return await self._start_roster_watch(row, occurred, exc.observed_at)
            if attempts < _LAST_OUTBOX_ATTEMPT:
                if row["roster_watch_seen_at"] is None or row["roster_watch_seen_at"] < exc.observed_at:
                    await self.database.execute(
                        "UPDATE majestic_membership_events SET roster_watch_seen_at=? WHERE guild_id=? AND source_ordinal=? "
                        "AND result='pending' AND coalesce(roster_watch_seen_at,0)<?",
                        (exc.observed_at, guild.id, ordinal, exc.observed_at),
                    )
                raise
            return await self._finish(row, "roster_unconfirmed", blocked=row["blocked_roles"])
        except (DepartureEvidenceUnavailable, discord.HTTPException, TimeoutError) as exc:
            if attempts < _LAST_OUTBOX_ATTEMPT:
                raise
            LOG.warning("GOD Majestic departure needs review for archive entry %d: %s", ordinal, type(exc).__name__)
            return await self._finish(row, "verification_failed", blocked=row["blocked_roles"])
