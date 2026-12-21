"""Read the latest complete snapshot from the isolated Majestic collector."""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# The standalone collector/watchdog ships only the validators and must not
# translate validated CDN sources into web application routes.
if __package__:
    from .garage_images import garage_image


MAX_SNAPSHOT_BYTES = 512 * 1024
MAX_VISIBLE_ROWS = 1_000
MAX_MINOR_UNITS = (1 << 53) - 1
SNAPSHOT_STALE_AFTER = timedelta(minutes=3)
SECTIONS = {"overview", "journal", "money"}
JOURNAL_PARTICIPANTS = ("actor", "target")
VERIFIED_COLLECTOR_TIMEZONE = "Etc/UTC"
SOURCE_BINDING = {
    "origin": "https://id.majestic-rp.ru",
    "server": "RU15",
    "characterId": os.getenv("GOD_MAJESTIC_CHARACTER_ID", "").strip(),
    "familyName": os.getenv("GOD_MAJESTIC_FAMILY_NAME", "").strip(),
}
VISIBLE_LABEL = re.compile(r"[\w .(),/'&+\[\]\-–—№:$·%!?…«»]{2,160}", re.UNICODE)
LOCAL_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
STATIC_ID = re.compile(r"[1-9][0-9]{0,9}")
NICKNAME_PUNCTUATION = frozenset(" ._()'’–—-")
HISTORY_JOB_ID = re.compile(r"[a-z0-9-]{8,32}")
VEHICLE_IMAGE = re.compile(r"https://cdn\.majestic-files\.net/public/master/static/img/vehicles/[A-Za-z0-9_-]{1,96}\.png")


class InvalidMajesticSnapshot(ValueError):
    pass


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InvalidMajesticSnapshot("expected snapshot object")
    return value


def _integer(value: object, *, minimum: int = -MAX_MINOR_UNITS, maximum: int = MAX_MINOR_UNITS) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise InvalidMajesticSnapshot("invalid snapshot integer")
    return value


def _label(value: object) -> str:
    if not isinstance(value, str) or not VISIBLE_LABEL.fullmatch(value):
        raise InvalidMajesticSnapshot("invalid snapshot label")
    return value


def _rows(value: object) -> list[Any]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_VISIBLE_ROWS:
        raise InvalidMajesticSnapshot("invalid snapshot row count")
    return value


def _stamp(value: object) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise InvalidMajesticSnapshot("invalid observation time")
    return datetime.fromisoformat(value[:-1] + "+00:00")


def majestic_occurrence_utc(value: object, *, source_timezone: str | None) -> datetime | None:
    """Interpret only the verified deployed collector display zone, at presentation time."""
    if source_timezone != VERIFIED_COLLECTOR_TIMEZONE or not isinstance(value, str) or not LOCAL_TIME.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=UTC)
    except ValueError:
        return None


def present_journal_entries(
    entries: list[dict[str, Any]], *, source_timezone: str | None,
) -> list[dict[str, Any]]:
    if source_timezone != VERIFIED_COLLECTOR_TIMEZONE:
        return entries
    result = []
    for entry in entries:
        occurred = majestic_occurrence_utc(entry.get("occurred_local"), source_timezone=source_timezone)
        result.append(
            {**entry, "occurred_at": occurred.isoformat(timespec="seconds").replace("+00:00", "Z")}
            if occurred is not None else entry
        )
    return result


def _overview(data: dict[str, Any]) -> dict[str, Any]:
    if data.get("currency") != "game_dollar":
        raise InvalidMajesticSnapshot("unexpected overview currency")
    garage = _object(data.get("garage"))
    floors = [_integer(value, minimum=1, maximum=99) for value in _rows(garage.get("floors"))]
    if len(set(floors)) != len(floors):
        raise InvalidMajesticSnapshot("duplicate garage floor")
    vehicles = []
    for position, raw in enumerate(_rows(garage.get("vehicles")), start=1):
        row = _object(raw)
        vehicle = {"position": position, "model": _label(row.get("model"))}
        image_url = row.get("image_url")
        image = image_url if isinstance(image_url, str) and VEHICLE_IMAGE.fullmatch(image_url) else None
        if __package__:
            image = garage_image(vehicle["model"], image)
        if image:
            vehicle["image_url"] = image
        vehicles.append(vehicle)
    return {
        "currency": "game_dollar",
        "family_balance_minor_units": _integer(data.get("family_balance_minor_units")),
        "garage": {
            "floors": sorted(floors),
            "vehicles": vehicles,
        },
    }


def _journal_participant(value: object, *, allow_id_only: bool = False) -> dict[str, str]:
    participant = _object(value)
    if not participant or not participant.keys() <= {"name", "static_id"}:
        raise InvalidMajesticSnapshot("unexpected journal participant field")
    result: dict[str, str] = {}
    if "name" in participant or not allow_id_only:
        name = participant.get("name")
        if not isinstance(name, str):
            raise InvalidMajesticSnapshot("invalid journal participant name")
        name = unicodedata.normalize("NFC", name)
        if not 1 <= len(name) <= 96 or name != name.strip():
            raise InvalidMajesticSnapshot("invalid journal participant name")
        categories = [unicodedata.category(character)[0] for character in name]
        if "L" not in categories or any(
            category not in "LMN" and character not in NICKNAME_PUNCTUATION
            for character, category in zip(name, categories, strict=True)
        ):
            raise InvalidMajesticSnapshot("invalid journal participant name")
        result["name"] = name
    if "static_id" in participant:
        static_id = participant["static_id"]
        if not isinstance(static_id, str) or not STATIC_ID.fullmatch(static_id):
            raise InvalidMajesticSnapshot("invalid journal participant Static ID")
        result["static_id"] = static_id
    return result


def project_journal_entry(raw: object, *, money: bool) -> dict[str, Any]:
    row = _object(raw)
    when = row.get("occurred_local")
    if not isinstance(when, str) or not LOCAL_TIME.fullmatch(when):
        raise InvalidMajesticSnapshot("invalid journal time")
    datetime.fromisoformat(when)
    entry = {"occurred_local": when, "operation": _label(row.get("operation"))}
    for participant in JOURNAL_PARTICIPANTS:
        if participant in row:
            entry[participant] = _journal_participant(row[participant], allow_id_only=not money)
    if money:
        entry["delta_minor_units"] = _integer(row.get("delta_minor_units"))
        if "balance_after_minor_units" in row:
            entry["balance_after_minor_units"] = _integer(row["balance_after_minor_units"])
    return entry


def _journal(data: dict[str, Any], *, money: bool, history: bool = False) -> dict[str, Any]:
    if data.get("coverage") != "visible_window" or type(data.get("load_more_available")) is not bool:
        raise InvalidMajesticSnapshot("unconfirmed journal coverage")
    if money and data.get("currency") != "game_dollar":
        raise InvalidMajesticSnapshot("unexpected journal currency")
    entries = []
    for position, raw in enumerate(_rows(data.get("entries")), start=1):
        entry = project_journal_entry(raw, money=money)
        if history:
            position = _integer(_object(raw).get("position"), minimum=1)
            if entries and (
                position != entries[-1]["position"] + 1
                or entry["occurred_local"] > entries[-1]["occurred_local"]
            ):
                raise InvalidMajesticSnapshot("history rows are out of order")
            if money and "balance_after_minor_units" not in entry:
                raise InvalidMajesticSnapshot("history finance row has no resulting balance")
        entries.append({"position": position, **entry})
    return {
        "coverage": "visible_window",
        "load_more_available": data["load_more_available"],
        "displayed_timezone": None,
        **({"currency": "game_dollar"} if money else {}),
        "entries": entries,
    }


def validated_history_chunk(payload: object, *, now: datetime) -> dict[str, Any]:
    envelope = _object(payload)
    job = envelope.get("job_id")
    if (
        type(envelope.get("schema_version")) is not int or envelope["schema_version"] != 1
        or envelope.get("action") != "history_chunk" or not isinstance(job, str)
        or not HISTORY_JOB_ID.fullmatch(job)
    ):
        raise InvalidMajesticSnapshot("invalid history request")
    depth = _integer(envelope.get("depth"), minimum=0, maximum=99_999)
    capture = _object(envelope.get("capture"))
    section = capture.get("section")
    if (
        type(capture.get("schema_version")) is not int or capture["schema_version"] != 1
        or capture.get("source") != "majestic_family_dom" or capture.get("binding") != SOURCE_BINDING
        or not isinstance(section, str) or section not in {"journal", "money"}
    ):
        raise InvalidMajesticSnapshot("invalid history source")
    observed = capture.get("observed_at")
    if _stamp(observed) > now + timedelta(seconds=30):
        raise InvalidMajesticSnapshot("history observation is in the future")
    return {
        "schema_version": 1, "action": "history_chunk", "job_id": job, "depth": depth,
        "capture": {
            "schema_version": 1, "source": "majestic_family_dom", "binding": SOURCE_BINDING.copy(),
            "section": section, "observed_at": observed,
            "data": _journal(_object(capture.get("data")), money=section == "money", history=True),
        },
    }


def validated_snapshot(payload: object, *, now: datetime) -> dict[str, Any]:
    envelope = _object(payload)
    captures = _rows(envelope.get("captures"))
    if envelope.get("schema_version") != 1 or len(captures) != len(SECTIONS):
        raise InvalidMajesticSnapshot("incomplete capture cycle")
    sections = {}
    times = {}
    for raw in captures:
        capture = _object(raw)
        section = capture.get("section")
        if (
            capture.get("schema_version") != 1 or capture.get("source") != "majestic_family_dom"
            or capture.get("binding") != SOURCE_BINDING or not isinstance(section, str)
            or section not in SECTIONS or section in sections
        ):
            raise InvalidMajesticSnapshot("invalid source binding")
        times[section] = _stamp(capture.get("observed_at"))
        data = _object(capture.get("data"))
        sections[section] = _overview(data) if section == "overview" else _journal(data, money=section == "money")
        sections[section]["observed_at"] = times[section].strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    first, last = min(times.values()), max(times.values())
    if first != times["overview"] or last - first > timedelta(minutes=2) or last > now + timedelta(seconds=30):
        raise InvalidMajesticSnapshot("inconsistent observation window")
    return {
        "status": "stale" if now - last > SNAPSHOT_STALE_AFTER else "ready",
        "observed_at": last.isoformat(),
        "sections": sections,
    }


def read_capture_envelope(path: Path) -> dict[str, Any]:
    """Read a bounded regular file from the isolated collector."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as file:
        metadata = os.fstat(file.fileno())
        if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) & ~0o640:
            raise InvalidMajesticSnapshot("snapshot permissions are too broad")
        body = file.read(MAX_SNAPSHOT_BYTES + 1)
        if len(body) > MAX_SNAPSHOT_BYTES:
            raise InvalidMajesticSnapshot("snapshot too large")
    return _object(json.loads(body))


def read_current_snapshot(path: Path) -> dict[str, Any]:
    """Project only verified capture fields. The collector atomically replaces the file."""
    try:
        return validated_snapshot(read_capture_envelope(path), now=datetime.now(UTC))
    except FileNotFoundError:
        return {"status": "awaiting_capture"}
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {"status": "unavailable"}
