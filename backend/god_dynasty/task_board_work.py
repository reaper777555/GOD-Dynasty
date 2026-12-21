"""Versioned acceptance criteria and ordered checklists for a private task."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID

import aiosqlite
from aiohttp import web

from . import web as core
from .task_board import TaskBoard, TaskConflict, TaskNotFound
from .task_board_web import _access, _id, _reply


_MAX_CHECKLIST = 30
_WORK_KEYS = {"criteria", "checklist", "version"}
_ITEM_KEYS = {"id", "text", "done"}


def _fields(payload: dict) -> tuple[str, list[dict], int]:
    if payload.keys() != _WORK_KEYS or not isinstance(payload["criteria"], str):
        raise web.HTTPBadRequest(text="Укажите критерии, чек-лист и версию задачи.")
    criteria = core._optional_bounded_text(payload["criteria"], field="Критерии готовности", maximum=4000)
    checklist = payload["checklist"]
    if not isinstance(checklist, list) or len(checklist) > _MAX_CHECKLIST:
        raise web.HTTPBadRequest(text="Укажите не более 30 пунктов чек-листа.")
    items = []
    ids = set()
    for item in checklist:
        if not isinstance(item, dict) or item.keys() != _ITEM_KEYS or type(item["done"]) is not bool:
            raise web.HTTPBadRequest(text="Некорректный пункт чек-листа.")
        item_id = item["id"]
        if not isinstance(item_id, str) or len(item_id) != 36:
            raise web.HTTPBadRequest(text="Некорректный ID пункта чек-листа.")
        try:
            accepted = str(UUID(item_id)) == item_id
        except ValueError:
            accepted = False
        if not accepted or item_id in ids:
            raise web.HTTPBadRequest(text="ID пунктов чек-листа должны быть действительными и уникальными.")
        ids.add(item_id)
        title = core._required_bounded_text(item["text"], field="Название пункта", maximum=200)
        items.append({"id": item_id, "text": title, "done": item["done"]})
    version = core._bounded_integer(payload["version"], field="Версия чек-листа", minimum=0, maximum=2**53 - 1)
    return criteria, items, version


async def _load(connection: aiosqlite.Connection, task_id: str) -> dict:
    async with connection.execute(
        "SELECT criteria,checklist_json,version,updated_at FROM development_task_work WHERE task_id=?", (task_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return {"criteria": "", "checklist": [], "version": 0, "updated_at": None}
    return {"criteria": row["criteria"], "checklist": json.loads(row["checklist_json"]),
            "version": row["version"], "updated_at": row["updated_at"]}


async def _save(board: TaskBoard, task_id: str, actor_id: str, actor_name: str, key: str,
                criteria: str, checklist: list[dict], version: int) -> dict:
    encoded = json.dumps([task_id, version, criteria, checklist], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
    async with board.database.transaction() as connection:
        await board._get(connection, task_id)
        current = await _load(connection, task_id)
        async with connection.execute(
            "SELECT fingerprint,task_id FROM development_task_work_requests WHERE guild_id=? AND actor_user_id=? AND request_key=?",
            (board.guild_id, actor_id, key),
        ) as cursor:
            prior = await cursor.fetchone()
        if prior is not None:
            if prior["task_id"] != task_id or prior["fingerprint"] != fingerprint:
                raise TaskConflict("Этот ключ уже использован для другого изменения чек-листа.")
            return current
        if version != current["version"]:
            raise TaskConflict("Критерии или чек-лист уже изменились. Откройте свежую версию.")
        changes = {}
        for field, value in (("criteria", criteria), ("checklist", checklist)):
            if value != current[field]:
                changes[field] = {"before": current[field], "after": value}
        if changes:
            now = datetime.now(UTC).isoformat()
            await connection.execute(
                """
                INSERT INTO development_task_work(task_id,criteria,checklist_json,version,updated_at) VALUES (?,?,?,?,?)
                ON CONFLICT(task_id) DO UPDATE SET criteria=excluded.criteria,checklist_json=excluded.checklist_json,
                    version=excluded.version,updated_at=excluded.updated_at
                """, (task_id, criteria, json.dumps(checklist, ensure_ascii=False), version + 1, now),
            )
            await connection.execute(
                """INSERT INTO development_task_events(task_id,actor_user_id,actor_name,action,changes_json,created_at)
                   VALUES (?,?,?,'updated',?,?)""",
                (task_id, actor_id, actor_name, json.dumps(changes, ensure_ascii=False), now),
            )
            current = {"criteria": criteria, "checklist": checklist, "version": version + 1, "updated_at": now}
        await connection.execute(
            "INSERT INTO development_task_work_requests(guild_id,actor_user_id,request_key,fingerprint,task_id) VALUES (?,?,?,?,?)",
            (board.guild_id, actor_id, key, fingerprint, task_id),
        )
        return current


async def task_work(request: web.Request) -> web.Response:
    mutate = request.method == "PUT"
    session, board = await _access(request, mutate=mutate)
    task_id = _id(request)
    try:
        if mutate:
            key = core._idempotency_key(request)
            criteria, checklist, version = _fields(await core._read_json(request))
            work = await _save(board, task_id, session.user_id, session.display_name, key, criteria, checklist, version)
        else:
            async with board.database.read_transaction() as connection:
                await board._get(connection, task_id)
                work = await _load(connection, task_id)
    except TaskNotFound as exc:
        raise web.HTTPNotFound(text=str(exc)) from None
    except TaskConflict as exc:
        raise web.HTTPConflict(text=str(exc)) from None
    return _reply({"work": work})


def add_routes(router: web.UrlDispatcher) -> None:
    path = "/api/staff/tasks/{task_id}/work"
    router.add_get(path, task_work)
    router.add_put(path, task_work)
