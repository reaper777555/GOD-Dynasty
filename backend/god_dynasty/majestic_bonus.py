"""Project bonus participants when the two Majestic journals identify the same award."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Collection, Sequence
from typing import Any

from .majestic_family import JOURNAL_PARTICIPANTS, LOCAL_TIME, MAX_MINOR_UNITS
from .majestic_window import JournalEntry, journal_entries_match, same_journal_participants


BonusKey = tuple[str, str, int]
_MONEY_BONUS = re.compile(r"премия\s*:\s*(?P<reason>.+)")
_ACTION_BONUS = re.compile(
    r"премия \$ ?(?P<major>[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(?:,(?P<minor>[0-9]{1,2}))?\s*·\s*(?P<reason>.+)"
)


def _bonus_label(entry: JournalEntry, pattern: re.Pattern[str]) -> tuple[str, re.Match[str]] | None:
    minute, operation = entry.get("occurred_local"), entry.get("operation")
    if not isinstance(minute, str) or not LOCAL_TIME.fullmatch(minute) or not isinstance(operation, str):
        return None
    normalized = " ".join(unicodedata.normalize("NFC", operation.casefold()).split())
    label = pattern.fullmatch(normalized)
    return (minute, label) if label is not None else None


def money_bonus_key(entry: JournalEntry) -> BonusKey | None:
    matched = _bonus_label(entry, _MONEY_BONUS)
    delta = entry.get("delta_minor_units")
    if matched is None or type(delta) is not int or not 0 < abs(delta) <= MAX_MINOR_UNITS:
        return None
    minute, label = matched
    return minute, label["reason"], abs(delta)


def action_bonus_key(entry: JournalEntry) -> BonusKey | None:
    matched = _bonus_label(entry, _ACTION_BONUS)
    if matched is None:
        return None
    minute, label = matched
    amount = int(label["major"].replace(" ", "")) * 100 + int((label["minor"] or "").ljust(2, "0"))
    return (minute, label["reason"], amount) if 0 < amount <= MAX_MINOR_UNITS else None


def enrich_bonus_participants(
    money_entries: Sequence[dict[str, Any]], action_entries: Sequence[dict[str, Any]],
    *, incomplete_minutes: Collection[str] = (),
) -> list[dict[str, Any]]:
    """Fill missing party fields using exactly one match in each supplied window."""
    money_keys = [money_bonus_key(entry) for entry in money_entries]
    money_counts = Counter(key for key in money_keys if key is not None)
    actions_by_key: dict[BonusKey, list[dict[str, Any]]] = defaultdict(list)
    for action in action_entries:
        if (key := action_bonus_key(action)) is not None and key in money_counts:
            actions_by_key[key].append(action)

    result = []
    for entry, key in zip(money_entries, money_keys, strict=True):
        candidates = (
            actions_by_key.get(key, [])
            if key is not None and key[0] not in incomplete_minutes and money_counts[key] == 1 else []
        )
        if len(candidates) == 1 and same_journal_participants(entry, candidates[0]):
            additions = {
                role: dict(candidates[0][role])
                for role in JOURNAL_PARTICIPANTS
                if role not in entry and role in candidates[0]
            }
            if additions:
                entry = {**entry, **additions}
        result.append(entry)
    return result


def older_bonus_actions(
    live: Sequence[dict[str, Any]], archived: Sequence[dict[str, Any]], *, archive_complete: bool,
) -> list[dict[str, Any]]:
    """Select only older action minutes reached by one verified archive overlap."""
    if not live or not archived:
        return []
    live_minutes = [row["occurred_local"] for row in live]
    archive_minutes = [row["occurred_local"] for row in archived]
    if live_minutes != sorted(live_minutes, reverse=True) or archive_minutes != sorted(archive_minutes, reverse=True):
        return []
    anchor = live[-3:]
    overlaps = sum(
        all(journal_entries_match(visible, saved, section="journal")
            for visible, saved in zip(anchor, archived[start:start + len(anchor)], strict=True))
        for start in range(len(archived) - len(anchor) + 1)
    )
    if overlaps != 1:
        return []
    oldest_live, oldest_archived = live_minutes[-1], archive_minutes[-1]
    return [
        row for row in archived
        if row["occurred_local"] < oldest_live
        and (archive_complete or row["occurred_local"] > oldest_archived)
    ]
