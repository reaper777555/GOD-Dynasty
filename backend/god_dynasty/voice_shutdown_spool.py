"""Private recovery for frozen voice intervals awaiting the main database."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
from threading import Lock

from .activity_shutdown_file import PrivateActivityFile


_MAX_INTERVALS = 4096
_MAX_BYTES = 16 * 1024 * 1024


class VoiceShutdownSpoolError(RuntimeError):
    """Frozen intervals could not be saved or safely replayed."""


@dataclass(frozen=True, slots=True)
class VoiceParticipantSnapshot:
    user_id: int
    has_family_role: bool
    is_bot: bool = False
    is_afk: bool = False
    is_waiting: bool = False
    is_interview: bool = False
    self_muted: bool = False
    self_deafened: bool = False
    server_muted: bool = False
    server_deafened: bool = False


@dataclass(frozen=True, slots=True)
class VoiceIntervalEvent:
    interval_id: str
    channel_id: int
    category_id: int | None
    started_at: datetime
    ended_at: datetime
    participants: tuple[VoiceParticipantSnapshot, ...]


@dataclass(frozen=True, slots=True)
class SavedVoiceIntervals:
    digest: str
    intervals: tuple[VoiceIntervalEvent, ...]


def voice_interval_id(channel_id: int, started_at: datetime, ended_at: datetime) -> str:
    return f"voice:{channel_id}:{int(started_at.timestamp() * 1_000_000)}:{int(ended_at.timestamp() * 1_000_000)}"


def _discord_id(value: object) -> int:
    if type(value) is not int or not 0 < value < 2**63:
        raise VoiceShutdownSpoolError("Invalid saved voice identifier")
    return value


def _time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise VoiceShutdownSpoolError("Invalid saved voice timestamp")
    return parsed.astimezone(UTC)


def _encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


_INTERVAL_FIELDS = {field.name for field in fields(VoiceIntervalEvent)}
_PARTICIPANT_FIELDS = {field.name for field in fields(VoiceParticipantSnapshot)}
_PARTICIPANT_FLAGS = _PARTICIPANT_FIELDS - {"user_id"}


def _interval(value: object) -> VoiceIntervalEvent:
    if not isinstance(value, dict) or value.keys() != _INTERVAL_FIELDS or not isinstance(value["participants"], list):
        raise VoiceShutdownSpoolError("Invalid saved voice interval")
    channel_id = _discord_id(value["channel_id"])
    category = value["category_id"]
    category_id = _discord_id(category) if category is not None else None
    started, ended = _time(value["started_at"]), _time(value["ended_at"])
    key = voice_interval_id(channel_id, started, ended)
    if value["interval_id"] != key or int(started.timestamp()) >= int(ended.timestamp()):
        raise VoiceShutdownSpoolError("Invalid saved voice interval boundary")
    participants: dict[int, VoiceParticipantSnapshot] = {}
    for row in value["participants"]:
        if not isinstance(row, dict) or row.keys() != _PARTICIPANT_FIELDS or any(
            type(row[flag]) is not bool for flag in _PARTICIPANT_FLAGS
        ):
            raise VoiceShutdownSpoolError("Invalid saved voice participant")
        user_id = _discord_id(row["user_id"])
        if user_id in participants:
            raise VoiceShutdownSpoolError("Duplicate saved voice participant")
        participants[user_id] = VoiceParticipantSnapshot(**row)
    return VoiceIntervalEvent(key, channel_id, category_id, started, ended, tuple(participants.values()))


class VoiceShutdownSpool:
    def __init__(self, database: Path, guild_id: int) -> None:
        self.path = database.absolute().parent / "voice-activity" / "pending-intervals.json"
        self._file = PrivateActivityFile(self.path, max_bytes=_MAX_BYTES, error=VoiceShutdownSpoolError)
        self._identity = {"version": 1, "database": database.name, "guild_id": _discord_id(guild_id)}
        self._lock = Lock()

    def _read(self) -> SavedVoiceIntervals | None:
        data = self._file.read()
        if data is None:
            return None
        try:
            value = json.loads(data)
            body = value["body"]
            digest = value["sha256"]
            records = body["events"]
            if (value.keys() != {"sha256", "body"} or body.keys() != self._identity.keys() | {"events"}
                    or any(body[key] != expected for key, expected in self._identity.items())
                    or not isinstance(records, list) or not 0 < len(records) <= _MAX_INTERVALS
                    or digest != sha256(_encode(body)).hexdigest()):
                raise VoiceShutdownSpoolError("Invalid voice journal")
            intervals = tuple(_interval(record) for record in records)
            if len({item.interval_id for item in intervals}) != len(intervals):
                raise VoiceShutdownSpoolError("Duplicate saved voice interval")
        except (AttributeError, KeyError, OSError, OverflowError, RecursionError, TypeError, ValueError):
            raise VoiceShutdownSpoolError("Invalid voice journal") from None
        return SavedVoiceIntervals(digest, intervals)

    def load(self) -> SavedVoiceIntervals | None:
        with self._lock:
            return self._read()

    def preserve(self, intervals: Sequence[VoiceIntervalEvent]) -> SavedVoiceIntervals:
        with self._lock:
            existing = self._read()
            by_id = {item.interval_id: item for item in existing.intervals} if existing else {}
            for item in intervals:
                if by_id.setdefault(item.interval_id, item) != item:
                    raise VoiceShutdownSpoolError("Conflicting saved voice interval")
            if not 0 < len(by_id) <= _MAX_INTERVALS:
                raise VoiceShutdownSpoolError("Voice journal exceeds interval capacity")
            records = []
            size = 0
            for item in by_id.values():
                record = asdict(item)
                record["started_at"], record["ended_at"] = item.started_at.isoformat(), item.ended_at.isoformat()
                record["participants"] = list(record["participants"])
                if _interval(record) != item:
                    raise VoiceShutdownSpoolError("Invalid frozen voice interval")
                size += len(_encode(record)) + 1
                if size > _MAX_BYTES:
                    raise VoiceShutdownSpoolError("Voice journal exceeds size capacity")
                records.append(record)
            body = {**self._identity, "events": records}
            digest = sha256(_encode(body)).hexdigest()
            data = _encode({"sha256": digest, "body": body})
            if len(data) > _MAX_BYTES:
                raise VoiceShutdownSpoolError("Voice journal exceeds size capacity")
            self._file.replace(data)
            return SavedVoiceIntervals(digest, tuple(by_id.values()))

    def acknowledge(self, saved: SavedVoiceIntervals) -> bool:
        with self._lock:
            current = self._read()
            if current is None:
                return True
            if current.digest != saved.digest:
                return False
            self._file.unlink()
            return True
