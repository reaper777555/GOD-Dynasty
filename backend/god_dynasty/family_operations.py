"""Operation schedules and confirmed Discord attendance windows."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from uuid import uuid4

import aiosqlite

from .db import Database


PRIZE_SLOTS = ("first", "second", "third", "market", "site")
MAX_DURATION_SECONDS = 31 * 86400
MAX_TOTAL_PRIZES = 1_000_000_000
_PRIZE_DEFAULTS = dict.fromkeys(PRIZE_SLOTS, 0)
_PUBLIC_STATES = ("published", "finalized")
_NOT_FOUND = "Мероприятие не найдено."
_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:-]{8,128}")


class OperationError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _snowflake(value: object, message: str) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    if type(value) is not int or not 0 < value < 2**63:
        raise OperationError(message)
    return value


def _integer(value: object, minimum: int, maximum: int, message: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise OperationError(message)
    return value


def _box_loading_points(value: object) -> int:
    if type(value) is not int or value not in (0, 5, 10):
        raise OperationError("За погрузку можно выбрать 5 или 10 баллов в день либо отключить зачёт.")
    return value


def _epoch(value: object, message: str) -> int:
    if not isinstance(value, str) or len(value) > 48:
        raise OperationError(message)
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.utcoffset() is None:
            raise ValueError
        seconds = int(timestamp.timestamp())
    except (ValueError, OverflowError, OSError):
        raise OperationError(message) from None
    if not 0 <= seconds < 4102444800:
        raise OperationError(message)
    return seconds


def _utc_iso(value: int) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def operation_state(row: Mapping | aiosqlite.Row, now: int) -> str:
    if row["state"] != "published":
        return str(row["state"])
    if now < row["starts_at"]:
        return "scheduled"
    if now < row["ends_at"]:
        return "active"
    return "ended"


def operation_payload(row: Mapping | aiosqlite.Row, now: int) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "starts_at": _utc_iso(row["starts_at"]),
        "ends_at": _utc_iso(row["ends_at"]),
        "channel_ids": json.loads(row["channel_ids"]),
        "voice_step_minutes": row["voice_step_minutes"],
        "voice_max_points": row["voice_max_points"],
        "box_loading_points_per_day": row["box_loading_points_per_day"],
        "box_loading_enabled_at": _utc_iso(row["box_loading_enabled_at"])
        if row["box_loading_enabled_at"] is not None else None,
        "marathon_evidence_enabled": bool(row["marathon_evidence_enabled"]),
        "prizes": json.loads(row["prizes"]),
        "state": operation_state(row, now),
        "created_at": _utc_iso(row["created_at"]),
        "updated_at": _utc_iso(row["updated_at"]),
        "finalized_at": _utc_iso(row["finalized_at"]) if row["finalized_at"] is not None else None,
    }


async def operation_voice_seconds(
    connection: aiosqlite.Connection,
    *,
    starts_at: int,
    ends_at: int,
    channel_ids: Iterable[int | str],
    now: int,
) -> dict[int, int]:
    """Sum the union of persisted intervals per user within an operation."""
    cutoff = min(ends_at, now)
    channels = tuple(dict.fromkeys(int(channel) for channel in channel_ids))
    if starts_at >= cutoff or not channels:
        return {}
    placeholders = ",".join("?" for _ in channels)
    seconds: dict[int, int] = {}
    recent: dict[int, tuple[int, int]] = {}
    async with connection.execute(
        f"""
        SELECT user_id, started_at, ended_at FROM voice_activity_segments
        WHERE ended_at > ? AND started_at < ? AND channel_id IN ({placeholders})
        ORDER BY user_id, started_at, ended_at
        """,
        (starts_at, cutoff, *channels),
    ) as cursor:
        async for row in cursor:
            user_id = row["user_id"]
            start = max(starts_at, row["started_at"])
            end = min(cutoff, row["ended_at"])
            previous = recent.get(user_id)
            if previous is not None:
                previous_start, previous_end = previous
                if start <= previous_end:
                    recent[user_id] = (previous_start, max(previous_end, end))
                    continue
                seconds[user_id] = seconds.get(user_id, 0) + previous_end - previous_start
            recent[user_id] = (start, end)
    return {user_id: seconds.get(user_id, 0) + end - start for user_id, (start, end) in recent.items()}


def _validated_fields(payload: Mapping[str, object], allowed_channel_ids: Iterable[int | str]) -> tuple:
    title = payload.get("title")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 120 or not title.strip().isprintable():
        raise OperationError("Название должно содержать от 1 до 120 символов в одной строке.")
    start = _epoch(payload.get("starts_at"), "Укажите дату и время начала с часовым поясом.")
    end = _epoch(payload.get("ends_at"), "Укажите дату и время окончания с часовым поясом.")
    if not 0 < end - start <= MAX_DURATION_SECONDS:
        raise OperationError("Мероприятие должно закончиться после начала и длиться до 31 дня.")

    channels = payload.get("channel_ids")
    if not isinstance(channels, (list, tuple)) or not 1 <= len(channels) <= 100:
        raise OperationError("Выберите от одного до ста голосовых каналов.")
    invalid_channel = "Выберите каналы, где бот ведёт учёт активности."
    allowed = {_snowflake(channel, invalid_channel) for channel in allowed_channel_ids}
    chosen = {_snowflake(channel, invalid_channel) for channel in channels}
    if not chosen <= allowed:
        raise OperationError(invalid_channel)

    step = _integer(payload.get("voice_step_minutes", 15), 1, 240, "Шаг зачёта войса должен быть от 1 до 240 минут.")
    voice_max = _integer(payload.get("voice_max_points", 60), 0, 1000, "Предел баллов за войс должен быть от 0 до 1000.")
    raw_prizes = payload.get("prizes", _PRIZE_DEFAULTS)
    if not isinstance(raw_prizes, Mapping) or set(raw_prizes) != set(PRIZE_SLOTS):
        raise OperationError("Укажите суммы для всех пяти призовых мест.")
    invalid_prize = "Укажите целые суммы призов от нуля до 1 000 000 000 $ в общем фонде."
    prizes = {slot: _integer(raw_prizes[slot], 0, MAX_TOTAL_PRIZES, invalid_prize) for slot in PRIZE_SLOTS}
    if sum(prizes.values()) > MAX_TOTAL_PRIZES:
        raise OperationError(invalid_prize)
    box_points = _box_loading_points(payload.get("box_loading_points_per_day", 0))
    marathon_enabled = payload.get("marathon_evidence_enabled", False)
    if type(marathon_enabled) is not bool:
        raise OperationError("Некорректная настройка приёма работ из «Марафона».")
    return (
        title.strip(), start, end, json.dumps([str(channel) for channel in sorted(chosen)]),
        step, voice_max, json.dumps(prizes), box_points, int(marathon_enabled),
    )


class OperationStore:
    def __init__(self, database: Database, *, clock: Callable[[], float] = time.time) -> None:
        self.database = database
        self.clock = clock

    async def list(self, *, staff: bool = False) -> list[dict]:
        rows = await self.database.fetchall(
            """
            SELECT * FROM family_operations WHERE ? OR state IN ('published', 'finalized')
            ORDER BY starts_at DESC, created_at DESC, id DESC
            """,
            (staff,),
        )
        now = int(self.clock())
        return [operation_payload(row, now) for row in rows]

    async def get(self, operation_id: str, *, staff: bool = False) -> dict:
        row = await self.database.fetchone("SELECT * FROM family_operations WHERE id = ?", (operation_id,))
        if row is None or (not staff and row["state"] not in _PUBLIC_STATES):
            raise OperationError(_NOT_FOUND, 404)
        return operation_payload(row, int(self.clock()))

    async def save(
        self,
        payload: Mapping[str, object],
        actor_id: int,
        allowed_channel_ids: Iterable[int | str],
        operation_id: str | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict:
        if not isinstance(payload, Mapping):
            raise OperationError("Выберите настройки мероприятия.")
        actor_id = _snowflake(actor_id, "Не удалось определить организатора.")
        fields = _validated_fields(payload, allowed_channel_ids)
        async with self.database.transaction() as connection:
            now = int(self.clock())
            if operation_id is None:
                request_hash = None
                if idempotency_key is None:
                    operation_id = uuid4().hex
                else:
                    if not isinstance(idempotency_key, str) or not _IDEMPOTENCY_KEY.fullmatch(idempotency_key):
                        raise OperationError("Некорректный ключ запроса.")
                    material = f"god-operation-create\0{actor_id}\0{idempotency_key}".encode("ascii")
                    operation_id = hashlib.sha256(material).hexdigest()[:32]
                    # Preserve the hash for retries of pre-existing disabled/default requests.
                    hash_fields = fields
                    if not fields[-1]:
                        hash_fields = fields[:-1] if fields[-2] else fields[:-2]
                    request_hash = hashlib.sha256(json.dumps(hash_fields).encode()).hexdigest()
                    saved = await (await connection.execute(
                        "SELECT * FROM family_operations WHERE id = ?", (operation_id,),
                    )).fetchone()
                    if saved is not None:
                        if saved["created_by"] != actor_id or saved["create_request_hash"] != request_hash:
                            raise OperationError("Этот ключ уже использован для другого запроса.", 409)
                        return operation_payload(saved, now)
                await connection.execute(
                    """
                    INSERT INTO family_operations (
                        id, title, starts_at, ends_at, channel_ids, voice_step_minutes, voice_max_points,
                        prizes, box_loading_points_per_day, marathon_evidence_enabled,
                        state, created_by, created_at, updated_at, create_request_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?)
                    """,
                    (operation_id, *fields, actor_id, now, now, request_hash),
                )
            else:
                await connection.execute(
                    """
                    UPDATE family_operations SET title = ?, starts_at = ?, ends_at = ?, channel_ids = ?,
                        voice_step_minutes = ?, voice_max_points = ?, prizes = ?, box_loading_points_per_day = ?,
                        marathon_evidence_enabled = ?, updated_at = ?
                    WHERE id = ? AND state = 'draft'
                    """,
                    (*fields, now, operation_id),
                )
            row = await (await connection.execute("SELECT * FROM family_operations WHERE id = ?", (operation_id,))).fetchone()
            if row is None:
                raise OperationError(_NOT_FOUND, 404)
            if row["state"] != "draft":
                raise OperationError("Редактировать можно только черновик.", 409)
            return operation_payload(row, now)

    async def enable_box_loading(self, operation_id: str, points: int) -> dict:
        """Enable a new daily task from now on without re-scoring earlier activity."""
        points = _box_loading_points(points)
        if points == 0:
            raise OperationError("Выберите 5 или 10 баллов за день погрузки.")
        async with self.database.transaction() as connection:
            row = await (await connection.execute(
                "SELECT * FROM family_operations WHERE id=?", (operation_id,),
            )).fetchone()
            if row is None:
                raise OperationError(_NOT_FOUND, 404)
            now = int(self.clock())
            if operation_state(row, now) != "active":
                raise OperationError("Включить зачёт погрузки можно во время мероприятия.", 409)
            current = row["box_loading_points_per_day"]
            if current == points:
                return operation_payload(row, now)
            if current:
                raise OperationError("Правило погрузки уже действует. Его нельзя изменить посреди мероприятия.", 409)
            await connection.execute(
                """UPDATE family_operations SET box_loading_points_per_day=?,box_loading_enabled_at=?,updated_at=?
                   WHERE id=?""",
                (points, now, now, operation_id),
            )
            updated = dict(row)
            updated.update(box_loading_points_per_day=points, box_loading_enabled_at=now, updated_at=now)
            return operation_payload(updated, now)

    @staticmethod
    async def _require_marathon_window_available(connection: aiosqlite.Connection, row: aiosqlite.Row) -> None:
        async with connection.execute(
            """SELECT 1 FROM family_operations WHERE id<>? AND state='published' AND marathon_evidence_enabled=1
               AND starts_at<? AND ends_at>? LIMIT 1""",
            (row["id"], row["ends_at"], row["starts_at"]),
        ) as cursor:
            if await cursor.fetchone() is not None:
                raise OperationError("В это время работы из «Марафона» уже принимает другое мероприятие.", 409)

    async def enable_marathon_evidence(self, operation_id: str) -> dict:
        async with self.database.transaction() as connection:
            row = await (await connection.execute(
                "SELECT * FROM family_operations WHERE id=?", (operation_id,),
            )).fetchone()
            if row is None:
                raise OperationError(_NOT_FOUND, 404)
            now = int(self.clock())
            if operation_state(row, now) != "active":
                raise OperationError("Работы из «Марафона» можно подключить к действующему мероприятию.", 409)
            if row["marathon_evidence_enabled"]:
                return operation_payload(row, now)
            await self._require_marathon_window_available(connection, row)
            await connection.execute(
                "UPDATE family_operations SET marathon_evidence_enabled=1, updated_at=? WHERE id=?",
                (now, operation_id),
            )
            return operation_payload(dict(row) | {"marathon_evidence_enabled": 1, "updated_at": now}, now)

    async def transition(self, operation_id: str, action: str, actor_id: int) -> dict:
        _snowflake(actor_id, "Не удалось определить организатора.")
        if action not in ("publish", "cancel"):
            raise OperationError("Неизвестное действие с мероприятием.")
        target = "published" if action == "publish" else "cancelled"
        async with self.database.transaction() as connection:
            row = await (await connection.execute("SELECT * FROM family_operations WHERE id = ?", (operation_id,))).fetchone()
            if row is None:
                raise OperationError(_NOT_FOUND, 404)
            now = int(self.clock())
            current = row["state"]
            if current == target:
                return operation_payload(row, now)
            if action == "publish" and (current != "draft" or now >= row["ends_at"]):
                raise OperationError("Опубликовать можно черновик до окончания мероприятия.", 409)
            if action == "publish" and row["marathon_evidence_enabled"]:
                await self._require_marathon_window_available(connection, row)
            if action == "cancel" and current == "finalized":
                raise OperationError("Итоги уже зафиксированы.", 409)
            await connection.execute(
                "UPDATE family_operations SET state = ?, updated_at = ? WHERE id = ?",
                (target, now, operation_id),
            )
            updated = dict(row)
            updated.update(state=target, updated_at=now)
            return operation_payload(updated, now)
