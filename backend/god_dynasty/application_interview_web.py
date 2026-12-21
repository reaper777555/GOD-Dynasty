"""Staff controls for asynchronous Discord interview delivery."""

from __future__ import annotations

import uuid

from aiohttp import web

from . import web as core
from .application_interview import INTERVIEW_REQUEST_STATUSES, WebInterviews
from .applications import ApplicationConflictError, ApplicationDecisionPermissionError, ApplicationNotFoundError
from .discord_access import DiscordUnavailable, can_decide_application, can_review_restricted_return
from .member_return_staff import ReturnReviewAccessDenied, require_return_staff_action
from .outbox import OutboxService


async def _require_recruiter(request: web.Request, *, modifying: bool = False) -> int:
    session, roles = await core._require_staff(request)
    actor_id = int(session.user_id)
    context = core._ctx(request)
    if not can_decide_application(context.settings, actor_id, roles):
        raise web.HTTPForbidden(text="Обзвон доступен рекрутерам и руководству.")
    if modifying:
        try:
            await require_return_staff_action(
                context.database, request.match_info["application_id"], reviewer=True,
                leadership=can_review_restricted_return(context.settings, actor_id, roles),
                service=context.application_service,
            )
        except ReturnReviewAccessDenied as exc:
            raise web.HTTPForbidden(text=str(exc)) from exc
    return actor_id


def _store(request: web.Request) -> WebInterviews:
    context = core._ctx(request)
    return WebInterviews(OutboxService(context.database), context.settings.guild_id)


async def staff_application_interview(request: web.Request) -> web.Response:
    await _require_recruiter(request)
    context = core._ctx(request)
    application_id = request.match_info["application_id"]
    application = await context.database.fetchone(
        "SELECT status, redacted_at, closed_at FROM applications WHERE application_id=?", (application_id,),
    )
    if application is None or application["redacted_at"] is not None:
        raise web.HTTPNotFound(text="Заявка не найдена.")
    receipt_id = request.query.get("receipt_id")
    if receipt_id is not None:
        try:
            if str(uuid.UUID(receipt_id)) != receipt_id:
                raise ValueError
        except ValueError:
            raise web.HTTPBadRequest(text="Неверный номер вызова.") from None
    receipt = await _store(request).receipt(application_id, receipt_id)
    if receipt_id is not None and receipt is None:
        raise web.HTTPNotFound(text="Вызов по этой заявке не найден.")
    result = {"ok": True, "receipt": receipt}
    if request.query.get("channels") == "1":
        if application["closed_at"] is not None or application["status"] not in INTERVIEW_REQUEST_STATUSES:
            raise web.HTTPConflict(text="Для этой заявки обзвон недоступен.")
        try:
            result["channels"] = await context.discord.interview_voice_options()
        except DiscordUnavailable:
            raise web.HTTPServiceUnavailable(text="Список войсов Discord пока недоступен.") from None
    return core._json_response(result, status=200)


async def staff_request_application_interview(request: web.Request) -> web.Response:
    await core._require_csrf(request)
    key = core._idempotency_key(request)
    payload = await core._read_json(request)
    actor_id = await _require_recruiter(request, modifying=True)
    if core._ctx(request).settings.shadow_mode:
        raise web.HTTPConflict(text="Отправка обзвона недоступна в безопасном режиме.")
    if set(payload) != {"voice_channel_id", "expected_version"}:
        raise web.HTTPBadRequest(text="Укажите голосовой канал и актуальную версию заявки.")
    voice_id = payload["voice_channel_id"]
    if not isinstance(voice_id, str) or not core.DISCORD_SNOWFLAKE.fullmatch(voice_id) or int(voice_id) <= 0:
        raise web.HTTPBadRequest(text="Неверный голосовой канал.")
    version = core._bounded_integer(
        payload["expected_version"], field="Версия заявки", minimum=1, maximum=core.MAX_SQLITE_INTEGER,
    )
    try:
        receipt = await _store(request).queue(request.match_info["application_id"], actor_id, int(voice_id), version, key)
    except ApplicationDecisionPermissionError as exc:
        raise web.HTTPForbidden(text=str(exc)) from exc
    except ApplicationNotFoundError:
        raise web.HTTPNotFound(text="Заявка не найдена.") from None
    except ApplicationConflictError as exc:
        raise web.HTTPConflict(text=str(exc)) from None
    return core._json_response({"ok": True, "receipt": receipt}, status=202 if receipt["status"] == "pending" else 200)


def add_routes(router: web.UrlDispatcher) -> None:
    path = "/api/staff/applications/{application_id}/interview"
    router.add_get(path, staff_application_interview, allow_head=False)
    router.add_post(path, staff_request_application_interview)
