"""Decode the two family territory notifications sent by Majestic."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import re
from typing import Literal
from unicodedata import category, normalize
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_FIELDS = (
    "Сервер",
    "Персонаж",
    "Начало",
    "Название квадрата",
    "Номер квадрата",
    "Количество нападающих",
)
_GRID_LETTERS = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")
_FIELD = re.compile(r"(?P<label>[^:：]+)[:：]\s*(?P<value>.+)")
_CHARACTER = re.compile(r"(?P<name>.+?)\s*#\s*(?P<static_id>[1-9][0-9]{0,11})")
_START = re.compile(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2}")
_SQUARE_CODE = re.compile(r"[A-Z]{1,3}[0-9]{1,3}")
_ATTACKER_COUNT = re.compile(r"[1-9][0-9]{0,2}")
_LABEL_CHARACTERS = re.compile(r"[\w .,'’()&+№–—-]+")
_SQUARE_NAME_CHARACTERS = re.compile(r"[\w /.,'’()&+№–—-]+")


@dataclass(frozen=True, slots=True)
class MajesticCaptureNotice:
    direction: Literal["attack", "defense"]
    opponent: str
    server: str
    character_name: str
    static_id: int
    starts_at: datetime
    square_name: str
    square_code: str
    attacker_count: int


def _valid_label(value: str, maximum_length: int, *, characters: re.Pattern[str] = _LABEL_CHARACTERS) -> bool:
    return (
        0 < len(value) <= maximum_length
        and any(character.isalnum() for character in value)
        and characters.fullmatch(value) is not None
    )


def parse_majestic_notice(
    text: str,
    *,
    organization: str = "GOD DYNASTY",
    server: str = "Phoenix",
    source_timezone: str = "Europe/Moscow",
) -> MajesticCaptureNotice | None:
    """Return only complete capture notices for the configured organization and server."""
    if not isinstance(text, str) or not 0 < len(text) <= 1800:
        return None
    if any(category(char).startswith("C") and char not in "\r\n\t" for char in text):
        return None

    lines = [" ".join(line.split()) for line in normalize("NFC", text).splitlines() if line.strip()]
    if len(lines) != len(_FIELDS) + 1:
        return None

    own_org = " ".join(organization.split())
    organization_pattern = re.escape(own_org)
    direction: Literal["attack", "defense"] = "attack"
    header = re.fullmatch(rf"Ваша организация {organization_pattern} напала на (.+)!", lines[0], re.IGNORECASE)
    if header is None:
        direction = "defense"
        header = re.fullmatch(rf"На вашу организацию {organization_pattern} напали (.+)!", lines[0], re.IGNORECASE)
    if header is None:
        return None
    opponent = header.group(1).strip()
    if not _valid_label(opponent, 48) or opponent.casefold() == own_org.casefold():
        return None

    fields: dict[str, str] = {}
    for name, line in zip(_FIELDS, lines[1:], strict=True):
        field = _FIELD.fullmatch(line)
        if field is None or field["label"].strip().casefold() != name.casefold():
            return None
        fields[name] = field["value"].strip()
    if fields["Сервер"].casefold() != server.casefold():
        return None

    character = _CHARACTER.fullmatch(fields["Персонаж"])
    square_name = fields["Название квадрата"]
    square_code = fields["Номер квадрата"].upper().translate(_GRID_LETTERS)
    attacker_count = fields["Количество нападающих"]
    if (
        character is None
        or not _valid_label(character["name"], 64)
        or not _valid_label(square_name, 64, characters=_SQUARE_NAME_CHARACTERS)
        or not _SQUARE_CODE.fullmatch(square_code)
        or not _ATTACKER_COUNT.fullmatch(attacker_count)
        or not _START.fullmatch(fields["Начало"])
    ):
        return None

    try:
        local_time = datetime.strptime(fields["Начало"], "%d.%m.%Y %H:%M:%S")
        timestamp = local_time.replace(tzinfo=ZoneInfo(source_timezone))
        if timestamp.utcoffset() != timestamp.replace(fold=1).utcoffset():
            return None
        starts_at = timestamp.astimezone(UTC)
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        return None

    return MajesticCaptureNotice(
        direction=direction,
        opponent=opponent,
        server=server,
        character_name=character["name"].strip(),
        static_id=int(character["static_id"]),
        starts_at=starts_at,
        square_name=square_name,
        square_code=square_code,
        attacker_count=int(attacker_count),
    )
