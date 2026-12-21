"""Private tactical frames for active GOD members, independent of rank.

Any active member can create or view a room. Only its original session can
replace the latest frame or stop the presentation. A room lives in memory for
at most one hour, expires after 45 seconds of inactivity and has no history.
The map, its public data and ordinary links do not use this private API.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime

from aiohttp import web

from . import web as core
from .discord_access import AccessVersion, access_versions


_PATH = "/api/capture-map/room"
_ID = re.compile(r"[A-Za-z0-9_-]{32}")
_IDLE = 45
_LIFETIME = 3600
_ROLE_TTL = 30
_XY = ((-4100, 4300), (-4300, 7825))
_COLOR = re.compile(r"#[a-fA-F0-9]{6}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def _now() -> float:
    return asyncio.get_running_loop().time()


def _vector(values: object, ranges: tuple) -> bool:
    return isinstance(values, list) and len(values) == len(ranges) and all(
        type(value) in (float, int) and low <= value <= high for value, (low, high) in zip(values, ranges)
    )


def _valid_frame(frame: object) -> bool:
    # Keep these limits aligned with frontend/public/assets/god-map-plan.js.
    if (not isinstance(frame, dict) or frame.keys() - {"layers", "focus"} != {"v", "view", "flight", "plan"}
            or type(frame["v"]) is not int or frame["v"] != 1
            or not _vector(frame["view"], (*_XY, (0.01, 30)))):
        return False
    # Eleven visible layers. Bit 10 is the optional local landmark overlay.
    if "layers" in frame and (type(frame["layers"]) is not int or not 0 <= frame["layers"] <= 2047):
        return False
    focus = frame.get("focus")
    if focus is not None and (not isinstance(focus, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,48}", focus)):
        return False
    if frame["flight"] is not None and not _vector(
        frame["flight"], (*_XY, (0, 1200), (-100000, 100000), (-1.56, 1.56)),
    ):
        return False
    plan = frame["plan"]
    if (not isinstance(plan, dict) or plan.keys() != {"v", "active", "stages"}
            or type(plan["v"]) is not int or plan["v"] != 1
            or not isinstance(plan["stages"], list) or not 1 <= len(plan["stages"]) <= 8
            or type(plan["active"]) is not int or not 0 <= plan["active"] < len(plan["stages"])):
        return False
    remaining = 3200
    for stage in plan["stages"]:
        if not isinstance(stage, list) or len(stage) > 120:
            return False
        for mark in stage:
            if not isinstance(mark, dict) or mark.keys() - {"type", "points", "color", "label"}:
                return False
            kind, points, color = mark.get("type"), mark.get("points"), mark.get("color")
            if (kind not in ("player", "text", "climb", "shot", "sector", "route", "pen")
                    or not isinstance(color, str) or not _COLOR.fullmatch(color) or not isinstance(points, list)):
                return False
            if kind in ("route", "pen"):
                if not 2 <= len(points) <= 200:
                    return False
            elif len(points) != (2 if kind == "sector" else 1):
                return False
            remaining -= len(points)
            if remaining < 0 or not all(_vector(point, _XY) for point in points):
                return False
            label = mark.get("label", "")
            if (not isinstance(label, str) or _CONTROL.search(label) or label.strip() != label
                    or len(label.encode("utf-16-le")) > 64 or (kind == "text" and not label)):
                return False
    return len(json.dumps(plan, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 48000


def _reply(**fields) -> web.Response:
    response = core._json_response({"ok": True, **fields})
    response.headers["Cache-Control"] = "private, no-store"
    return response


@dataclass(slots=True)
class _Room:
    id: str
    presenter: str
    session_hash: str
    frame: dict
    deadline: float
    proof: tuple[AccessVersion, float]
    revision: int = 1
    expires: float = 0
    timer: asyncio.TimerHandle | None = None
    viewers: dict[str, tuple[AccessVersion, float]] = field(default_factory=dict)

    def summary(self) -> dict:
        return {"id": self.id, "revision": self.revision, "ttl": max(0, math.ceil(self.expires - _now()))}


async def _admit(request: web.Request, limiter: core.SlidingWindowLimiter, *, write: bool) -> core.WebSession:
    session = await core._require_login(request)
    if (request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}
            or ("Origin" in request.headers and not core._trusted_origin(request))):
        raise web.HTTPForbidden(text="Показ доступен только на сайте GOD.")
    if write:
        await core._require_csrf(request, session)
    if not await limiter.admit(session.user_id):
        raise web.HTTPTooManyRequests(text="Слишком частые запросы.", headers={"Retry-After": "5"})
    return session


async def _check_access(request, session, proof, *, host: bool) -> tuple[AccessVersion, float]:
    context = core._ctx(request)
    settings = context.settings
    uid = session.user_id
    version = (await access_versions(context.database, settings.guild_id, (uid,)))[uid]
    # Cache only this room's verified grant. Every request checks the live session,
    # the project's user/guild revocation counters and any unresolved return.
    # Renew on a presenter heartbeat (normally 15 s) before viewers hit the hard cutoff.
    refresh_after = _now() + (16 if host else 0)
    if proof is None or proof[0] != version or proof[1] <= refresh_after:
        if host:
            roles = await core._fresh_roles(request, session, remember=False)
        else:
            roles = await core._roles_for_read(request, session)
        if settings.member_role_id not in roles:
            raise web.HTTPForbidden(text="Нет доступа к показу.")
        proof = (version, _now() + _ROLE_TTL)
    if await core.load_open_return(context.database, settings.guild_id, int(uid)) is not None:
        raise web.HTTPForbidden(text="Участие в семье не подтверждено.")
    return proof


class _Rooms:
    def __init__(self):
        self.active: dict[str, _Room] = {}
        self.reads = core.SlidingWindowLimiter(per_client=12, global_limit=1000, window_seconds=10)
        self.writes = core.SlidingWindowLimiter(per_client=16, global_limit=160, window_seconds=10)

    def _drop(self, code: str) -> None:
        room = self.active.pop(code, None)
        if room and room.timer:
            room.timer.cancel()

    def _find(self, code: str) -> _Room:
        room = self.active.get(code)
        if room is None or room.expires <= _now():
            self._drop(code)
            raise web.HTTPNotFound(text="Показ завершён или не найден.")
        return room

    async def close(self, app: web.Application) -> None:
        for code in list(self.active):
            self._drop(code)

    async def write(self, request: web.Request) -> web.Response:
        session = await _admit(request, self.writes, write=True)
        if request.headers.get("Content-Encoding", "identity") != "identity":
            raise web.HTTPUnsupportedMediaType(text="Нужен несжатый JSON.")
        body = await core._read_strict_json(request, limit=49152)
        action, code = body.get("action"), body.get("id")
        if action not in ("create", "update", "stop"):
            raise web.HTTPBadRequest(text="Неизвестное действие.")
        fields = {"action", "frame"} if action == "create" else {"action", "id"}
        if action == "update":
            fields.add("frame")
        if body.keys() != fields or (action != "stop" and not _valid_frame(body["frame"])):
            raise web.HTTPBadRequest(text="Проверьте параметры показа.")

        context = core._ctx(request)
        digest = context.repository.digest("session", core._raw_session(request))
        room = None
        if action != "create":
            if not isinstance(code, str) or not _ID.fullmatch(code):
                raise web.HTTPBadRequest(text="Некорректный код показа.")
            room = self._find(code)
            if room.presenter != session.user_id or room.session_hash != digest:
                raise web.HTTPForbidden(text="Только ведущий может менять показ.")

        try:
            proof = await _check_access(request, session, room.proof if room else None, host=True)
            await core._require_session_still_active(request, session)
        except (web.HTTPForbidden, web.HTTPUnauthorized):
            if room is not None:
                self._drop(room.id)
            raise
        versions = await access_versions(context.database, context.settings.guild_id, (session.user_id,))
        if versions[session.user_id] != proof[0]:
            raise web.HTTPForbidden(text="Права изменились.")
        # No await between the final room lookup and replacement of the frame.
        if room is None:
            if any(r.presenter == session.user_id for r in self.active.values()):
                raise web.HTTPConflict(text="У вас уже есть активный показ.")
            if len(self.active) >= 8:
                raise web.HTTPTooManyRequests(text="Все места для показа заняты.")
            code = secrets.token_urlsafe(24)
            room = _Room(code, session.user_id, digest, body["frame"], _now() + _LIFETIME, proof)
            self.active[code] = room
        else:
            room = self._find(code)
            if action == "stop":
                self._drop(code)
                return _reply()
            room.proof = proof
            room.revision += 1
            room.frame = body["frame"]
            if room.timer:
                room.timer.cancel()
        room.expires = min(room.deadline, _now() + _IDLE)
        room.timer = asyncio.get_running_loop().call_later(room.expires - _now(), self._drop, code)
        return _reply(**room.summary())

    async def read(self, request: web.Request) -> web.Response:
        session = await _admit(request, self.reads, write=False)
        room = self._find(request.match_info["code"])
        context = core._ctx(request)
        digest = context.repository.digest("session", core._raw_session(request))
        proof = await _check_access(request, session, room.viewers.get(digest), host=False)
        guild = context.settings.guild_id
        if (not await context.database.fetchval(
            "SELECT 1 FROM web_sessions WHERE session_hash=? AND user_id=? AND revoked_at IS NULL "
            "AND expires_at>=? AND support_static_only=0",
            (room.session_hash, room.presenter, datetime.now(UTC).isoformat(timespec="seconds")),
        ) or await core.load_open_return(context.database, guild, int(room.presenter)) is not None):
            self._drop(room.id)
            raise web.HTTPNotFound(text="Показ завершён.")
        await core._require_session_still_active(request, session)
        versions = await access_versions(context.database, guild, (session.user_id, room.presenter))
        if versions[session.user_id] != proof[0]:
            raise web.HTTPForbidden(text="Права изменились.")
        if versions[room.presenter] != room.proof[0]:
            raise web.HTTPNotFound(text="Ведущий должен подтвердить доступ.")
        self._find(room.id)
        if min(room.proof[1], proof[1]) <= _now():
            raise web.HTTPServiceUnavailable(text="Ждём подтверждения доступа.", headers={"Retry-After": "3"})
        if len(room.viewers) >= 256:
            room.viewers = {key: grant for key, grant in room.viewers.items() if grant[1] > _now()}
        if len(room.viewers) < 256:
            room.viewers[digest] = proof
        data = room.summary()
        if request.query.get("since") != str(room.revision):
            data["frame"] = room.frame
        return _reply(**data)


def install_capture_rooms(app: web.Application) -> None:
    rooms = _Rooms()
    app.router.add_post(_PATH, rooms.write)
    app.router.add_get(_PATH + r"/{code:[A-Za-z0-9_-]{32}}", rooms.read)
    app.on_cleanup.append(rooms.close)
