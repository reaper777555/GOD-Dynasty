from __future__ import annotations

import asyncio
import json
from datetime import date
from uuid import UUID

from aiohttp import BodyPartReader, web

from . import web as core
from .config import Settings
from .discord_access import can_manage_task_board
from .security import PersonalDataCipher
from .support import MAX_IMAGE_BYTES
from .support_web import _IMAGE_EXTENSIONS, _read_part
from .task_board import MAX_IMPORT_TASKS, TASK_PRIORITIES, TASK_STATUSES, TaskBoard, TaskConflict, TaskImage, TaskNotFound


_FIELDS = frozenset({"title", "description", "status", "priority", "assignee_user_id", "due_date"})
_MAX_VERSION = 2**53 - 1
_MAX_SCREENSHOTS = 3
_MAX_SCREENSHOT_TOTAL = core.MAX_UPLOAD_BYTES
_MAX_META_BYTES = 60 * 1024


def _reply(payload: dict, *, status: int = 200) -> web.Response:
    response = core._json_response({"ok": True, **payload}, status=status)
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _access(
    request: web.Request, *, mutate: bool = False, refresh_roles: bool = False,
) -> tuple[core.WebSession, TaskBoard]:
    session = await core._require_login(request)
    context = core._ctx(request)
    if mutate:
        await core._require_csrf(request, session)
        await _require_write_access(request, session)
    else:
        roles = (
            await core._fresh_roles(request, session, remember=False) if refresh_roles
            else await core._roles_for_read(request, session, management=True)
        )
        _require_board_role(context.settings, session.user_id, roles)
    return session, TaskBoard(
        context.database, context.settings.guild_id, cipher=PersonalDataCipher(context.settings.pii_encryption_key),
    )


def _require_board_role(settings: Settings, user_id: str, roles: frozenset[int]) -> None:
    if not can_manage_task_board(settings, user_id, roles):
        raise web.HTTPForbidden(text="Таблица задач доступна агентам техподдержки и руководителю.")


async def _require_write_access(request: web.Request, session: core.WebSession) -> None:
    settings = core._ctx(request).settings
    roles = await core._fresh_roles(request, session, remember=False)
    _require_board_role(settings, session.user_id, roles)
    if settings.shadow_mode:
        raise web.HTTPConflict(text="Изменение задач отключено в безопасном режиме.")


def _id(request: web.Request) -> str:
    value = request.match_info["task_id"]
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise web.HTTPNotFound(text="Задача не найдена.")


def _choice(value: object, choices: frozenset[str], label: str) -> str:
    if not isinstance(value, str) or value not in choices:
        raise web.HTTPBadRequest(text=f"Укажите допустимое значение для поля «{label}».")
    return value


def _due_date(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and len(value) == 10:
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            pass
        else:
            if parsed.isoformat() == value:
                return value
    raise web.HTTPBadRequest(text="Укажите дату в формате ГГГГ-ММ-ДД.")


def _fields(payload: dict, *, create: bool) -> dict[str, str | None]:
    if payload.keys() - _FIELDS or (not create and not payload):
        raise web.HTTPBadRequest(text="Укажите поля задачи, которые нужно сохранить.")
    fields = {}
    if create or "title" in payload:
        fields["title"] = core._required_bounded_text(payload.get("title"), field="Название", maximum=140)
    if "description" in payload:
        fields["description"] = core._optional_bounded_text(payload["description"], field="Описание", maximum=12000)
    if "status" in payload:
        fields["status"] = _choice(payload["status"], TASK_STATUSES, "Статус")
    if "priority" in payload:
        fields["priority"] = _choice(payload["priority"], TASK_PRIORITIES, "Приоритет")
    if "due_date" in payload:
        fields["due_date"] = _due_date(payload["due_date"])
    if "assignee_user_id" in payload:
        target = payload["assignee_user_id"]
        if target is not None and (not isinstance(target, str) or not core.DISCORD_SNOWFLAKE.fullmatch(target)):
            raise web.HTTPBadRequest(text="Укажите участника из списка исполнителей.")
        fields["assignee_user_id"] = target
    return fields


async def list_tasks(request: web.Request) -> web.Response:
    session, board = await _access(request)
    status = request.query.get("status")
    priority = request.query.get("priority")
    mode = request.query.get("assignee", "")
    if mode not in {"", "all", "mine", "unassigned"}:
        raise web.HTTPBadRequest(text="Выберите исполнителя из списка.")
    filters = await board.list(
        status=_choice(status, TASK_STATUSES, "Статус") if status and status != "all" else None,
        priority=_choice(priority, TASK_PRIORITIES, "Приоритет") if priority and priority != "all" else None,
        assignee={"mine": session.user_id, "unassigned": ""}.get(mode),
        query=core._optional_bounded_text(request.query.get("q"), field="Поиск", maximum=140),
        offset=core._bounded_integer(request.query.get("offset", "0"), field="Страница", minimum=0, maximum=1_000_000),
    )
    return _reply(filters)


async def assignees(request: web.Request) -> web.Response:
    session, _ = await _access(request)
    resolver = core._ctx(request).discord
    list_assignees = getattr(resolver, "task_board_assignees", None)
    if list_assignees is None:
        return _reply({"assignees": [{"user_id": session.user_id, "display_name": session.display_name}]})
    try:
        result = await list_assignees()
    except core.DiscordUnavailable as exc:
        raise web.HTTPServiceUnavailable(text="Не удалось получить список исполнителей из Discord.") from exc
    return _reply({"assignees": result})


async def task_detail(request: web.Request) -> web.Response:
    _, board = await _access(request)
    try:
        task = await board.get(_id(request))
    except TaskNotFound as exc:
        raise web.HTTPNotFound(text=str(exc)) from None
    return _reply({"task": task})


async def task_submission(request: web.Request) -> web.Response:
    session, board = await _access(request, refresh_roles=True)
    ids = await board.task_submission(actor_id=session.user_id, key=core._idempotency_key(request))
    return _reply({"task_ids": ids})


async def history(request: web.Request) -> web.Response:
    _, board = await _access(request)
    before = core._bounded_integer(
        request.query.get("before", _MAX_VERSION), field="История", minimum=1, maximum=_MAX_VERSION,
    )
    try:
        return _reply(await board.history(_id(request), before))
    except TaskNotFound as exc:
        raise web.HTTPNotFound(text=str(exc)) from None


async def save(request: web.Request) -> web.Response:
    session, board = await _access(request, mutate=True)
    create = request.method == "POST"
    task_id = None if create else _id(request)
    key = core._idempotency_key(request)
    images = ()
    if create and request.content_type == "multipart/form-data":
        raw, images = await _multipart(request, "task")
        try:
            payload = json.loads(raw or "")
        except json.JSONDecodeError:
            raise web.HTTPBadRequest(text="Не удалось прочитать поля новой задачи.") from None
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Передайте поля новой задачи как объект JSON.")
        await _require_write_access(request, session)
    else:
        payload = await core._read_json(request)
    version = None if create else core._bounded_integer(
        payload.pop("version", None), field="Версия", minimum=1, maximum=_MAX_VERSION,
    )
    fields = _fields(payload, create=create)
    target = fields.get("assignee_user_id")
    name = None
    status = 201 if create else 200
    try:
        if target == session.user_id:
            name = session.display_name
        elif target:
            prior = await board.prior(
                task_id=task_id, version=version, actor_id=session.user_id, fields=fields, key=key, images=images,
            )
            if prior is not None:
                return _reply({"task": prior}, status=status)
            if task_id is None or target != (await board.get(task_id))["assignee_user_id"]:
                resolver = core._ctx(request).discord
                resolve_assignee = getattr(resolver, "task_board_assignee", None)
                name = await resolve_assignee(target) if resolve_assignee is not None else None
                if name is None:
                    raise web.HTTPBadRequest(text="У этого участника больше нет доступа к таблице задач.")
        task = await board.save(
            task_id=task_id, version=version, actor_id=session.user_id, actor_name=session.display_name,
            fields=fields, key=key, assignee_name=name, images=images,
        )
    except core.DiscordUnavailable as exc:
        raise web.HTTPServiceUnavailable(text="Не удалось проверить права исполнителя в Discord.") from exc
    except TaskNotFound as exc:
        raise web.HTTPNotFound(text=str(exc)) from None
    except TaskConflict as exc:
        raise web.HTTPConflict(text=str(exc)) from None
    return _reply({"task": task}, status=status)


async def import_tasks(request: web.Request) -> web.Response:
    session, board = await _access(request, mutate=True)
    key = core._idempotency_key(request)
    payload = await core._read_json(request)
    tasks = payload.get("tasks")
    if payload.keys() != {"tasks"} or not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_IMPORT_TASKS:
        raise web.HTTPBadRequest(text=f"Передайте список из 1–{MAX_IMPORT_TASKS} задач для импорта.")
    fields = []
    for index, task in enumerate(tasks, start=1):
        if not isinstance(task, dict) or task.keys() - {"title", "description"}:
            raise web.HTTPBadRequest(text=f"У задачи №{index} можно указать только название и описание.")
        try:
            fields.append(_fields(task, create=True))
        except web.HTTPBadRequest as exc:
            raise web.HTTPBadRequest(text=f"Задача №{index} содержит ошибку. {exc.text}") from exc
    await _require_write_access(request, session)
    try:
        imported = await board.import_tasks(actor_id=session.user_id, actor_name=session.display_name, tasks=fields, key=key)
    except TaskConflict as exc:
        raise web.HTTPConflict(text=str(exc)) from None
    except TaskNotFound as exc:
        raise web.HTTPNotFound(text=str(exc)) from None
    return _reply({"tasks": imported}, status=201)


async def _multipart(request: web.Request, text_field: str) -> tuple[str | None, tuple[TaskImage, ...]]:
    limit = _MAX_SCREENSHOT_TOTAL + 64 * 1024
    if request.content_length is not None and request.content_length > limit:
        raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=request.content_length)
    slots = core._ctx(request).upload_slots
    if slots is None:
        raise web.HTTPServiceUnavailable(text="Загрузка временно недоступна.")
    try:
        await asyncio.wait_for(slots.acquire(), timeout=1.0)
    except TimeoutError:
        raise web.HTTPTooManyRequests(text="Загрузка занята. Повторите запрос через несколько секунд.") from None
    try:
        text = None
        images: list[TaskImage] = []
        remaining = _MAX_SCREENSHOT_TOTAL
        async with asyncio.timeout(15):
            reader = await request.multipart()
            while part := await reader.next():
                if not isinstance(part, BodyPartReader):
                    raise ValueError
                if part.name == text_field and not part.filename and text is None:
                    text = (await _read_part(part, _MAX_META_BYTES)).decode("utf-8")
                elif part.name == "screenshots" and part.filename and len(images) < _MAX_SCREENSHOTS:
                    data = await _read_part(part, min(MAX_IMAGE_BYTES, remaining))
                    detected = await asyncio.to_thread(core._detect_image, data)
                    if detected is None:
                        raise ValueError
                    images.append((detected[0], data))
                    remaining -= len(data)
                else:
                    raise ValueError
        return text, tuple(images)
    except TimeoutError:
        raise web.HTTPRequestTimeout(text="Загрузка заняла слишком много времени.") from None
    except (ValueError, AssertionError):
        raise web.HTTPBadRequest(text="Приложите до трёх корректных скриншотов PNG, JPEG или WebP.") from None
    finally:
        slots.release()


async def comments(request: web.Request) -> web.Response:
    session, board = await _access(request, mutate=request.method == "POST")
    task_id = _id(request)
    try:
        if request.method == "GET":
            before = core._bounded_integer(
                request.query.get("before", _MAX_VERSION), field="Обсуждение", minimum=1, maximum=_MAX_VERSION,
            )
            return _reply(await board.comments(task_id, before))
        key = core._idempotency_key(request)
        if request.content_type == "multipart/form-data":
            raw_body, images = await _multipart(request, "body")
            await _require_write_access(request, session)
        else:
            payload = await core._read_json(request)
            if payload.keys() - {"body"}:
                raise web.HTTPBadRequest(text="В комментарии можно передать текст и скриншоты.")
            raw_body, images = payload.get("body"), ()
        body = core._optional_bounded_text(raw_body, field="Комментарий", maximum=6000)
        if not body and not images:
            raise web.HTTPBadRequest(text="Напишите комментарий или приложите скриншот.")
        comment = await board.add_comment(task_id, session.user_id, session.display_name, body, images, key)
        return _reply({"comment": comment}, status=201)
    except TaskNotFound as exc:
        raise web.HTTPNotFound(text=str(exc)) from None
    except TaskConflict as exc:
        raise web.HTTPConflict(text=str(exc)) from None


async def attachment(request: web.Request) -> web.Response:
    _, board = await _access(request)
    sequence = core._bounded_integer(
        request.match_info["attachment_id"], field="Скриншот", minimum=1, maximum=_MAX_VERSION,
    )
    try:
        media_type, data = await board.attachment(_id(request), sequence)
    except TaskNotFound as exc:
        raise web.HTTPNotFound(text=str(exc)) from None
    mode = "attachment" if request.query.get("download") == "1" else "inline"
    return web.Response(body=data, content_type=media_type, headers={
        "Cache-Control": "private, no-store",
        "Content-Disposition": f'{mode}; filename="screenshot-{sequence}.{_IMAGE_EXTENSIONS[media_type]}"',
        "Cross-Origin-Resource-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
    })


async def comment_submission(request: web.Request) -> web.Response:
    session, board = await _access(request, refresh_roles=True)
    comment_id = await board.comment_submission(
        task_id=_id(request), actor_id=session.user_id, key=core._idempotency_key(request),
    )
    return _reply({"comment_id": comment_id})


def add_routes(router: web.UrlDispatcher) -> None:
    root = "/api/staff/tasks"
    router.add_get(root, list_tasks)
    router.add_post(root, save)
    router.add_post(f"{root}/import", import_tasks)
    router.add_get(f"{root}/assignees", assignees)
    router.add_get(f"{root}/submission", task_submission, allow_head=False)
    router.add_get(f"{root}/{{task_id}}", task_detail)
    router.add_patch(f"{root}/{{task_id}}", save)
    router.add_get(f"{root}/{{task_id}}/history", history)
    router.add_get(f"{root}/{{task_id}}/comments", comments, allow_head=False)
    router.add_post(f"{root}/{{task_id}}/comments", comments)
    router.add_get(f"{root}/{{task_id}}/comments/submission", comment_submission, allow_head=False)
    router.add_get(f"{root}/{{task_id}}/attachments/{{attachment_id}}", attachment, allow_head=False)
