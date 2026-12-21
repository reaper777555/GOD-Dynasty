from __future__ import annotations

import asyncio
import re
import unicodedata
from datetime import UTC, datetime
from typing import Any

from aiohttp import web

from . import web as core
from .gatherings import (
    ACTIONS, ATTENDANCE, RSVP_RESPONSES, TEMPLATES, GatheringConflict, GatheringNotFound,
    Gatherings, InvalidGatheringSchedule, RosterSnapshot, ScheduleValue,
)
from .majestic_family import MAX_VISIBLE_ROWS, STATIC_ID
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members


GATHERING_ID = re.compile(r"[0-9a-f]{32}")
SCHEDULE_FIELDS = {"template_key", "starts_at", "location", "voice_channel_id", "group_id", "reminder_minutes"}
SCHEDULE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})")


def _reply(payload: dict, *, status: int = 200) -> web.Response:
    response = core._json_response({"ok": True, **payload}, status=status)
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _access(request: web.Request, *, write: bool = False) -> tuple[core.WebSession, Gatherings]:
    if write:
        await core._require_csrf(request)
    session, roles = await core._require_staff(request, leadership=True, batch_read=not write)
    context = core._ctx(request)
    request["gathering_roles"] = roles
    if write and context.settings.shadow_mode:
        raise web.HTTPConflict(text="Изменение сборов отключено в безопасном режиме.")
    return session, Gatherings(context.database, context.settings.guild_id)


async def _source(request: web.Request) -> RosterSnapshot:
    path = core._ctx(request).settings.majestic_family_snapshot_path
    if path is None:
        return RosterSnapshot("awaiting_capture", None, {})
    return RosterSnapshot.from_members_capture(
        await asyncio.to_thread(read_current_members, path.with_name(MEMBERS_FILE_NAME))
    )


def _gathering_id(request: web.Request) -> str:
    gathering_id = request.match_info["gathering_id"]
    if not GATHERING_ID.fullmatch(gathering_id):
        raise web.HTTPNotFound(text="Сбор не найден.")
    return gathering_id


def _one_line(value: object, *, field: str, maximum: int) -> str:
    text = core._required_bounded_text(value, field=field, maximum=maximum)
    if any(unicodedata.category(character).startswith("C") for character in text):
        raise web.HTTPBadRequest(text=f"{field} должно быть одной строкой обычного текста.")
    return text


def _normalized_schedule(payload: dict) -> dict[str, ScheduleValue]:
    if payload.keys() - (SCHEDULE_FIELDS | {"title"}):
        raise web.HTTPBadRequest(text="Неизвестное поле расписания.")
    values = dict(payload)
    if "title" in values:
        values["title"] = _one_line(values["title"], field="Название", maximum=120)
    if values.get("location") is not None:
        values["location"] = _one_line(values["location"], field="Место сбора", maximum=200)
    template = values.get("template_key")
    if template is not None and (not isinstance(template, str) or template not in TEMPLATES):
        raise web.HTTPBadRequest(text="Неизвестный шаблон сбора.")
    voice = values.get("voice_channel_id")
    if voice is not None and (not isinstance(voice, str) or not core.DISCORD_SNOWFLAKE.fullmatch(voice)):
        raise web.HTTPBadRequest(text="Выберите голосовой канал Discord из списка.")
    starts_at = values.get("starts_at")
    if starts_at is not None:
        try:
            if not isinstance(starts_at, str) or not SCHEDULE_TIME.fullmatch(starts_at):
                raise ValueError
            parsed = datetime.fromisoformat(starts_at)
            values["starts_at"] = parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError) as error:
            raise web.HTTPBadRequest(text="Укажите дату и время начала с часовым поясом.") from error
    return values


def _offset(request: web.Request) -> int:
    return core._bounded_integer(request.query.get("offset", "0"), field="Страница", minimum=0, maximum=1_000_000)


def _version(version: object) -> int:
    if type(version) is not int or not 1 <= version < 2**53 - 1:
        raise web.HTTPBadRequest(text="Некорректная версия сбора.")
    return version


async def _detail_response(request: web.Request, gathering: dict, status: int = 200) -> web.Response:
    from .family_leave_web import may_see_periods

    marked = [p for p in gathering.get("participants", ()) if p.get("leave")]
    if marked:
        actor = int(core._session(request).user_id)
        if not await may_see_periods(core._ctx(request), actor, request["gathering_roles"]):
            for row in marked:
                # Preserve attendance restrictions without revealing private dates to support staff.
                if row.pop("leave")["exempt"]:
                    row["leave"] = {"exempt": True}
    return _reply({"gathering": gathering}, status=status)


async def list_gatherings(request: web.Request) -> web.Response:
    _, service = await _access(request)
    return _reply(await service.list(offset=_offset(request), source=await _source(request)))


async def get_gathering_channels(request: web.Request) -> web.Response:
    _, service = await _access(request)
    return _reply(await service.channels())


async def create_gathering(request: web.Request) -> web.Response:
    session, service = await _access(request, write=True)
    key = core._idempotency_key(request)
    payload = await core._read_json(request)
    if "title" not in payload:
        raise web.HTTPBadRequest(text="Укажите название сбора.")
    schedule = _normalized_schedule(payload)
    title = schedule.pop("title")
    try:
        gathering = await service.create(
            title=title, actor_user_id=int(session.user_id), idempotency_key=key,
            source=await _source(request), schedule=schedule,
        )
    except GatheringConflict as error:
        raise web.HTTPConflict(text=str(error)) from error
    except InvalidGatheringSchedule as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    return await _detail_response(request, gathering, status=201)


async def get_gathering(request: web.Request) -> web.Response:
    _, service = await _access(request)
    try:
        gathering = await service.detail(_gathering_id(request), await _source(request))
    except GatheringNotFound as error:
        raise web.HTTPNotFound(text=str(error)) from error
    return await _detail_response(request, gathering)


async def get_gathering_history(request: web.Request) -> web.Response:
    _, service = await _access(request)
    try:
        return _reply(await service.history(_gathering_id(request), offset=_offset(request)))
    except GatheringNotFound as error:
        raise web.HTTPNotFound(text=str(error)) from error


async def get_gathering_capture_result(request: web.Request) -> web.Response:
    _, service = await _access(request)
    try:
        return _reply(await service.capture_result(_gathering_id(request)))
    except GatheringNotFound as error:
        raise web.HTTPNotFound(text=str(error)) from error


async def choose_gathering_capture_result(request: web.Request) -> web.Response:
    session, service = await _access(request, write=True)
    key = core._idempotency_key(request)
    payload = await core._read_json(request)
    if (payload.keys() != {"match_id", "version"} or type(match_id := payload["match_id"]) is not int
            or not 0 < match_id < 2**53):
        raise web.HTTPBadRequest(text="Выберите подтверждённый итог капта.")
    try:
        result = await service.choose_capture_result(
            _gathering_id(request), match_id=match_id, version=_version(payload["version"]),
            actor_user_id=int(session.user_id), idempotency_key=key, source=await _source(request),
        )
    except GatheringNotFound as error:
        raise web.HTTPNotFound(text=str(error)) from error
    except GatheringConflict as error:
        raise web.HTTPConflict(text=str(error)) from error
    return _reply({"result": result, "candidates": []})


async def publish_gathering(request: web.Request) -> web.Response:
    session, service = await _access(request, write=True)
    key = core._idempotency_key(request)
    payload = await core._read_json(request)
    if payload.keys() != {"version"}:
        raise web.HTTPBadRequest(text="Укажите версию сбора.")
    channel_id = getattr(core._ctx(request).settings, "gathering_announcement_channel_id", None)
    try:
        gathering = await service.publish(
            _gathering_id(request), version=_version(payload["version"]), channel_id=str(channel_id) if channel_id else None,
            actor_user_id=int(session.user_id), idempotency_key=key, source=await _source(request),
        )
    except GatheringNotFound as error:
        raise web.HTTPNotFound(text=str(error)) from error
    except GatheringConflict as error:
        raise web.HTTPConflict(text=str(error)) from error
    return await _detail_response(request, gathering, status=202)


async def update_gathering(request: web.Request) -> web.Response:
    session, service = await _access(request, write=True)
    gathering_id = _gathering_id(request)
    key = core._idempotency_key(request)
    payload = await core._read_json(request)
    required = {"version", "action", "marks"}
    if not required <= payload.keys() or payload.keys() - (required | {"mark_versions", "schedule"}):
        raise web.HTTPBadRequest(text="Укажите версию, действие и отметки.")
    action, marks, version = payload["action"], payload["marks"], _version(payload["version"])
    if not isinstance(action, str) or action not in ACTIONS:
        raise web.HTTPBadRequest(text="Неизвестное действие со сбором.")
    if (
        not isinstance(marks, dict)
        or len(marks) > MAX_VISIBLE_ROWS
        or any(
            not STATIC_ID.fullmatch(static_id) or not isinstance(value, str) or value not in ATTENDANCE
            for static_id, value in marks.items()
        )
    ):
        raise web.HTTPBadRequest(text="Некорректные отметки участников.")
    mark_versions = payload.get("mark_versions")
    if "mark_versions" in payload and (
        not isinstance(mark_versions, dict) or mark_versions.keys() != marks.keys()
        or any(type(value) is not int or not 0 <= value < 2**53 - 1 for value in mark_versions.values())
    ):
        raise web.HTTPBadRequest(text="Проверьте версии отметок участников.")
    schedule = payload.get("schedule", {})
    if not isinstance(schedule, dict):
        raise web.HTTPBadRequest(text="Некорректное расписание сбора.")
    try:
        gathering = await service.update(
            gathering_id, version=version, action=action, marks=marks,
            actor_user_id=int(session.user_id), idempotency_key=key, source=await _source(request),
            mark_versions=mark_versions, schedule=_normalized_schedule(schedule),
        )
    except GatheringNotFound as error:
        raise web.HTTPNotFound(text=str(error)) from error
    except GatheringConflict as error:
        if error.conflicts is not None:
            return _reply({"ok": False, "error": str(error), "conflicts": error.conflicts}, status=409)
        raise web.HTTPConflict(text=str(error)) from error
    except InvalidGatheringSchedule as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    return await _detail_response(request, gathering)


async def _member_access(request: web.Request, *, write: bool = False) -> tuple[core.WebSession, Gatherings]:
    session, roles = await core._require_member(request, batch_read=not write)
    context = core._ctx(request)
    if context.settings.member_role_id not in roles:
        raise web.HTTPForbidden(text="Сборы доступны участникам семьи GOD.")
    return session, Gatherings(context.database, context.settings.guild_id)


def _member_gathering_card(
    row: dict[str, Any] | None, guild_id: int, *, shadow_mode: bool,
) -> dict[str, Any] | None:
    if row is None:
        return None
    discord = f"https://discord.com/channels/{guild_id}"
    voice = row["voice_channel_id"]
    return {
        "id": row["id"], "title": row["title"], "starts_at": row["starts_at"], "location": row["location"],
        "voice_url": f"{discord}/{voice}" if voice else None,
        "voice_name": row["voice_channel_name"],
        "announcement_url": f"{discord}/{row['discord_channel_id']}/{row['discord_message_id']}",
        "response": row["response"], "publication_revision": row["publication_revision"],
        **({"auto_capture": True} if row["auto_capture"] else {}),
        **({"leave": {key: row["leave"][key] for key in ("kind", "starts_at", "ends_at", "exempt")}}
           if row.get("leave") else {}),
        **({"awaiting_result": True} if row["awaiting_result"] else {}),
        "can_respond": not row["auto_capture"] and bool(row["has_binding"]) and not shadow_mode,
        "needs_binding": not row["auto_capture"] and not row["has_binding"],
    }


async def member_next_gathering(request: web.Request) -> web.Response:
    session, service = await _member_access(request)
    row = await service.next_for_member(int(session.user_id))
    return _reply({"gathering": _member_gathering_card(
        row, service.guild_id, shadow_mode=core._ctx(request).settings.shadow_mode,
    )})


async def member_gathering_schedule(request: web.Request) -> web.Response:
    session, service = await _member_access(request)
    cards = await service.schedule_for_member(int(session.user_id))
    shadow_mode = core._ctx(request).settings.shadow_mode
    return _reply({
        phase: _member_gathering_card(cards.get(phase), service.guild_id, shadow_mode=shadow_mode)
        for phase in ("current", "upcoming")
    })


async def member_gathering_rsvp(request: web.Request) -> web.Response:
    await core._require_csrf(request)
    gathering_id = _gathering_id(request)
    payload = await core._read_json(request)
    if payload.keys() != {"response", "publication_revision"} or payload["response"] not in RSVP_RESPONSES:
        raise web.HTTPBadRequest(text="Выберите ответ на сбор и укажите версию объявления.")
    revision = _version(payload["publication_revision"])
    session, service = await _member_access(request, write=True)
    if core._ctx(request).settings.shadow_mode:
        raise web.HTTPConflict(text="Запись на сбор сейчас недоступна.")
    # A nearer announcement may replace the card on the dashboard before the member answers.
    cards = await service.schedule_for_member(int(session.user_id), upcoming_id=gathering_id)
    row = next((card for card in cards.values() if card["id"] == gathering_id), None)
    if row is None or row["publication_revision"] != revision:
        raise web.HTTPConflict(text="Сбор изменился или закрылся. Проверьте список сборов.")
    if row["auto_capture"]:
        raise web.HTTPConflict(text="На автоматический капт отвечать не нужно. Участников определит итог Majestic.")
    if not row["has_binding"]:
        raise web.HTTPForbidden(text="Для ответа на сбор нужен подтверждённый Static ID.")
    if not await service.set_rsvp(
        gathering_id, int(session.user_id), payload["response"], channel_id=int(row["discord_channel_id"]),
        message_id=int(row["discord_message_id"]), publication_revision=revision,
    ):
        raise web.HTTPConflict(text="Сбор или привязка Static ID изменились. Проверьте список сборов.")
    return _reply({"response": payload["response"]})


def add_routes(router: web.UrlDispatcher) -> None:
    root = "/api/staff/gatherings"
    router.add_get(root, list_gatherings)
    router.add_post(root, create_gathering)
    router.add_get(root + "/channels", get_gathering_channels)
    router.add_get(root + "/{gathering_id}", get_gathering)
    router.add_put(root + "/{gathering_id}", update_gathering)
    router.add_get(root + "/{gathering_id}/history", get_gathering_history)
    router.add_get(root + "/{gathering_id}/capture-result", get_gathering_capture_result)
    router.add_post(root + "/{gathering_id}/capture-result", choose_gathering_capture_result)
    router.add_post(root + "/{gathering_id}/publish", publish_gathering)
    from .gathering_announcement_review import review_announcement
    router.add_post(root + "/{gathering_id}/review-announcement", review_announcement)
    router.add_get("/api/me/gatherings", member_gathering_schedule)
    router.add_get("/api/me/gatherings/next", member_next_gathering)
    router.add_put("/api/me/gatherings/{gathering_id}/rsvp", member_gathering_rsvp)
