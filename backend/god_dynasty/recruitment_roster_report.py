"""Read confirmed roster and journal evidence for the private recruitment report."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from .config import Settings
from .db import Database
from .majestic_departure import source_change
from .majestic_family import SNAPSHOT_STALE_AFTER, VERIFIED_COLLECTOR_TIMEZONE, majestic_occurrence_utc
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .majestic_history import MajesticHistoryStore
from .majestic_roster import enrich_roster
from .security import PersonalDataCipher, PersonalDataError

if TYPE_CHECKING:
    from .web import DiscordGuildMember


LOG = logging.getLogger(__name__)
_JOURNAL_BATCH = 250
_JOURNAL_MAX_BATCHES = 16
_CONFIRMED_CHECKPOINTS = {"baseline", "repeat", "new"}
RosterStatus = Literal["ready", "stale", "awaiting_capture", "unavailable"]
JournalStatus = Literal["complete", "partial", "unavailable"]


@dataclass(frozen=True, slots=True)
class RosterIssue:
    name: str
    static_id: str


@dataclass(frozen=True, slots=True)
class RecruitmentRosterReport:
    roster_status: RosterStatus
    roster_observed_at: datetime | None
    roster_total: int | None
    active_count: int | None
    discord_checked: bool
    discord_unknown_count: int
    unlinked: tuple[RosterIssue, ...]
    outside_server: tuple[RosterIssue, ...]
    without_role: tuple[RosterIssue, ...]
    conflicts: tuple[RosterIssue, ...]
    journal_status: JournalStatus
    journal_observed_at: datetime | None
    joined_count: int
    left_count: int
    unattributed_count: int
    joined: tuple[RosterIssue, ...]
    left: tuple[RosterIssue, ...]


@dataclass(frozen=True, slots=True)
class _JournalActivity:
    status: JournalStatus = "unavailable"
    observed_at: datetime | None = None
    joined: tuple[RosterIssue, ...] = ()
    left: tuple[RosterIssue, ...] = ()
    joined_without_static: int = 0
    left_without_static: int = 0


async def read_recruitment_roster_state(
    database: Database, settings: Settings, *, now: datetime,
    discord_members: Mapping[str, DiscordGuildMember] | None,
) -> tuple[RosterStatus, datetime | None, list[dict], list[dict]]:
    source = settings.majestic_family_snapshot_path
    capture = await asyncio.to_thread(read_current_members, source.with_name(MEMBERS_FILE_NAME)) if source else {
        "status": "awaiting_capture", "observed_at": None, "members": [],
    }
    roster_status: RosterStatus = capture["status"]
    roster_observed_at = datetime.fromisoformat(capture["observed_at"]).astimezone(UTC) if capture["observed_at"] else None
    if roster_status == "ready" and (roster_observed_at is None or
            not timedelta(0) <= now - roster_observed_at <= SNAPSHOT_STALE_AFTER):
        roster_status = "stale"
    members = await enrich_roster(
        database, settings, capture, leadership=True, discord_members=discord_members, status_only=True,
    ) if roster_status == "ready" else []
    return roster_status, roster_observed_at, capture["members"], members


async def read_recruitment_roster_report(
    database: Database, settings: Settings, *, start: datetime, end: datetime, now: datetime,
    discord_members: Mapping[str, DiscordGuildMember] | None,
) -> RecruitmentRosterReport:
    roster_status, roster_observed_at, captured, members = await read_recruitment_roster_state(
        database, settings, now=now, discord_members=discord_members,
    )
    roster_total = len(captured) if roster_status in {"ready", "stale"} else None
    discord_checked = roster_status == "ready" and discord_members is not None
    groups: dict[str, list[RosterIssue]] = defaultdict(list)
    for member in sorted(members, key=lambda member: (member["name"].casefold(), int(member["static_id"]))):
        groups[member.get("discord_link_status", "unavailable")].append(RosterIssue(member["name"], member["static_id"]))
    names = {member["static_id"]: member["name"] for member in captured}
    activity = await _read_journal_activity(database, settings, names, start=start, end=end, now=now)
    return RecruitmentRosterReport(
        roster_status=roster_status,
        roster_observed_at=roster_observed_at,
        roster_total=roster_total,
        active_count=len(groups["active"]) if discord_checked else None,
        discord_checked=discord_checked,
        discord_unknown_count=len(groups["unavailable"]),
        unlinked=tuple(groups["unlinked"]),
        outside_server=tuple(groups["outside_server"]),
        without_role=tuple(groups["without_role"]),
        conflicts=tuple(groups["conflict"]),
        journal_status=activity.status,
        journal_observed_at=activity.observed_at,
        joined_count=len(activity.joined) + activity.joined_without_static,
        left_count=len(activity.left) + activity.left_without_static,
        unattributed_count=activity.joined_without_static + activity.left_without_static,
        joined=activity.joined,
        left=activity.left,
    )


async def _read_journal_activity(
    database: Database, settings: Settings, roster_names: Mapping[str, str], *,
    start: datetime, end: datetime, now: datetime,
) -> _JournalActivity:
    source_timezone = settings.majestic_collector_timezone
    if source_timezone != VERIFIED_COLLECTOR_TIMEZONE:
        return _JournalActivity()
    history = MajesticHistoryStore(database, PersonalDataCipher(settings.pii_encryption_key))
    joined: list[RosterIssue] = []
    left: list[RosterIssue] = []
    joined_without_static = left_without_static = 0
    verified_rows = 0
    continuous = True
    start_covered = False
    previous_occurrence = None
    async with database.read_transaction() as connection:
        async with connection.execute(
            """SELECT c.status, c.last_observed_at, c.checkpoint_observed_at, s.oldest_confirmed,
                      (SELECT min(ordinal) FROM majestic_history_entries WHERE section='journal') AS oldest,
                      (SELECT max(ordinal) FROM majestic_history_entries WHERE section='journal') AS newest
               FROM majestic_journal_checkpoints c
               LEFT JOIN majestic_history_sections s USING(section)
               WHERE c.section='journal'""",
        ) as cursor:
            checkpoint = await cursor.fetchone()
        if checkpoint is None or checkpoint["checkpoint_observed_at"] is None:
            return _JournalActivity()
        observed_at = datetime.fromisoformat(checkpoint["checkpoint_observed_at"])
        if not observed_at.tzinfo or observed_at > now + timedelta(seconds=30) or checkpoint["oldest"] is None:
            return _JournalActivity()
        oldest = checkpoint["oldest"]
        newest = expected_ordinal = checkpoint["newest"]
        for _ in range(_JOURNAL_MAX_BATCHES):
            first = max(oldest, newest - _JOURNAL_BATCH + 1)
            try:
                page = await history.journal_after(connection, first - 1, limit=_JOURNAL_BATCH)
            except PersonalDataError:
                LOG.warning("Majestic journal integrity verification failed for the recruitment report")
                continuous = False
                break
            for entry in reversed(page):
                if entry["ordinal"] > newest:
                    continue
                occurrence = majestic_occurrence_utc(entry["occurred_local"], source_timezone=source_timezone)
                if (entry["ordinal"] != expected_ordinal or occurrence is None
                        or previous_occurrence is not None and occurrence > previous_occurrence):
                    continuous = False
                expected_ordinal = entry["ordinal"] - 1
                if occurrence is None:
                    continue
                verified_rows += 1
                if occurrence < start:
                    start_covered = True
                    break
                previous_occurrence = occurrence
                if occurrence >= end:
                    continue
                change = source_change(entry, source_timezone=source_timezone)
                if change is None:
                    continue
                is_join = change.action == "joined"
                if change.static_id is None:
                    if is_join:
                        joined_without_static += 1
                    else:
                        left_without_static += 1
                    continue
                name = entry.get("target", {}).get("name") or roster_names.get(change.static_id) or "Ник не указан"
                (joined if is_join else left).append(RosterIssue(name, change.static_id))
            if start_covered:
                break
            if first == oldest:
                start_covered = bool(checkpoint["oldest_confirmed"]) and expected_ordinal == oldest - 1
                break
            newest = first - 1
    status: JournalStatus = "unavailable"
    if verified_rows:
        current_head = checkpoint["status"] in _CONFIRMED_CHECKPOINTS and (
            checkpoint["checkpoint_observed_at"] == checkpoint["last_observed_at"]
        )
        status = "complete" if continuous and start_covered and current_head and observed_at >= end else "partial"
    return _JournalActivity(
        status, observed_at, tuple(joined), tuple(left), joined_without_static, left_without_static,
    )
