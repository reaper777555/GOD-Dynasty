"""Shared read projection for the family-only birthday calendar."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date

from .family_reports import Birthday


@dataclass(frozen=True, slots=True)
class CalendarBirthday:
    user_id: str
    name: str
    day: int
    month: int
    next_on: date


def calendar_birthdays(
    birthdays: Iterable[Birthday], names: Mapping[int, str], *, today: date,
) -> list[CalendarBirthday]:
    rows = [
        CalendarBirthday(str(item.user_id), names[item.user_id], item.day, item.month, item.next_on_or_after(today))
        for item in birthdays if item.user_id in names
    ]
    return sorted(rows, key=lambda row: (row.next_on, row.name.casefold(), row.user_id))
