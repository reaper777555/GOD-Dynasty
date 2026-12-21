"""Staff preview, confirmation and delivery receipts for manual roster links."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import UUID

from aiohttp import web

from . import web as core
from .discord_access import DiscordMemberNotFound, DiscordUnavailable, DiscordUserNotFound
from .majestic_roster_links import (
    RosterLink, RosterLinkConflict, RosterLinkEvidenceUnavailable, RosterLinkLegacyConflict,
    RosterLinkStore, can_link_roster_member,
)
from .member_identity import MemberIdentityConflict, _game_name_words, normalize_static_id, split_legacy_nickname
from .recruitment_cases import CASE_KINDS, RecruitmentCases
from .support import LegacyReviewTarget, SupportConflict
from .support_web import staff_support_permissions


def _reply(payload: dict, *, status: int = 200) -> web.Response:
    response = core._json_response({"ok": True, **payload}, status=status)
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _access(request: web.Request, *, write: bool = False) -> tuple[int, RosterLinkStore, bool, bool]:
    session = await (core._require_csrf(request) if write else core._require_login(request))
    context = core._ctx(request)
    actor_id = int(session.user_id)
    roles = await core._fresh_roles(request, session)
    if not can_link_roster_member(context.settings, actor_id, roles):
        raise web.HTTPForbidden(text="Ручная привязка доступна рекрутерам и руководству GOD.")
    if write and context.settings.shadow_mode:
        raise web.HTTPConflict(text="Привязка недоступна в безопасном режиме.")
    applications = context.application_service
    if applications is None or applications.outbox is None:
        raise web.HTTPServiceUnavailable(text="Сервис привязки Discord недоступен.")
    store = RosterLinkStore(context.database, context.settings, applications.identities, applications.outbox)
    can_read_support, _ = staff_support_permissions(context.settings, actor_id, roles)
    can_link_secondary = can_link_roster_member(context.settings, actor_id, roles, character_kind="secondary")
    return actor_id, store, can_link_secondary, can_read_support


def _pair(payload: dict, *, commit: bool = False) -> tuple[str, str]:
    fields = {"static_id", "discord_user_id"}
    if commit:
        fields.add("discord_joined_at")
        if "character_kind" in payload:
            if payload["character_kind"] not in ("primary", "secondary"):
                raise web.HTTPBadRequest(text="Укажите, какого персонажа нужно привязать.")
            fields.add("character_kind")
            if payload["character_kind"] == "secondary":
                fields.add("primary_static_id")
    if payload.keys() != fields:
        raise web.HTTPBadRequest(text="Укажите Static ID и Discord ID из проверки аккаунта.")
    static_id = normalize_static_id(payload["static_id"])
    if static_id is None or static_id != payload["static_id"]:
        raise web.HTTPBadRequest(text="Укажите корректный Static ID.")
    discord_id = payload["discord_user_id"]
    if (not isinstance(discord_id, str) or len(discord_id) < 15
            or not core.DISCORD_SNOWFLAKE.fullmatch(discord_id) or int(discord_id) >= 2 ** 63):
        raise web.HTTPBadRequest(text="Скопируйте числовой ID пользователя Discord.")
    return static_id, discord_id


def _joined_at(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= 40:
        try:
            joined = datetime.fromisoformat(value)
            if joined.utcoffset() is not None:
                return joined.astimezone(UTC).isoformat()
        except (ValueError, OverflowError):
            pass
    return None


@dataclass(frozen=True, slots=True)
class _DiscordAccount:
    display_name: str
    joined_at: str
    has_family_role: bool
    nickname: str

    def matches_roster_character(self, static_id: str, character_name: str) -> bool:
        name, claimed_id, _ = split_legacy_nickname(self.nickname)
        game_name = _game_name_words(character_name)[:1]
        return bool(
            self.has_family_role and claimed_id == static_id and game_name
            and _game_name_words(name.partition("|")[0])[:1] == game_name
        )


async def _discord_account(request: web.Request, discord_id: str) -> _DiscordAccount:
    context = core._ctx(request)
    try:
        member = await context.discord.member_for(discord_id)
        roles = core._discord_member_roles(member)
    except DiscordUserNotFound as error:
        raise web.HTTPNotFound(text="Discord не нашёл пользователя с этим ID. Скопируйте ID пользователя заново.") from error
    except DiscordMemberNotFound as error:
        raise web.HTTPNotFound(text="Этот пользователь ещё не на сервере GOD в Discord.") from error
    except DiscordUnavailable as error:
        raise web.HTTPServiceUnavailable(text="Не удалось проверить участника Discord. Повторите попытку.") from error
    user = member.get("user")
    joined_at = _joined_at(member.get("joined_at"))
    if not isinstance(user, dict) or user.get("id") != discord_id or joined_at is None:
        raise web.HTTPServiceUnavailable(text="Discord не подтвердил точный аккаунт или дату входа.")
    if user.get("bot") is True or user.get("system") is True:
        raise web.HTTPConflict(text="Привязать можно только аккаунт участника.")
    display_name = next((value.strip() for value in (member.get("nick"), user.get("global_name"), user.get("username"))
                         if isinstance(value, str) and value.strip()), discord_id)
    nickname = member.get("nick")
    return _DiscordAccount(display_name[:80], joined_at, context.settings.member_role_id in roles,
                           nickname if isinstance(nickname, str) else "")


async def _legacy_conflict_response(
    request: web.Request, error: RosterLinkLegacyConflict, store: RosterLinkStore, *,
    static_id: str, discord_id: str, can_read_support: bool, can_open_review: bool,
    character_name: str | None = None, account: _DiscordAccount | None = None,
) -> web.Response:
    payload = {"ok": False, "error": str(error), "code": "legacy_identity_conflict"}
    support = core._ctx(request).support
    if can_read_support and support is not None and support.guild_id == store.settings.guild_id:
        ticket_id, can_open = await support.legacy_review_status(int(discord_id), static_id)
        if ticket_id is not None:
            payload["ticket_id"] = ticket_id
        elif can_open and can_open_review:
            try:
                name = character_name or await store.character(static_id)
                member = account or await _discord_account(request, discord_id)
                if member.matches_roster_character(static_id, name):
                    payload["eligible_staff_review"] = True
            except (RosterLinkConflict, RosterLinkEvidenceUnavailable, web.HTTPException):
                pass
    return _reply(payload, status=409)


async def _receipt(store: RosterLinkStore, link: RosterLink) -> dict:
    status, reason = link.status, link.reason
    nickname_status = None
    if status == "linked":
        identity = await store.binding(link)
        if identity is None:
            status, reason = "failed", "binding_or_source_changed"
        elif link.character_kind == "primary":
            nickname_status = identity.sync_status
    payload = {"id": link.id, "status": status, "reason": reason, "nickname_status": nickname_status}
    if link.character_kind == "secondary":
        payload["character_kind"] = link.character_kind
    return {"link": payload}


async def preview_link(request: web.Request) -> web.Response:
    _, store, can_link_secondary, can_read_support = await _access(request, write=True)
    static_id, discord_id = _pair(await core._read_json(request))
    try:
        name = await store.character(static_id)
        primary_static_id = None
        async with store.database.read_transaction() as connection:
            await store.require_resolved_identity(connection, int(discord_id))
            identity = await store.identities.get(store.settings.guild_id, int(discord_id), connection=connection)
            if identity is not None and identity.verified and identity.static_id != static_id:
                if not can_link_secondary:
                    raise RosterLinkConflict("У аккаунта уже есть основной персонаж. Твинка может привязать руководство.")
                primary_static_id = identity.static_id
            await store.check_pair(connection, static_id, int(discord_id),
                                   character_kind="secondary" if primary_static_id else "primary",
                                   primary_static_id=primary_static_id)
    except RosterLinkLegacyConflict as error:
        return await _legacy_conflict_response(
            request, error, store, static_id=static_id, discord_id=discord_id, can_read_support=can_read_support,
            can_open_review=can_link_secondary, character_name=name,
        )
    except RosterLinkConflict as error:
        raise web.HTTPConflict(text=str(error)) from error
    except RosterLinkEvidenceUnavailable as error:
        raise web.HTTPServiceUnavailable(text=str(error)) from error
    account = await _discord_account(request, discord_id)
    preview = {"static_id": static_id, "character_name": name, "discord_user_id": discord_id,
               "discord_name": account.display_name, "discord_joined_at": account.joined_at,
               "has_family_role": account.has_family_role}
    if primary_static_id is not None:
        preview["primary_static_id"] = primary_static_id
    return _reply(preview)


async def confirm_link(request: web.Request) -> web.Response:
    actor_id, store, can_link_secondary, can_read_support = await _access(request, write=True)
    key = core._idempotency_key(request)
    payload = await core._read_json(request)
    static_id, discord_id = _pair(payload, commit=True)
    expected_join = _joined_at(payload["discord_joined_at"])
    if expected_join is None:
        raise web.HTTPBadRequest(text="Сначала проверьте аккаунт Discord.")
    pair = {"actor_user_id": actor_id, "static_id": static_id, "discord_user_id": int(discord_id),
            "discord_joined_at": expected_join, "idempotency_key": key}
    secondary = payload.get("character_kind") == "secondary"
    if secondary:
        if not can_link_secondary:
            raise web.HTTPForbidden(text="Твинка может привязать только руководство GOD.")
        primary = payload["primary_static_id"]
        if not isinstance(primary, str) or normalize_static_id(primary) != primary or primary == static_id:
            raise web.HTTPBadRequest(text="Сначала проверьте основного персонажа этого аккаунта.")
        pair.update(character_kind="secondary", primary_static_id=primary)

    async def refresh_access() -> tuple[bool, bool]:
        current_actor, _, current_secondary, current_support = await _access(request, write=True)
        if current_actor != actor_id or (secondary and not current_secondary):
            raise web.HTTPForbidden(text="Права на подтверждение привязки изменились.")
        return current_secondary, current_support

    account = None
    try:
        receipt = await store.replay(**pair)
        if receipt is not None:
            await refresh_access()
            return _reply(await _receipt(store, receipt))
        try:
            account = await _discord_account(request, discord_id)
            if account.joined_at != expected_join:
                raise RosterLinkConflict("Участник вышел или вошёл в Discord повторно. Проверьте аккаунт заново.")
            can_link_secondary, can_read_support = await refresh_access()
            link = await store.queue(**pair)
        except (web.HTTPNotFound, web.HTTPConflict, web.HTTPServiceUnavailable,
                RosterLinkConflict, RosterLinkEvidenceUnavailable):
            # The same request may have committed while the target evidence was being read.
            can_link_secondary, can_read_support = await refresh_access()
            receipt = await store.replay(**pair)
            if receipt is not None:
                return _reply(await _receipt(store, receipt))
            raise
    except RosterLinkLegacyConflict as error:
        return await _legacy_conflict_response(
            request, error, store, static_id=static_id, discord_id=discord_id, can_read_support=can_read_support,
            can_open_review=can_link_secondary, account=account,
        )
    except RosterLinkConflict as error:
        raise web.HTTPConflict(text=str(error)) from error
    except RosterLinkEvidenceUnavailable as error:
        raise web.HTTPServiceUnavailable(text=str(error)) from error
    return _reply(await _receipt(store, link), status=202)


async def verify_legacy_review_target(request: web.Request, target: LegacyReviewTarget) -> None:
    context = core._ctx(request)
    applications = context.application_service
    if applications is None or applications.outbox is None:
        raise web.HTTPServiceUnavailable(text="Сервис привязки Discord недоступен.")
    store = RosterLinkStore(context.database, context.settings, applications.identities, applications.outbox)
    try:
        name = await store.character(target.static_id)
    except RosterLinkConflict as error:
        raise web.HTTPConflict(text=str(error)) from error
    except RosterLinkEvidenceUnavailable as error:
        raise web.HTTPServiceUnavailable(text=str(error)) from error
    account = await _discord_account(request, str(target.author))
    if (not account.matches_roster_character(target.static_id, name) or account.joined_at != target.joined_at
            or _game_name_words(name)[:1] != _game_name_words(target.source_given_name)):
        raise web.HTTPConflict(text="Состав Majestic или профиль Discord изменился. Нужна повторная сверка.")


async def _require_legacy_review_actor(request: web.Request, actor_id: int) -> None:
    current_actor, _, admin, can_read_support = await _access(request, write=True)
    if current_actor != actor_id or not admin or not can_read_support:
        raise web.HTTPForbidden(text="Открыть проверку старого Static ID может руководство GOD.")


async def open_legacy_review(request: web.Request) -> web.Response:
    actor_id, store, admin, can_read_support = await _access(request, write=True)
    if not admin or not can_read_support:
        raise web.HTTPForbidden(text="Открыть проверку старого Static ID может руководство GOD.")
    context = core._ctx(request)
    support = context.support
    if support is None or support.guild_id != store.settings.guild_id:
        raise web.HTTPServiceUnavailable(text="Сервис техподдержки недоступен.")
    key = core._idempotency_key(request)
    static_id, discord_id = _pair(await core._read_json(request))
    operation = {"actor": actor_id, "author": int(discord_id), "key": key, "static_id": static_id}
    try:
        if (ticket_id := await support.legacy_open_receipt(**operation)) is not None:
            await _require_legacy_review_actor(request, actor_id)
            return _reply({"ticket_id": ticket_id}, status=201)
        try:
            marker = await support.legacy_review_marker(operation["author"])
            if marker is None:
                raise RosterLinkConflict("Старая привязка уже проверена. Откройте проверку аккаунта заново.")
            name = await store.character(static_id)
            account = await _discord_account(request, discord_id)
            if not account.matches_roster_character(static_id, name):
                raise RosterLinkConflict("Discord не подтвердил семейную роль, имя персонажа и Static ID в нике.")
        except (RosterLinkConflict, RosterLinkEvidenceUnavailable,
                web.HTTPNotFound, web.HTTPConflict, web.HTTPServiceUnavailable):
            await _require_legacy_review_actor(request, actor_id)
            if (ticket_id := await support.legacy_open_receipt(**operation)) is not None:
                return _reply({"ticket_id": ticket_id}, status=201)
            raise
        await _require_legacy_review_actor(request, actor_id)
        async with store.database.transaction() as connection:
            ticket_id, created = await support.open_legacy_review(
                connection, **operation, joined_at=account.joined_at,
                legacy_marker=marker, source_given_name=name.split(maxsplit=1)[0],
            )
            if created:
                await context.repository.audit(
                    actor_user_id=str(actor_id), action="support_legacy_identity_review_opened",
                    target_type="support_ticket", target_id=ticket_id, connection=connection,
                    detail={"target_discord_user_id": discord_id, "legacy_conflict_detected_at": marker},
                )
    except (RosterLinkConflict, MemberIdentityConflict, SupportConflict) as error:
        raise web.HTTPConflict(text=str(error)) from error
    except RosterLinkEvidenceUnavailable as error:
        raise web.HTTPServiceUnavailable(text=str(error)) from error
    return _reply({"ticket_id": ticket_id}, status=201)


async def link_status(request: web.Request) -> web.Response:
    actor_id, store, can_link_secondary, _ = await _access(request)
    link_id = request.match_info["link_id"]
    try:
        if str(UUID(link_id)) != link_id:
            raise ValueError
    except ValueError:
        raise web.HTTPNotFound(text="Привязка не найдена.") from None
    link = await store.get(link_id)
    if link is None or (not can_link_secondary and (link.character_kind != "primary" or link.actor_user_id != actor_id)):
        raise web.HTTPNotFound(text="Привязка не найдена.")
    return _reply(await _receipt(store, link))


async def roster_link_members(request: web.Request) -> web.Response:
    actor_id, store, _, _ = await _access(request)
    context = core._ctx(request)
    state = await core._read_majestic_roster(context)
    members = state.get("members", [])
    linked = await store.linked_discord_accounts() if members else {}
    outside = set()
    if linked and (batch_lookup := getattr(context.discord, "roster_members", None)) is not None:
        try:
            current = await batch_lookup()
        except DiscordUnavailable:
            pass
        else:
            viewer = current.get(str(actor_id))
            if viewer is not None and not viewer.bot:
                outside = {static_id for static_id, user_id in linked.items() if user_id not in current}
    return _reply({
        "status": state["status"], "observed_at": state.get("observed_at"),
        **({"login_required": True} if state.get("login_required") else {}),
        "members": [
            {**{field: member[field] for field in ("static_id", "name", "online", "rank") if field in member},
             "discord_linked": member["static_id"] in linked,
             **({"discord_link_status": "outside_server"} if member["static_id"] in outside else {})}
            for member in members
        ],
    })


async def roster_link_receipts(request: web.Request) -> web.Response:
    actor_id, store, can_link_secondary, _ = await _access(request)
    receipts = await store.latest_receipt_ids(actor_id, can_link_secondary=can_link_secondary)
    return _reply({"receipts": receipts})


async def recruitment_cases(request: web.Request) -> web.Response:
    actor_id, store, _, _ = await _access(request)
    service = RecruitmentCases(store.database, store.settings.guild_id)
    return _reply(await service.status(actor_id, datetime.now(UTC)))


async def claim_recruitment_case(request: web.Request) -> web.Response:
    actor_id, store, _, _ = await _access(request, write=True)
    static_id, kind = request.match_info["static_id"], request.match_info["kind"]
    if normalize_static_id(static_id) != static_id or kind not in CASE_KINDS:
        raise web.HTTPNotFound(text="Случай сверки не найден.")
    service = RecruitmentCases(store.database, store.settings.guild_id)
    now = datetime.now(UTC)
    if not await service.claim(static_id=static_id, kind=kind, actor_id=actor_id, now=now):
        raise web.HTTPConflict(text="Случай изменился, уже назначен или сверка устарела. Обновите список.")
    return _reply(await service.status(actor_id, now))


async def recruiter_report_delivery(request: web.Request) -> web.Response:
    await core._require_staff(request, leadership=True)
    context = core._ctx(request)
    raw_day = request.query.get("day", "")
    try:
        if date.fromisoformat(raw_day).isoformat() != raw_day:
            raise ValueError
    except ValueError:
        raise web.HTTPBadRequest(text="Укажите дату отправки сводки.") from None
    service = RecruitmentCases(context.database, context.settings.guild_id)
    return _reply({"delivery": await service.delivery(raw_day)})


def add_routes(router: web.UrlDispatcher) -> None:
    router.add_get("/api/staff/majestic-roster-links/members", roster_link_members)
    router.add_get("/api/staff/majestic-roster-links/receipts", roster_link_receipts)
    router.add_get("/api/staff/majestic-roster-links/cases", recruitment_cases)
    router.add_post("/api/staff/majestic-roster-links/cases/{static_id}/{kind}/claim", claim_recruitment_case)
    router.add_get("/api/staff/reports/recruiter-channel", recruiter_report_delivery)
    router.add_post("/api/admin/majestic-roster-links/preview", preview_link)
    router.add_post("/api/admin/majestic-roster-links/legacy-review", open_legacy_review)
    router.add_post("/api/admin/majestic-roster-links", confirm_link)
    router.add_get("/api/admin/majestic-roster-links/{link_id}", link_status)
