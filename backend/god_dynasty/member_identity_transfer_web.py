"""Leadership-only confirmation of a disputed Static ID on an existing form."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from aiohttp import ClientError, web

from . import web as core
from . import member_transfer_access as access
from .discord_access import DiscordMemberNotFound, DiscordUnavailable, access_versions, can_review_restricted_return, site_role_ids
from .majestic_family_members import MEMBERS_FILE_NAME, SNAPSHOT_STALE_AFTER, read_current_members
from .majestic_roster_link_evidence import RosterLinkConflict, RosterLinkEvidenceUnavailable, read_roster_evidence
from .member_identity import MemberIdentityConflict, _application_identity
from . import member_transfer_review as review
from .security import PersonalDataError
from .member_identity_transfer import (
    _REVIEWABLE, TransferAccessChanged, confirm_identity_transfer, identity_transfer_details, matches_transfer_visit,
)
from .member_return import ReturnCaseConflict, _open, is_truncated_visit, joined_key


@dataclass(frozen=True)
class _Account:
    user_id: int
    state: str
    name: str | None = None
    joined: str | None = None
    roles: tuple[int, ...] = ()
    all_roles: frozenset[int] = frozenset()

    def public(self, names: dict[int, str]) -> dict:
        return {
            "id": str(self.user_id), "name": self.name, "state": self.state,
            "roles": [{"id": str(role), "name": names.get(role)} for role in self.roles],
        }


async def _member(context: core.WebContext, user_id: int) -> _Account:
    resolver = getattr(context.discord, "member_for", None)
    unknown = _Account(user_id, "unknown")
    if resolver is None:
        return unknown
    try:
        async with asyncio.timeout(5):
            member = await resolver(str(user_id))
        if not isinstance(member, dict):
            return unknown
        roles = core._discord_member_roles(member)
    except DiscordMemberNotFound:
        return _Account(user_id, "absent")
    except (DiscordUnavailable, ClientError, OSError, TimeoutError, ValueError):
        return unknown
    identity = member.get("user")
    joining = joined_key(member.get("joined_at"))
    if (not isinstance(identity, dict) or identity.get("id") != str(user_id) or identity.get("bot")
            or joining is None or datetime.fromisoformat(joining) > datetime.now(UTC) or member.get("pending")):
        return unknown
    labels = (member.get("nick"), identity.get("global_name"), identity.get("username"))
    name = next((v.strip()[:80] for v in labels if isinstance(v, str) and v.strip()), None)
    blocked = roles & (site_role_ids(context.settings) | context.settings.majestic_removable_family_role_ids)
    return _Account(user_id, "blocked" if blocked else "clear", name, joining, tuple(sorted(blocked)), roles)


async def _names(context: core.WebContext) -> dict[int, str]:
    lookup = getattr(context.discord, "guild_role_names", None)
    if lookup:
        try:
            async with asyncio.timeout(3):
                return await lookup()
        except (DiscordUnavailable, ClientError, OSError, TimeoutError, ValueError):
            pass
    return {}


async def _verify_roles(context: core.WebContext, user_id: int, *, permit_absence: bool) -> _Account:
    account = await _member(context, user_id)
    if account.state == "absent":
        if permit_absence:
            return account
        raise web.HTTPConflict(text="Кандидат отсутствует на сервере GOD.")
    if account.state == "unknown":
        raise web.HTTPServiceUnavailable(text="Discord не подтвердил аккаунт или дату входа. Повторите проверку.")
    if account.roles:
        names = await _names(context)
        who = "прежнего аккаунта" if permit_absence else "кандидата"
        labels = ", ".join(names.get(role) or str(role) for role in account.roles)
        raise web.HTTPConflict(text=f"У {who} остались роли GOD — {labels}. Проверьте доступ в Discord и повторите проверку.")
    return account


async def _open_claim(context, application_id, actor):
    claim = await context.database.fetchone(
        f"""SELECT t.*, a.version FROM member_identity_transfer_claims t JOIN applications a USING(application_id)
            WHERE t.guild_id=? AND t.application_id=? AND t.new_user_id=a.applicant_user_id
              AND a.closed_at IS NULL AND a.redacted_at IS NULL AND a.status IN ({_REVIEWABLE})
              AND t.old_secondary=0""", (context.settings.guild_id, application_id),
    )
    if claim is None:
        raise web.HTTPNotFound(text="Нет открытой заявки на перенос. Обновите карточку.")
    accounts = {claim["old_user_id"], claim["new_user_id"]}
    if (len(accounts) != 2 or actor in accounts or accounts & context.settings.superadmin_user_ids
            or accounts & {context.settings.majestic_recovery_owner_id, context.settings.discord_client_id,
                           context.settings.guild_id}):
        raise web.HTTPForbidden(text="Для этого аккаунта требуется отдельное решение руководства.")
    if claim["confirmed_at"] is not None:
        try:
            if not await review.needs_recheck(context.application_service, application_id, claim["version"]):
                raise web.HTTPNotFound(text="Перенос уже подтверждён. Обновите карточку.")
        except MemberIdentityConflict as exc:
            raise web.HTTPConflict(text=str(exc)) from exc
    return claim


_MISSING = "Персонажа нет в составе GOD на Majestic. Сверьте Static ID с кандидатом."


async def _prerequisites(context, claim, old: _Account, new: _Account) -> str | None:
    if new.roles:
        return "У нового аккаунта уже есть роли GOD. Снимите их в Discord (роль выдаст бот после одобрения заявки) и нажмите «Проверить снова»."
    if new.state == "absent":
        return "Попросите кандидата войти на сервер GOD и подать новую заявку."
    if "unknown" in (old.state, new.state):
        return "Discord не подтвердил данные. Повторите проверку через минуту."
    guild = context.settings.guild_id
    async with context.database.read_transaction() as conn:
        if not await matches_transfer_visit(conn, claim, new.joined):
            return "Кандидат заново вошёл в Discord. Нужна новая заявка."
        observed = await access._membership(conn, guild, new.user_id)
        if observed and observed["joined_at"] != new.joined and not is_truncated_visit(new.joined, observed["joined_at"]):
            return "Вход кандидата изменился. Откройте актуальную заявку."
        new_case = await _open(conn, guild, new.user_id)
        if new_case and new_case.application_id not in (None, claim["application_id"]):
            return "Кандидат уже связан с другой заявкой. Сверьте его анкету."
        if await (await conn.execute(
            f"""SELECT 1 FROM applications WHERE applicant_user_id=? AND closed_at IS NULL
                AND status IN ({_REVIEWABLE},'accepted_pending_role')""", (old.user_id,),
        )).fetchone():
            return "Сначала завершите рассмотрение активной заявки прежнего аккаунта."
        identities = context.application_service.identities
        owner = await identities.resolve_static(guild, claim["static_id"], connection=conn)
        candidate = await identities.get(guild, new.user_id, connection=conn)
        if claim["confirmed_at"] is not None:
            if old.roles:
                return access.CHANGED
            try:
                await review.manual_review(conn, context.application_service, claim["application_id"],
                                           claim["version"] + 1, claim["static_id"], None, recheck=True)
            except MemberIdentityConflict as exc:
                return str(exc)
        elif (owner is None or owner.user_id != old.user_id or owner.binding_revision != claim["old_binding_revision"]
                or candidate and (candidate.verified or candidate.static_id != claim["static_id"])):
            return "Привязка изменилась. Сверьте персонажа и аккаунты в составе GOD."
        for account in (old, new):
            if await identities.has_static_reservation(conn, guild, account.user_id, claim["static_id"]):
                return "Сначала завершите ожидающую выдачу роли."
        if await (await conn.execute(
            """SELECT 1 FROM majestic_roster_secondary_characters WHERE guild_id=? AND discord_user_id IN (?,?)
               UNION ALL SELECT 1 FROM majestic_roster_links WHERE guild_id=? AND status='pending'
               AND (discord_user_id IN (?,?) OR static_id=?) LIMIT 1""",
            (guild, old.user_id, new.user_id, guild, old.user_id, new.user_id, claim["static_id"]),
        )).fetchone():
            return "Проверьте дополнительные персонажи и незавершённые привязки в составе GOD."
    path = context.settings.majestic_family_snapshot_path
    if path is None:
        return "Проверка состава Majestic сейчас недоступна."
    roster = await asyncio.to_thread(read_current_members, path.with_name(MEMBERS_FILE_NAME))
    observed = joined_key(roster.get("observed_at"))
    if (roster.get("status") != "ready" or not observed
            or not timedelta(0) <= datetime.now(UTC) - datetime.fromisoformat(observed) <= SNAPSHOT_STALE_AFTER):
        return "Дождитесь обновления состава GOD на Majestic и повторите проверку."
    if not any(row["static_id"] == claim["static_id"] for row in roster["members"]):
        return _MISSING
    return None


async def _manual_evidence(context, claim, version):
    try:
        application = await context.application_service.get(claim["application_id"], include_personal=True)
        if (not application or application.version != version or application.applicant_user_id != claim["new_user_id"]
                or not application.personal_data):
            raise web.HTTPConflict(text=access.CHANGED)
        if application.status == "needs_info":
            raise web.HTTPConflict(text="Верните анкету на рассмотрение перед ручной проверкой.")
        name, static = _application_identity(application.personal_data)
        if not name or static != claim["static_id"]:
            raise web.HTTPConflict(text="Имя или Static ID в анкете не совпадают с заявкой на перенос.")
        image = application.personal_data.get("image")
        if isinstance(image, dict) and image.get("base64") and not image.get("sha256"):
            raise web.HTTPNotFound()
        await core._application_screenshot_bytes(context, application)
    except (PersonalDataError, web.HTTPNotFound):
        raise web.HTTPConflict(text="Нет доступного скриншота этой заявки. Запросите новую анкету со снимком.") from None
    try:
        listed, head = await read_roster_evidence(
            context.database, context.settings, static, manual_application_at=claim["created_at"],
        )
        if listed is not None and claim["confirmed_at"] is None:
            raise web.HTTPConflict(text=access.CHANGED)
        async with context.database.read_transaction() as conn:
            await review._evidence(conn, claim, head)
    except (RosterLinkConflict, RosterLinkEvidenceUnavailable, MemberIdentityConflict) as exc:
        raise web.HTTPConflict(text=str(exc)) from exc
    return name, head


async def _readiness(context, claim, old: _Account, new: _Account, actor, roles):
    issue = await _prerequisites(context, claim, old, new)
    recheck = claim["confirmed_at"] is not None
    manual = issue == _MISSING or (recheck and not issue)
    async with context.database.read_transaction() as conn:
        guild = context.settings.guild_id
        exited, _ = await access.matching_exit(conn, guild, old, claim["application_id"])
        if manual and not exited and old.state == "clear":
            exited = await review.confirmed_game_exit(conn, claim, await _open(conn, guild, old.user_id), old.joined)
        approval, hint = await access.plan(context, conn, claim, old, exited)
        if recheck and (approval or not exited):
            approval, hint = None, access.CHANGED
    if manual:
        try:
            await _manual_evidence(context, claim, claim["version"])
            issue = None
        except web.HTTPConflict as exc:
            issue = exc.text
    if not issue and not hint and (approval or manual):
        hint = await access.hierarchy(context, old, new, actor, roles)
    return exited, approval, issue or hint, manual


async def status(request: web.Request) -> web.Response:
    session, roles = await core._require_staff(request)
    context = core._ctx(request)
    actor = int(session.user_id)
    if not can_review_restricted_return(context.settings, actor, roles):
        raise web.HTTPForbidden(text="Привязку проверяет руководство GOD.")
    if context.settings.shadow_mode or context.application_service is None:
        raise web.HTTPServiceUnavailable(text="Проверка переноса сейчас недоступна.")
    app_id = request.match_info["application_id"]
    claim = await _open_claim(context, app_id, actor)
    old, new = await asyncio.gather(_member(context, claim["old_user_id"]), _member(context, claim["new_user_id"]))
    names = await _names(context) if old.roles or new.roles else {}
    exited, approval, hint, manual = await _readiness(context, claim, old, new, actor, roles)
    live = await core._fresh_roles(request, session)
    if not can_review_restricted_return(context.settings, actor, live):
        raise web.HTTPForbidden(text="Discord не подтвердил права руководителя.")
    await core._require_session_still_active(request, session)
    if dict(await _open_claim(context, app_id, actor)) != dict(claim):
        raise web.HTTPConflict(text="Заявка изменилась. Обновите карточку.")
    response = core._json_response({"old": old.public(names), "new": new.public(names),
                                    **({"manual_review": True} if manual else {}),
                                    "exit_confirmed": exited, "ready": hint is None, "hint": hint,
                                    **({"auto_revoke": True} if approval and not hint else {})})
    response.headers["Cache-Control"] = "private, no-store"
    return response


# Only one in-flight request per old account in this web process. SQLite checks
# and Discord readback remain authoritative across retries and restarts.
_inflight: set[tuple[int, int]] = set()


async def _auto_revoke(request, session, claim, version, actor, reason, payload):
    context = core._ctx(request)
    app_id = claim["application_id"]

    async def current_roles():
        live = await core._fresh_roles(request, session)
        if not can_review_restricted_return(context.settings, actor, live):
            raise web.HTTPForbidden(text="Discord не подтвердил права руководителя.")
        await core._require_session_still_active(request, session)
        current = await _open_claim(context, app_id, actor)
        if current["version"] != version or any(current[k] != claim[k] for k in claim.keys()):
            raise web.HTTPConflict(text=access.CHANGED)
        return live

    async def read_old():
        return await _member(context, claim["old_user_id"])

    live, old, new = await asyncio.gather(current_roles(), read_old(), _member(context, claim["new_user_id"]))
    if (payload["revoke_from"] != str(old.user_id) or payload["revoke_roles"] != [str(r) for r in old.roles]):
        raise web.HTTPConflict(text=access.CHANGED)
    _, approval, hint, manual = await _readiness(context, await _open_claim(context, app_id, actor), old, new, actor, live)
    if hint or not approval or manual != ("screenshot_checked" in payload):
        raise web.HTTPConflict(text=hint or access.CHANGED)

    async def revalidate():
        current, candidate = await asyncio.gather(current_roles(), _member(context, claim["new_user_id"]))
        if current != live:
            raise web.HTTPConflict(text=access.CHANGED)
        issue = await _prerequisites(context, claim, old, candidate)
        if manual and issue == _MISSING:
            await _manual_evidence(context, claim, version)
        elif issue or manual:
            raise web.HTTPConflict(text=issue or access.CHANGED)

    await access.authorize(context, claim, version, actor, reason, old, approval)
    if old.roles:
        checked = await access.remove_roles(context, claim, actor, old, read_old, revalidate)
    else:
        await revalidate()
        checked = await read_old()
    if checked.state not in ("clear", "absent") or checked.joined != old.joined:
        raise web.HTTPConflict(text=access.RETRY)
    await access.receipt(context, claim, actor, checked, approval)


async def confirm(request: web.Request) -> web.Response:
    session, roles = await core._require_staff(request)
    await core._require_csrf(request, session)
    context = core._ctx(request)
    settings = context.settings
    actor = int(session.user_id)
    if not can_review_restricted_return(settings, actor, roles):
        raise web.HTTPForbidden(text="Перенос Static ID подтверждает руководство GOD.")
    if settings.shadow_mode:
        raise web.HTTPConflict(text="В безопасном режиме перенос недоступен.")
    service = context.application_service
    if service is None or settings.majestic_family_snapshot_path is None:
        raise web.HTTPServiceUnavailable(text="Проверка состава и заявок сейчас недоступна.")
    payload = await core._read_json(request)
    manual = payload.get("screenshot_checked") is True and payload.get("identity_confirmed") is True
    fields = {"expected_version", "reason"}
    if manual:
        fields.update(("screenshot_checked", "identity_confirmed"))
    auto = payload.keys() == fields | {"revoke_from", "revoke_roles"}
    if not auto and payload.keys() != fields:
        raise web.HTTPBadRequest(text="Подтвердите текущую версию заявки и укажите основание.")
    version = core._bounded_integer(payload["expected_version"], field="Версия заявки", minimum=1, maximum=2**53-1)
    reason = payload["reason"]
    if not isinstance(reason, str) or not 10 <= len(reason.strip()) <= 500 or not any(c.isalpha() for c in reason):
        raise web.HTTPBadRequest(text="Опишите словами, как проверили владельца Static ID, от 10 до 500 символов.")
    claim = await identity_transfer_details(context.database, settings.guild_id, request.match_info["application_id"])
    if claim is None:
        raise web.HTTPNotFound(text="Заявка на проверку привязки не найдена.")
    if actor in (claim["new_user_id"], claim["old_user_id"]) or settings.majestic_recovery_owner_id in (
        claim["old_user_id"], claim["new_user_id"],
    ) or any(
        user in settings.superadmin_user_ids for user in (claim["new_user_id"], claim["old_user_id"])
    ):
        raise web.HTTPForbidden(text="Для этого аккаунта требуется отдельное решение руководства.")
    if claim["confirmed_at"] is not None:
        application = await service.get(claim["application_id"])
        if not application or application.version != version:
            raise web.HTTPConflict(text=access.CHANGED)
        try:
            if not await review.needs_recheck(service, claim["application_id"], version):
                return core._json_response({"ok": True})
        except MemberIdentityConflict as exc:
            raise web.HTTPConflict(text=str(exc)) from exc
        if not manual or auto:
            raise web.HTTPConflict(text=review.CHANGED)
    current = await _open_claim(context, claim["application_id"], actor)
    if current["version"] != version or any(current[key] != claim[key] for key in claim.keys()):
        raise web.HTTPConflict(text=access.CHANGED)

    key = settings.guild_id, claim["old_user_id"]
    if key in _inflight:
        raise web.HTTPConflict(text="Перенос уже выполняется. Дождитесь окончания и обновите заявку.")
    _inflight.add(key)
    try:
        if auto:
            await _auto_revoke(request, session, claim, version, actor, reason.strip(), payload)
        # Discard earlier proof after revocation. A late gateway event can
        # invalidate the first snapshot. Repeat reads only, never DELETE.
        for attempt in range(2):
            try:
                return await _finish(request, session, current, version, actor, reason, manual)
            except (MemberIdentityConflict, ReturnCaseConflict) as error:
                if auto and not attempt and isinstance(error, TransferAccessChanged):
                    continue
                raise web.HTTPConflict(text=str(error)) from error
    finally:
        _inflight.discard(key)


async def _finish(request, session, claim, version, actor, reason, manual):
    context = core._ctx(request)
    settings, service = context.settings, context.application_service
    users = tuple(map(str, (actor, claim["old_user_id"], claim["new_user_id"])))
    proof = await access_versions(context.database, settings.guild_id, users)
    new, old, roster = await asyncio.gather(
        _verify_roles(context, claim["new_user_id"], permit_absence=False),
        _verify_roles(context, claim["old_user_id"], permit_absence=True),
        asyncio.to_thread(read_current_members, settings.majestic_family_snapshot_path.with_name(MEMBERS_FILE_NAME)),
    )
    live_roles = await core._fresh_roles(request, session)
    if not can_review_restricted_return(settings, actor, live_roles):
        raise web.HTTPForbidden(text="Discord не подтвердил права руководителя.")
    now = datetime.now(UTC)
    observed_at = roster.get("observed_at")
    if (roster.get("status") != "ready" or not observed_at
            or not timedelta(0) <= now - datetime.fromisoformat(observed_at) <= SNAPSHOT_STALE_AFTER):
        raise web.HTTPServiceUnavailable(text="Нужен свежий подтверждённый состав Majestic.")
    character = next((row for row in roster["members"] if row["static_id"] == claim["static_id"]), None)
    head = None
    if manual:
        issue = await _prerequisites(context, claim, old, new)
        if issue != _MISSING and (issue or claim["confirmed_at"] is None):
            raise web.HTTPConflict(text=issue or access.CHANGED)
        name, head = await _manual_evidence(context, claim, version)
        if hint := await access.hierarchy(context, old, new, actor, live_roles):
            raise web.HTTPConflict(text=hint)
        live_roles = await core._fresh_roles(request, session)
        if not can_review_restricted_return(settings, actor, live_roles):
            raise web.HTTPForbidden(text="Discord не подтвердил права руководителя.")
    elif character is None:
        raise web.HTTPConflict(text="Персонажа нет в подтверждённом составе GOD на Majestic.")
    else:
        name = character["name"]
    applicant_joining = new.joined
    if applicant_joining is None or datetime.fromisoformat(applicant_joining) > now:
        raise web.HTTPConflict(text="Вход кандидата в Discord не подтверждён.")
    await core._require_session_still_active(request, session)
    async with context.database.read_transaction() as conn:
        exited, old_joining = await access.matching_exit(conn, settings.guild_id, old, claim["application_id"])
        if manual and not exited:
            source = await _open(conn, settings.guild_id, old.user_id)
            if not await review.confirmed_game_exit(conn, claim, source, old.joined):
                raise web.HTTPConflict(text=access.CHANGED)
            old_joining = source.current_joined_at
    await confirm_identity_transfer(
        context.database, service.identities, claim=claim, expected_version=version, actor_id=actor,
        evidence_note=reason.strip(), candidate_joined_at=applicant_joining, old_joined_at=old_joining,
        verified_character_name=name, access_proof=proof, now=now,
        applications=service, manual_head=head,
    )
    return core._json_response({"ok": True})
