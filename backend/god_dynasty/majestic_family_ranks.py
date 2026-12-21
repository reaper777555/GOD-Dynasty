"""Validate hierarchy and the read-only permission matrix from Majestic ID."""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

if __package__:
    from .majestic_family import (
        SOURCE_BINDING, InvalidMajesticSnapshot, _integer, _object, _rows, _stamp, read_capture_envelope,
    )
else:
    from majestic_family import (
        SOURCE_BINDING, InvalidMajesticSnapshot, _integer, _object, _rows, _stamp, read_capture_envelope,
    )


RANKS_FILE_NAME = "ranks.json"
# The browser schedules rank reads every five minutes. Allow the next live
# cycle and the auction priority window before marking the ranks as stale.
RANKS_STALE_AFTER = timedelta(minutes=9)
MIN_PERMISSIONS = 40
MAX_PERMISSIONS = 128
MAX_RANKS = 101
_OBSERVED_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")


def _label(value: object, maximum: int) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= maximum
            or value != " ".join(value.split()) or value != unicodedata.normalize("NFC", value)
            or any(unicodedata.category(character).startswith("C") for character in value)):
        raise InvalidMajesticSnapshot("invalid rank matrix label")
    return value


def _rank(raw: object) -> dict[str, Any]:
    rank = _object(raw)
    if rank.keys() != {"name", "level", "permissions"}:
        raise InvalidMajesticSnapshot("invalid rank matrix row")
    level = _integer(rank["level"], minimum=0, maximum=100)
    permissions = _rows(rank["permissions"])
    if not MIN_PERMISSIONS <= len(permissions) <= MAX_PERMISSIONS:
        raise InvalidMajesticSnapshot("incomplete rank permission list")
    canonical = []
    for raw_permission in permissions:
        permission = _object(raw_permission)
        if (permission.keys() != {"name", "enabled"} or type(permission["enabled"]) is not bool
                or (level == 100 and not permission["enabled"])):
            raise InvalidMajesticSnapshot("invalid rank permission")
        canonical.append({"name": _label(permission["name"], 160), "enabled": permission["enabled"]})
    return {"name": _label(rank["name"], 80), "level": level, "permissions": canonical}


def validated_ranks_capture(payload: object, *, now: datetime) -> tuple[dict[str, Any], datetime]:
    """Accept only a complete observed hierarchy and consistent permission rows."""
    frame = _object(payload)
    if (frame.keys() != {"schema_version", "action", "capture"}
            or type(frame["schema_version"]) is not int or frame["schema_version"] != 1
            or frame["action"] != "ranks"):
        raise InvalidMajesticSnapshot("invalid ranks envelope")

    capture = _object(frame["capture"])
    if (capture.keys() != {"schema_version", "source", "binding", "section", "observed_at", "data"}
            or type(capture["schema_version"]) is not int or capture["schema_version"] != 1
            or capture["source"] != "majestic_family_dom" or capture["section"] != "ranks"
            or capture["binding"] != SOURCE_BINDING
            or not isinstance(capture["observed_at"], str) or not _OBSERVED_AT.fullmatch(capture["observed_at"])):
        raise InvalidMajesticSnapshot("invalid ranks capture")

    observed_at = _stamp(capture["observed_at"])
    if observed_at > now + timedelta(seconds=30):
        raise InvalidMajesticSnapshot("future ranks observation")

    data = _object(capture["data"])
    if data.keys() != {"complete", "ranks"} or data["complete"] is not True:
        raise InvalidMajesticSnapshot("incomplete rank matrix")
    rows = _rows(data["ranks"])
    if len(rows) > MAX_RANKS:
        raise InvalidMajesticSnapshot("too many rank rows")
    ranks = [_rank(row) for row in rows]
    levels = [rank["level"] for rank in ranks]
    vocabulary = [permission["name"] for permission in ranks[0]["permissions"]]
    if (levels[0] != 100 or 100 in levels[1:] or levels != sorted(levels, reverse=True)
            or any([item["name"] for item in rank["permissions"]] != vocabulary for rank in ranks[1:])):
        raise InvalidMajesticSnapshot("inconsistent rank matrix")

    return {
        "schema_version": 1,
        "action": "ranks",
        "capture": {
            "schema_version": 1,
            "source": "majestic_family_dom",
            "binding": SOURCE_BINDING,
            "section": "ranks",
            "observed_at": capture["observed_at"],
            "data": {"complete": True, "ranks": ranks},
        },
    }, observed_at


def read_current_ranks(path: Path) -> dict[str, Any]:
    """Present the last accepted matrix and its observation time."""
    now = datetime.now(UTC)
    try:
        canonical, observed = validated_ranks_capture(read_capture_envelope(path), now=now)
    except FileNotFoundError:
        return {"status": "awaiting_capture", "observed_at": None, "ranks": []}
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {"status": "unavailable", "observed_at": None, "ranks": []}
    capture = canonical["capture"]
    return {
        "status": "stale" if now - observed > RANKS_STALE_AFTER else "ready",
        "observed_at": capture["observed_at"],
        "ranks": capture["data"]["ranks"],
    }
