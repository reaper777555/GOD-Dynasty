"""Encrypted Majestic journal history and an offline importer for verified captures."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from .db import Database
from .majestic_bonus import enrich_bonus_participants, money_bonus_key
from .majestic_family import (
    JOURNAL_PARTICIPANTS,
    MAX_SNAPSHOT_BYTES,
    InvalidMajesticSnapshot,
    majestic_occurrence_utc,
    project_journal_entry,
    read_capture_envelope,
    validated_history_chunk,
)
from .majestic_window import VISIBLE_WINDOW_SIZE, JournalEntry, JournalSection, journal_entries_match
from .security import PersonalDataCipher, PersonalDataError


_SEARCH_SCAN_LIMIT = 1_000
_BONUS_ACTION_SCAN_LIMIT = 600
_MOSCOW = ZoneInfo("Europe/Moscow")


class MajesticHistoryAnchorUnavailable(InvalidMajesticSnapshot):
    pass


def normalize_journal_search(value: str) -> str:
    return unicodedata.normalize("NFC", value.strip().casefold())


@dataclass(frozen=True, slots=True)
class MajesticHistoryFilters:
    static_id: str = ""
    name: str = ""
    operation: str = ""
    date_from: date | None = None
    date_to: date | None = None

    def __bool__(self) -> bool:
        return bool(self.static_id or self.name or self.operation or self.date_from or self.date_to)

    def matches(self, entry: dict[str, Any], *, source_timezone: str | None) -> bool:
        if self.operation and self.operation not in normalize_journal_search(entry["operation"]):
            return False
        if (self.static_id or self.name) and not any(
            (not self.static_id or person.get("static_id") == self.static_id)
            and (not self.name or self.name in normalize_journal_search(person.get("name", "")))
            for role in JOURNAL_PARTICIPANTS
            if (person := entry.get(role)) is not None
        ):
            return False
        if self.date_from is None and self.date_to is None:
            return True
        instant = majestic_occurrence_utc(entry["occurred_local"], source_timezone=source_timezone)
        if instant is None:
            return False
        try:
            moscow_date = instant.astimezone(_MOSCOW).date()
        except OverflowError:
            return False
        return (
            (self.date_from is None or self.date_from <= moscow_date)
            and (self.date_to is None or moscow_date <= self.date_to)
        )


class MajesticHistoryStore:
    def __init__(self, database: Database, cipher: PersonalDataCipher) -> None:
        self.database = database
        self.cipher = cipher

    async def page(
        self, section: JournalSection, *, before: int | None, limit: int,
        filters: MajesticHistoryFilters | None = None, source_timezone: str | None = None,
        with_money_participants: bool = False,
    ) -> dict[str, Any]:
        scan_limit = _SEARCH_SCAN_LIMIT if filters else limit
        parameters = (section, scan_limit + 1) if before is None else (section, before, scan_limit + 1)
        cutoff = "" if before is None else "AND ordinal < ?"
        head = None
        async with self.database.read_transaction() as connection:
            state = await (await connection.execute(
                """
                SELECT h.oldest_confirmed, c.status
                FROM majestic_history_sections h
                LEFT JOIN majestic_journal_checkpoints c ON c.section = h.section
                WHERE h.section = ?
                """,
                (section,),
            )).fetchone()
            rows = await (await connection.execute(
                f"""
                SELECT ordinal, encrypted_details FROM majestic_history_entries
                WHERE section = ? {cutoff}
                ORDER BY ordinal DESC LIMIT ?
                """,
                parameters,
            )).fetchall()
            if section == "money" and with_money_participants and before is not None:
                head = await (await connection.execute(
                    "SELECT ordinal, encrypted_details FROM majestic_history_entries WHERE section=? AND ordinal=?",
                    (section, before),
                )).fetchone()
        complete = state is not None and state["oldest_confirmed"] and state["status"] != "gap"
        if section == "money" and with_money_participants:
            entries = await asyncio.to_thread(self._read_page, section, rows[:scan_limit])
            if entries and (state is None or state["status"] != "gap"):
                partial_head = before is not None and (
                    head is None or self._read_entry(section, head)["occurred_local"] <= entries[0]["occurred_local"]
                )
                partial_tail = (
                    self._read_entry(section, rows[scan_limit])["occurred_local"] >= entries[-1]["occurred_local"]
                    if len(rows) > scan_limit else not complete
                )
                entries = await self._project_money_participants(
                    entries, partial_head=partial_head, partial_tail=partial_tail,
                )
            examined = len(entries)
            if filters:
                entries, examined = self._filter_projected_page(entries, limit, filters, source_timezone)
        elif filters:
            entries, examined = await asyncio.to_thread(
                self._filter_page, section, rows[:scan_limit], limit, filters, source_timezone,
            )
        else:
            entries = await asyncio.to_thread(self._read_page, section, rows[:limit])
            examined = len(entries)
        return {
            "section": section,
            "entries": entries,
            "coverage": "complete" if complete else "partial",
            "next_cursor": f"{section}:{rows[examined - 1]['ordinal']}" if examined < len(rows) else None,
        }

    def _read_page(self, section: JournalSection, rows: Sequence[aiosqlite.Row]) -> list[dict[str, Any]]:
        return [{"ordinal": row["ordinal"], **self._read_entry(section, row)} for row in rows]

    async def project_visible_journal(
        self, entries: list[dict[str, Any]], *, observed_at: str, load_more: bool,
    ) -> list[dict[str, Any]]:
        """Project archive identities only for the exact captured, continuous journal head."""
        if not 1 <= len(entries) <= VISIBLE_WINDOW_SIZE or (load_more and len(entries) != VISIBLE_WINDOW_SIZE):
            return entries
        if any(left["occurred_local"] < right["occurred_local"] for left, right in zip(entries, entries[1:])):
            return entries
        async with self.database.read_transaction() as connection:
            checkpoint = await (await connection.execute(
                """
                SELECT encrypted_window FROM majestic_journal_checkpoints
                WHERE section = 'journal' AND status IN ('baseline', 'repeat', 'new')
                    AND checkpoint_observed_at = ? AND last_observed_at = checkpoint_observed_at
                """,
                (observed_at,),
            )).fetchone()
            if checkpoint is None:
                return entries
            archive = await self._edge(connection, "journal", count=VISIBLE_WINDOW_SIZE)
            if len(archive) != len(entries) or any(
                row["ordinal"] != archive[0]["ordinal"] - offset for offset, row in enumerate(archive)
            ):
                return entries
            return await asyncio.to_thread(
                self._project_aligned_journal, entries, observed_at, checkpoint["encrypted_window"], archive,
            )

    def _project_aligned_journal(
        self, entries: list[dict[str, Any]], observed_at: str, encrypted_window: bytes,
        archive: Sequence[aiosqlite.Row],
    ) -> list[dict[str, Any]]:
        checkpoint = self.cipher.decrypt_mapping(encrypted_window)
        stored = checkpoint.get("entries")
        if (checkpoint.get("section") != "journal" or checkpoint.get("observed_at") != observed_at
                or not isinstance(stored, list) or len(stored) != len(entries)):
            return entries
        display = []
        for entry, captured, row in zip(entries, stored, archive, strict=True):
            # Position and presentation timestamps do not identify a source row.
            current = project_journal_entry(entry, money=False)
            if current != project_journal_entry(captured, money=False):
                return entries
            saved = self._read_entry("journal", row)
            if not journal_entries_match(current, saved, section="journal"):
                return entries
            additions = {
                role: {**person, **current.get(role, {})}
                for role in JOURNAL_PARTICIPANTS
                if (person := saved.get(role)) is not None and "static_id" in person
            }
            display.append({**entry, **additions} if additions else entry)
        return display

    async def journal_after(self, connection: aiosqlite.Connection, ordinal: int, *, limit: int) -> list[dict[str, Any]]:
        rows = await (await connection.execute(
            """
            SELECT ordinal, encrypted_details FROM majestic_history_entries
            WHERE section = 'journal' AND ordinal > ? ORDER BY ordinal LIMIT ?
            """,
            (ordinal, limit),
        )).fetchall()
        return await asyncio.to_thread(self._read_page, "journal", rows)

    async def _project_money_participants(
        self, entries: list[dict[str, Any]], *, partial_head: bool, partial_tail: bool,
    ) -> list[dict[str, Any]]:
        minutes = [entry["occurred_local"] for entry in entries]
        if minutes != sorted(minutes, reverse=True):
            return entries
        incomplete = set()
        if partial_head:
            incomplete.add(minutes[0])
        if partial_tail:
            incomplete.add(minutes[-1])
        if not any(
            (key := money_bonus_key(entry)) is not None and key[0] not in incomplete
            and any(role not in entry for role in JOURNAL_PARTICIPANTS)
            for entry in entries
        ):
            return entries
        try:
            if await self.database.fetchval(
                "SELECT status FROM majestic_journal_checkpoints WHERE section='journal'"
            ) == "gap":
                return entries
            page = await self.page("journal", before=None, limit=_BONUS_ACTION_SCAN_LIMIT)
        except (PersonalDataError, sqlite3.OperationalError):
            return entries
        actions = page["entries"]
        action_minutes = [entry["occurred_local"] for entry in actions]
        if action_minutes != sorted(action_minutes, reverse=True):
            return entries
        if actions and (page["next_cursor"] is not None or page["coverage"] != "complete"):
            incomplete.add(action_minutes[-1])
        return enrich_bonus_participants(entries, actions, incomplete_minutes=incomplete)

    @staticmethod
    def _filter_projected_page(
        rows: list[dict[str, Any]], limit: int, filters: MajesticHistoryFilters, source_timezone: str | None,
    ) -> tuple[list[dict[str, Any]], int]:
        entries = []
        for examined, row in enumerate(rows, start=1):
            if filters.matches(row, source_timezone=source_timezone):
                entries.append(row)
                if len(entries) == limit:
                    return entries, examined
        return entries, len(rows)

    def _filter_page(
        self, section: JournalSection, rows: Sequence[aiosqlite.Row], limit: int,
        filters: MajesticHistoryFilters, source_timezone: str | None,
    ) -> tuple[list[dict[str, Any]], int]:
        entries = []
        for examined, row in enumerate(rows, start=1):
            entry = self._read_entry(section, row)
            if filters.matches(entry, source_timezone=source_timezone):
                entries.append({"ordinal": row["ordinal"], **entry})
                if len(entries) == limit:
                    return entries, examined
        return entries, len(rows)

    async def record_live(
        self,
        connection: aiosqlite.Connection,
        section: JournalSection,
        entries: Sequence[JournalEntry],
        known_new_count: int,
        *,
        load_more: bool,
    ) -> None:
        head = await self._edge(connection, section, count=VISIBLE_WINDOW_SIZE)
        if not head:
            await connection.execute(
                "INSERT INTO majestic_history_sections (section, oldest_confirmed) VALUES (?, ?)",
                (section, int(not load_more)),
            )
            await self._insert_entries(connection, section, 1, 1, reversed(entries))
            return

        old_entries = entries[known_new_count:]
        await self._enrich_overlap(connection, section, head[:len(old_entries)], old_entries)
        await self._insert_entries(
            connection, section, int(head[0]["ordinal"]) + 1, 1, reversed(entries[:known_new_count]),
        )

    async def import_history(self, payload: object, *, now: datetime) -> int:
        """Append only an unambiguously anchored older suffix. No live event writes."""
        chunk = validated_history_chunk(payload, now=now)
        capture = chunk["capture"]
        section = capture["section"]
        entries = capture["data"]["entries"]
        load_more = capture["data"]["load_more_available"]
        identity = (chunk["job_id"], section, chunk["depth"])
        proof = {
            "job_id": chunk["job_id"], "section": section, "depth": chunk["depth"],
            "digest": hashlib.sha256(json.dumps(
                chunk, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest(),
        }
        async with self.database.transaction() as connection:
            receipt = await (await connection.execute(
                "SELECT encrypted_receipt FROM majestic_history_imports WHERE job_id = ? AND section = ? AND depth = ?",
                identity,
            )).fetchone()
            if receipt is not None:
                if self.cipher.decrypt_mapping(receipt["encrypted_receipt"]) != proof:
                    raise InvalidMajesticSnapshot("history chunk conflicts with an earlier import")
                return 0

            tail = list(reversed(await self._edge(
                connection, section, count=VISIBLE_WINDOW_SIZE, oldest=True,
            )))
            if not tail:
                raise MajesticHistoryAnchorUnavailable("history has no verified live anchor")
            previous = [self._read_entry(section, row) for row in tail]
            anchor_length = len(previous)
            matches = [
                offset for offset in range(len(entries) - anchor_length + 1)
                if all(
                    journal_entries_match(before, after, section=section)
                    and all(role not in before or role in after for role in JOURNAL_PARTICIPANTS)
                    for before, after in zip(previous, entries[offset:offset + anchor_length], strict=True)
                )
            ]
            if len(matches) != 1:
                raise MajesticHistoryAnchorUnavailable("history archive tail has no unique source anchor")
            start = matches[0]
            end = start + anchor_length
            older = entries[end:]
            await self._enrich_overlap(connection, section, tail, entries[start:end])
            await self._insert_entries(connection, section, int(tail[-1]["ordinal"]) - 1, -1, older)
            if older or not load_more:
                await connection.execute(
                    "UPDATE majestic_history_sections SET oldest_confirmed = ? WHERE section = ?",
                    (int(not load_more), section),
                )
            await connection.execute(
                """
                INSERT INTO majestic_history_imports (job_id, section, depth, encrypted_receipt)
                VALUES (?, ?, ?, ?)
                """,
                (*identity, self.cipher.encrypt_mapping(proof)),
            )
        return len(older)

    @staticmethod
    async def _edge(
        connection: aiosqlite.Connection, section: JournalSection, *, count: int, oldest: bool = False,
    ) -> list[aiosqlite.Row]:
        direction = "ASC" if oldest else "DESC"
        return await (await connection.execute(
            f"""
            SELECT ordinal, encrypted_details FROM majestic_history_entries
            WHERE section = ? ORDER BY ordinal {direction} LIMIT ?
            """,
            (section, count),
        )).fetchall()

    def _read_entry(self, section: JournalSection, row: aiosqlite.Row) -> dict[str, Any]:
        unsealed = self.cipher.decrypt_mapping(row["encrypted_details"])
        if unsealed.get("ordinal") != row["ordinal"] or unsealed.get("section") != section:
            raise PersonalDataError("history row could not be verified")
        try:
            return project_journal_entry(unsealed.get("entry"), money=section == "money")
        except ValueError as error:
            raise PersonalDataError("history entry could not be verified") from error

    def _seal(self, section: JournalSection, ordinal: int, entry: JournalEntry) -> bytes:
        return self.cipher.encrypt_mapping({
            "section": section, "ordinal": ordinal,
            "entry": {key: value for key, value in entry.items() if key != "position"},
        })

    async def _insert_entries(
        self, connection: aiosqlite.Connection, section: JournalSection, start: int, step: int,
        entries: Iterable[JournalEntry],
    ) -> None:
        await connection.executemany(
            "INSERT INTO majestic_history_entries (section, ordinal, encrypted_details) VALUES (?, ?, ?)",
            (
                (section, start + step * index, self._seal(section, start + step * index, entry))
                for index, entry in enumerate(entries)
            ),
        )

    async def _enrich_overlap(
        self, connection: aiosqlite.Connection, section: JournalSection,
        archived_rows: Sequence[aiosqlite.Row], source_rows: Sequence[JournalEntry],
    ) -> None:
        if len(archived_rows) != len(source_rows):
            raise PersonalDataError("history row alignment could not be verified")
        changes = []
        for row, source in zip(archived_rows, source_rows, strict=True):
            before = self._read_entry(section, row)
            if not journal_entries_match(before, source, section=section):
                raise PersonalDataError("history row does not match its source window")
            enriched = before.copy()
            for role in JOURNAL_PARTICIPANTS:
                captured = source.get(role)
                if not isinstance(captured, dict):
                    continue
                existing = before.get(role)
                if existing is None:
                    enriched[role] = captured
                elif "static_id" in captured and "static_id" not in existing:
                    enriched[role] = {**existing, "static_id": captured["static_id"]}
                elif (
                    "name" in captured and "name" not in existing
                    and existing.get("static_id") == captured.get("static_id")
                ):
                    enriched[role] = {**existing, "name": captured["name"]}
            if enriched != before:
                changes.append((self._seal(section, row["ordinal"], enriched), section, row["ordinal"]))
        await connection.executemany(
            "UPDATE majestic_history_entries SET encrypted_details = ? WHERE section = ? AND ordinal = ?",
            changes,
        )


async def _import_file(path: Path) -> int:
    from .config import Settings

    settings = Settings.from_env()
    source = settings.majestic_family_snapshot_path
    if source is None or not source.is_absolute():
        raise ValueError("Majestic history source is not configured")
    directory = source.parent / "history"
    if directory.is_symlink() or path.parent.resolve(strict=True) != directory.resolve(strict=True):
        raise ValueError("history chunk must be in the dedicated collector spool")
    now = datetime.now(UTC)
    chunk = validated_history_chunk(await asyncio.to_thread(read_capture_envelope, path), now=now)
    if path.name != _chunk_filename(chunk):
        raise ValueError("history chunk filename does not match its capture")
    store = MajesticHistoryStore(Database(settings.database_path), PersonalDataCipher(settings.pii_encryption_key))
    return await store.import_history(chunk, now=now)


def _chunk_filename(chunk: dict[str, Any]) -> str:
    return f"{chunk['job_id']}.{chunk['capture']['section']}.{chunk['depth']:02d}.json"


async def _import_stdin(filename: str) -> dict[str, Any]:
    from .majestic_history_runtime import service_account

    from .majestic_history_runtime import HistoryRuntime

    if os.geteuid() != service_account("GOD_HISTORY_APP_USER").pw_uid:
        raise PermissionError("history importer must use the GOD application account")
    settings = HistoryRuntime.from_values(os.environ)
    raw = sys.stdin.buffer.read(MAX_SNAPSHOT_BYTES + 1)
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise InvalidMajesticSnapshot("history chunk is too large")
    now = datetime.now(UTC)
    chunk = validated_history_chunk(json.loads(raw), now=now)
    if filename != _chunk_filename(chunk):
        raise InvalidMajesticSnapshot("history chunk filename does not match its capture")
    more = chunk["capture"]["data"]["load_more_available"]
    store = MajesticHistoryStore(Database(settings.database_path), PersonalDataCipher(settings.pii_encryption_key))
    try:
        imported = await store.import_history(chunk, now=now)
    except MajesticHistoryAnchorUnavailable:
        return {"status": "anchor_unavailable", "imported_rows": 0, "load_more_available": more}
    return {"status": "imported", "imported_rows": imported, "load_more_available": more}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, nargs="?", help="verified history chunk in the dedicated collector spool")
    parser.add_argument("--drain", action="store_true", help="consume a bounded batch of pending collector chunks")
    parser.add_argument("--import-stdin", metavar="FILENAME", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if sum(value for value in (options.path is not None, options.drain, options.import_stdin is not None)) != 1:
        parser.error("provide a chunk path or --drain")
    if options.import_stdin is not None:
        from .config import SettingsError

        try:
            result = asyncio.run(_import_stdin(options.import_stdin))
        except (OSError, sqlite3.Error, SettingsError, PersonalDataError):
            return 2
        except (ValueError, RecursionError):
            result = {"status": "rejected", "imported_rows": 0, "load_more_available": False}
        print(json.dumps(result, separators=(",", ":")))
        return 0
    if options.drain:
        from .majestic_history_spool import drain_history

        try:
            drained = drain_history()
        except (OSError, ValueError, ImportError, KeyError) as error:
            print(f"history drain failed ({type(error).__name__})")
            return 1
        print(json.dumps(drained, separators=(",", ":")))
        return 0
    try:
        imported = asyncio.run(_import_file(options.path))
    except (OSError, ValueError, sqlite3.Error, RecursionError) as error:
        print(f"history import rejected ({type(error).__name__})")
        return 1
    print(f"history rows imported: {imported}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
