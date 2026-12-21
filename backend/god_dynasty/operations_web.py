"""Family operation schedules, rankings, and staff decisions over HTTP."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, time, timedelta, timezone

from aiohttp import web

from . import web as core
from .family_operations import OperationError, OperationStore
from .gatherings import Gatherings
from .operation_results import OperationResultError, OperationResults, member_qualification_issues


_OPERATION_ID = re.compile(r"[0-9a-f]{32}")
_PARTICIPANT_ID = re.compile(r"[1-9][0-9]{16,18}")
_MSK = timezone(timedelta(hours=3))


def _reply(payload: dict, *, status: int = 200) -> web.Response:
    response = core._json_response({"ok": status < 400, **payload}, status=status)
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _access(request: web.Request, *, staff: bool, write: bool = False) -> int:
    session = await core._require_login(request)
    context = core._ctx(request)
    if write:
        await core._require_csrf(request, session)
        roles = await core._fresh_roles(request, session, remember=False)
    else:
        roles = await core._roles_for_read(request, session, management=staff)
    actor = int(session.user_id)
    settings = context.settings
    allowed = (
        actor in settings.superadmin_user_ids or bool(roles & settings.leadership_role_ids)
        if staff else settings.member_role_id in roles
    )
    if not allowed:
        raise web.HTTPForbidden(text="Мероприятия доступны участникам семьи, управление доступно руководству.")
    if write and settings.shadow_mode:
        raise web.HTTPConflict(text="Изменение мероприятий отключено в безопасном режиме.")
    return actor


def _services(request: web.Request) -> tuple[OperationStore, OperationResults]:
    context = core._ctx(request)
    settings = context.settings
    archive = settings.database_path.with_name("majestic-captures.json") if settings.capture_results_channel_id is not None else None
    return OperationStore(context.database), OperationResults(
        context.database, settings.guild_id, capture_archive=archive,
        capture_publish_from=settings.capture_results_publish_from,
        marathon_channel_id=settings.marathon_channel_id,
    )


def _operation_id(request: web.Request) -> str:
    value = request.match_info["operation_id"]
    if not _OPERATION_ID.fullmatch(value):
        raise web.HTTPNotFound(text="Мероприятие не найдено.")
    return value


async def _voice_channels(request: web.Request) -> list[dict[str, str]]:
    context = core._ctx(request)
    settings = context.settings
    allowed = settings.voice_activity_channel_ids - {
        settings.afk_channel_id, *settings.waiting_channel_ids, *settings.interview_channel_ids,
    }
    channels = await Gatherings(context.database, settings.guild_id).channels()
    known = {row["id"]: row["name"] for row in channels["voice_channels"]}
    return sorted(
        ({"id": str(value), "name": known.get(str(value), f"Войс {value}"),
          "url": f"https://discord.com/channels/{settings.guild_id}/{value}"} for value in allowed),
        key=lambda channel: (channel["name"].casefold(), channel["id"]),
    )


def _preset(channels: list[dict[str, str]]) -> dict:
    now = datetime.now(_MSK).replace(second=0, microsecond=0)
    monday = now.date() + timedelta(days=7 - now.weekday())
    end = datetime.combine(monday, time.min, tzinfo=_MSK)
    return {
        "title": "Операция 2КК", "starts_at": now.isoformat(), "ends_at": end.isoformat(),
        "channel_ids": [channel["id"] for channel in channels
                        if re.search(r"(?:voice|семья-и-друзья)-\d+$", channel["name"], re.IGNORECASE)],
        "voice_step_minutes": 15, "voice_max_points": 60,
        "prizes": {"first": 750_000, "second": 450_000, "third": 300_000, "market": 250_000, "site": 250_000},
    }


def _staff(request: web.Request) -> bool:
    return request.path.startswith("/api/staff/")


async def list_operations(request: web.Request) -> web.Response:
    staff = _staff(request)
    await _access(request, staff=staff)
    store, _ = _services(request)
    operations = await store.list(staff=staff)
    payload: dict = {"operations": operations}
    if staff:
        channels = await _voice_channels(request)
        payload.update(voice_channels=channels, preset=_preset(channels))
    return _reply(payload)


async def _attach_names(request: web.Request, rows: list[dict]) -> None:
    ids = sorted({str(row["user_id"]) for row in rows})
    if not ids:
        return
    context = core._ctx(request)
    records = await context.database.fetchall(
        """
        SELECT target.value AS user_id,
               COALESCE(NULLIF(TRIM(observed.display_name), ''),
                        NULLIF(TRIM(identity.display_name), ''),
                        NULLIF(TRIM(profile.display_name), '')) AS display_name
        FROM json_each(?) AS target
        LEFT JOIN family_member_observations AS observed
            ON observed.user_id=CAST(target.value AS INTEGER) AND observed.has_family_role=1
        LEFT JOIN member_identities AS identity
            ON identity.user_id=CAST(target.value AS INTEGER) AND identity.guild_id=?
           AND identity.proof IN ('accepted','roster','admin')
        LEFT JOIN member_profiles AS profile ON profile.user_id=target.value
        """, (json.dumps(ids), context.settings.guild_id),
    )
    names = {record["user_id"]: record["display_name"] for record in records if record["display_name"]}
    if missing := set(ids) - names.keys():
        reader = getattr(context.discord, "_guild_role_members", None)
        if reader is not None:
            try:
                members = await reader()
            except core.DiscordUnavailable:
                members = {}
            for user_id in missing:
                member = members.get(user_id)
                if member is not None and not member.bot:
                    names[user_id] = member.display_name
    for row in rows:
        row["display_name"] = names.get(str(row["user_id"])) or f"Участник {str(row['user_id'])[-4:]}"


async def _attach_marathon_posts(request: web.Request, operation_id: str, rows: list[dict]) -> None:
    by_user = {str(row["user_id"]): row for row in rows if row.get("marathon_evidence_version") is not None}
    if not by_user:
        return
    context = core._ctx(request)
    guild_id = context.settings.guild_id
    posts = await context.database.fetchall(
        """SELECT * FROM (
               SELECT user_id,channel_id,message_id,posted_at,
                      ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY posted_at DESC,message_id DESC) AS position
               FROM family_operation_marathon_posts
               WHERE operation_id=? AND guild_id=? AND CAST(user_id AS TEXT) IN (SELECT value FROM json_each(?))
           ) WHERE position<=20 ORDER BY user_id,position""",
        (operation_id, guild_id, json.dumps(list(by_user))),
    )
    for post in posts:
        by_user[str(post["user_id"])].setdefault("marathon_posts", []).append({
            "url": f"https://discord.com/channels/{guild_id}/{post['channel_id']}/{post['message_id']}",
            "posted_at": datetime.fromtimestamp(post["posted_at"], UTC).isoformat(),
        })


async def get_operation(request: web.Request) -> web.Response:
    staff = _staff(request)
    actor = await _access(request, staff=staff)
    operation_id = _operation_id(request)
    store, results = _services(request)
    try:
        operation = await store.get(operation_id, staff=staff)
        rows = await results.standings(operation, include_unqualified=True)
        for row in rows:
            row.pop("gathering_progress", None)
        winners = await results.winners(operation_id) if operation["state"] == "finalized" else []
        payload = {"operation": operation, "rows": rows, "winners": winners}
        participant = None
        if not staff:
            own = next((row for row in rows if row["user_id"] == str(actor)), None)
            if own is None:
                (own,) = await results.standings(operation, user_id=actor)
            public_rows = [{key: value for key, value in row.items()
                            if key not in {"ticket_id", "market_merit", "site_merit", "submitted_at",
                                           "marathon_evidence_version", "marathon_evidence_pending"}}
                           for row in rows if row["qualified"]]
            payload["rows"] = public_rows
            payload["me"] = own
            payload["qualification_issues"] = member_qualification_issues(operation, own)
            payload["gathering_progress"] = await results.member_gathering_progress(operation, actor)
            settings = core._ctx(request).settings
            if settings.marathon_channel_id is not None:
                payload["marathon_url"] = f"https://discord.com/channels/{settings.guild_id}/{settings.marathon_channel_id}"
        elif member := request.query.get("member"):
            if not _PARTICIPANT_ID.fullmatch(member) or int(member) >= 2**63:
                raise web.HTTPBadRequest(text="Укажите корректный Discord ID участника.")
            participant = next((row for row in rows if row["user_id"] == member), None) or {"user_id": member}
            payload["attendance_review"] = {
                "participant": participant,
                "gatherings": await results.member_gathering_progress(operation, int(member)),
            }
        if staff and operation["state"] in ("active", "ended"):
            payload["unlinked_capture_attendance"] = await results.unlinked_capture_attendance(operation_id)
        selected = [participant] if participant else [payload["me"]] if not staff else []
        await _attach_names(request, [*payload["rows"], *winners, *selected])
        await _attach_marathon_posts(request, operation_id, rows if staff else [payload["me"]])
        allowed = set(operation["channel_ids"])
        payload["voice_channels"] = [channel for channel in await _voice_channels(request) if channel["id"] in allowed]
        return _reply(payload)
    except (OperationError, OperationResultError) as error:
        return _reply({"error": str(error)}, status=error.status)


async def save_operation(request: web.Request) -> web.Response:
    actor = await _access(request, staff=True, write=True)
    store, _ = _services(request)
    operation_id = _operation_id(request) if request.method == "PUT" else None
    key = core._idempotency_key(request) if operation_id is None else None
    channels = await _voice_channels(request)
    try:
        payload = await core._read_json(request)
        if payload.get("marathon_evidence_enabled") is True and core._ctx(request).settings.marathon_channel_id is None:
            raise OperationError("На сервере GOD не настроен канал «Марафон».", 409)
        operation = await store.save(
            payload, actor, {channel["id"] for channel in channels},
            operation_id=operation_id, idempotency_key=key,
        )
        return _reply({"operation": operation}, status=200 if operation_id is not None else 201)
    except OperationError as error:
        return _reply({"error": str(error)}, status=error.status)


async def _eligible_users(request: web.Request) -> set[int]:
    context = core._ctx(request)
    reader = getattr(context.discord, "_guild_role_members", None)
    try:
        if reader is None:
            raise core.DiscordUnavailable("Role snapshot is not available")
        members = await reader()
    except core.DiscordUnavailable as exc:
        raise web.HTTPServiceUnavailable(text="Не удалось подтвердить текущий состав семьи. Повторите подведение итогов.") from exc
    return {int(user_id) for user_id, member in members.items()
            if not member.bot and context.settings.member_role_id in member.roles}


async def operation_action(request: web.Request) -> web.Response:
    actor = await _access(request, staff=True, write=True)
    operation_id = _operation_id(request)
    payload = await core._read_json(request)
    action = payload.get("action")
    if set(payload) != {"action"} or action not in ("publish", "cancel", "finalize"):
        raise web.HTTPBadRequest(text="Выберите действие с мероприятием.")
    store, results = _services(request)
    try:
        if action == "finalize":
            operation = await store.get(operation_id, staff=True)
            if operation["state"] != "finalized":
                eligible = await _eligible_users(request)
                await _access(request, staff=True, write=True)
                await results.finalize(operation_id, actor, eligible_user_ids=eligible)
            operation = await store.get(operation_id, staff=True)
        else:
            if action == "publish":
                current = await store.get(operation_id, staff=True)
                if current["marathon_evidence_enabled"] and core._ctx(request).settings.marathon_channel_id is None:
                    raise OperationError("На сервере GOD не настроен канал «Марафон».", 409)
                live_channels = {channel["id"] for channel in await _voice_channels(request)}
                if current["state"] == "draft" and not set(current["channel_ids"]) <= live_channels:
                    raise OperationError("Обновите список голосовых каналов в черновике.", 409)
            operation = await store.transition(operation_id, action, actor)
        return _reply({"operation": operation})
    except (OperationError, OperationResultError) as error:
        return _reply({"error": str(error)}, status=error.status)


async def review_operation(request: web.Request) -> web.Response:
    actor = await _access(request, staff=True, write=True)
    user_id = request.match_info["user_id"]
    if not core.DISCORD_SNOWFLAKE.fullmatch(user_id) or not 0 < int(user_id) < 2**63:
        raise web.HTTPBadRequest(text="Укажите участника Discord.")
    _, results = _services(request)
    try:
        await results.review(_operation_id(request), int(user_id), actor, await core._read_json(request))
    except OperationResultError as error:
        return _reply({"error": str(error)}, status=error.status)
    return _reply({})


async def mark_prize_paid(request: web.Request) -> web.Response:
    actor = await _access(request, staff=True, write=True)
    if await core._read_json(request):
        raise web.HTTPBadRequest(text="Подтвердите выплату в выбранной строке.")
    _, results = _services(request)
    try:
        await results.mark_paid(_operation_id(request), request.match_info["slot"], actor)
    except OperationResultError as error:
        return _reply({"error": str(error)}, status=error.status)
    return _reply({})


async def operation_shell(request: web.Request) -> web.StreamResponse:
    shell = core._ctx(request).frontend_dist / "operations.html"
    if not shell.is_file():
        raise web.HTTPServiceUnavailable(text="Страница мероприятий временно недоступна.")
    return web.FileResponse(shell, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})


def add_routes(router: web.UrlDispatcher) -> None:
    router.add_get("/operations.html", operation_shell)
    for scope in ("me", "staff"):
        base = f"/api/{scope}/operations"
        router.add_get(base, list_operations, allow_head=False)
        router.add_get(base + "/{operation_id}", get_operation, allow_head=False)
    base = "/api/staff/operations"
    item = base + "/{operation_id}"
    router.add_post(base, save_operation)
    router.add_put(item, save_operation)
    router.add_post(item + "/action", operation_action)
    router.add_post(item + "/reviews/{user_id}", review_operation)
    router.add_post(item + "/winners/{slot}/paid", mark_prize_paid)
