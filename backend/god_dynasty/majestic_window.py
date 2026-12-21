"""Reconcile two observed heads of one Majestic journal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from .majestic_family import JOURNAL_PARTICIPANTS


VISIBLE_WINDOW_SIZE = 50

JournalSection = Literal["journal", "money"]
JournalEntry = Mapping[str, object]
RowKey = tuple[str, str] | tuple[str, str, int, int]
WindowStatus = Literal["baseline", "repeat", "new", "gap"]


@dataclass(frozen=True, slots=True)
class JournalReconciliation:
    status: WindowStatus
    new_entries: tuple[JournalEntry, ...] = ()


def _row_key(entry: JournalEntry, section: JournalSection) -> RowKey | None:
    minute, operation = entry.get("occurred_local"), entry.get("operation")
    if not isinstance(minute, str) or not isinstance(operation, str):
        return None
    if section == "money":
        delta, balance = entry.get("delta_minor_units"), entry.get("balance_after_minor_units")
        if type(delta) is not int or type(balance) is not int:
            return None
        return minute, operation, delta, balance
    return minute, operation


def _ordered_keys(entries: Sequence[JournalEntry], section: JournalSection) -> tuple[RowKey, ...] | None:
    if not 1 <= len(entries) <= VISIBLE_WINDOW_SIZE:
        return None
    keys: list[RowKey] = []
    for entry in entries:
        key = _row_key(entry, section)
        if key is None or (keys and key[0] > keys[-1][0]):
            return None
        keys.append(key)
    return tuple(keys)


def same_journal_participants(previous: JournalEntry, current: JournalEntry) -> bool:
    for role in JOURNAL_PARTICIPANTS:
        if role not in previous or role not in current:
            # Legacy captures have no identity projection for otherwise comparable rows.
            continue
        before, after = previous[role], current[role]
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            return False
        before_id, after_id = before.get("static_id"), after.get("static_id")
        if before_id is not None and after_id is not None:
            if before_id != after_id:
                return False
        else:
            before_name, after_name = before.get("name"), after.get("name")
            if (not isinstance(before_name, str) or not isinstance(after_name, str)
                    or before_name.casefold() != after_name.casefold()):
                return False
    return True


def _same_window(previous: Sequence[JournalEntry], current: Sequence[JournalEntry]) -> bool:
    return all(same_journal_participants(before, after) for before, after in zip(previous, current, strict=True))


def journal_entries_match(previous: JournalEntry, current: JournalEntry, *, section: JournalSection) -> bool:
    key = _row_key(previous, section)
    return key is not None and key == _row_key(current, section) and same_journal_participants(previous, current)


def latest_complete_money_balance(entries: Sequence[JournalEntry], *, load_more: bool) -> int | None:
    """Return the newest resulting balance only from a complete, ordered finance head."""
    if load_more and len(entries) != VISIBLE_WINDOW_SIZE:
        return None
    if _ordered_keys(entries, "money") is None:
        return None
    balance = entries[0].get("balance_after_minor_units")
    return balance if type(balance) is int else None


def reconcile_journal_window(
    previous: Sequence[JournalEntry] | None,
    current: Sequence[JournalEntry],
    *,
    section: JournalSection,
) -> JournalReconciliation:
    """Compare validated, chronological captures of the same append-only journal.

    Each capture must contain the newest 50 rows or all rows when fewer exist.
    The caller verifies source binding, freshness and observation order. Positions
    change on every insertion and provide no identity. New entries are returned
    newest-first, including any identical occurrences in the new prefix. A gap
    publishes nothing. A repeat means equal visible rows, even if unobserved
    replacements could look identical at the source's minute precision.
    """
    current_keys = _ordered_keys(current, section)
    if current_keys is None:
        return JournalReconciliation("gap")
    if previous is None:
        return JournalReconciliation("baseline")
    previous_keys = _ordered_keys(previous, section)
    if previous_keys is None:
        return JournalReconciliation("gap")
    if current_keys == previous_keys and _same_window(previous, current):
        return JournalReconciliation("repeat")

    offsets = []
    for offset in range(1, len(current_keys)):
        expected_size = min(VISIBLE_WINDOW_SIZE, offset + len(previous_keys))
        retained = len(current_keys) - offset
        if (
            len(current_keys) == expected_size
            and current_keys[offset:] == previous_keys[:retained]
            and _same_window(previous[:retained], current[offset:])
        ):
            offsets.append(offset)
    if len(offsets) != 1:
        return JournalReconciliation("gap")

    # An all-new full window can mimic a retained suffix at minute precision.
    # At least one older minute must still be visible to exclude that case.
    if len(current_keys) == VISIBLE_WINDOW_SIZE and current_keys[-1][0] >= previous_keys[0][0]:
        return JournalReconciliation("gap")
    return JournalReconciliation("new", tuple(current[:offsets[0]]))
