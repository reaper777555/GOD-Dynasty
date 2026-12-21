"""Verify the live Majestic evidence required for a manual roster link."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta

from .config import Settings
from .db import Database
from .majestic_departure import FamilyChange, source_change
from .majestic_family import SNAPSHOT_STALE_AFTER, VERIFIED_COLLECTOR_TIMEZONE, read_current_snapshot
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .majestic_window import VISIBLE_WINDOW_SIZE, reconcile_journal_window
from .member_identity import normalize_static_id


class RosterLinkEvidenceUnavailable(RuntimeError):
    """The collector or departure ledger must advance before a link can be checked."""


class RosterSnapshotPending(RosterLinkEvidenceUnavailable):
    """A later normal capture or completed import can supply the missing evidence."""


class RosterLinkConflict(ValueError):
    """Verified evidence currently excludes this character from linking."""


def _fresh_observation(value: object, *, now: datetime) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        observed = datetime.fromisoformat(value)
        if observed.tzinfo is not None and now - SNAPSHOT_STALE_AFTER <= observed <= now + timedelta(seconds=30):
            return observed
    except (ValueError, OverflowError):
        pass
    return None


def _awaiting_capture(status: object, stamp: object, now: datetime) -> bool:
    if status in {"stale", "awaiting_capture"}:
        return True
    # The envelope's last section can still be fresh after its journal section ages out.
    if status != "ready" or not isinstance(stamp, str):
        return False
    try:
        observed = datetime.fromisoformat(stamp)
        return observed.tzinfo is not None and observed < now - SNAPSHOT_STALE_AFTER
    except (ValueError, OverflowError):
        return False


async def _processed_membership(
    database: Database, *, guild_id: int, static_id: str, observed_at: str,
) -> tuple[int, tuple[int, FamilyChange] | None]:
    try:
        async with database.read_transaction() as connection:
            async with connection.execute(
                """
                SELECT c.status,c.checkpoint_observed_at,c.last_observed_at,d.last_ordinal,
                    (SELECT max(ordinal) FROM majestic_history_entries WHERE section='journal') AS head
                FROM majestic_journal_checkpoints AS c CROSS JOIN majestic_departure_checkpoints AS d
                WHERE c.section='journal' AND d.guild_id=?
                """,
                (guild_id,),
            ) as cursor:
                checkpoint = await cursor.fetchone()
            if checkpoint is None or checkpoint["status"] not in {"baseline", "new", "repeat"}:
                raise RosterLinkEvidenceUnavailable("Журнал Majestic ещё не подтвердил текущую выгрузку.")
            if checkpoint["checkpoint_observed_at"] != observed_at or checkpoint["last_observed_at"] != observed_at:
                raise RosterSnapshotPending("Журнал Majestic ещё не подтвердил текущую выгрузку.")
            head = checkpoint["head"]
            if type(head) is int and type(checkpoint["last_ordinal"]) is int and checkpoint["last_ordinal"] < head:
                raise RosterSnapshotPending("Последние события состава Majestic ещё обрабатываются.")
            if type(head) is not int or checkpoint["last_ordinal"] != head:
                raise RosterLinkEvidenceUnavailable("Последние события состава Majestic ещё обрабатываются.")
            async with connection.execute(
                """SELECT source_ordinal,action,occurred_at,result FROM majestic_membership_events
                   WHERE guild_id=? AND static_id=? ORDER BY source_ordinal DESC LIMIT 1""",
                (guild_id, static_id),
            ) as cursor:
                latest = await cursor.fetchone()
    except sqlite3.Error as error:
        raise RosterLinkEvidenceUnavailable("Проверка журнала Majestic временно недоступна.") from error
    if latest is None:
        return head, None
    ordinal, action, occurrence, result = latest
    if type(ordinal) is not int or ordinal > head or (action == "joined" and result != "recorded"):
        raise RosterLinkEvidenceUnavailable("Последнее событие состава Majestic требует повторной сверки.")
    try:
        occurred = datetime.fromtimestamp(occurrence, tz=UTC)
    except (ValueError, OverflowError, OSError, TypeError) as error:
        raise RosterLinkEvidenceUnavailable("Время последнего события состава Majestic не подтверждено.") from error
    return head, (ordinal, FamilyChange(action, static_id, occurred))


async def require_roster_character(database: Database, settings: Settings, static_id: str) -> str:
    """Return the full game name when live roster and processed journal evidence agree."""
    name, _ = await read_roster_evidence(database, settings, static_id)
    assert name is not None
    return name


async def read_roster_evidence(
    database: Database, settings: Settings, static_id: str, *, manual_application_at: int | None = None,
) -> tuple[str | None, int]:
    """Only a manual admission can review absence after a departure predating the application."""
    canonical = normalize_static_id(static_id)
    if canonical is None:
        raise RosterLinkConflict("Укажите корректный Static ID.")
    path = settings.majestic_family_snapshot_path
    if path is None or settings.majestic_collector_timezone != VERIFIED_COLLECTOR_TIMEZONE:
        raise RosterLinkEvidenceUnavailable("Подтверждённый источник состава Majestic недоступен.")
    roster, journal = await asyncio.gather(
        asyncio.to_thread(read_current_members, path.with_name(MEMBERS_FILE_NAME)),
        asyncio.to_thread(read_current_snapshot, path),
    )
    now = datetime.now(UTC)
    roster_time = _fresh_observation(roster.get("observed_at"), now=now)
    if roster_time is None and _awaiting_capture(roster.get("status"), roster.get("observed_at"), now):
        raise RosterSnapshotPending("Дождитесь свежей полной выгрузки состава Majestic.")
    if roster.get("status") != "ready" or roster_time is None:
        raise RosterLinkEvidenceUnavailable("Дождитесь свежей полной выгрузки состава Majestic.")
    matches = [member["name"] for member in roster["members"] if member["static_id"] == canonical]
    if not matches and manual_application_at is None:
        raise RosterLinkConflict("В текущем составе Majestic нет этого Static ID.")
    if len(matches) > 1:
        raise RosterLinkEvidenceUnavailable("Этот Static ID неоднозначен в выгрузке состава Majestic.")

    current = journal.get("sections", {}).get("journal", {})
    observed_at = current.get("observed_at")
    journal_time = _fresh_observation(observed_at, now=now)
    entries = current.get("entries", [])
    if journal_time is None and _awaiting_capture(journal.get("status"), observed_at, now):
        raise RosterSnapshotPending("Дождитесь свежей полной выгрузки журнала Majestic.")
    if (journal.get("status") != "ready" or journal_time is None
            or reconcile_journal_window(None, entries, section="journal").status != "baseline"
            or (current.get("load_more_available") and len(entries) != VISIBLE_WINDOW_SIZE)):
        raise RosterLinkEvidenceUnavailable("Дождитесь свежей полной выгрузки журнала Majestic.")
    head, latest = await _processed_membership(database, guild_id=settings.guild_id, static_id=canonical,
                                               observed_at=observed_at)
    for offset, entry in enumerate(entries):
        event = source_change(entry, source_timezone=settings.majestic_collector_timezone)
        if event is None or event.static_id != canonical:
            continue
        visible = (head - offset, event)
        if latest is None or visible[0] > latest[0]:
            latest = visible
        elif visible[0] == latest[0] and visible[1] != latest[1]:
            raise RosterLinkEvidenceUnavailable("Выгрузка Majestic расходится с обработанным журналом.")
        break
    if latest is not None:
        event = latest[1]
        if event.occurred > journal_time:
            raise RosterLinkEvidenceUnavailable("Время последнего события состава Majestic не подтверждено.")
        if not matches:
            if event.action not in {"left", "removed"}:
                raise RosterSnapshotPending("Состав Majestic ещё не подтвердил последнее вступление.")
            if manual_application_at is not None and event.occurred.timestamp() < manual_application_at:
                return None, head
        if event.action in {"left", "removed"}:
            raise RosterLinkConflict("Журнал Majestic подтверждает выход этого персонажа из семьи.")
        if roster_time <= event.occurred + timedelta(minutes=1):
            raise RosterSnapshotPending("Состав Majestic ещё не подтвердил повторное вступление.")
    return (matches[0] if matches else None), head
