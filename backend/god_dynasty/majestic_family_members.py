"""Validate the independently published Majestic family presence snapshot."""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

if __package__:
    from .majestic_family import (
        SNAPSHOT_STALE_AFTER, SOURCE_BINDING, InvalidMajesticSnapshot,
        _journal_participant, _object, _rows, _stamp, read_capture_envelope,
    )
else:
    from majestic_family import (
        SNAPSHOT_STALE_AFTER, SOURCE_BINDING, InvalidMajesticSnapshot,
        _journal_participant, _object, _rows, _stamp, read_capture_envelope,
    )


MEMBERS_FILE_NAME = "members.json"
_OBSERVED_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")
_MEMBER_KEYS = {"name", "static_id", "online"}


def _valid_rank(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 80
        and value == " ".join(value.split())
        and value == unicodedata.normalize("NFC", value)
        and value != "Отсутствует"
        and not any(unicodedata.category(character).startswith("C") for character in value)
    )


def validated_members_capture(payload: object, *, now: datetime) -> tuple[dict[str, Any], datetime]:
    """Return the canonical native envelope and its observation timestamp."""
    frame = _object(payload)
    if (frame.keys() != {"schema_version", "action", "capture"}
            or type(frame["schema_version"]) is not int or frame["schema_version"] != 1
            or frame["action"] != "members"):
        raise InvalidMajesticSnapshot("invalid members envelope")

    capture = _object(frame["capture"])
    if (capture.keys() != {"schema_version", "source", "binding", "section", "observed_at", "data"}
            or type(capture["schema_version"]) is not int or capture["schema_version"] != 1
            or capture["source"] != "majestic_family_dom" or capture["section"] != "members"
            or capture["binding"] != SOURCE_BINDING
            or not isinstance(capture["observed_at"], str) or not _OBSERVED_AT.fullmatch(capture["observed_at"])):
        raise InvalidMajesticSnapshot("invalid members capture")

    observed_at = _stamp(capture["observed_at"])
    if observed_at > now + timedelta(seconds=30):
        raise InvalidMajesticSnapshot("future members observation")

    data = _object(capture["data"])
    if (data.keys() not in ({"complete", "members"}, {"complete", "members", "rank_sorted"})
            or data["complete"] is not True
            or ("rank_sorted" in data and data["rank_sorted"] is not True)):
        raise InvalidMajesticSnapshot("incomplete members data")
    members = []
    for raw in _rows(data["members"]):
        row = _object(raw)
        if row.keys() not in (_MEMBER_KEYS, _MEMBER_KEYS | {"rank"}) or type(row["online"]) is not bool:
            raise InvalidMajesticSnapshot("invalid members row")
        member = _journal_participant({"name": row["name"], "static_id": row["static_id"]})
        entry = {**member, "online": row["online"]}
        if _valid_rank(rank := row.get("rank")):
            entry["rank"] = rank
        members.append(entry)
    if len({member["static_id"] for member in members}) != len(members):
        raise InvalidMajesticSnapshot("duplicate members Static ID")
    canonical_data = {"complete": True, "members": members}
    if data.get("rank_sorted") is True:
        canonical_data["rank_sorted"] = True
    return {
        "schema_version": 1,
        "action": "members",
        "capture": {
            "schema_version": 1,
            "source": "majestic_family_dom",
            "binding": SOURCE_BINDING,
            "section": "members",
            "observed_at": capture["observed_at"],
            "data": canonical_data,
        },
    }, observed_at


def read_current_members(path: Path) -> dict[str, Any]:
    """Keep last-known rows and make their age explicit to the caller."""
    now = datetime.now(UTC)
    try:
        canonical, observed = validated_members_capture(read_capture_envelope(path), now=now)
    except FileNotFoundError:
        return {"status": "awaiting_capture", "observed_at": None, "members": []}
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {"status": "unavailable", "observed_at": None, "members": []}
    capture = canonical["capture"]
    return {
        "status": "stale" if now - observed > SNAPSHOT_STALE_AFTER else "ready",
        "observed_at": capture["observed_at"],
        "members": capture["data"]["members"],
        **({"rank_sorted": True} if capture["data"].get("rank_sorted") else {}),
    }
