"""Public, player-free Phoenix map built only from successful Majestic polls."""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .majestic_captures import (
    FAMILY_ID, HISTORY_PATH, SERVER_ID, SERVER_NAME, STALE_AFTER, ZONES_INTERVAL, ZONES_PATH,
    InvalidCaptureData, _label, _number, _prefer_values, _server_payload, _timestamp, _write_json,
)


LOG = logging.getLogger(__name__)
MATCH_LIMIT = 1000
CHANGE_LIMIT = 5000
_LINK = re.compile(
    r"[/\\]{2}|(?:https?|ftp|file|mailto|data|javascript|discord|tg)\s*:|www\."
    r"|[\w.-]+@[\w.-]+\.\w{2,}|[\w-]+\.[\w-]{2,}[/\\]", re.I,
)


def _public_label(value: object) -> str | None:
    label = _label(value)
    return label if label and not _LINK.search(label) else None


def _zone_id(value: object) -> int | None:
    return _number(value, minimum=0)


# Reject unexpected fields (including nested fields) before serving a restored file.
_TEAM = {"id": _number, "name": _public_label}
_ZONE = {"zone_id": _zone_id, "family_id": _number, "family_name": _public_label}
_CHANGE = {**_ZONE, "previous_family_id": _number, "previous_family_name": _public_label, "observed_at": _timestamp}
_MATCH = {
    "id": _number, "capture_id": _number, "zone_id": _zone_id, "map_name": _public_label, "status": _public_label,
    "started_at": _timestamp, "ended_at": _timestamp, "winner_family_id": _number,
    "attacker": _TEAM, "defender": _TEAM,
}


def _validate(row: dict, fields: dict) -> None:
    if not isinstance(row, dict) or row.keys() != fields.keys():
        raise InvalidCaptureData("unexpected map fields")
    for key, check in fields.items():
        value = row[key]
        if isinstance(check, dict):
            _validate(value, check)
        elif value is not None and check(value) != value:
            raise InvalidCaptureData("invalid map value")


def _empty() -> dict[str, Any]:
    return {"observed_at": None, "zones_observed_at": None, "history_since": None,
            "zones": [], "matches": [], "changes": []}


def _restore(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_bytes())
    if (not isinstance(data, dict) or data.pop("schema_version", None) != 1
            or data.pop("server_id", None) != SERVER_ID or data.keys() != _empty().keys()):
        raise InvalidCaptureData("invalid Phoenix map")
    for key in ("observed_at", "zones_observed_at", "history_since"):
        if _timestamp(data[key]) != data[key]:
            raise InvalidCaptureData("invalid map time")
    for key, fields in (("zones", _ZONE), ("matches", _MATCH), ("changes", _CHANGE)):
        if not isinstance(data[key], list):
            raise InvalidCaptureData("invalid map records")
        for row in data[key]:
            _validate(row, fields)
            if row["id" if key == "matches" else "zone_id"] is None or (
                key == "changes" and row["observed_at"] is None
            ):
                raise InvalidCaptureData("missing map identity")
    return data


def _zones(state: dict, payload: object) -> dict:
    source, rows = _server_payload(payload, "zones")
    observed = _timestamp(source.get("lastUpdated"))
    if not observed or observed <= (state["zones_observed_at"] or ""):
        return state
    owners = {}
    for row in rows:
        zone_id = _zone_id(row.get("zoneId"))
        raw_owner = row.get("familyId")
        family_id = _number(raw_owner)
        if (row.get("serverId") not in (None, SERVER_ID) or zone_id is None or "familyId" not in row
                or (raw_owner is not None and _zone_id(raw_owner) is None)):
            raise InvalidCaptureData("invalid map ownership")
        zone = {"zone_id": zone_id, "family_id": family_id,
                "family_name": _public_label(row.get("familyName")) if family_id else None}
        if zone_id in owners and owners[zone_id] != zone:
            raise InvalidCaptureData("conflicting map owners")
        owners[zone_id] = zone

    previous = {zone["zone_id"]: zone for zone in state["zones"]}
    zones = [owners[key] for key in sorted(owners)]
    changes = []
    for zone in zones:
        old = previous.get(zone["zone_id"])
        # A first sighting or missing row is not evidence that ownership changed.
        if old is not None and old["family_id"] != zone["family_id"]:
            changes.append({**zone, "observed_at": observed, "previous_family_id": old["family_id"],
                            "previous_family_name": old["family_name"]})
    changes.extend(state["changes"])
    since = state["history_since"] or observed
    if len(changes) > CHANGE_LIMIT:
        changes = changes[:CHANGE_LIMIT]
        since = changes[-1]["observed_at"]
    return {**state, "zones": zones, "changes": changes, "zones_observed_at": observed, "history_since": since}


def _matches(state: dict, payload: object, observed: str) -> dict:
    _, rows = _server_payload(payload, "captures")
    matches = {match["id"]: match for match in state["matches"]}
    for row in rows:
        identifier = _number(row.get("id"))
        if identifier is None:
            continue
        # Do not use the staff archive or infer names from the players collection.
        match = {
            "id": identifier, "capture_id": _number(row.get("captureId")),
            "zone_id": _zone_id(row.get("gangZoneId")), "map_name": _public_label(row.get("selectedMapName")),
            "started_at": _timestamp(row.get("startAt")), "ended_at": _timestamp(row.get("endAt")),
            "status": _public_label(row.get("status")), "winner_family_id": _number(row.get("winner")),
            "attacker": {"id": _number(row.get("attackersId")), "name": _public_label(row.get("attackersName"))},
            "defender": {"id": _number(row.get("defendersId")), "name": _public_label(row.get("defendersName"))},
        }
        old = matches.get(identifier)
        if old:
            if old["status"] == "finished" and match["status"] in ("active", "started", "planned", "scheduled"):
                continue
            for role in ("attacker", "defender"):
                if match[role]["id"] in (None, old[role]["id"]):
                    match[role] = _prefer_values(old[role], match[role])
            match = _prefer_values(old, match)
        if match["winner_family_id"] not in (match["attacker"]["id"], match["defender"]["id"]):
            match["winner_family_id"] = None
        matches[identifier] = match
    ordered = sorted(matches.values(), key=lambda row: (row["started_at"] or row["ended_at"] or "", row["id"]),
                     reverse=True)
    return {**state, "observed_at": observed, "matches": ordered[:MATCH_LIMIT]}


class CaptureMap:
    def __init__(self, archive_path: Path, *, enabled: bool):
        self._path = archive_path.with_name(archive_path.stem + ".map.json")
        self._enabled = enabled
        self._state = _empty()
        self._writable = True

    def load(self) -> None:
        try:
            self._state = _restore(self._path)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, RecursionError) as error:
            self._writable = False  # Preserve an unreadable file and continue collecting in memory.
            LOG.warning("Phoenix map unavailable (%s)", type(error).__name__)

    def update(self, path: str, payload: object, observed: str | None) -> None:
        try:
            if path == ZONES_PATH:
                state = _zones(self._state, payload)
            elif path == HISTORY_PATH and observed:
                state = _matches(self._state, payload, observed)
            else:
                return
            if state is self._state:
                return
            self._state = state
            if self._writable:
                _write_json(self._path, {"schema_version": 1, "server_id": SERVER_ID, **state})
        except (OSError, ValueError, TypeError) as error:
            LOG.warning("Phoenix map refresh failed (%s)", type(error).__name__)

    def snapshot(self) -> dict[str, Any]:
        state = self._state
        now = time.time()
        status = "loading" if self._enabled else "unavailable"
        checks = ((state["observed_at"], STALE_AFTER), (state["zones_observed_at"], 2 * ZONES_INTERVAL))
        if any(value for value, _ in checks):
            if not self._enabled or any(value and now - datetime.fromisoformat(value).timestamp() > limit
                                        for value, limit in checks):
                status = "stale"
            elif all(value for value, _ in checks):
                status = "ready"
        return {"server_id": SERVER_ID, "server_name": SERVER_NAME, "family_id": FAMILY_ID,
                "status": status, **state}
