"""Persist pending Discord activity metadata across a graceful restart."""

from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
from threading import Lock

from .activity_shutdown_file import PrivateActivityFile


_MAX_EVENTS = 16_384
_MAX_BYTES = 4 * 1024 * 1024


class TextShutdownSpoolError(RuntimeError):
    """Text events could not be saved or safely replayed."""


@dataclass(frozen=True, slots=True)
class TextActivityEvent:
    event_id: str
    user_id: int
    channel_id: int
    occurred_at: datetime
    has_family_role: bool
    is_bot: bool = False
    is_webhook: bool = False


@dataclass(frozen=True, slots=True)
class SavedTextEvents:
    digest: str
    events: tuple[TextActivityEvent, ...]


_EVENT_FIELDS = {field.name for field in fields(TextActivityEvent)}


def _encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def _valid_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def _event(record: object) -> TextActivityEvent:
    if not isinstance(record, dict) or record.keys() != _EVENT_FIELDS:
        raise TextShutdownSpoolError("Invalid saved text event")
    event_id = record["event_id"]
    occurred_at = datetime.fromisoformat(record["occurred_at"])
    if (
        not isinstance(event_id, str) or not 1 <= len(event_id) <= 19 or not event_id.isascii()
        or not event_id.isdecimal() or not _valid_id(int(event_id)) or str(int(event_id)) != event_id
        or not _valid_id(record["user_id"]) or not _valid_id(record["channel_id"])
        or occurred_at.utcoffset() is None or record["has_family_role"] is not True
        or record["is_bot"] is not False or record["is_webhook"] is not False
    ):
        raise TextShutdownSpoolError("Invalid saved text event")
    return TextActivityEvent(**{**record, "occurred_at": occurred_at.astimezone(UTC)})


class TextShutdownSpool:
    def __init__(self, database: Path, guild_id: int) -> None:
        self.path = database.absolute().parent / "voice-activity" / "pending-text-events.json"
        self._identity = {"version": 1, "database": database.name, "guild_id": guild_id}
        self._file = PrivateActivityFile(self.path, max_bytes=_MAX_BYTES, error=TextShutdownSpoolError)
        self._lock = Lock()

    def _read(self) -> SavedTextEvents | None:
        data = self._file.read()
        if data is None:
            return None
        try:
            value = json.loads(data)
            body = value["body"]
            records = body["events"]
            digest = value["sha256"]
            if (
                value.keys() != {"body", "sha256"} or body.keys() != self._identity.keys() | {"events"}
                or any(body[key] != expected for key, expected in self._identity.items())
                or not isinstance(records, list) or not 0 < len(records) <= _MAX_EVENTS
                or digest != sha256(_encode(body)).hexdigest()
            ):
                raise TextShutdownSpoolError("Invalid text activity journal")
            events = tuple(_event(record) for record in records)
            if len({event.event_id for event in events}) != len(events):
                raise TextShutdownSpoolError("Duplicate saved text event")
        except (AttributeError, KeyError, OverflowError, RecursionError, TypeError, ValueError):
            raise TextShutdownSpoolError("Invalid text activity journal") from None
        return SavedTextEvents(digest, events)

    def load(self) -> SavedTextEvents | None:
        with self._lock:
            return self._read()

    def preserve(self, events: Iterable[TextActivityEvent], loaded: SavedTextEvents | None) -> None:
        with self._lock:
            current = self._read()
            by_id: dict[str, TextActivityEvent] = {}
            # Until the current file has been loaded, its events may still need recovery.
            if current is not None and (loaded is None or current.digest != loaded.digest):
                by_id.update((event.event_id, event) for event in current.events)
            for event in events:
                if by_id.setdefault(event.event_id, event) != event:
                    raise TextShutdownSpoolError("Conflicting saved text event")
            if not 0 < len(by_id) <= _MAX_EVENTS:
                raise TextShutdownSpoolError("Text journal exceeds event capacity")
            records = []
            for event in by_id.values():
                record = {**asdict(event), "occurred_at": event.occurred_at.isoformat()}
                _event(record)
                records.append(record)
            body = {**self._identity, "events": records}
            self._file.replace(_encode({"body": body, "sha256": sha256(_encode(body)).hexdigest()}))

    def acknowledge(self, saved: SavedTextEvents) -> bool:
        with self._lock:
            current = self._read()
            if current is None:
                return True
            if current.digest != saved.digest:
                return False
            self._file.unlink()
            return True
