"""Authenticated, role-gated browser notification preferences."""

from __future__ import annotations

from aiohttp import web

from . import web as core
from .browser_notifications import (
    BrowserNotificationConflict, BrowserNotificationError,
    NOTIFICATION_CATEGORIES, STAFF_NOTIFICATION_CATEGORIES,
)
from .discord_access import can_decide_application
from .support_web import staff_support_permissions


_PATH = "/api/me/notifications"
_APPLICATION_SCOPE = ("application_status",)
_ERRORS = {
    "invalid_push_categories": "Проверьте выбранные категории уведомлений.",
    "invalid_push_enabled": "Проверьте настройку уведомлений.",
    "invalid_push_endpoint": "Браузер вернул некорректный адрес подписки.",
    "invalid_push_key": "Браузер вернул некорректный ключ подписки.",
    "invalid_push_subscription": "Не удалось подключить подписку браузера.",
    "push_device_already_linked": "Это устройство уже подключено к другому аккаунту GOD.",
    "push_device_limit": "Отключите одно из прежних устройств и попробуйте снова.",
    "push_opt_in_required": "Сначала включите уведомления в GOD.",
    "push_unavailable": "Уведомления в браузере временно недоступны.",
    "invalid_push_test_id": "Не удалось запустить проверку уведомлений.",
    "push_test_device_not_connected": "Подключите этот браузер в настройках уведомлений GOD.",
    "push_test_device_expired": "Подписка браузера истекла. Переподключите этот браузер.",
    "push_test_rate_limit": "Недавно уже запускали проверку. Подождите немного и попробуйте снова.",
    "push_test_unavailable": "Сервис доставки не принял тест. Попробуйте позже.",
    "unsupported_push_endpoint": "Этот браузер использует неподдерживаемый сервис уведомлений.",
}


def _json(payload: dict, *, status: int = 200) -> web.Response:
    response = core._json_response({"ok": status < 400, **payload}, status=status)
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _push_error(error: BrowserNotificationError) -> web.Response:
    code = str(error)
    if isinstance(error, BrowserNotificationConflict):
        status = 409
    elif code in {"push_unavailable", "push_test_unavailable"}:
        status = 503
    elif code == "push_test_rate_limit":
        status = 429
    else:
        status = 400
    return _json({"code": code, "error": _ERRORS.get(code, "Не удалось сохранить уведомления.")}, status=status)


async def _access(request: web.Request, *, mutate: bool) -> tuple[core.WebSession, tuple[str, ...], bool]:
    session = await core._require_login(request)
    scope = request.query.get("scope")
    if scope not in {None, "application"}:
        raise web.HTTPBadRequest(text="Неизвестный раздел уведомлений.")
    application_scope = scope == "application"
    if session.support_static_only and not application_scope:
        raise web.HTTPForbidden(text="Уведомления доступны участникам семьи и агентам поддержки.")
    if mutate:
        await core._require_csrf(request, session)
    settings = core._ctx(request).settings
    if application_scope:
        if await core._active_discord_member_roles(request, session.user_id) is None:
            raise web.HTTPForbidden(text="Уведомления о заявке доступны участникам сервера GOD.")
        await core._require_session_still_active(request, session)
        if mutate and settings.shadow_mode:
            raise web.HTTPConflict(text="Изменения уведомлений отключены в безопасном режиме.")
        return session, _APPLICATION_SCOPE, True
    try:
        roles = await core._fresh_roles(request, session, remember=False)
    except web.HTTPServiceUnavailable as error:
        if isinstance(error.__cause__, core.DiscordMemberNotFound):
            raise web.HTTPForbidden(text="Уведомления доступны участникам сервера GOD.") from None
        raise
    if mutate and settings.shadow_mode:
        raise web.HTTPConflict(text="Изменения уведомлений отключены в безопасном режиме.")
    staff, _ = staff_support_permissions(settings, int(session.user_id), roles)
    recruiter = can_decide_application(settings, int(session.user_id), roles)
    support_access = settings.member_role_id in roles or staff
    if not support_access and not recruiter:
        raise web.HTTPForbidden(text="Уведомления доступны участникам семьи и сотрудникам GOD.")
    allowed = tuple(category for category in NOTIFICATION_CATEGORIES if (
        category == "application_status"
        or (category == "application_new" and recruiter)
        or (category != "application_new" and support_access and (staff or category not in STAFF_NOTIFICATION_CATEGORIES))
    ))
    return session, allowed, False


def _categories(payload: dict, allowed: tuple[str, ...]) -> list[str]:
    categories = payload.get("categories")
    if not isinstance(categories, list) or not all(isinstance(item, str) and item in NOTIFICATION_CATEGORIES for item in categories):
        raise BrowserNotificationError("invalid_push_categories")
    if any(item not in allowed for item in categories):
        raise web.HTTPForbidden(text="У этого аккаунта нет доступа к выбранным уведомлениям.")
    return categories


def _present(state: dict, allowed: tuple[str, ...], application_scope: bool) -> dict:
    categories = [category for category in state["categories"] if category in allowed]
    return {
        **state,
        "enabled": state["enabled"] and (not application_scope or bool(categories)),
        "devices": [] if application_scope else state["devices"],
        "categories": categories,
        "allowed_categories": list(allowed),
    }


async def preferences(request: web.Request) -> web.Response:
    mutate = request.method == "PUT"
    session, allowed, application_scope = await _access(request, mutate=mutate)
    service = core._ctx(request).browser_notifications
    if not mutate:
        state = await service.state(session.user_id)
        if core._ctx(request).settings.shadow_mode:
            state = {**state, "available": False, "public_key": None}
        return _json(_present(state, allowed, application_scope))
    payload = await core._read_json(request)
    try:
        categories = _categories(payload, allowed)
        enabled = payload.get("enabled")
        if application_scope and enabled is True and not categories:
            raise BrowserNotificationError("invalid_push_categories")
        state = await service.set_preferences(
            session.user_id, enabled=enabled, categories=categories,
            staff_access=None if application_scope else "support_new" in allowed,
            visible_categories=allowed, application_scope=application_scope,
        )
    except BrowserNotificationError as error:
        return _push_error(error)
    return _json(_present(state, allowed, application_scope))


async def register_device(request: web.Request) -> web.Response:
    session, allowed, application_scope = await _access(request, mutate=True)
    service = core._ctx(request).browser_notifications
    payload = await core._read_json(request)
    try:
        categories = _categories(payload, allowed)
        if application_scope and not categories:
            raise BrowserNotificationError("invalid_push_categories")
        device = await service.subscribe(
            session.user_id, payload.get("subscription"), enable_categories=categories,
            staff_access=None if application_scope else "support_new" in allowed, visible_categories=allowed,
        )
    except BrowserNotificationError as error:
        return _push_error(error)
    return _json({
        "device_id": device["id"],
        "state": _present(await service.state(session.user_id), allowed, application_scope),
    }, status=201)


async def remove_device(request: web.Request) -> web.Response:
    session, _, application_scope = await _access(request, mutate=True)
    if application_scope:
        raise web.HTTPForbidden(text="Подключённые браузеры управляются в общих настройках уведомлений.")
    await core._ctx(request).browser_notifications.unsubscribe(session.user_id, request.match_info["device_id"])
    return web.Response(status=204, headers={"Cache-Control": "private, no-store"})


async def test_device(request: web.Request) -> web.Response:
    session, _, _ = await _access(request, mutate=True)
    service = core._ctx(request).browser_notifications
    payload = await core._read_json(request)
    await core._require_session_still_active(request, session)
    try:
        await service.test_device(session.user_id, payload.get("subscription"), payload.get("test_id"))
    except BrowserNotificationError as error:
        return _push_error(error)
    return _json({"provider_accepted": True}, status=202)


def add_routes(router: web.UrlDispatcher) -> None:
    router.add_get(_PATH, preferences, allow_head=False)
    router.add_put(_PATH, preferences)
    router.add_post(f"{_PATH}/devices", register_device)
    router.add_post(f"{_PATH}/devices/test", test_device)
    router.add_delete(f"{_PATH}/devices/{{device_id}}", remove_device)
