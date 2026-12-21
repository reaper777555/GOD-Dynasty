from __future__ import annotations

import asyncio
import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime
from uuid import uuid4

import aiosqlite

from .db import Database
from .security import PersonalDataCipher


TASK_STATUSES = frozenset({"todo", "in_progress", "review", "done"})
TASK_PRIORITIES = frozenset({"low", "normal", "high", "urgent"})
TASK_FIELDS = ("title", "description", "status", "priority", "assignee_user_id", "assignee_name", "due_date")
PAGE_SIZE = 50
HISTORY_SIZE = 50
DISCUSSION_SIZE = 30
MAX_IMPORT_TASKS = 30
TaskImage = tuple[str, bytes]


class TaskNotFound(Exception):
    pass


class TaskConflict(Exception):
    pass


def _image_fingerprints(images: tuple[TaskImage, ...]) -> list[tuple[str, str]]:
    return [(media_type, hashlib.sha256(data).hexdigest()) for media_type, data in images]


def _digest(value: list) -> str:
    body = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def _fingerprint(
    task_id: str | None, version: int | None, fields: dict[str, str | None], images: tuple[TaskImage, ...],
) -> str:
    values = [task_id, version, fields]
    if images:
        values.append(_image_fingerprints(images))
    return _digest(values)


def _import_request_keys(key: str, count: int) -> list[str]:
    return [key, *(f"{key}/import/{index}" for index in range(1, count))]


class TaskBoard:
    def __init__(self, database: Database, guild_id: int, *, cipher: PersonalDataCipher) -> None:
        self.database = database
        self.guild_id = guild_id
        self.cipher = cipher

    @staticmethod
    def _public(row: aiosqlite.Row) -> dict:
        result = dict(row)
        result.pop("guild_id")
        result.pop("search_text")
        return result

    async def list(
        self, *, status: str | None, priority: str | None, assignee: str | None, query: str, offset: int,
    ) -> dict:
        conditions = ["guild_id=?"]
        parameters: list[str | int] = [self.guild_id]
        for column, value in (("status", status), ("priority", priority), ("assignee_user_id", assignee)):
            if value is not None:
                conditions.append(f"{column}=?" if value else f"{column} IS NULL")
                if value:
                    parameters.append(value)
        if query:
            conditions.append("instr(search_text,?)>0")
            parameters.append(query.casefold())
        rows = await self.database.fetchall(
            f"""SELECT * FROM development_tasks WHERE {' AND '.join(conditions)}
                ORDER BY (status='done'), updated_at DESC, id DESC LIMIT ? OFFSET ?""",
            (*parameters, PAGE_SIZE + 1, offset),
        )
        return {
            "tasks": [self._public(row) for row in rows[:PAGE_SIZE]],
            "next_offset": offset + PAGE_SIZE if len(rows) > PAGE_SIZE else None,
        }

    async def history(self, task_id: str, before: int) -> dict:
        async with self.database.read_transaction() as connection:
            await self._get(connection, task_id)
            cursor = await connection.execute(
                """SELECT id,actor_user_id,actor_name,action,changes_json,created_at
                   FROM development_task_events WHERE task_id=? AND id<? ORDER BY id DESC LIMIT ?""",
                (task_id, before, HISTORY_SIZE + 1),
            )
            rows = await cursor.fetchall()
        events = []
        for row in rows[:HISTORY_SIZE]:
            event = dict(row)
            event["changes"] = json.loads(event.pop("changes_json"))
            events.append(event)
        return {"events": events, "next_before": events[-1]["id"] if len(rows) > HISTORY_SIZE else None}

    async def get(self, task_id: str) -> dict:
        async with self.database.read_transaction() as connection:
            return self._public(await self._get(connection, task_id))

    async def _get(self, connection: aiosqlite.Connection, task_id: str) -> aiosqlite.Row:
        cursor = await connection.execute(
            "SELECT * FROM development_tasks WHERE id=? AND guild_id=?", (task_id, self.guild_id),
        )
        row = await cursor.fetchone()
        if row is None:
            raise TaskNotFound("Задача не найдена.")
        return row

    async def prior(
        self, *, task_id: str | None, version: int | None, actor_id: str, fields: dict[str, str | None], key: str,
        images: tuple[TaskImage, ...] = (),
    ) -> dict | None:
        async with self.database.read_transaction() as connection:
            return await self._replay(connection, actor_id, key, _fingerprint(task_id, version, fields, images))

    async def task_submission(self, *, actor_id: str, key: str) -> list[str]:
        keys = _import_request_keys(key, MAX_IMPORT_TASKS)
        placeholders = ",".join("?" for _ in keys)
        rows = await self.database.fetchall(
            f"""SELECT r.request_key,r.fingerprint,r.task_id FROM development_task_requests r
                JOIN development_tasks t ON t.id=r.task_id AND t.guild_id=r.guild_id
                    AND t.created_by=r.actor_user_id
                WHERE r.guild_id=? AND r.actor_user_id=? AND r.request_key IN ({placeholders})""",
            (self.guild_id, actor_id, *keys),
        )
        by_key = {item["request_key"]: item for item in rows}
        base = by_key.get(key)
        ordered = [by_key[item] for item in keys[:len(rows)] if item in by_key]
        if base is None or len(ordered) != len(rows) or any(row["fingerprint"] != base["fingerprint"] for row in ordered):
            return []
        return [row["task_id"] for row in ordered]

    async def _replay(
        self, connection: aiosqlite.Connection, actor_id: str, key: str, fingerprint: str,
    ) -> dict | None:
        cursor = await connection.execute(
            """SELECT fingerprint,task_id FROM development_task_requests
               WHERE guild_id=? AND actor_user_id=? AND request_key=?""",
            (self.guild_id, actor_id, key),
        )
        prior = await cursor.fetchone()
        if prior is None:
            return None
        if prior["fingerprint"] != fingerprint:
            raise TaskConflict("Этот ключ уже использован для другого действия.")
        return self._public(await self._get(connection, prior["task_id"]))

    async def save(
        self, *, task_id: str | None, version: int | None, actor_id: str, actor_name: str,
        fields: dict[str, str | None], key: str, assignee_name: str | None, images: tuple[TaskImage, ...] = (),
    ) -> dict:
        fingerprint = _fingerprint(task_id, version, fields, images)
        initial_comment = await asyncio.to_thread(self._encrypt_comment, "", images) if images else None
        async with self.database.transaction() as connection:
            prior = await self._replay(connection, actor_id, key, fingerprint)
            if prior is not None:
                return prior
            now = datetime.now(UTC).isoformat()
            if task_id is None:
                task_id = await self._create_task(
                    connection, actor_id, actor_name, fields, now, assignee_name=assignee_name,
                    initial_comment=initial_comment,
                )
            else:
                row = await self._get(connection, task_id)
                if row["version"] != version:
                    raise TaskConflict("Задачу уже обновил другой участник. Загрузите свежую версию.")
                current = {field: row[field] for field in TASK_FIELDS}
                new = {**current, **fields}
                if new["assignee_user_id"] != current["assignee_user_id"]:
                    new["assignee_name"] = assignee_name
                if new == current:
                    await self._record_request(connection, actor_id, key, fingerprint, task_id)
                    return self._public(row)
                await connection.execute(
                    """UPDATE development_tasks SET title=?,description=?,status=?,priority=?,assignee_user_id=?,
                       assignee_name=?,due_date=?,search_text=?,updated_at=?,version=version+1 WHERE id=? AND guild_id=?""",
                    (*(new[field] for field in TASK_FIELDS), f"{new['title']} {new['description']}".casefold(),
                     now, task_id, self.guild_id),
                )
                await self._record_event(connection, task_id, actor_id, actor_name, "updated", current, new, now)
            await self._record_request(connection, actor_id, key, fingerprint, task_id)
            return self._public(await self._get(connection, task_id))

    async def import_tasks(
        self, *, actor_id: str, actor_name: str, tasks: list[dict[str, str | None]], key: str,
    ) -> list[dict]:
        fingerprint = _digest(["import", tasks])
        # The first row claims the original key. The slash keeps subsequent rows outside public request keys.
        keys = _import_request_keys(key, len(tasks))
        async with self.database.transaction() as connection:
            prior = await self._replay(connection, actor_id, key, fingerprint)
            if prior is not None:
                result = [prior]
                for row_key in keys[1:]:
                    task = await self._replay(connection, actor_id, row_key, fingerprint)
                    if task is None:
                        raise TaskConflict("Не удалось подтвердить все ранее импортированные задачи.")
                    result.append(task)
                return result

            now = datetime.now(UTC).isoformat()
            result = []
            for fields, row_key in zip(tasks, keys, strict=True):
                task_id = await self._create_task(connection, actor_id, actor_name, fields, now)
                await self._record_request(connection, actor_id, row_key, fingerprint, task_id)
                result.append(self._public(await self._get(connection, task_id)))
            return result

    async def _create_task(
        self, connection: aiosqlite.Connection, actor_id: str, actor_name: str,
        fields: dict[str, str | None], now: str, *, assignee_name: str | None = None,
        initial_comment: tuple[bytes, list[tuple[str, int, bytes]]] | None = None,
    ) -> str:
        task_id = str(uuid4())
        current = dict.fromkeys(TASK_FIELDS)
        new = {**current, "description": "", "status": "todo", "priority": "normal", **fields}
        new["assignee_name"] = assignee_name
        await connection.execute(
            """INSERT INTO development_tasks
               (id,guild_id,title,description,status,priority,assignee_user_id,assignee_name,due_date,
                search_text,created_by,created_at,updated_at,version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
            (task_id, self.guild_id, *(new[field] for field in TASK_FIELDS),
             f"{new['title']} {new['description']}".casefold(), actor_id, now, now),
        )
        if initial_comment is not None:
            await self._insert_comment(connection, task_id, actor_id, actor_name, now, *initial_comment)
        await self._record_event(connection, task_id, actor_id, actor_name, "created", current, new, now)
        return task_id

    async def _record_event(
        self, connection: aiosqlite.Connection, task_id: str, actor_id: str, actor_name: str, action: str,
        current: dict[str, str | None], new: dict[str, str | None], now: str,
    ) -> None:
        changes = {field: {"before": current[field], "after": new[field]}
                   for field in TASK_FIELDS if current[field] != new[field]}
        await connection.execute(
            """INSERT INTO development_task_events (task_id,actor_user_id,actor_name,action,changes_json,created_at)
               VALUES (?,?,?,?,?,?)""",
            (task_id, actor_id, actor_name, action, json.dumps(changes, ensure_ascii=False), now),
        )

    async def comments(self, task_id: str, before: int) -> dict:
        async with self.database.read_transaction() as connection:
            await self._get(connection, task_id)
            rows = await connection.execute_fetchall(
                """SELECT * FROM development_task_comments WHERE task_id=? AND id<?
                   ORDER BY id DESC LIMIT ?""", (task_id, before, DISCUSSION_SIZE + 1),
            )
            result = await self._format_comments(connection, task_id, rows[:DISCUSSION_SIZE])
        return {"comments": result, "next_before": result[-1]["id"] if len(rows) > DISCUSSION_SIZE else None}

    async def comment_submission(self, *, task_id: str, actor_id: str, key: str) -> int | None:
        row = await self.database.fetchone(
            """SELECT r.comment_id FROM development_task_comment_requests r
               JOIN development_task_comments c ON c.id=r.comment_id AND c.author_user_id=r.actor_user_id
               JOIN development_tasks t ON t.id=c.task_id AND t.guild_id=r.guild_id
               WHERE r.guild_id=? AND r.actor_user_id=? AND r.request_key=? AND c.task_id=?""",
            (self.guild_id, actor_id, key, task_id),
        )
        return row["comment_id"] if row is not None else None

    async def add_comment(
        self, task_id: str, actor_id: str, actor_name: str, body: str, images: tuple[TaskImage, ...], key: str,
    ) -> dict:
        fingerprint = _digest([task_id, body, _image_fingerprints(images)])
        prepared = await asyncio.to_thread(self._encrypt_comment, body, images)
        async with self.database.transaction() as connection:
            await self._get(connection, task_id)
            previous = await connection.execute_fetchall(
                """SELECT fingerprint,comment_id FROM development_task_comment_requests
                   WHERE guild_id=? AND actor_user_id=? AND request_key=?""", (self.guild_id, actor_id, key),
            )
            if previous:
                if previous[0]["fingerprint"] != fingerprint:
                    raise TaskConflict("Этот ключ уже использован для другого действия.")
                comment_id = previous[0]["comment_id"]
            else:
                now = datetime.now(UTC).isoformat()
                comment_id = await self._insert_comment(connection, task_id, actor_id, actor_name, now, *prepared)
                await connection.execute(
                    """INSERT INTO development_task_comment_requests
                       (guild_id,actor_user_id,request_key,fingerprint,comment_id) VALUES (?,?,?,?,?)""",
                    (self.guild_id, actor_id, key, fingerprint, comment_id),
                )
                await connection.execute(
                    "UPDATE development_tasks SET updated_at=? WHERE id=? AND guild_id=?",
                    (now, task_id, self.guild_id),
                )
            rows = await connection.execute_fetchall(
                "SELECT * FROM development_task_comments WHERE id=?", (comment_id,),
            )
            return (await self._format_comments(connection, task_id, rows))[0]

    async def attachment(self, task_id: str, attachment_id: int) -> tuple[str, bytes]:
        row = await self.database.fetchone(
            """SELECT a.media_type,a.encrypted_data FROM development_task_attachments a
               JOIN development_task_comments c ON c.id=a.comment_id
               JOIN development_tasks t ON t.id=c.task_id AND t.guild_id=?
               WHERE c.task_id=? AND a.id=?""", (self.guild_id, task_id, attachment_id),
        )
        if row is None:
            raise TaskNotFound("Скриншот не найден.")
        return row["media_type"], await asyncio.to_thread(self.cipher.decrypt_bytes, row["encrypted_data"])

    def _encrypt_comment(self, body: str, images: tuple[TaskImage, ...]) -> tuple[bytes, list[tuple[str, int, bytes]]]:
        return self.cipher.encrypt_bytes(body.encode()), [
            (media_type, len(data), self.cipher.encrypt_bytes(data)) for media_type, data in images
        ]

    async def _insert_comment(
        self, connection: aiosqlite.Connection, task_id: str, actor_id: str, actor_name: str, now: str,
        encrypted_body: bytes, attachments: list[tuple[str, int, bytes]],
    ) -> int:
        cursor = await connection.execute(
            """INSERT INTO development_task_comments (task_id,author_user_id,author_name,encrypted_body,created_at)
               VALUES (?,?,?,?,?)""", (task_id, actor_id, actor_name, encrypted_body, now),
        )
        comment_id = int(cursor.lastrowid)
        if attachments:
            await connection.executemany(
                """INSERT INTO development_task_attachments (comment_id,media_type,size,encrypted_data)
                   VALUES (?,?,?,?)""", ((comment_id, *attachment) for attachment in attachments),
            )
        return comment_id

    async def _format_comments(
        self, connection: aiosqlite.Connection, task_id: str, rows: list[aiosqlite.Row],
    ) -> list[dict]:
        if not rows:
            return []
        ids = [row["id"] for row in rows]
        placeholders = ",".join("?" for _ in ids)
        attachments = await connection.execute_fetchall(
            f"""SELECT id,comment_id,media_type,size FROM development_task_attachments
                WHERE comment_id IN ({placeholders}) ORDER BY id""", ids,
        )
        by_comment: dict[int, list[dict]] = defaultdict(list)
        for item in attachments:
            url = f"/api/staff/tasks/{task_id}/attachments/{item['id']}"
            by_comment[item["comment_id"]].append({
                "id": item["id"], "media_type": item["media_type"], "size": item["size"],
                "url": url, "download_url": f"{url}?download=1",
            })
        result = []
        for row in rows:
            comment = dict(row)
            comment.pop("task_id")
            comment["body"] = self.cipher.decrypt_bytes(comment.pop("encrypted_body")).decode()
            comment["attachments"] = by_comment[comment["id"]]
            result.append(comment)
        return result

    async def _record_request(
        self, connection: aiosqlite.Connection, actor: str, key: str, fingerprint: str, task_id: str,
    ) -> None:
        await connection.execute(
            """INSERT INTO development_task_requests (guild_id,actor_user_id,request_key,fingerprint,task_id)
               VALUES (?,?,?,?,?)""", (self.guild_id, actor, key, fingerprint, task_id),
        )
