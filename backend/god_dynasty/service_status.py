from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .db import Database


LOGGER = logging.getLogger(__name__)
VALID_STATES = frozenset({"online", "degraded", "offline", "unknown"})
PUBLIC_NAMES = {
    "core": "GOD Core",
    "bot": "GOD Bot",
}
GAME_PROJECTS = {
    "majestic": "Majestic RP",
    "russiaonline": "Россия Онлайн",
}
DEFAULT_GAME_SERVERS_URL = "https://api.majestic-files.net/meta/servers"
MAX_GAME_SERVERS_RESPONSE_BYTES = 2 * 1024 * 1024
_SERVER_ID = re.compile(r"(?:RU|RO)[1-9][0-9]{0,2}\Z")


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except (TypeError, ValueError):
        return None


def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed >= 0 else None


def _empty_game_servers(
    observed_at: str | None, *, items: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "status": "unknown",
        "updated_at": observed_at,
        "data_delayed": False,
        "players": None,
        "queued_players": None,
        "servers": None,
        "online_servers": None,
        "items": items or [],
        "projects": [
            {
                "id": project_id,
                "name": name,
                "status": "unknown",
                "players": None,
                "queued_players": None,
                "servers": None,
                "online_servers": None,
            }
            for project_id, name in GAME_PROJECTS.items()
        ],
    }


def _game_server_items(rows: object, *, meta_ok: bool) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    items: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        server_id = str(row.get("id") or "").strip().upper()
        if not _SERVER_ID.fullmatch(server_id) or server_id in items:
            continue
        project_id = "majestic" if server_id.startswith("RU") else "russiaonline"
        if row.get("project_id") != project_id:
            continue
        name = row.get("name")
        label = " ".join(name.split())[:48] if isinstance(name, str) else ""
        online = row.get("online") if meta_ok else None
        if meta_ok and row.get("tech_works") is True:
            status = "maintenance"
        elif online is True:
            status = "online"
        elif online is False:
            status = "offline"
        else:
            status = "unknown"
        reliable = status == "online" and row.get("players_reliable") is True
        items[server_id] = {
            "id": server_id,
            "name": label or server_id,
            "project_id": project_id,
            "status": status,
            "players": (
                _nonnegative_int(row.get("players"))
                if reliable and row.get("players_valid") is not False else None
            ),
            "queued_players": _nonnegative_int(row.get("queued_players")) if reliable else None,
            "player_capacity": (_nonnegative_int(row.get("player_capacity")) or None) if meta_ok else None,
        }
    return list(items.values())


def _project_state(*, servers: int | None, online: int | None) -> str:
    if servers is None or online is None or servers <= 0:
        return "unknown"
    if online <= 0:
        return "offline"
    if online < servers:
        return "degraded"
    return "online"


def normalize_game_servers(value: Mapping[str, Any], *, observed_at: str) -> dict[str, Any]:
    """Select public counters and ordered server rows from MIKI's snapshot."""
    meta_ok = value.get("meta_ok") is True
    items = _game_server_items(value.get("servers"), meta_ok=meta_ok)
    if not meta_ok:
        return _empty_game_servers(observed_at, items=items)
    raw_totals = value.get("totals")
    raw_projects = value.get("project_totals")
    if not isinstance(raw_totals, Mapping) or not isinstance(raw_projects, Mapping):
        return _empty_game_servers(observed_at, items=items)

    projects: list[dict[str, Any]] = []
    for project_id, name in GAME_PROJECTS.items():
        raw = raw_projects.get(project_id)
        if not isinstance(raw, Mapping):
            projects.append(_empty_game_servers(observed_at)["projects"][len(projects)])
            continue
        reliable = bool(raw.get("players_reliable"))
        servers = _nonnegative_int(raw.get("servers"))
        online = _nonnegative_int(raw.get("online"))
        projects.append(
            {
                "id": project_id,
                "name": name,
                "status": _project_state(servers=servers, online=online),
                "players": _nonnegative_int(raw.get("players")) if reliable else None,
                "queued_players": (
                    _nonnegative_int(raw.get("queued_players")) if reliable else None
                ),
                "servers": servers,
                "online_servers": online,
            }
        )

    reliable = bool(raw_totals.get("players_reliable"))
    servers = _nonnegative_int(raw_totals.get("servers"))
    online = _nonnegative_int(raw_totals.get("online"))
    source_updated = str(value.get("data_updated_at") or "").strip()
    updated_at = source_updated if _parse_iso(source_updated) is not None else observed_at
    return {
        "status": _project_state(servers=servers, online=online),
        "updated_at": updated_at,
        "data_delayed": value.get("data_delayed") is True,
        "players": _nonnegative_int(raw_totals.get("players")) if reliable else None,
        "queued_players": (
            _nonnegative_int(raw_totals.get("queued_players")) if reliable else None
        ),
        "servers": servers,
        "online_servers": online,
        "projects": projects,
        "items": items,
    }


def adapt_majestic_server_feed(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Project the public RU/RO listing into the GOD dashboard contract."""
    result = payload.get("result")
    if (payload.get("code") != 200 or payload.get("status") is not True
        or not isinstance(result, Mapping) or result.get("ok") is not True
        or not isinstance(result.get("servers"), list)):
        raise ValueError("invalid Majestic public server feed")
    rows: dict[str, dict[str, Any]] = {}

    def counter(raw: object) -> int | None:
        return raw if type(raw) is int and raw >= 0 else None

    for raw in result["servers"]:
        if not isinstance(raw, Mapping):
            continue
        server_id = str(raw.get("id") or "").strip().upper()
        if not _SERVER_ID.fullmatch(server_id) or server_id in rows:
            continue
        project_id = "majestic" if server_id.startswith("RU") else "russiaonline"
        if raw.get("project") != project_id:
            continue
        extras = raw.get("extras")
        if isinstance(extras, Mapping) and extras.get("showInWebsite") is False:
            continue
        status = raw.get("status")
        if type(status) not in (bool, int) or status not in (0, 1):
            raise ValueError("invalid Majestic server state")
        tech_works = raw.get("techWorks") is True
        online = bool(status) and not tech_works
        players = counter(raw.get("players")) if online else None
        queue = counter(raw.get("queuedPlayers")) if online else None
        rows[server_id] = {
            "id": server_id, "project_id": project_id, "name": raw.get("name"),
            "online": online, "tech_works": tech_works,
            "players": players, "queued_players": queue,
            "players_reliable": players is not None, "players_valid": players is not None,
        }
    if not rows:
        raise ValueError("no public RU/RO servers in Majestic feed")

    def totals(items: list[dict[str, Any]]) -> dict[str, Any]:
        active = [row for row in items if row["online"]]
        reliable = bool(items) and all(row["players"] is not None for row in active)
        queue_known = bool(items) and all(row["queued_players"] is not None for row in active)
        return {
            "servers": len(items), "online": len(active), "players_reliable": reliable,
            "players": sum(row["players"] for row in active) if reliable else None,
            "queued_players": sum(row["queued_players"] for row in active) if queue_known else None,
        }

    items = sorted(rows.values(), key=lambda row: (row["project_id"], int(row["id"][2:])))
    return {
        "meta_ok": True, "servers": items, "totals": totals(items),
        "project_totals": {
            name: totals([row for row in items if row["project_id"] == name])
            for name in GAME_PROJECTS
        },
    }


class MikiGameServersClient:
    """Bounded, read-only client for public game-server status."""

    def __init__(self, url: str, *, timeout_seconds: float = 5.0) -> None:
        parsed = urlsplit(str(url).strip())
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("game-server status URL must be an absolute HTTPS URL")
        self.url = parsed.geturl()
        self.timeout_seconds = max(1.0, min(float(timeout_seconds), 10.0))

    def _fetch(self) -> Mapping[str, Any]:
        request = Request(
            self.url,
            headers={
                "Accept": "application/json",
                "User-Agent": "god-dynasty-status/1",
            },
            method="GET",
        )
        with urlopen(request, timeout=self.timeout_seconds) as response:  # noqa: S310
            if response.status != 200:
                raise OSError(f"game-server status returned HTTP {response.status}")
            final = urlsplit(response.geturl())
            expected = urlsplit(self.url)
            if (final.scheme, final.netloc, final.path) != (
                expected.scheme,
                expected.netloc,
                expected.path,
            ):
                raise OSError("game-server status redirected unexpectedly")
            content_type = str(response.headers.get("Content-Type") or "").lower()
            if "application/json" not in content_type:
                raise OSError("game-server status did not return JSON")
            body = response.read(MAX_GAME_SERVERS_RESPONSE_BYTES + 1)
        if len(body) > MAX_GAME_SERVERS_RESPONSE_BYTES:
            raise OSError("game-server status response is too large")
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError("game-server status payload must be an object")
        return adapt_majestic_server_feed(payload) if self.url == DEFAULT_GAME_SERVERS_URL else payload

    async def snapshot(self) -> Mapping[str, Any]:
        return await asyncio.to_thread(self._fetch)


class ServiceStatusService:
    """Privacy-minimized status projection backed by real heartbeats.

    The web process itself is `core`.  Other processes must publish a heartbeat;
    stale data is `unknown`, never optimistic `online`.
    """

    def __init__(
        self,
        database: Database,
        *,
        game_servers_health: Callable[[], Awaitable[Mapping[str, Any]]] | None = None,
        clock: Callable[[], datetime] | None = None,
        bot_ttl: timedelta = timedelta(minutes=3),
        game_servers_timeout_seconds: float = 6.0,
        cache_seconds: float = 20.0,
    ) -> None:
        self.database = database
        self.game_servers_health = game_servers_health
        self.clock = clock or (lambda: datetime.now(UTC))
        self.bot_ttl = bot_ttl
        self.game_servers_timeout_seconds = max(
            0.5, min(float(game_servers_timeout_seconds), 10.0)
        )
        self.cache_seconds = max(1.0, min(float(cache_seconds), 120.0))
        self._game_servers_cache: tuple[float, dict[str, Any]] | None = None
        self._game_servers_lock = asyncio.Lock()
        self._public_cache: tuple[float, dict[str, Any]] | None = None
        self._public_refresh_timeout = self.game_servers_timeout_seconds + 2.0

    async def heartbeat(
        self,
        service_key: str,
        state: str = "online",
        *,
        observed_at: datetime | None = None,
    ) -> None:
        if service_key not in PUBLIC_NAMES:
            raise ValueError("unsupported service key")
        if state not in VALID_STATES:
            raise ValueError("unsupported service state")
        now = self.clock().astimezone(UTC)
        observed = (observed_at or now).astimezone(UTC)
        await self.database.execute(
            """
            INSERT INTO service_heartbeats(service_key, state, observed_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(service_key) DO UPDATE SET
                state = excluded.state,
                observed_at = excluded.observed_at,
                updated_at = excluded.updated_at
            """,
            (service_key, state, _iso(observed), _iso(now)),
        )

    async def _heartbeat_state(
        self, service_key: str, *, ttl: timedelta
    ) -> tuple[str, str]:
        row = await self.database.fetchone(
            "SELECT state, observed_at FROM service_heartbeats WHERE service_key = ?",
            (service_key,),
        )
        now = self.clock().astimezone(UTC)
        if row is None:
            return "unknown", _iso(now)
        observed_text = str(row["observed_at"])
        if not self._heartbeat_is_current(observed_text, now, ttl):
            return "unknown", observed_text
        state = str(row["state"])
        return (state if state in VALID_STATES else "unknown"), observed_text

    @staticmethod
    def _heartbeat_is_current(observed_at: str, now: datetime, ttl: timedelta) -> bool:
        observed = _parse_iso(observed_at)
        return observed is not None and -timedelta(minutes=1) <= now - observed <= ttl

    async def _game_servers_state(self) -> dict[str, Any]:
        observed = _iso(self.clock())
        if self.game_servers_health is None:
            return _empty_game_servers(observed)
        loop = asyncio.get_running_loop()
        cached = self._game_servers_cache
        now_mono = loop.time()
        if cached is not None and now_mono - cached[0] < self.cache_seconds:
            return dict(cached[1])
        async with self._game_servers_lock:
            cached = self._game_servers_cache
            now_mono = loop.time()
            if cached is not None and now_mono - cached[0] < self.cache_seconds:
                return dict(cached[1])
            try:
                raw = await asyncio.wait_for(
                    self.game_servers_health(),
                    timeout=self.game_servers_timeout_seconds,
                )
                result = normalize_game_servers(raw, observed_at=observed)
            except (
                asyncio.TimeoutError,
                json.JSONDecodeError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ):
                previous_items = cached[1]["items"] if cached else []
                result = _empty_game_servers(
                    observed, items=_game_server_items(previous_items, meta_ok=False)
                )
            self._game_servers_cache = (loop.time(), result)
            return dict(result)

    async def snapshot(self) -> dict[str, Any]:
        now = self.clock().astimezone(UTC)
        checks = (
            asyncio.create_task(self._heartbeat_state("bot", ttl=self.bot_ttl)),
            asyncio.create_task(self._game_servers_state()),
        )
        try:
            bot, game_servers = await asyncio.gather(*checks)
        except BaseException:
            for check in checks:
                check.cancel()
            await asyncio.gather(*checks, return_exceptions=True)
            raise
        return {
            "ok": True,
            "updated_at": _iso(now),
            "services": [
                {
                    "id": "core",
                    "name": PUBLIC_NAMES["core"],
                    "status": "online",
                    "updated_at": _iso(now),
                },
                {
                    "id": "bot",
                    "name": PUBLIC_NAMES["bot"],
                    "status": bot[0],
                    "updated_at": bot[1],
                },
            ],
            "game_servers": game_servers,
        }

    async def run_public_refresh(self) -> None:
        """Refresh outside the request path, with one worker per web app."""
        loop = asyncio.get_running_loop()
        while True:
            try:
                async with asyncio.timeout(self._public_refresh_timeout):
                    snapshot = await self.snapshot()
                self._public_cache = (loop.time(), snapshot)
            except Exception as exc:
                LOGGER.warning("Public service status refresh failed (%s)", type(exc).__name__)
            await asyncio.sleep(self.cache_seconds)

    def public_snapshot(self) -> dict[str, Any]:
        now = self.clock().astimezone(UTC)
        observed_at = _iso(now)
        cached = self._public_cache
        if cached is None:
            return {
                "ok": True,
                "updated_at": None,
                "services": [
                    {"id": key, "name": name, "status": "online" if key == "core" else "unknown",
                     "updated_at": observed_at}
                    for key, name in PUBLIC_NAMES.items()
                ],
                "game_servers": _empty_game_servers(None),
            }

        cached_at, snapshot = cached
        expired = asyncio.get_running_loop().time() - cached_at >= (
            self.cache_seconds + self._public_refresh_timeout
        )
        heartbeat_ttls = {"bot": self.bot_ttl}
        services = []
        for item in snapshot["services"]:
            key = item["id"]
            ttl = heartbeat_ttls.get(key)
            if key == "core":
                item = {**item, "updated_at": observed_at}
            elif expired or (ttl is not None and not self._heartbeat_is_current(item["updated_at"], now, ttl)):
                item = {**item, "status": "unknown"}
            services.append(item)

        game_servers = snapshot["game_servers"]
        if expired:
            game_servers = {
                **_empty_game_servers(
                    game_servers["updated_at"],
                    items=_game_server_items(game_servers["items"], meta_ok=False),
                ),
                "data_delayed": True,
            }
        return {**snapshot, "services": services, "game_servers": game_servers}
