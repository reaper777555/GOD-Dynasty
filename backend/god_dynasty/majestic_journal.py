"""Store verified captures of the authorized Majestic family journals."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

import aiosqlite

from .db import Database
from .majestic_bonus import money_bonus_key
from .majestic_family import JOURNAL_PARTICIPANTS, InvalidMajesticSnapshot, validated_history_chunk, validated_snapshot
from .majestic_history import MajesticHistoryStore
from .majestic_window import (
    VISIBLE_WINDOW_SIZE,
    JournalEntry,
    JournalSection,
    WindowStatus,
    journal_entries_match,
    reconcile_journal_window,
)
from .outbox import MAJESTIC_EVENT_TOPIC, OutboxService
from .security import PersonalDataCipher, PersonalDataError


JOURNALS: tuple[JournalSection, ...] = ("journal", "money")
_DELIVERY_MONEY_SCAN_LIMIT = 100
_MAX_REPAIR_CHUNKS = 20
_REPAIR_HEAD_MISMATCH = "journal repair head does not match the fresh capture"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _same_repair_rows(
    known: Sequence[JournalEntry], observed: Sequence[JournalEntry], section: JournalSection,
) -> bool:
    return len(known) == len(observed) and all(
        journal_entries_match(before, after, section=section)
        and all(role not in before or role in after for role in JOURNAL_PARTICIPANTS)
        for before, after in zip(known, observed, strict=True)
    )


def _recent_repair_entries(chunks: Sequence[object], now: datetime) -> tuple[JournalSection, list[JournalEntry]]:
    if not 1 <= len(chunks) <= _MAX_REPAIR_CHUNKS:
        raise InvalidMajesticSnapshot("invalid number of journal repair chunks")
    section = None
    job = None
    seen_at = None
    load_more = True
    entries: list[JournalEntry] = []
    for depth, raw in enumerate(chunks):
        chunk = validated_history_chunk(raw, now=now)
        capture = chunk["capture"]
        data = capture["data"]
        if depth == 0:
            section = capture["section"]
            job = chunk["job_id"]
        observed_at = datetime.fromisoformat(capture["observed_at"])
        if (chunk["depth"] != depth or chunk["job_id"] != job or capture["section"] != section
                or not load_more or (seen_at is not None and observed_at < seen_at)):
            raise InvalidMajesticSnapshot("journal repair chunks do not form one observation chain")
        seen_at = observed_at
        load_more = data["load_more_available"]
        page = data["entries"]
        first, last = page[0]["position"], page[-1]["position"]
        growth = last - len(entries)
        if (not 0 < growth <= VISIBLE_WINDOW_SIZE or (load_more and growth != VISIBLE_WINDOW_SIZE)
                or len(page) > VISIBLE_WINDOW_SIZE * 2):
            raise InvalidMajesticSnapshot("journal repair page growth is invalid")
        if depth == 0:
            if first != 1 or len(page) != VISIBLE_WINDOW_SIZE:
                raise InvalidMajesticSnapshot("journal repair must start at a complete visible head")
            entries.extend(page)
            continue
        overlap = len(entries) - first + 1
        if overlap < VISIBLE_WINDOW_SIZE or not _same_repair_rows(entries[first - 1:], page[:overlap], section):
            raise InvalidMajesticSnapshot("journal repair pages have no verified overlap")
        entries.extend(page[overlap:])
    return section, entries


@dataclass(frozen=True, slots=True)
class JournalCaptureResult:
    status: WindowStatus | Literal["ignored"]
    event_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class JournalCheckpoint:
    status: WindowStatus
    last_observed_at: str
    checkpoint_observed_at: str | None
    last_gap_at: str | None


@dataclass(frozen=True, slots=True)
class MajesticJournalEvent:
    event_id: str
    section: JournalSection
    observed_at: str
    capture_ordinal: int
    entry: JournalEntry = field(repr=False)


class MajesticJournalStore:
    def __init__(
        self,
        database: Database,
        cipher: PersonalDataCipher,
        *,
        clock: Callable[[], datetime] = _utc_now,
        outbox: OutboxService | None = None,
        destination: tuple[int, int] | None = None,
    ) -> None:
        if destination is not None and (
            outbox is None or not isinstance(destination, tuple) or len(destination) != 2
            or not all(type(identifier) is int and 0 < identifier < (1 << 64) for identifier in destination)
        ):
            raise ValueError("journal delivery needs an outbox and a Discord guild and channel")
        self.database = database
        self.cipher = cipher
        self.clock = clock
        self._history = MajesticHistoryStore(database, cipher)
        self._outbox = outbox
        self._destination = destination

    async def ingest_snapshot(self, payload: dict[str, Any]) -> dict[JournalSection, JournalCaptureResult]:
        """Apply both journals from one fresh, source-bound capture cycle."""
        snapshot = validated_snapshot(payload, now=self.clock())
        if snapshot["status"] != "ready":
            raise InvalidMajesticSnapshot("journal capture is stale")
        stamps = {
            capture["section"]: datetime.fromisoformat(capture["observed_at"]).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            for capture in payload["captures"]
        }
        results: dict[JournalSection, JournalCaptureResult] = {}
        async with self.database.transaction() as connection:
            for section in JOURNALS:
                journal = snapshot["sections"][section]
                results[section] = await self._apply(
                    connection,
                    section,
                    stamps[section],
                    journal["entries"],
                    load_more=journal["load_more_available"],
                )
        return results

    async def checkpoint(self, section: JournalSection) -> JournalCheckpoint | None:
        row = await self.database.fetchone(
            """
            SELECT status, last_observed_at, checkpoint_observed_at, last_gap_at
            FROM majestic_journal_checkpoints WHERE section = ?
            """,
            (section,),
        )
        return JournalCheckpoint(**dict(row)) if row is not None else None

    async def repair_live_window(self, history_chunks: Sequence[object], current_snapshot: object) -> int:
        """Reconnect the encrypted head with a confirmed contiguous source prefix, without Discord replay."""
        now = self.clock()
        section, entries = _recent_repair_entries(history_chunks, now)
        live = validated_snapshot(current_snapshot, now=now)
        live_head = live["sections"][section]
        if live["status"] != "ready" or not live_head["load_more_available"]:
            raise InvalidMajesticSnapshot(_REPAIR_HEAD_MISMATCH)
        live_observed = next(
            datetime.fromisoformat(capture["observed_at"])
            for capture in current_snapshot["captures"] if capture["section"] == section
        )
        head = entries[:VISIBLE_WINDOW_SIZE]
        live_entries = live_head["entries"]
        if not _same_repair_rows(live_entries, head, section):
            archive_observed = datetime.fromisoformat(history_chunks[0]["capture"]["observed_at"])
            if live_observed <= archive_observed or len(live_entries) != VISIBLE_WINDOW_SIZE:
                raise InvalidMajesticSnapshot(_REPAIR_HEAD_MISMATCH)
            # A newer live head can extend the archive chain only through its proven retained suffix.
            added = reconcile_journal_window(head, live_entries, section=section).new_entries
            retained = VISIBLE_WINDOW_SIZE - len(added)
            if not added or not _same_repair_rows(head[:retained], live_entries[len(added):], section):
                raise InvalidMajesticSnapshot(_REPAIR_HEAD_MISMATCH)
            entries = [dict(entry, position=position)
                       for position, entry in enumerate([*live_entries, *entries[retained:]], 1)]
            head = entries[:VISIBLE_WINDOW_SIZE]
        observed_at = live_observed.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        async with self.database.transaction() as connection:
            row = await (await connection.execute(
                """
                SELECT status, last_observed_at, checkpoint_observed_at, encrypted_window
                FROM majestic_journal_checkpoints WHERE section = ?
                """,
                (section,),
            )).fetchone()
            if row is None or row["status"] != "gap":
                return 0
            if row["encrypted_window"] is None or row["last_observed_at"] > observed_at:
                raise InvalidMajesticSnapshot("journal repair checkpoint is missing or has advanced")
            anchor = self._read_checkpoint_entries(section, row)
            if len(anchor) != VISIBLE_WINDOW_SIZE:
                raise InvalidMajesticSnapshot("journal repair requires a full previous checkpoint")
            offsets = [
                offset for offset in range(len(entries) - VISIBLE_WINDOW_SIZE + 1)
                if _same_repair_rows(anchor, entries[offset:offset + VISIBLE_WINDOW_SIZE], section)
            ]
            if (len(offsets) != 1 or offsets[0] == 0
                    or entries[-1]["occurred_local"] >= anchor[0]["occurred_local"]):
                raise InvalidMajesticSnapshot("journal repair requires one unambiguous older checkpoint anchor")

            offset = offsets[0]
            await self._history.record_live(
                connection, section, entries[:offset + VISIBLE_WINDOW_SIZE], offset, load_more=True,
            )
            encrypted = self.cipher.encrypt_mapping({"section": section, "observed_at": observed_at, "entries": head})
            await connection.execute(
                """
                UPDATE majestic_journal_checkpoints
                SET last_observed_at = ?, status = 'new', checkpoint_observed_at = ?, encrypted_window = ?
                WHERE section = ?
                """,
                (observed_at, observed_at, encrypted, section),
            )
        return offset

    async def read_event(self, event_id: str) -> MajesticJournalEvent | None:
        row = await self.database.fetchone(
            """
            SELECT event_id, section, observed_at, capture_ordinal, encrypted_details
            FROM majestic_journal_events WHERE event_id = ?
            """,
            (event_id,),
        )
        if row is None:
            return None
        details = self.cipher.decrypt_mapping(row["encrypted_details"])
        entry = details.get("entry")
        if not isinstance(entry, dict) or any(
            details.get(key) != row[key] for key in ("event_id", "section", "observed_at", "capture_ordinal")
        ):
            raise PersonalDataError("journal event could not be verified")
        return MajesticJournalEvent(
            event_id=row["event_id"],
            section=row["section"],
            observed_at=row["observed_at"],
            capture_ordinal=row["capture_ordinal"],
            entry=entry,
        )

    async def delivery_event(self, event: MajesticJournalEvent) -> MajesticJournalEvent:
        if (event.section != "money" or money_bonus_key(event.entry) is None
                or all(role in event.entry for role in JOURNAL_PARTICIPANTS)):
            return event
        try:
            page = await self._history.page(
                "money", before=None, limit=_DELIVERY_MONEY_SCAN_LIMIT, with_money_participants=True,
            )
        except (PersonalDataError, sqlite3.OperationalError):
            return event
        matches = [row for row in page["entries"] if journal_entries_match(event.entry, row, section="money")]
        if len(matches) != 1:
            return event
        additions = {role: matches[0][role] for role in JOURNAL_PARTICIPANTS if role not in event.entry and role in matches[0]}
        return replace(event, entry={**event.entry, **additions}) if additions else event

    def _read_checkpoint_entries(self, section: JournalSection, row: aiosqlite.Row) -> list[JournalEntry]:
        stored = self.cipher.decrypt_mapping(row["encrypted_window"])
        entries = stored.get("entries")
        if (stored.get("section") != section or stored.get("observed_at") != row["checkpoint_observed_at"]
                or not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries)):
            raise PersonalDataError("journal checkpoint could not be verified")
        return entries

    async def _apply(
        self,
        connection: aiosqlite.Connection,
        section: JournalSection,
        observed_at: str,
        entries: Sequence[JournalEntry],
        *,
        load_more: bool,
    ) -> JournalCaptureResult:
        row = await (
            await connection.execute(
                """
                SELECT last_observed_at, checkpoint_observed_at, encrypted_window
                FROM majestic_journal_checkpoints WHERE section = ?
                """,
                (section,),
            )
        ).fetchone()
        if row is not None and observed_at <= row["last_observed_at"]:
            return JournalCaptureResult("ignored")
        previous = None
        if row is not None and row["encrypted_window"] is not None:
            previous = self._read_checkpoint_entries(section, row)
        checked = reconcile_journal_window(previous, entries, section=section)
        incomplete = len(entries) < VISIBLE_WINDOW_SIZE and load_more
        if incomplete or checked.status == "gap":
            await connection.execute(
                """
                INSERT INTO majestic_journal_checkpoints (section, last_observed_at, status, last_gap_at)
                VALUES (?, ?, 'gap', ?)
                ON CONFLICT(section) DO UPDATE SET
                    last_observed_at = excluded.last_observed_at,
                    status = excluded.status,
                    last_gap_at = excluded.last_gap_at
                """,
                (section, observed_at, observed_at),
            )
            return JournalCaptureResult("gap")

        encrypted_window = self.cipher.encrypt_mapping({
            "section": section, "observed_at": observed_at, "entries": entries,
        })
        await connection.execute(
            """
            INSERT INTO majestic_journal_checkpoints (
                section, last_observed_at, status, checkpoint_observed_at, encrypted_window
            )
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(section) DO UPDATE SET
                last_observed_at = excluded.last_observed_at,
                status = excluded.status,
                checkpoint_observed_at = excluded.checkpoint_observed_at,
                encrypted_window = excluded.encrypted_window
            """,
            (section, observed_at, checked.status, observed_at, encrypted_window),
        )
        await self._history.record_live(
            connection, section, entries, len(checked.new_entries), load_more=load_more,
        )

        # Preserve identical occurrences. These are local storage IDs, not source identities.
        event_ids = []
        for ordinal, entry in enumerate(reversed(checked.new_entries), start=1):
            event_id = str(uuid4())
            encrypted_details = self.cipher.encrypt_mapping({
                "event_id": event_id,
                "section": section,
                "observed_at": observed_at,
                "capture_ordinal": ordinal,
                "entry": {key: value for key, value in entry.items() if key != "position"},
            })
            await connection.execute(
                """
                INSERT INTO majestic_journal_events (
                    event_id, section, observed_at, capture_ordinal, encrypted_details
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (event_id, section, observed_at, ordinal, encrypted_details),
            )
            if self._outbox is not None and self._destination is not None:
                guild_id, channel_id = self._destination
                await self._outbox.enqueue(
                    MAJESTIC_EVENT_TOPIC,
                    "majestic_journal_event",
                    event_id,
                    {"event_id": event_id, "guild_id": guild_id, "channel_id": channel_id},
                    dedupe_key=f"{MAJESTIC_EVENT_TOPIC}:{event_id}",
                    connection=connection,
                )
            event_ids.append(event_id)
        return JournalCaptureResult(checked.status, tuple(event_ids))
