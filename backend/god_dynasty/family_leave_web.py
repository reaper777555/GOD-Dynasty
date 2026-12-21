"""Family leave API. Private records never use the public calendar projection."""

from __future__ import annotations

import re
from functools import wraps

from aiohttp import web

from . import web as core
from .family_leave import LeaveError, LeaveStore, can_review, presence_labels
from .member_return import load_open_return


async def may_see_periods(context, actor: int, roles: frozenset[int]) -> bool:
    if can_review(context.settings, actor, roles):
        return True
    return (context.settings.member_role_id in roles
            and await load_open_return(context.database, context.settings.guild_id, actor) is None)


async def _access(request: web.Request, *, reviewer: bool, write: bool) -> tuple[int, bool]:
    session = await core._require_login(request)
    if write:
        await core._require_csrf(request, session)
    if reviewer or write:
        roles = await core._fresh_roles(request, session, remember=False)
    else:
        roles = await core._roles_for_read(request, session)
    context = core._ctx(request)
    settings = context.settings
    actor = int(session.user_id)
    review = can_review(settings, actor, roles)
    if reviewer:
        if not review:
            raise web.HTTPForbidden(text="Рассмотрение отпусков доступно руководителю и заместителю.")
    elif settings.member_role_id not in roles or await load_open_return(context.database, settings.guild_id, actor):
        raise web.HTTPForbidden(text="Для доступа к отпускам нужна действующая роль FQ.")
    if write and settings.shadow_mode:
        raise web.HTTPConflict(text="Изменение отпусков отключено в безопасном режиме.")
    return actor, review


async def require_reviewer(request: web.Request, *, write: bool = False) -> int:
    actor, _ = await _access(request, reviewer=True, write=write)
    return actor


async def require_member(request: web.Request, *, write: bool = False) -> int:
    actor, _ = await _access(request, reviewer=False, write=write)
    return actor


def _endpoint(handler):
    @wraps(handler)
    async def handle(request: web.Request) -> web.Response:
        try:
            result = await handler(request)
        except LeaveError as error:
            status = {"binding": 409, "overlap": 409, "conflict": 409, "privacy": 503,
                      "forbidden": 403, "not_found": 404}.get(error.code, 400)
            response = core._json_response({"ok": False, "error": str(error)}, status=status)
        else:
            response = core._json_response({"ok": True, **result})
        response.headers["Cache-Control"] = "private, no-store"
        return response
    return handle


def _store(request: web.Request) -> LeaveStore:
    context = core._ctx(request)
    return LeaveStore(context.database, context.settings)


def _period(request: web.Request) -> dict[str, int]:
    period = {}
    for field in ("since", "until"):
        if field in request.query:
            values = request.query.getall(field)
            if len(values) != 1 or not re.fullmatch(r"[0-9]{1,12}", values[0]):
                raise web.HTTPBadRequest(text="Укажите границы календаря в секундах UTC.")
            period[field] = int(values[0])
    return period


def _request_id(request: web.Request) -> str:
    key = request.match_info["id"]
    if not re.fullmatch(r"[0-9a-f]{32}", key):
        raise web.HTTPNotFound(text="Заявка не найдена.")
    return key


@_endpoint
async def calendar(request: web.Request) -> dict:
    actor, review = await _access(request, reviewer=False, write=False)
    store = _store(request)
    period = _period(request)
    visible = ("name", "kind", "status", "availability", "starts_at", "ends_at", "ended_at")
    calendar_rows = await store.list_for(actor, **period)
    return {
        "items": [{field: row[field] for field in visible} for row in calendar_rows],
        "mine": await store.list_for(actor, mine=True, **period),
        "can_review": review, "user_id": str(actor),
    }


@_endpoint
async def staff_calendar(request: web.Request) -> dict:
    actor = await require_reviewer(request)
    items = await _store(request).list_for(actor, staff=True, include_pending=True, **_period(request))
    return {"items": items, "user_id": str(actor), "can_review": True}


@_endpoint
async def submit(request: web.Request) -> dict:
    actor = await require_member(request, write=True)
    payload = await core._read_json(request)
    required = {"starts_at", "ends_at", "availability"}
    if not required <= payload.keys() or payload.keys() - required - {"kind", "reason"}:
        raise web.HTTPBadRequest(text="Проверьте даты и поля заявки.")
    payload.setdefault("reason", "")
    return {"item": await _store(request).submit(actor, **payload)}


@_endpoint
async def finish(request: web.Request) -> dict:
    actor = await require_member(request, write=True)
    payload = await core._read_json(request)
    if payload.keys() != {"revision"}:
        raise web.HTTPBadRequest(text="Укажите текущую версию заявки.")
    return {"item": await _store(request).finish(actor, _request_id(request), revision=payload["revision"])}


@_endpoint
async def staff_finish(request: web.Request) -> dict:
    actor = await require_reviewer(request, write=True)
    payload = await core._read_json(request)
    if payload.keys() != {"revision"} or type(payload["revision"]) is not int or payload["revision"] < 1:
        raise web.HTTPBadRequest(text="Укажите текущую версию заявки.")
    return {"item": await _store(request).finish_by_staff(actor, _request_id(request), revision=payload["revision"])}


@_endpoint
async def decide(request: web.Request) -> dict:
    actor = await require_reviewer(request, write=True)
    key = _request_id(request)
    payload = await core._read_json(request)
    required = {"approve", "revision"}
    if (not required <= payload.keys() or payload.keys() - required - {"comment"}
            or type(payload["approve"]) is not bool or type(payload["revision"]) is not int):
        raise web.HTTPBadRequest(text="Укажите решение и текущую версию заявки.")
    store = _store(request)
    if payload["approve"]:
        owner = await store.pending_owner(key)
        if owner == actor:
            raise web.HTTPForbidden(text="Свою заявку должен рассмотреть другой руководитель.")
        context = core._ctx(request)
        roles = await core._active_discord_member_roles(request, str(owner))
        await core._require_session_still_active(request, await core._require_login(request))
        if (not roles or context.settings.member_role_id not in roles
                or await load_open_return(context.database, context.settings.guild_id, owner)):
            raise web.HTTPConflict(text="У заявителя нет действующей роли FQ.")
    return {"item": await store.decide(actor, key, **payload)}


@_endpoint
async def adjustment_notice(request: web.Request) -> dict:
    """Only economy staff may look up a current exemption when entering a manual deduction."""
    session, roles = await core._require_economy_admin(request)
    target = core._bounded_integer(request.match_info["user_id"], field="user_id", minimum=1,
                                   maximum=core.MAX_SQLITE_INTEGER)
    context = core._ctx(request)
    if not await may_see_periods(context, int(session.user_id), roles):
        raise web.HTTPForbidden(text="Для просмотра отпусков нужна роль FQ.")
    async with context.database.read_transaction() as connection:
        labels = await presence_labels(connection, context.settings.guild_id, user_id=target)
    return {"leave": labels.get(str(target))}


def add_routes(router: web.UrlDispatcher) -> None:
    router.add_get("/api/staff/adjustments/leave/{user_id}", adjustment_notice, allow_head=False)
    router.add_get("/api/me/leave", calendar, allow_head=False)
    router.add_get("/api/staff/leave", staff_calendar, allow_head=False)
    router.add_post("/api/me/leave", submit)
    router.add_post("/api/me/leave/{id}/finish", finish)
    router.add_post("/api/staff/leave/{id}/finish", staff_finish)
    router.add_post("/api/staff/leave/{id}/decision", decide)
