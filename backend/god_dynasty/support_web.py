"""Role-gated HTTP routes for the GOD help desk."""

from __future__ import annotations

import asyncio
import re
from uuid import UUID

from aiohttp import BodyPartReader, web

from . import web as core
from .config import Settings
from .member_identity import MemberIdentityConflict
from .support import CATEGORIES, FEEDBACK_DECISIONS, MAX_IMAGE_BYTES, STATUSES, SupportConflict, SupportNotFound


_DECISIONS = {"approve_static", "decline_static", *FEEDBACK_DECISIONS}
_ADMIN_ACTIONS = {"take", "release", "work", "wait", "close", "reopen", *_DECISIONS}
_IMAGE_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


def _private(response: web.Response) -> web.Response:
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _json(payload: dict, *, status: int = 200) -> web.Response:
    return _private(core._json_response({"ok": status < 400, **payload}, status=status))


def staff_support_permissions(settings: Settings, actor: int, roles: frozenset[int]) -> tuple[bool, bool]:
    admin = actor in settings.superadmin_user_ids or bool(roles & settings.leadership_role_ids)
    return admin or core._is_tech_support_agent(settings, roles), admin


async def _access(request: web.Request, *, mutate: bool = False) -> tuple[int, bool, bool, str | None]:
    session = await core._require_login(request)
    queue = request.path.startswith("/api/staff/support")
    if mutate:
        await core._require_csrf(request, session)
    active_member = False
    if session.support_static_only and not queue:
        roles = await core._active_discord_member_roles(request, session.user_id)
        if roles is None:
            raise web.HTTPForbidden(text="Обращение доступно участнику Discord-сервера GOD.")
        active_member = True
    elif mutate:
        roles = await core._fresh_roles(request, session, remember=False)
    else:
        roles = await core._roles_for_read(request, session, management=queue)
    settings = core._ctx(request).settings
    actor = int(session.user_id)
    can_read_queue, admin = staff_support_permissions(settings, actor, roles)
    application_id = None
    if queue and not can_read_queue:
        raise web.HTTPForbidden(text="Очередь обращений доступна агентам технической поддержки.")
    if not queue and not core._has_member_support_access(settings, session.user_id, roles):
        application_id = await core._ctx(request).support.application_context(actor)
        if application_id is None or (
            not active_member and await core._active_discord_member_roles(request, session.user_id) is None
        ):
            raise web.HTTPForbidden(text="Для доступа к обращениям нужна роль семьи GOD или действующая заявка.")
    if active_member or application_id is not None:
        await core._require_session_still_active(request, session)
    if mutate and settings.shadow_mode:
        raise web.HTTPConflict(text="Изменения обращений отключены в безопасном режиме.")
    return actor, queue, admin, application_id


async def _recheck_write_access(
    request: web.Request, previous: tuple[int, bool, bool, str | None],
) -> None:
    if await _access(request, mutate=True) != previous:
        raise web.HTTPForbidden(text="Доступ к обращению изменился. Обновите страницу.")


def _ticket_id(request: web.Request) -> str:
    value = request.match_info["ticket_id"]
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise web.HTTPNotFound(text="Обращение не найдено.")


def _number(value: str, *, minimum: int = 0, maximum: int = 2**53 - 1) -> int:
    if not re.fullmatch(r"[0-9]{1,16}", value) or not minimum <= int(value) <= maximum:
        raise web.HTTPBadRequest(text="Некорректное значение для загружаемой страницы.")
    return int(value)


async def _read_part(part: BodyPartReader, limit: int) -> bytes:
    body = bytearray()
    while chunk := await part.read_chunk(64 * 1024):
        if len(body) + len(chunk) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(body) + len(chunk))
        body.extend(chunk)
    return bytes(body)


async def _multipart(request: web.Request, allowed: frozenset[str]) -> tuple[dict, tuple[str, bytes] | None]:
    slots = core._ctx(request).upload_slots
    if slots is None:
        raise web.HTTPServiceUnavailable(text="Загрузка временно недоступна.")
    try:
        await asyncio.wait_for(slots.acquire(), timeout=1.0)
    except TimeoutError:
        raise web.HTTPTooManyRequests(text="Загрузка занята. Повторите запрос через несколько секунд.") from None
    try:
        payload = {}
        image = None
        try:
            async with asyncio.timeout(15):
                reader = await request.multipart()
                while part := await reader.next():
                    if not isinstance(part, BodyPartReader):
                        raise ValueError("Вложенные части запроса недоступны.")
                    if part.name == "image" and image is None and part.filename:
                        data = await _read_part(part, MAX_IMAGE_BYTES)
                        detected = await asyncio.to_thread(core._detect_image, data)
                        if not detected:
                            raise ValueError("Приложите корректный PNG, JPEG или WebP.")
                        image = (detected[0], data)
                    elif part.name in allowed and part.name not in payload and not part.filename:
                        payload[part.name] = (await _read_part(part, 20_000)).decode("utf-8")
                    else:
                        raise ValueError("Обращение содержит неизвестное или повторяющееся поле.")
        except TimeoutError:
            raise web.HTTPRequestTimeout(text="Загрузка заняла слишком много времени.") from None
        except (ValueError, AssertionError):
            raise web.HTTPBadRequest(text="Проверьте поля и вложение PNG, JPEG или WebP до 4 МБ.") from None
        return payload, image
    finally:
        slots.release()


async def _payload(request: web.Request, fields: set[str]) -> tuple[dict, tuple[str, bytes] | None]:
    if request.content_type == "multipart/form-data":
        return await _multipart(request, frozenset(fields))
    payload = await core._read_json(request)
    if set(payload) - fields:
        raise web.HTTPBadRequest(text="Обращение содержит неизвестные поля.")
    return payload, None


async def list_tickets(request: web.Request) -> web.Response:
    actor, staff, admin, application_id = await _access(request)
    status = request.query.get("status", "open")
    assignee = request.query.get("assignee", "all")
    category = request.query.get("category") or None
    number = request.query.get("number", "").strip().removeprefix("#").lower()
    if (status not in {*STATUSES, "open", "all"} or assignee not in {"all", "mine", "unassigned"}
            or category is not None and category not in CATEGORIES):
        raise web.HTTPBadRequest(text="Выберите подходящие фильтры.")
    if number and not re.fullmatch(r"[0-9a-f-]{1,36}", number):
        raise web.HTTPBadRequest(text="Введите номер обращения.")
    offset = _number(request.query.get("offset", "0"))
    try:
        result = await core._ctx(request).support.list_tickets(
            actor, staff=staff, status=status, status_assignee=assignee, number=number, offset=offset,
            application_id=application_id, category=category,
        )
    except SupportNotFound as exc:
        return _json({"error": str(exc)}, status=404)
    return _json({**result, "can_approve_static": staff and admin, "can_decide_feedback": staff and admin,
                  "static_only": application_id is not None})


async def create_ticket(request: web.Request) -> web.Response:
    access = await _access(request, mutate=True)
    actor, _, _, application_id = access
    key = core._idempotency_key(request)
    payload, image = await _payload(request, {"title", "body", "category", "proposed_static_id", "operation_id"})
    await _recheck_write_access(request, access)
    category = payload.get("category")
    if not isinstance(category, str) or category not in CATEGORIES:
        raise web.HTTPBadRequest(text="Выберите категорию обращения.")
    operation_id = payload.get("operation_id")
    if operation_id is not None and (
        not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
        or category != "feedback"
    ):
        raise web.HTTPBadRequest(text="Проверьте мероприятие и категорию заявки.")
    if application_id is not None and category != "static_id":
        raise web.HTTPForbidden(text="Заявителю доступно только исправление Static ID.")
    if category == "feedback":
        roles = await core._active_discord_member_roles(request, str(actor))
        if roles is None or core._ctx(request).settings.member_role_id not in roles:
            raise web.HTTPForbidden(text="Обратная связь доступна участникам семьи GOD с ролью FQ.")
        await _recheck_write_access(request, access)
    title = core._required_bounded_text(payload.get("title"), field="Тема", maximum=100)
    body = core._required_bounded_text(payload.get("body"), field="Описание", maximum=4000)
    try:
        ticket_id = await core._ctx(request).support.create(
            actor, key, category=category, title=title, body=body,
            proposed_static_id=payload.get("proposed_static_id"), image=image, application_id=application_id,
            operation_id=operation_id,
        )
    except SupportConflict as exc:
        return _json({"error": str(exc)}, status=409)
    except ValueError as exc:
        return _json({"error": str(exc)}, status=400)
    return _json({"ticket_id": ticket_id}, status=201)


async def ticket_receipt(request: web.Request) -> web.Response:
    actor, _, _, application_id = await _access(request)
    ticket_id = await core._ctx(request).support.owned_operation_ticket(
        actor, core._idempotency_key(request), application_id=application_id,
    )
    return _json({"ticket_id": ticket_id})


async def ticket_detail(request: web.Request) -> web.Response:
    actor, staff, admin, application_id = await _access(request)
    ticket_id = _ticket_id(request)
    before = _number(request.query["before"], minimum=1) if "before" in request.query else None
    try:
        result = await core._ctx(request).support.detail(
            ticket_id, actor, staff=staff, before=before, application_id=application_id,
        )
    except SupportNotFound as exc:
        return _json({"error": str(exc)}, status=404)
    return _json({**result, "can_approve_static": staff and admin, "can_decide_feedback": staff and admin,
                  "static_only": application_id is not None})


async def ticket_change(request: web.Request) -> web.Response:
    access = await _access(request, mutate=True)
    actor, staff, admin, application_id = access
    ticket_id = _ticket_id(request)
    key = core._idempotency_key(request)
    reply = request.path.endswith("/messages")
    confirmed_legacy_target = None
    confirmed_feedback_author = None
    reward_role_id = None
    if reply:
        payload, image = await _payload(request, {"body"})
        action = "reply"
        version = None
        body = core._required_bounded_text(payload.get("body"), field="Ответ", maximum=4000)
    else:
        payload = await core._read_json(request)
        action, version = payload.get("action"), payload.get("version")
        if (set(payload) - {"action", "version", "reason"} or not isinstance(action, str)
                or action not in _ADMIN_ACTIONS or type(version) is not int or version < 1):
            raise web.HTTPBadRequest(text="Некорректное действие или версия обращения.")
        if action in _DECISIONS and not admin:
            if action in FEEDBACK_DECISIONS:
                raise web.HTTPForbidden(text="Решение по обратной связи принимает руководство.")
            raise web.HTTPForbidden(text="Решение по Static ID принимает администрация.")
        body = (core._required_bounded_text(payload.get("reason"), field="Причина", maximum=1500)
                if action in {"close", *_DECISIONS} else None)
        image = None
    await _recheck_write_access(request, access)
    support = core._ctx(request).support
    try:
        if action == "approve_static":
            assert version is not None and body is not None
            if await support.has_static_approval_receipt(ticket_id, actor, key, version=version, reason=body):
                return _json({"ticket_id": ticket_id})
            candidate = await support.candidate_author(ticket_id)
            check_error = None
            try:
                if candidate is not None and await core._active_discord_member_roles(request, candidate) is None:
                    raise web.HTTPConflict(text="Кандидат больше не состоит на Discord-сервере GOD.")
                confirmed_legacy_target = await support.legacy_review_approval_target(ticket_id, version)
                if confirmed_legacy_target is not None:
                    from .majestic_roster_links_web import verify_legacy_review_target

                    await verify_legacy_review_target(request, confirmed_legacy_target)
            except (web.HTTPNotFound, web.HTTPConflict, web.HTTPServiceUnavailable) as exc:
                check_error = exc
            if candidate is not None or confirmed_legacy_target is not None or check_error is not None:
                await _recheck_write_access(request, access)
            if check_error is not None:
                # Another exact request may have committed during the external lookup.
                if await support.has_static_approval_receipt(ticket_id, actor, key, version=version, reason=body):
                    return _json({"ticket_id": ticket_id})
                raise check_error
        if action == "approve_feedback":
            assert version is not None and body is not None
            confirmed_feedback_author = await support.feedback_approval_target(
                ticket_id, actor, key, version=version, reason=body,
            )
            if confirmed_feedback_author is None:
                return _json({"ticket_id": ticket_id})
            settings = core._ctx(request).settings
            reward_role_id = settings.feedback_reward_role_id
            if reward_role_id is None:
                raise web.HTTPServiceUnavailable(text="Роль для награды GOD ещё не настроена.")
            author_roles = await core._active_discord_member_roles(request, str(confirmed_feedback_author))
            await _recheck_write_access(request, access)
            if author_roles is None or settings.member_role_id not in author_roles:
                # Another copy of this exact request may have completed during the Discord check.
                if await support.feedback_approval_target(ticket_id, actor, key, version=version, reason=body) is None:
                    return _json({"ticket_id": ticket_id})
                raise SupportConflict("У автора обратной связи больше нет роли FQ.")
        await support.change(ticket_id, actor, key, staff=staff, admin=admin,
                             action=action, version=version, body=body, image=image,
                             application_id=application_id, confirmed_legacy_target=confirmed_legacy_target,
                             reward_role_id=reward_role_id, confirmed_feedback_author=confirmed_feedback_author)
    except SupportNotFound as exc:
        return _json({"error": str(exc)}, status=404)
    except (SupportConflict, MemberIdentityConflict) as exc:
        return _json({"error": str(exc)}, status=409)
    return _json({"ticket_id": ticket_id})


async def ticket_attachment(request: web.Request) -> web.Response:
    actor, staff, _, application_id = await _access(request)
    ticket_id = _ticket_id(request)
    sequence = _number(request.match_info["sequence"], minimum=1)
    try:
        media_type, data = await core._ctx(request).support.attachment(
            ticket_id, sequence, actor, staff=staff, application_id=application_id,
        )
    except SupportNotFound as exc:
        return _json({"error": str(exc)}, status=404)
    return _private(web.Response(
        body=data, content_type=media_type,
        headers={"Content-Disposition": f'inline; filename="screenshot.{_IMAGE_EXTENSIONS[media_type]}"',
                 "Cross-Origin-Resource-Policy": "same-origin", "X-Content-Type-Options": "nosniff"},
    ))


def add_routes(router: web.UrlDispatcher) -> None:
    router.add_get("/api/me/support/receipt", ticket_receipt, allow_head=False)
    for root in ("/api/me/support", "/api/staff/support"):
        router.add_get(root, list_tickets, allow_head=False)
        router.add_get(root + "/{ticket_id}", ticket_detail, allow_head=False)
        router.add_post(root + "/{ticket_id}/messages", ticket_change)
        router.add_get(root + "/{ticket_id}/attachments/{sequence}", ticket_attachment, allow_head=False)
    router.add_post("/api/me/support", create_ticket)
    router.add_post("/api/staff/support/{ticket_id}/actions", ticket_change)
