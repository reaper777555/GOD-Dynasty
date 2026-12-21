"""Read and retain Phoenix captures from the documented Majestic external API."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import stat
import tempfile
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


LOG = logging.getLogger(__name__)
API_ORIGIN = "https://api.majestic-files.net"
SERVER_ID = "RU15"
SERVER_NAME = "Phoenix"
FAMILY_ID = int(os.getenv("GOD_MAJESTIC_FAMILY_ID", "").strip() or "0")
HISTORY_PATH = f"/v1/ext/family-wars/{SERVER_ID}"
ZONES_PATH = f"/v1/ext/captures/{SERVER_ID}"
ORGANIZATIONS_PATH = f"/v1/ext/rating-organizations/{SERVER_ID}?period=season"
MIN_REQUEST_GAP = 31  # Two GOD calls per rolling 60 s, leaving three for MIKI.
HISTORY_INTERVAL = 30
HISTORY_WINDOW_LIMIT = 50
BACKFILL_INTERVAL = 30
ZONES_INTERVAL = 120
ORGANIZATIONS_INTERVAL = 900
STALE_AFTER = 150
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
BACKFILL_FILE_NAME = "majestic-captures-backfill.json"
HISTORICAL_SOURCE = "historical_export"
LOGO_HOSTS = frozenset({"cdn.majestic-files.net", "cdn.majestic-files.com",
                        "cdn-eu.majestic-files.net", "cdn-world.majestic-files.net"})
LOGO_PATH = f"/public/master/ugc/familyLogos/{SERVER_ID}/"
LOGO_EXTENSIONS = frozenset({"png", "jpeg", "jpg", "webp"})
OFFICIAL_LOGO_TEMPLATE = (
    "https://cdn.majestic-files.net/public/master/ugc/familyLogos/{server_id}/{family_id}.{extension}"
)
PRINCIPAL_SIDES = ("attacker", "defender")
NO_OPPONENT_LABELS = frozenset({
    "-", "—", "нет", "не указана", "семья не указана", "без соперника", "свободная зона", "нейтральная зона",
})


class InvalidCaptureData(ValueError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None  # Never forward the key to another origin.


def _number(value: object, *, minimum: int = 1) -> int | None:
    if isinstance(value, str) and len(value) <= 18 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and minimum <= value < 2**53 else None


def _label(value: object) -> str | None:
    if isinstance(value, str):
        value = " ".join(value.split())
        if value and value.isprintable():
            return value[:200]
    return None


def _timestamp(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        pass
    return None


def _stamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _server_payload(payload: object, field_name: str) -> tuple[dict[str, Any], list[Any]]:
    if isinstance(payload, dict) and payload.get("status") is True:
        payload = payload.get("result", payload)
    if (not isinstance(payload, dict) or payload.get("serverId") != SERVER_ID
            or payload.get("serverName") != SERVER_NAME or not isinstance(payload.get(field_name), list)):
        raise InvalidCaptureData("unexpected Phoenix response")
    return payload, payload[field_name]


def _damage(value: object) -> int | float | None:
    if type(value) is int:
        return _number(value, minimum=0)
    if type(value) is float and math.isfinite(value) and 0 <= value < 2**53:
        return value
    return None


def _players(raw: object, family_id: int | None) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(raw, dict) or not family_id or not isinstance(raw.get(str(family_id)), list):
        return [], None
    result = {}
    family_names = set()
    for item in raw[str(family_id)]:
        if not isinstance(item, dict) or _number(item.get("familyId")) != family_id:
            continue
        player_id, name = _number(item.get("id")), _label(item.get("name"))
        if player_id is None or name is None:
            continue
        if family_name := _label(item.get("familyName")):
            family_names.add(family_name)
        player = {"id": player_id, "name": name, "damage": _damage(item.get("damage")),
                  "kills": _number(item.get("kills"), minimum=0)}
        if player_id in result and result[player_id] != player:
            raise InvalidCaptureData("conflicting player statistics")
        result[player_id] = player
    family_name = next(iter(family_names)) if len(family_names) == 1 else None
    return _by_damage(result.values()), family_name


def _by_damage(players: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(players, key=lambda player: -(player["damage"] if player["damage"] is not None else -1))


def _safe_logo(value: object, family_id: int | None) -> str | None:
    if (family_id is None or not isinstance(value, str) or not value.isascii()
            or not value.isprintable() or len(value) > 512):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (parsed.scheme == "https" and parsed.netloc in LOGO_HOSTS and not parsed.query and not parsed.fragment
            and parsed.path in {f"{LOGO_PATH}{family_id}.{extension}" for extension in LOGO_EXTENSIONS}):
        return value
    return None


def _side(row: dict[str, Any], *, family_id: int | None, attacking: bool) -> dict[str, Any]:
    prefix = "attackers" if attacking else "defenders"
    players, family_name = _players(row.get("players"), family_id)
    return {
        "id": family_id, "name": _label(row.get(f"{prefix}Name")) or family_name,
        "logo_url": _safe_logo(row.get(f"{prefix}Logo"), family_id),
        "player_count": _number(row.get("uniqueAttackers" if attacking else "uniqueDefenders"), minimum=0),
        "rating": _number(row.get("attackerRating" if attacking else "defenderRating"), minimum=0),
        "players": players,
    }


def _additional_teams(raw: object, *principal_ids: int | None) -> list[dict[str, Any]]:
    if not isinstance(raw, dict):
        return []
    teams = []
    for key in raw:
        family_id = _number(key)
        if family_id is None or key != str(family_id) or family_id in principal_ids:
            continue
        players, name = _players(raw, family_id)
        if players:
            teams.append({"id": family_id, "name": name, "logo_url": None, "player_count": None,
                          "rating": None, "players": players})
    return sorted(teams, key=lambda team: team["id"])


def _historical_participants(row: dict[str, Any]) -> dict[int, str | None]:
    participants = row.get("participantTeams", [])
    if not isinstance(participants, list):
        raise InvalidCaptureData("invalid historical participants")
    teams = {}
    for team in participants:
        if not isinstance(team, dict) or (team_id := _number(team.get("id"))) is None:
            raise InvalidCaptureData("invalid historical participant")
        teams[team_id] = _label(team.get("name"))
    return teams


def _is_family_duel(match: Mapping[str, Any]) -> bool:
    attacker, defender = (match[role] for role in PRINCIPAL_SIDES)
    if (attacker["id"] == FAMILY_ID) == (defender["id"] == FAMILY_ID):
        return False
    opponent = defender if attacker["id"] == FAMILY_ID else attacker
    name = _label(opponent["name"])
    if name is not None and name.casefold() in NO_OPPONENT_LABELS:
        return False
    return opponent["id"] is not None or (name is not None and name.casefold() != "god dynasty")


def _confirmed_result(match: Mapping[str, Any], raw_players: object) -> dict[str, Any] | None:
    finished_at = match["ended_at"]
    if (match["status"] != "finished" or finished_at is None or finished_at < match["started_at"]
            or not _is_family_duel(match)):
        return None
    own, opponent = match["attacker"], match["defender"]
    if own["id"] != FAMILY_ID:
        own, opponent = opponent, own
    players = own["players"]
    if not players or any(player["damage"] is None for player in players) or (own["player_count"] or 0) > len(players):
        return None
    # A row with an unclear family or identity cannot prove that all recorded GOD players are present.
    raw_own = raw_players.get(str(FAMILY_ID)) if isinstance(raw_players, dict) else None
    if not isinstance(raw_own, list):
        return None
    for raw in raw_own:
        if not isinstance(raw, dict) or _number(raw.get("familyId")) is None:
            return None
        if _number(raw["familyId"]) == FAMILY_ID and (_number(raw.get("id")) is None or _label(raw.get("name")) is None):
            return None
    winner = match["winner_family_id"]
    outcome = "win" if winner == FAMILY_ID else "loss" if winner is not None and winner == opponent["id"] else None
    return {
        "match_id": match["id"], "played_at": match["started_at"], "finished_at": finished_at,
        "opponent_id": opponent["id"], "opponent": opponent["name"], "outcome": outcome,
        "players": [{"name": player["name"], "damage": player["damage"]} for player in players],
        "player_static_ids": sorted(player["id"] for player in players),
    }


def _prior_live_start(known: Mapping[str, Any] | None, match: Mapping[str, Any]) -> str | None:
    if (known is None or known.get("source") is not None or known["id"] != match["id"]
            or match["capture_id"] is None or known["capture_id"] != match["capture_id"]):
        return None
    if any(match[role]["id"] is None or match[role]["id"] != known[role]["id"] for role in PRINCIPAL_SIDES):
        return None
    started_at = _timestamp(known.get("_observed_live_start"))
    if known["status"] == "finished" and known["started_at"] != started_at:
        return None  # An explicit final start supersedes the earlier active observation.
    confirmed = known.get("_confirmed_result")
    if isinstance(confirmed, dict) and _timestamp(confirmed.get("played_at")) != started_at:
        return None
    return started_at


def _project_history(
    payload: object, *, archived: Mapping[str, dict[str, Any]] | None = None, historical: bool = False,
) -> tuple[dict[str, dict[str, Any]], str | None, str | None, int]:
    _, rows = _server_payload(payload, "captures")
    result, timestamps = {}, []
    for row in rows:
        if not isinstance(row, dict):
            raise InvalidCaptureData("invalid battle row")
        if row.get("serverId") not in (None, SERVER_ID):
            raise InvalidCaptureData("mixed capture servers")
        original_start = started_at = _timestamp(row.get("startAt"))
        if started_at:
            timestamps.append(started_at)
        defenders_id = _number(row.get("defendersId"))
        attackers_id = _number(row.get("attackersId"))
        raw_players = row.get("players")
        match_id = _number(row.get("id"))
        key = str(match_id)
        known = result.get(key) or (archived.get(key) if archived is not None else None)
        if known is not None and known.get("source") == HISTORICAL_SOURCE:
            known = None  # A backfill match alone cannot establish official participation.
        participants = _historical_participants(row) if historical else {}
        if (FAMILY_ID not in (defenders_id, attackers_id) and FAMILY_ID not in participants
                and not known and not _players(raw_players, FAMILY_ID)[0]):
            continue
        if started_at is None and known is not None:
            started_at = known["started_at"]
        if match_id is None or started_at is None:
            raise InvalidCaptureData("GOD battle without identity or time")
        if attackers_id is not None and attackers_id == defenders_id:
            raise InvalidCaptureData("conflicting battle identity")
        additional_teams = _additional_teams(raw_players, defenders_id, attackers_id)
        recorded_ids = {team["id"] for team in additional_teams} | {defenders_id, attackers_id}
        for team_id in sorted(participants.keys() - recorded_ids):
            additional_teams.append({"id": team_id, "name": participants[team_id], "logo_url": None,
                                     "player_count": None, "rating": None, "players": []})
        match = {
            "id": match_id, "capture_id": _number(row.get("captureId")), "started_at": started_at,
            "ended_at": _timestamp(row.get("endAt")), "status": _label(row.get("status")),
            "zone_id": _number(row.get("gangZoneId"), minimum=0), "map_name": _label(row.get("selectedMapName")),
            "winner_family_id": _number(row.get("winner")),
            "attacker": _side(row, family_id=attackers_id, attacking=True),
            "defender": _side(row, family_id=defenders_id, attacking=False),
            "additional_teams": additional_teams,
        }
        if historical and row.get("winningSide") in PRINCIPAL_SIDES:
            match["winning_side"] = row["winningSide"]
        if not historical:
            if (original_start is not None and original_start <= _stamp(time.time())
                    and match["status"] in ("active", "started") and match["capture_id"] is not None
                    and FAMILY_ID in (attackers_id, defenders_id) and attackers_id is not None and defenders_id is not None):
                match["_observed_live_start"] = original_start
            confirmed_start = original_start
            if original_start is None and row.get("startAt") is None and match["status"] == "finished":
                confirmed_start = _prior_live_start(known, match)
                if confirmed_start is not None:
                    match["started_at"] = confirmed_start
            # Validate this response's own final stats before earlier observations are merged.
            if confirmed_start is not None and (confirmed := _confirmed_result(match, raw_players)):
                match["_confirmed_result"] = confirmed
        result[key] = _merge_match(result[key], match) if key in result else match
    if not timestamps and result:
        timestamps = [match["started_at"] for match in result.values()]
    if rows and not timestamps:
        raise InvalidCaptureData("unconfirmed battle window")
    return result, min(timestamps, default=None), max(timestamps, default=None), len(rows)


def _prefer_values(previous: dict[str, Any], preferred: dict[str, Any]) -> dict[str, Any]:
    return {**previous, **{key: value for key, value in preferred.items() if value is not None or key not in previous}}


def _merge_team(previous: dict[str, Any], preferred: dict[str, Any]) -> dict[str, Any]:
    players = {player["id"]: player for player in previous["players"]}
    for player in preferred["players"]:
        identifier = player["id"]
        players[identifier] = _prefer_values(players.get(identifier, {}), player)
    return {**_prefer_values(previous, preferred), "players": _by_damage(players.values())}


def _merge_match(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    identifiers = [(previous[key], current[key]) for key in ("id", "capture_id")]
    identifiers.extend((previous[role]["id"], current[role]["id"]) for role in PRINCIPAL_SIDES)
    if any(old is not None and new is not None and old != new for old, new in identifiers):
        raise InvalidCaptureData("conflicting battle identity")
    previous_historical = previous.get("source") == HISTORICAL_SOURCE
    current_historical = current.get("source") == HISTORICAL_SOURCE
    if previous_historical != current_historical:
        if current_historical:
            previous, current = current, previous
    elif previous["status"] == "finished" and current["status"] in ("active", "started", "planned", "scheduled"):
        # Keep finalized values over an older stage from the same source.
        previous, current = current, previous

    match = _prefer_values(previous, current)
    if current["status"] in ("cancelled", "canceled"):
        match.pop("_observed_live_start", None)
    if current.get("source") != HISTORICAL_SOURCE:
        match.pop("source", None)
    previous_teams = {team["id"]: team for team in previous.get("additional_teams", [])}
    current_teams = {team["id"]: team for team in current.get("additional_teams", [])}
    for role in PRINCIPAL_SIDES:
        old_side, new_side = previous[role], current[role]
        if old_side["id"] in current_teams:
            new_side = _merge_team(current_teams.pop(old_side["id"]), new_side)
        if new_side["id"] in previous_teams:
            old_side = _merge_team(previous_teams.pop(new_side["id"]), old_side)
        match[role] = _merge_team(old_side, new_side)
    attacker_id, defender_id = (match[role]["id"] for role in PRINCIPAL_SIDES)
    if attacker_id is not None and attacker_id == defender_id:
        raise InvalidCaptureData("conflicting battle identity")
    additional = previous_teams.copy()
    for identifier, team in current_teams.items():
        additional[identifier] = _merge_team(additional[identifier], team) if identifier in additional else team
    match["additional_teams"] = sorted(additional.values(), key=lambda team: team["id"])
    return match


def _merge_families(previous: dict[str, dict[str, Any]], preferred: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {**previous, **{identifier: _prefer_values(previous.get(identifier, {}), family)
                           for identifier, family in preferred.items()}}


def _catalog_logo(explicit: object, status: object, extension: object, family_id: int, template: str) -> str | None:
    if logo := _safe_logo(explicit, family_id):
        return logo
    if type(status) is int and status == 1 and isinstance(extension, str) and extension in LOGO_EXTENSIONS:
        return _safe_logo(template.format(family_id=family_id, extension=extension, server_id=SERVER_ID), family_id)
    return None


def _project_zones(payload: object, logo_template: str) -> tuple[dict[str, dict[str, Any]], str, int]:
    source, rows = _server_payload(payload, "zones")
    observed = _timestamp(source.get("lastUpdated"))
    if observed is None:
        raise InvalidCaptureData("zone observation has no source time")
    families = {}
    own_zones = set()
    for row in rows:
        if not isinstance(row, dict):
            raise InvalidCaptureData("invalid zone row")
        family_id = _number(row.get("familyId"))
        if family_id is None:
            continue
        if family_id == FAMILY_ID and (zone := _number(row.get("zoneId"), minimum=0)) is not None:
            own_zones.add(zone)
        logo = _catalog_logo(row.get("familyLogo"), row.get("familyLogoStatus"), row.get("familyLogoType"),
                             family_id, logo_template)
        family = families.setdefault(str(family_id), {"name": None, "logo_url": None})
        if name := _label(row.get("familyName")):
            family["name"] = name
        if logo:
            family["logo_url"] = logo
    return families, observed, len(own_zones)


def _project_organizations(payload: object, logo_template: str) -> dict[str, dict[str, Any]]:
    _, rows = _server_payload(payload, "organizations")
    families = {}
    for row in rows:
        if not isinstance(row, dict):
            raise InvalidCaptureData("invalid organization row")
        family_id = _number(row.get("familyId"))
        if family_id is None:
            continue
        logo = _catalog_logo(row.get("logo"), row.get("logoStatus"), row.get("logoType"), family_id, logo_template)
        families[str(family_id)] = {"name": _label(row.get("name")), "logo_url": logo}
    return families


def _write_json(path: Path, value: Any) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as file:
        candidate = file.name
        try:
            json.dump(value, file, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.replace(candidate, path)
        finally:
            Path(candidate).unlink(missing_ok=True)


def _capture_history_path(archive_path: Path) -> Path:
    return archive_path.with_name(archive_path.stem + ".history-gaps.json")


def _merge_history_gaps(gaps: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    merged: list[tuple[str, str]] = []
    for start, end in sorted(gaps):
        if merged and start <= merged[-1][1]:
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return tuple(merged)


@dataclass(frozen=True)
class _CaptureHistoryWindow:
    observed_at: str
    first_start: str
    last_start: str


@dataclass(frozen=True)
class _CaptureHistory:
    window: _CaptureHistoryWindow | None = None
    gaps: tuple[tuple[str, str], ...] = ()

    def as_json(self) -> dict[str, Any]:
        return {"schema_version": 1, "server_id": SERVER_ID, "family_id": FAMILY_ID,
                "window": vars(self.window) if self.window else None, "gaps": self.gaps}


def _read_capture_history(path: Path) -> _CaptureHistory:
    try:
        with path.open("rb") as file:
            raw = file.read(MAX_RESPONSE_BYTES + 1)
    except FileNotFoundError:
        return _CaptureHistory()
    if len(raw) > MAX_RESPONSE_BYTES:
        raise InvalidCaptureData("oversized capture history gap file")
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise InvalidCaptureData("invalid capture history gap file") from error
    if (not isinstance(body, dict) or set(body) != {"schema_version", "server_id", "family_id", "window", "gaps"}
            or type(body["schema_version"]) is not int or body["schema_version"] != 1
            or body["server_id"] != SERVER_ID or type(body["family_id"]) is not int
            or body["family_id"] != FAMILY_ID or not isinstance(body["gaps"], list)):
        raise InvalidCaptureData("invalid capture history gap file")
    window = body["window"]
    if window is not None:
        if not isinstance(window, dict) or set(window) != {"observed_at", "first_start", "last_start"}:
            raise InvalidCaptureData("invalid capture history window")
        observed, first, last = (_timestamp(window[key]) for key in ("observed_at", "first_start", "last_start"))
        if observed is None or first is None or last is None or not first <= last <= observed:
            raise InvalidCaptureData("invalid capture history window")
        window = _CaptureHistoryWindow(observed, first, last)
    gaps = []
    for gap in body["gaps"]:
        if not isinstance(gap, list) or len(gap) != 2:
            raise InvalidCaptureData("invalid capture history gap")
        start, end = map(_timestamp, gap)
        if start is None or end is None or start >= end:
            raise InvalidCaptureData("invalid capture history gap")
        gaps.append((start, end))
    return _CaptureHistory(window, _merge_history_gaps(gaps))


def read_capture_history_gaps(archive_path: Path) -> list[tuple[str, str]]:
    """Return unresolved half-open UTC intervals in the official capture history."""
    return list(_read_capture_history(_capture_history_path(archive_path)).gaps)


def _official_history_window(payload: object, observed_at: str) -> tuple[_CaptureHistoryWindow | None, str | None]:
    _, rows = _server_payload(payload, "captures")
    starts = []
    actual_starts = []
    match_ids = set()
    has_missing_start = False
    for row in rows:
        match_id = _number(row.get("id"))
        if match_id is None or match_id in match_ids:
            return None, None
        match_ids.add(match_id)
        raw_start = row.get("startAt")
        if raw_start is None:
            has_missing_start = True
            continue
        starts_at = _timestamp(raw_start)
        if starts_at is None:
            return None, None
        starts.append(starts_at)
        if row.get("status") in ("active", "started", "finished") and starts_at <= observed_at:
            actual_starts.append(starts_at)
    if not actual_starts:
        return None, None
    saturated_from = min(starts) if len(rows) == HISTORY_WINDOW_LIMIT else None
    if has_missing_start:
        # A saturated partial response can reveal a possible gap but cannot prove coverage.
        return None, saturated_from
    window = _CaptureHistoryWindow(observed_at, min(actual_starts), max(actual_starts))
    return window, saturated_from


def _trim_history_gaps(gaps: tuple[tuple[str, str], ...], window: _CaptureHistoryWindow) -> tuple[tuple[str, str], ...]:
    left, right = window.first_start, window.last_start
    if left == right:
        return gaps
    remaining = []
    for start, end in gaps:
        if end <= left or start >= right:
            remaining.append((start, end))
        else:
            if start < left:
                remaining.append((start, left))
            if right < end:
                remaining.append((right, end))
    return tuple(remaining)


def _retry_delay(value: str | None, now: float) -> float:
    if value:
        try:
            seconds = int(value)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(value).timestamp() - now
            except (ValueError, TypeError, OverflowError, OSError):
                return 65
        return max(65, seconds)
    return 65


def _fetch(path: str, key: str) -> tuple[Any, str | None, int]:
    request = Request(API_ORIGIN + path, headers={"Accept": "application/json", "X-API-KEY": key,
                      "X-Language": "ru", "User-Agent": "GOD-Dynasty/1.0"}, method="GET")
    try:
        with build_opener(_NoRedirect()).open(request, timeout=12) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise InvalidCaptureData("oversized Phoenix response")
            return json.loads(raw), None, response.status
    except HTTPError as error:
        return None, error.headers.get("Retry-After"), error.code


@dataclass
class _Archive:
    observed_at: str | None = None
    zones_observed_at: str | None = None
    window_start: str | None = None
    window_end: str | None = None
    upstream_window_count: int = 0
    controlled_zone_count: int | None = None
    matches: dict[str, dict[str, Any]] = field(default_factory=dict)
    families: dict[str, dict[str, Any]] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        return {"schema_version": 1, "server_id": SERVER_ID, "family_id": FAMILY_ID, **vars(self)}


def _load_archive(path: Path) -> _Archive:
    try:
        body = json.loads(path.read_bytes())
    except FileNotFoundError:
        return _Archive()
    if (not isinstance(body, dict) or body.pop("schema_version", None) != 1
            or body.pop("server_id", None) != SERVER_ID or body.pop("family_id", None) != FAMILY_ID
            or not isinstance(body.get("matches"), dict) or not isinstance(body.get("families"), dict)):
        raise InvalidCaptureData("invalid capture archive")
    archive = _Archive(**body)
    if archive.observed_at and not _timestamp(archive.observed_at):
        raise InvalidCaptureData("invalid archive timestamp")
    return archive


def _ingest_backfill(archive_path: Path, archive: _Archive) -> _Archive:
    path = archive_path.with_name(BACKFILL_FILE_NAME)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise InvalidCaptureData("historical export must be a regular file")
        with os.fdopen(os.open(path, flags), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise InvalidCaptureData("historical export must be a regular file")
            if info.st_size > MAX_RESPONSE_BYTES:
                raise InvalidCaptureData("oversized historical export")
            raw = file.read(MAX_RESPONSE_BYTES + 1)
    except FileNotFoundError:
        return archive
    if len(raw) > MAX_RESPONSE_BYTES:
        raise InvalidCaptureData("oversized historical export")

    matches, _, _, _ = _project_history(json.loads(raw), historical=True)
    retained = archive.matches.copy()
    for identifier, row in matches.items():
        candidate = {**row, "source": HISTORICAL_SOURCE}
        previous = retained.get(identifier)
        retained[identifier] = _merge_match(previous, candidate) if previous is not None else candidate
    if retained == archive.matches:
        return archive
    updated = replace(archive, matches=retained)
    _write_json(archive_path, updated.as_json())
    return updated


class MajesticCaptures:
    def __init__(self, *, api_key: str | None, archive_path: Path, logo_template: str | None = None):
        from .capture_map import CaptureMap

        self._key = api_key if api_key and re.fullmatch(r"[!-~]{1,512}", api_key) else None
        if logo_template is not None:
            try:
                rendered = logo_template.format(family_id=FAMILY_ID, extension="png", server_id=SERVER_ID)
            except (AttributeError, IndexError, KeyError, ValueError) as error:
                raise ValueError("Invalid Majestic family logo template") from error
            if not _safe_logo(rendered, FAMILY_ID) or "{family_id}" not in logo_template:
                raise ValueError("Invalid Majestic family logo template")
        self._logo_template = logo_template or OFFICIAL_LOGO_TEMPLATE
        self._path = archive_path
        self.capture_map = CaptureMap(archive_path, enabled=bool(self._key))
        self._request_state = archive_path.with_name(archive_path.name + ".request")
        self._archive = _Archive()
        self._status = "loading" if self._key else "unavailable"
        self._backfill_version: tuple[int, int, int, int] | None = None

    def feed_health(self) -> dict[str, str | None]:
        state = self._archive
        status = self._status
        if state.observed_at:
            age = time.time() - datetime.fromisoformat(state.observed_at).timestamp()
            status = "ready" if status == "ready" and age <= STALE_AFTER else "stale"
        elif any(_is_family_duel(match) for match in state.matches.values()):
            status = "stale"
        return {"status": status, "observed_at": state.observed_at}

    def snapshot(self, *, offset: int = 0, limit: int = 25) -> dict[str, Any]:
        offset, limit = max(0, offset), min(100, max(1, limit))
        state = self._archive
        duels = [match for match in state.matches.values() if _is_family_duel(match)]
        ordered = sorted(duels, key=lambda match: (match["started_at"], match["id"]), reverse=True)
        matches = []
        for raw in ordered[offset:offset + limit]:
            match = {**raw, **{role: self._team_info(raw[role]) for role in PRINCIPAL_SIDES}}
            match.pop("_confirmed_result", None)
            match.pop("_observed_live_start", None)
            match["additional_teams"] = []
            if match["winner_family_id"] not in {match[role]["id"] for role in PRINCIPAL_SIDES}:
                match["winner_family_id"] = None
            matches.append(match)
        return {**self.feed_health(), "server_id": SERVER_ID, "server_name": SERVER_NAME, "family_id": FAMILY_ID,
                "zones_observed_at": state.zones_observed_at,
                "window_start": state.window_start, "window_end": state.window_end,
                "archive_start": ordered[-1]["started_at"] if ordered else None,
                "archive_end": ordered[0]["started_at"] if ordered else None,
                "historical_count": sum(match.get("source") == HISTORICAL_SOURCE for match in ordered),
                "controlled_zone_count": state.controlled_zone_count,
                "upstream_window_count": state.upstream_window_count, "total": len(ordered), "offset": offset,
                "next_offset": offset + limit if offset + limit < len(ordered) else None, "matches": matches}

    def _admit(self, now: float) -> float:
        try:
            next_request = json.loads(self._request_state.read_bytes())
        except FileNotFoundError:
            next_request = 0
        if type(next_request) not in (int, float) or not math.isfinite(next_request) or next_request < 0:
            raise InvalidCaptureData("invalid rate checkpoint")
        delay = next_request - now
        if delay > 0:
            return delay
        _write_json(self._request_state, now + MIN_REQUEST_GAP)
        return 0

    def _team_info(self, team: dict[str, Any]) -> dict[str, Any]:
        family = self._archive.families.get(str(team["id"]), {})
        return _prefer_values(family, team)

    def _needs_organizations(self) -> bool:
        for match in self._archive.matches.values():
            if not _is_family_duel(match):
                continue
            for role in PRINCIPAL_SIDES:
                team = match[role]
                if team["id"] is not None:
                    info = self._team_info(team)
                    if not info["name"] or not info["logo_url"]:
                        return True
        return False

    async def _refresh_backfill(self) -> None:
        path = self._path.with_name(BACKFILL_FILE_NAME)
        try:
            info = await asyncio.to_thread(path.lstat)
        except FileNotFoundError:
            self._backfill_version = None
            return
        except OSError as error:
            LOG.warning("Majestic historical export could not be inspected (%s)", type(error).__name__)
            return
        version = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if version == self._backfill_version:
            return
        try:
            self._archive = await asyncio.to_thread(_ingest_backfill, self._path, self._archive)
        except (OSError, ValueError, RecursionError) as error:
            LOG.warning("Majestic historical export could not be imported (%s)", type(error).__name__)
            if isinstance(error, OSError):
                return  # Retry transient reads and archive writes on the next check.
        self._backfill_version = version

    async def run(self) -> None:
        await asyncio.to_thread(self.capture_map.load)
        try:
            self._archive = await asyncio.to_thread(_load_archive, self._path)
        except (OSError, TypeError, UnicodeError, ValueError) as error:
            self._status = "unavailable"
            LOG.warning("Majestic capture archive could not be loaded (%s)", type(error).__name__)
            return  # Do not overwrite an unreadable archive.
        if not self._key:
            return
        history_due = zones_due = organizations_due = not_before = 0.0
        backfill_due = 0.0
        while True:
            if time.monotonic() >= backfill_due:
                await self._refresh_backfill()
                backfill_due = time.monotonic() + BACKFILL_INTERVAL
            now = time.time()
            schedules = {HISTORY_PATH: history_due, ZONES_PATH: zones_due}
            if zones_due and self._needs_organizations():
                schedules[ORGANIZATIONS_PATH] = organizations_due
            path = min(schedules, key=schedules.__getitem__)
            due = max(not_before, schedules[path])
            if due > now:
                await asyncio.sleep(min(due - now, max(0, backfill_due - time.monotonic())))
                continue
            try:
                if delay := await asyncio.to_thread(self._admit, now):
                    not_before = now + delay
                    continue
                body, retry_after, status = await asyncio.to_thread(_fetch, path, self._key)
                if status == 200:
                    await self._save(path, body)
                elif status == 429:
                    received_at = time.time()
                    not_before = received_at + _retry_delay(retry_after, received_at)
                    await asyncio.to_thread(_write_json, self._request_state, not_before)
                elif status in (401, 403):
                    not_before = now + 300
                    await asyncio.to_thread(_write_json, self._request_state, not_before)
                if status != 200 and path == HISTORY_PATH:
                    self._status = "unavailable"
            except (OSError, TimeoutError, UnicodeError, ValueError) as error:
                if path == HISTORY_PATH:
                    self._status = "unavailable"
                LOG.warning("Majestic capture refresh failed (%s)", type(error).__name__)
            if path == HISTORY_PATH:
                history_due = now + HISTORY_INTERVAL
            elif path == ZONES_PATH:
                zones_due = now + ZONES_INTERVAL
            else:
                organizations_due = now + ORGANIZATIONS_INTERVAL

    async def _save(self, path: str, body: object) -> None:
        update = vars(self._archive).copy()
        history_after_save = None
        if path == HISTORY_PATH:
            existing = update["matches"]
            matches, start, end, count = _project_history(body, archived=existing)
            retained = existing.copy()
            for identifier, match in matches.items():
                previous = existing.get(identifier)
                if previous is not None:
                    try:
                        match = _merge_match(previous, match)
                    except InvalidCaptureData:
                        if previous.get("source") != HISTORICAL_SOURCE:
                            raise
                        LOG.warning("Majestic live capture superseded a conflicting historical match")
                retained[identifier] = match
            observed_at = _stamp(time.time())
            history_after_save = await self._prepare_history_checkpoint(body, observed_at)
            update.update(matches=retained, observed_at=observed_at,
                          window_start=start, window_end=end, upstream_window_count=count)
        elif path == ZONES_PATH:
            families, observed, count = _project_zones(body, self._logo_template)
            if update["zones_observed_at"] and observed < update["zones_observed_at"]:
                return
            update.update(families=_merge_families(update["families"], families), zones_observed_at=observed,
                          controlled_zone_count=count)
        else:
            families = _project_organizations(body, self._logo_template)
            # Newer zone metadata takes priority. The ratings supply teams without territory.
            update["families"] = _merge_families(families, update["families"])
        archive = _Archive(**update)
        await asyncio.to_thread(_write_json, self._path, archive.as_json())
        self._archive = archive
        if history_after_save is not None:
            await asyncio.to_thread(_write_json, _capture_history_path(self._path), history_after_save.as_json())
        if path == HISTORY_PATH:
            self._status = "ready"
        if path in (HISTORY_PATH, ZONES_PATH):
            await asyncio.to_thread(self.capture_map.update, path, body, archive.observed_at)

    async def _prepare_history_checkpoint(self, body: object, observed_at: str) -> _CaptureHistory | None:
        window, saturated_from = _official_history_window(body, observed_at)
        if window is None and saturated_from is None:
            return None
        path = _capture_history_path(self._path)
        try:
            history = await asyncio.to_thread(_read_capture_history, path)
        except (OSError, InvalidCaptureData) as error:
            LOG.warning("Majestic capture history gap file could not be read (%s)", type(error).__name__)
            return None
        previous = history.window
        archived_at = _timestamp(self._archive.observed_at)
        if ((archived_at is not None and observed_at <= archived_at)
                or (previous is not None and observed_at <= previous.observed_at)):
            return None
        gaps = history.gaps
        if previous is None or archived_at is None or previous.observed_at > archived_at:
            return _CaptureHistory(window, gaps) if window is not None else None
        if saturated_from is None:
            return None
        if previous.observed_at < saturated_from:
            gaps = _merge_history_gaps((*gaps, (previous.observed_at, saturated_from)))
            if gaps != history.gaps:
                # Finalization must see the new gap before it can read the advanced archive.
                await asyncio.to_thread(_write_json, path, _CaptureHistory(previous, gaps).as_json())
                LOG.warning("Majestic capture history gap detected [%s, %s)", previous.observed_at, saturated_from)
        if window is None:
            return None
        gaps = _trim_history_gaps(gaps, window)
        checkpoint = _CaptureHistory(window if window.last_start > previous.last_start else previous, gaps)
        return checkpoint if checkpoint != history else None
