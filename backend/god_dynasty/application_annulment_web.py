"""Staff-only reversal of a verified GOD admission."""

from __future__ import annotations

from datetime import datetime
from urllib.parse import quote

from aiohttp import ClientError, ClientTimeout, web

from . import web as core
from .application_annulment import ApplicationAlreadyAnnulled, ApplicationAnnulment
from .applications import ApplicationConflictError, ApplicationNotFoundError
from .config import Settings
from .discord_access import DiscordMemberNotFound, DiscordUnavailable
from .member_return import joined_key


def can_annul_application(settings: Settings, user_id: int, roles: frozenset[int]) -> bool:
    allowed_roles = {settings.leader_role_id, settings.deputy_role_id} | settings.tech_support_agent_role_ids
    return not settings.shadow_mode and (user_id in settings.superadmin_user_ids or bool(roles & allowed_roles))


async def _guild_member(discord: core.DiscordClient, user_id: str) -> tuple[frozenset[int], str] | None:
    try:
        member = await discord.member_for(user_id)
    except DiscordMemberNotFound:
        return None
    user = member.get("user")
    joined_at = joined_key(member.get("joined_at"))
    if not isinstance(user, dict) or user.get("id") != user_id or user.get("bot") or not joined_at:
        raise DiscordUnavailable("Discord returned unverified membership")
    return core._discord_member_roles(member), joined_at


async def _confirm_family_role_removed(
    discord: core.DiscordClient, settings: Settings, *, user_id: str, application_id: str, accepted_at: datetime,
) -> None:
    token = settings.discord_token
    if not token:
        raise DiscordUnavailable("Discord bot authentication unavailable")
    member = await _guild_member(discord, user_id)
    if member is None:
        return
    roles, joined_at = member
    protected_roles = settings.staff_role_ids | settings.leadership_role_ids | settings.tech_support_agent_role_ids
    if roles & protected_roles:
        raise ApplicationConflictError("У участника есть полномочия команды. Сначала проверьте его доступы.")
    if settings.member_role_id not in roles:
        return
    if datetime.fromisoformat(joined_at) > accepted_at:
        raise ApplicationConflictError("Участник позднее вступил на сервер заново. Проверьте текущий приём.")

    url = f"{core.DISCORD_API}/guilds/{settings.guild_id}/members/{user_id}/roles/{settings.member_role_id}"
    headers = {
        "Authorization": f"Bot {token}",
        "X-Audit-Log-Reason": quote(f"GOD: admission annulled for application {application_id}", safe=""),
    }
    try:
        async with discord.session.delete(url, headers=headers, timeout=ClientTimeout(total=6)) as response:
            if response.status not in {204, 404}:
                raise DiscordUnavailable(f"Discord role removal failed ({response.status})")
    except (ClientError, TimeoutError):
        # A response can be lost after Discord applies the removal. Read back before moving the application.
        pass
    current = await _guild_member(discord, user_id)
    if current is None:
        return
    current_roles, current_joined = current
    if current_joined != joined_at:
        raise ApplicationConflictError("Участник сменил вход на сервер во время проверки.")
    if settings.member_role_id in current_roles:
        raise DiscordUnavailable("Discord did not confirm family role removal")


async def annul_application(request: web.Request) -> web.Response:
    session, roles = await core._require_staff(request)
    await core._require_csrf(request, session)
    core._idempotency_key(request)
    context = core._ctx(request)
    settings = context.settings
    actor = int(session.user_id)
    if not can_annul_application(settings, actor, roles):
        raise web.HTTPForbidden(text="Недостаточно прав для отмены приёма.")
    if context.application_service is None:
        raise web.HTTPServiceUnavailable(text="Заявки временно недоступны.")
    body = await core._read_json(request)
    version = core._bounded_integer(
        body.get("expected_version"), field="Версия заявки", minimum=1, maximum=core.MAX_SQLITE_INTEGER,
    )
    reason = core._optional_bounded_text(body.get("reason"), field="Причина", maximum=1000)
    if not reason:
        raise web.HTTPBadRequest(text="Укажите причину отмены приёма.")
    service = ApplicationAnnulment(context.application_service)
    application_id = str(request.match_info["application_id"])
    try:
        target = await service.prepare(application_id, expected_version=version)
        if target.applicant_user_id == actor or target.applicant_user_id in settings.superadmin_user_ids:
            raise web.HTTPForbidden(text="Отмена для этого аккаунта недоступна.")
        await core._require_session_still_active(request, session)
        await _confirm_family_role_removed(
            context.discord, settings, user_id=str(target.applicant_user_id),
            application_id=application_id, accepted_at=target.accepted_at,
        )
        application = await service.finish(target, actor_user_id=actor, reason=reason)
    except ApplicationAlreadyAnnulled as exc:
        application = exc.application
    except ApplicationNotFoundError as exc:
        raise web.HTTPNotFound(text="Заявка не найдена.") from exc
    except ApplicationConflictError as exc:
        raise web.HTTPConflict(text=str(exc)) from exc
    except DiscordUnavailable as exc:
        raise web.HTTPServiceUnavailable(text="Не удалось подтвердить снятие роли FQ в Discord. Повторите операцию.") from exc
    return core._json_response({"ok": True, "application": core._staff_application_payload(application),
                                "admission_annulled": True})


def add_routes(router: web.UrlDispatcher) -> None:
    router.add_post("/api/staff/applications/{application_id}/annul", annul_application)
