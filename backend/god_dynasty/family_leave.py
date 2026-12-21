"""Family leave requests, their binding to Static ID and private delivery queue.

The HTTP and Discord entry points verify the actor's current roles. All writes
below use BEGIN IMMEDIATE to serialize overlap checks, decisions and DM claims.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import aiosqlite

from .security import PersonalDataCipher, PersonalDataError

if TYPE_CHECKING:
    from .config import Settings
    from .db import Database


FAMILY_LEAVE_SCHEMA = """
    CREATE TABLE family_leave_requests (
        id TEXT PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        static_id TEXT NOT NULL,
        binding_revision INTEGER NOT NULL,
        binding_deleted INTEGER NOT NULL DEFAULT 0 CHECK (binding_deleted IN (0,1)),
        kind TEXT NOT NULL CHECK (kind IN ('leave','afk')),
        starts_at INTEGER NOT NULL,
        ends_at INTEGER CHECK (ends_at > starts_at),
        ended_at INTEGER CHECK (ended_at >= starts_at),
        availability TEXT NOT NULL CHECK (availability IN ('away','capt','limited')),
        status TEXT NOT NULL CHECK (status IN ('pending','approved','declined','cancelled','finished')),
        revision INTEGER NOT NULL CHECK (revision > 0),
        created_at INTEGER NOT NULL,
        encrypted_detail BLOB NOT NULL,
        CHECK (kind <> 'afk' OR (ends_at IS NOT NULL AND ends_at - starts_at <= 10800)),
        CHECK ((status = 'finished') = (ended_at IS NOT NULL))
    );
    CREATE INDEX family_leave_user ON family_leave_requests(guild_id,user_id,starts_at);
    CREATE INDEX family_leave_dates ON family_leave_requests(guild_id,status,starts_at,ends_at);
    -- Annulment deletes a binding. A replacement can start at the very same revision.
    CREATE TRIGGER family_leave_detach AFTER DELETE ON member_identities
    BEGIN
        UPDATE family_leave_requests SET binding_deleted=1
        WHERE guild_id=OLD.guild_id AND user_id=OLD.user_id AND binding_deleted=0;
    END;
    CREATE TABLE family_leave_history (
        request_id TEXT NOT NULL REFERENCES family_leave_requests(id),
        revision INTEGER NOT NULL,
        status TEXT NOT NULL,
        actor_id INTEGER NOT NULL,
        occurred_at INTEGER NOT NULL,
        PRIMARY KEY (request_id,revision)
    );
    CREATE TABLE family_leave_notifications (
        notice_id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL REFERENCES family_leave_requests(id),
        notice_type TEXT NOT NULL CHECK (notice_type IN ('decision','reminder')),
        due_at INTEGER NOT NULL,
        next_attempt_at INTEGER NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL CHECK (state IN ('pending','sending','sent','blocked','failed','cancelled')),
        token TEXT,
        CHECK ((state = 'sending') = (token IS NOT NULL)),
        UNIQUE (request_id,notice_type,due_at)
    );
    CREATE INDEX family_leave_notifications_ready ON family_leave_notifications(next_attempt_at)
        WHERE state IN ('pending','sending');
"""

_AFK_LIMIT = 3 * 3600
_REMINDER_PERIOD = 14 * 86400
_LEASE = 300
_MAX_ATTEMPTS = 5
_PUBLIC = """
    r.id, r.user_id, i.display_name AS name, r.static_id, r.binding_revision, r.kind,
    r.starts_at, r.ends_at, r.ended_at, r.availability, r.status, r.revision
"""
_BOUND = """
    FROM family_leave_requests r JOIN member_identities i
    ON r.binding_deleted=0 AND i.guild_id=r.guild_id AND i.user_id=r.user_id AND i.static_id=r.static_id
        AND i.binding_revision=r.binding_revision AND i.proof IN ('accepted','roster','admin')
"""
_PRIVATE = """
    r.created_at, r.encrypted_detail,
    (SELECT CAST(h.actor_id AS TEXT) FROM family_leave_history h
     WHERE h.request_id=r.id AND h.revision=r.revision AND h.status='finished'
       AND h.actor_id<>r.user_id) AS closed_by,
    (SELECT state FROM family_leave_notifications n WHERE n.request_id=r.id
     AND (n.due_at<=:now OR n.notice_id GLOB 'finish:*') AND n.state<>'cancelled'
     ORDER BY n.due_at DESC LIMIT 1) AS dm_status
"""
_NOTICE = f"""
    {_BOUND}
    JOIN family_leave_notifications n ON n.request_id=r.id
    WHERE r.guild_id=:guild AND (
        (n.notice_type='decision' AND r.status IN ('approved','declined')) OR
        (n.notice_type='decision' AND r.status='finished' AND n.notice_id GLOB 'finish:*') OR
        (n.notice_type='reminder' AND r.status='approved' AND r.ends_at IS NULL AND r.starts_at<=:now)
    )
"""
_REVIEW_NOTICE = f"""
    {_BOUND}
    JOIN family_leave_review_notifications n ON n.request_id=r.id
    WHERE r.guild_id=:guild AND r.kind='leave' AND r.status='pending' AND r.revision=1
      AND (r.ends_at IS NULL OR r.ends_at>:now) AND n.recipient_id<>r.user_id
"""
_DISPATCH = f"{_REVIEW_NOTICE} AND n.recipient_id=0 AND n.state='pending'"


def _notice_source(review: bool) -> tuple[str, str]:
    if review:
        return "family_leave_review_notifications", _REVIEW_NOTICE + " AND n.recipient_id>0"
    return "family_leave_notifications", _NOTICE


def can_review(settings: Settings, actor_id: int, roles: frozenset[int]) -> bool:
    return actor_id == settings.superadmin_user_id or bool(roles & {settings.leader_role_id, settings.deputy_role_id})


def review_link(request_id: str) -> str:
    return "/dashboard/leave?tab=review&request=" + request_id


class LeaveError(ValueError):
    def __init__(self, message: str, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


def _user_id(value: int) -> int:
    if type(value) is not int or not 0 < value < 2**63:
        raise LeaveError("Укажите корректный Discord ID.")
    return value


def _timestamp(value: int) -> int:
    if type(value) is not int or not 0 <= value < 253402214400:
        raise LeaveError("Укажите корректную дату в секундах UTC.")
    return value


def _text(value: str, maximum: int) -> str:
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise LeaveError(f"Укажите текст длиной до {maximum} символов.")
    return value.strip()


def _result(row: sqlite3.Row, now: int) -> dict:
    data = dict(row)
    data["user_id"] = str(data["user_id"])
    if data["ends_at"] is not None and data["ends_at"] <= now:
        if data["status"] == "approved":
            data.update(status="finished", ended_at=data["ends_at"])
        elif data["status"] == "pending":
            data["status"] = "cancelled"
    return data


async def active_leaves(
    database: Database, guild_id: int, *, user_id: int | None = None, now: int | None = None,
) -> dict[int, dict]:
    """Read only the public fields for the nickname worker, without a PII key."""
    now = int(time.time()) if now is None else _timestamp(now)
    scope = "" if user_id is None else "AND r.user_id=:user"
    try:
        rows = await database.fetchall(
            f"""SELECT {_PUBLIC} {_BOUND}
                WHERE r.guild_id=:guild AND r.status='approved' AND r.starts_at<=:now
                    AND (r.ends_at IS NULL OR r.ends_at>:now) {scope}""",
            {"guild": guild_id, "user": user_id, "now": now},
        )
    except sqlite3.OperationalError as error:
        if str(error) != "no such table: family_leave_requests":
            raise
        return {}
    return {row["user_id"]: _result(row, now) for row in rows}


async def presence_labels(connection: aiosqlite.Connection, guild_id: int, *, user_id: int | None = None) -> dict:
    """Public markers for verified members. No notes, decision details or Discord identifiers in values."""
    async with connection.execute(
        f"""SELECT r.user_id,r.kind,r.starts_at,r.ends_at {_BOUND}
            WHERE r.guild_id=:guild AND (:actor IS NULL OR r.user_id=:actor)
              AND r.status='approved' AND r.starts_at<=:now AND (r.ends_at IS NULL OR r.ends_at>:now)""",
        {"guild": guild_id, "now": int(time.time()), "actor": user_id},
    ) as cursor:
        return {str(row["user_id"]): {key: row[key] for key in ("kind","starts_at","ends_at")}
                for row in await cursor.fetchall()}


async def review_queue(connection: aiosqlite.Connection, guild_id: int, actor: int, now: int, limit: int):
    """The staff overview only needs actionable requests, never private content."""
    async with connection.execute(
        f"""SELECT r.id,r.static_id,i.display_name,r.created_at,r.starts_at,r.ends_at,COUNT(*) OVER() AS total
            {_BOUND} WHERE r.guild_id=? AND r.kind='leave' AND r.status='pending' AND r.user_id<>?
            AND (r.ends_at IS NULL OR r.ends_at>?) ORDER BY r.starts_at,r.created_at,r.id LIMIT ?""",
        (guild_id, actor, now, limit),
    ) as cursor:
        rows = await cursor.fetchall()
    def day(ts: int) -> str:
        return datetime.fromtimestamp(ts, ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M")
    return ([{
        "id": row["id"], "title": f"{row['display_name'] or 'Участник'} · #{row['static_id']}",
        "wait_since": row["created_at"], "assignee": "Отпуск с " + day(row["starts_at"]),
        "note": "без даты возврата" if row["ends_at"] is None else "возврат " + day(row["ends_at"]) + " МСК",
        "href": review_link(row["id"]), "next_step": "Рассмотреть заявку",
    } for row in rows], rows[0]["total"] if rows else 0)


class LeaveStore:
    def __init__(self, database: Database, settings: Settings, *, clock: Callable[[], float] = time.time) -> None:
        self.database = database
        self.guild_id = settings.guild_id
        self.timezone = ZoneInfo(settings.timezone)
        self.cipher = PersonalDataCipher(settings.pii_encryption_key)
        self.clock = clock

    async def active(self, user_id: int | None = None, *, now: int | None = None) -> dict[int, dict]:
        return await active_leaves(
            self.database, self.guild_id, user_id=user_id, now=int(self.clock()) if now is None else now,
        )

    def _private_result(self, row: sqlite3.Row, now: int) -> dict:
        data = _result(row, now)
        try:
            detail = self.cipher.decrypt_mapping(data.pop("encrypted_detail"))
        except PersonalDataError as error:
            raise LeaveError("Личные данные заявки сейчас недоступны.", "privacy") from error
        data.update(reason=detail["reason"], comment=detail["comment"])
        if data["closed_by"] is None:
            data.pop("closed_by")
        else:
            data["closed_at"] = data["ended_at"]
        return data

    async def _get(self, conn: aiosqlite.Connection, request_id: str, now: int) -> dict:
        row = await (await conn.execute(
            f"SELECT {_PUBLIC}, {_PRIVATE} {_BOUND} WHERE r.guild_id=:guild AND r.id=:id",
            {"guild": self.guild_id, "id": request_id, "now": now},
        )).fetchone()
        if row is None:
            raise LeaveError("Заявка не найдена или изменилась привязка Static ID.", "not_found")
        return self._private_result(row, now)

    async def list_for(
        self, actor_id: int, *, staff: bool = False, mine: bool = False,
        since: int | None = None, until: int | None = None, include_pending: bool = False,
    ) -> list[dict]:
        """Calendar by default, or personal/staff records including private notes."""
        now = int(self.clock())
        since = now - 90 * 86400 if since is None else _timestamp(since)
        if until is not None and _timestamp(until) <= since:
            raise LeaveError("Конец периода должен быть позже начала.")
        if (type(staff) is not bool or type(mine) is not bool
                or type(include_pending) is not bool or (include_pending and not staff)):
            raise LeaveError("Некорректная область календаря.")
        columns = f"{_PUBLIC}, {_PRIVATE}" if mine or staff else _PUBLIC
        scope = "AND r.user_id=:actor" if mine else "" if staff else "AND r.status IN ('approved','finished')"
        rows = await self.database.fetchall(
            f"""SELECT {columns} {_BOUND} WHERE r.guild_id=:guild {scope}
                AND ((:pending AND r.status='pending' AND (r.ends_at IS NULL OR r.ends_at>:now))
                    OR ((:until IS NULL OR r.starts_at<:until)
                        AND (coalesce(r.ended_at,r.ends_at)>:since OR
                             (r.ends_at IS NULL AND r.ended_at IS NULL AND
                                (r.status IN ('approved','pending') OR r.starts_at>=:since)))))
                ORDER BY r.starts_at, r.id""",
            {"guild": self.guild_id, "actor": _user_id(actor_id), "now": now, "since": since, "until": until,
             "pending": include_pending},
        )
        project = self._private_result if mine or staff else _result
        return [project(row, now) for row in rows]

    async def pending_owner(self, request_id: str) -> int:
        """Resolve a trusted target for the live FQ check before approval."""
        row = await self.database.fetchone(
            f"SELECT r.user_id {_BOUND} WHERE r.id=? AND r.guild_id=? AND r.status='pending'",
            (request_id, self.guild_id),
        )
        if row is None:
            raise LeaveError("Заявка не найдена или уже рассмотрена.", "conflict")
        return row["user_id"]

    async def _check_dates(
        self, conn: aiosqlite.Connection, identity: sqlite3.Row, kind: str,
        starts_at: int, ends_at: int | None, now: int,
    ) -> None:
        midnight = datetime.fromtimestamp(now, self.timezone).replace(hour=0, minute=0, second=0, microsecond=0)
        if starts_at < midnight.timestamp() or (ends_at is not None and ends_at <= max(now, starts_at)):
            raise LeaveError("Начать можно с сегодняшнего дня. Окончание должно быть в будущем и позже начала.")
        if kind == "afk" and (ends_at is None or ends_at - starts_at > _AFK_LIMIT):
            raise LeaveError("Непрерывное АФК не может превышать 3 часа.")
        # Look one complete AFK interval either side for chains touching a new interval.
        margin = _AFK_LIMIT if kind == "afk" else 0
        rows = await (await conn.execute(
            """SELECT kind, starts_at, coalesce(ended_at,ends_at) AS stop FROM family_leave_requests
               WHERE guild_id=:guild AND user_id=:user AND static_id=:static AND binding_revision=:binding
                 AND binding_deleted=0
                 AND (status IN ('approved','finished') OR
                      (status='pending' AND (ends_at IS NULL OR ends_at>:now)))
                 AND (:upper IS NULL OR starts_at<:upper)
                 AND (coalesce(ended_at,ends_at)>:lower OR (ended_at IS NULL AND ends_at IS NULL))
                 AND (ended_at IS NULL OR ended_at>starts_at)
               ORDER BY starts_at""",
            {"guild": self.guild_id, "user": identity["user_id"], "static": identity["static_id"],
             "binding": identity["binding_revision"], "now": now, "lower": starts_at - margin,
             "upper": None if ends_at is None else ends_at + margin},
        )).fetchall()
        for other in rows:
            if ((ends_at is None or other["starts_at"] < ends_at)
                    and (other["stop"] is None or other["stop"] > starts_at)):
                raise LeaveError("Период пересекается с другой заявкой.", "overlap")
        if kind == "afk":
            for other in reversed(rows):
                if other["kind"] == "afk" and other["stop"] == starts_at:
                    starts_at = other["starts_at"]
            for other in rows:
                if other["kind"] == "afk" and other["starts_at"] == ends_at:
                    ends_at = other["stop"]
            if ends_at - starts_at > _AFK_LIMIT:
                raise LeaveError("Непрерывное АФК не может превышать 3 часа.")

    async def _record(
        self, conn: aiosqlite.Connection, request_id: str, actor_id: int, now: int,
    ) -> dict:
        await conn.execute(
            """INSERT INTO family_leave_history(request_id,revision,status,actor_id,occurred_at)
               SELECT id,revision,status,?,? FROM family_leave_requests WHERE id=? AND guild_id=?""",
            (actor_id, now, request_id, self.guild_id),
        )
        return await self._get(conn, request_id, now)

    async def submit(
        self, user_id: int, *, starts_at: int, ends_at: int | None, reason: str,
        availability: str, kind: str = "leave",
    ) -> dict:
        _user_id(user_id)
        _timestamp(starts_at)
        if ends_at is not None:
            _timestamp(ends_at)
        if kind not in ("leave", "afk") or availability not in ("away", "capt", "limited"):
            raise LeaveError("Выберите тип отсутствия и доступность.")
        reason = _text(reason, 500) if kind == "leave" else ""
        if kind == "leave" and not reason:
            raise LeaveError("Укажите причину отпуска.")
        request_id = uuid.uuid4().hex
        detail = self.cipher.encrypt_mapping({"reason": reason, "comment": ""})
        async with self.database.transaction() as conn:
            now = int(self.clock())
            identity = await (await conn.execute(
                """SELECT user_id,static_id,binding_revision FROM member_identities
                   WHERE guild_id=? AND user_id=? AND proof IN ('accepted','roster','admin')""",
                (self.guild_id, user_id),
            )).fetchone()
            if identity is None:
                raise LeaveError("Для заявки нужен подтверждённый Static ID.", "binding")
            await self._check_dates(conn, identity, kind, starts_at, ends_at, now)
            await conn.execute(
                """INSERT INTO family_leave_requests(
                    id,guild_id,user_id,static_id,binding_revision,kind,starts_at,ends_at,
                    availability,status,revision,created_at,encrypted_detail
                ) VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?)""",
                (request_id, self.guild_id, user_id, identity["static_id"], identity["binding_revision"],
                 kind, starts_at, ends_at, availability, "approved" if kind == "afk" else "pending", now, detail),
            )
            if kind == "leave":
                await conn.execute(
                    """INSERT INTO family_leave_review_notifications
                       (notice_id,request_id,recipient_id,next_attempt_at,state) VALUES (?,?,0,?,'pending')""",
                    ("dispatch:" + request_id, request_id, now),
                )
            return await self._record(conn, request_id, user_id, now)

    async def needs_review_recipients(self) -> bool:
        return await self.database.fetchone(
            f"SELECT 1 {_DISPATCH} LIMIT 1", {"guild": self.guild_id, "now": int(self.clock())},
        ) is not None

    async def plan_review_notifications(self, recipients: set[int]) -> None:
        """Replace only new dispatches with a fixed set of independently retried DMs."""
        targets = sorted({_user_id(uid) for uid in recipients})
        if not targets:
            return
        async with self.database.transaction() as conn:
            now = int(self.clock())
            rows = await (await conn.execute(
                f"SELECT r.id,r.user_id {_DISPATCH} ORDER BY n.next_attempt_at LIMIT 20",
                {"guild": self.guild_id, "now": now},
            )).fetchall()
            for row in rows:
                await conn.executemany(
                    """INSERT INTO family_leave_review_notifications
                       (notice_id,request_id,recipient_id,next_attempt_at,state) VALUES (?,?,?,?,'pending')""",
                    [("review:" + uuid.uuid4().hex, row["id"], uid, now)
                     for uid in targets if uid != row["user_id"]],
                )
                await conn.execute(
                    "DELETE FROM family_leave_review_notifications WHERE request_id=? AND recipient_id=0",
                    (row["id"],),
                )

    @staticmethod
    async def _enqueue(conn: aiosqlite.Connection, request_id: str, notice_type: str, due_at: int) -> None:
        await conn.execute(
            """INSERT INTO family_leave_notifications(notice_id,request_id,notice_type,state,due_at,next_attempt_at)
               VALUES (?,?,?,'pending',?,?) ON CONFLICT(request_id,notice_type,due_at) DO NOTHING""",
            (uuid.uuid4().hex, request_id, notice_type, due_at, due_at),
        )

    async def claim_notifications(self, *, limit: int = 10, review: bool = False) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise LeaveError("Выберите от 1 до 100 уведомлений.")
        table, source = _notice_source(review)
        ready = f"{source} AND n.state IN ('pending','sending') AND n.next_attempt_at<=:now"
        columns = ("r.id,r.user_id,r.created_at,n.recipient_id,'review' AS notice_type" if review else
                   f"{_PUBLIC},CASE WHEN r.status='finished' THEN 'finish' ELSE n.notice_type END AS notice_type")
        params = {"guild": self.guild_id, "now": int(self.clock()), "limit": limit}
        # Avoid contending for the shared SQLite write lock while the queue is idle.
        if not await self.database.fetchone(f"SELECT 1 {ready} LIMIT 1", params):
            return []
        claimed = []
        async with self.database.transaction() as conn:
            params["now"] = now = int(self.clock())
            rows = await (await conn.execute(
                f"""SELECT {columns},n.notice_id,n.attempts
                    {ready} ORDER BY n.next_attempt_at,n.notice_id LIMIT :limit""", params,
            )).fetchall()
            for row in rows:
                token = uuid.uuid4().hex
                await conn.execute(
                    f"""UPDATE {table}
                       SET state='sending',attempts=attempts+1,token=?,next_attempt_at=? WHERE notice_id=?""",
                    (token, now + _LEASE, row["notice_id"]),
                )
                data = dict(row) if review else _result(row, now)
                claimed.append({**data, "token": token, "attempts": row["attempts"] + 1})
        return claimed

    async def is_notification_current(self, notice_id: str, token: str, *, review: dict | None = None) -> bool:
        _, source = _notice_source(notice_id.startswith("review:"))
        params = {"guild": self.guild_id, "id": notice_id, "token": token, "now": int(self.clock())}
        if review is not None:
            if not notice_id.startswith("review:"):
                return False
            source += " AND r.id=:request AND r.user_id=:applicant AND n.recipient_id=:recipient"
            params.update(request=review["id"], applicant=review["user_id"], recipient=review["recipient_id"])
        return await self.database.fetchone(
            f"""SELECT 1 {source} AND n.notice_id=:id AND n.token=:token
                AND n.state='sending' AND n.next_attempt_at>:now""",
            params,
        ) is not None

    async def complete_notification(
        self, notice_id: str, token: str, *, delivered: bool, blocked: bool = False,
    ) -> bool:
        review = notice_id.startswith("review:")
        table, source = _notice_source(review)
        columns = "n.attempts" if review else "n.request_id,n.notice_type,n.attempts,n.due_at"
        async with self.database.transaction() as conn:
            now = int(self.clock())
            row = await (await conn.execute(
                f"""SELECT {columns} {source}
                    AND n.notice_id=:id AND n.token=:token AND n.state='sending' AND n.next_attempt_at>:now""",
                {"guild": self.guild_id, "id": notice_id, "token": token, "now": now},
            )).fetchone()
            if row is None:
                return False
            if delivered:
                state = "sent"
            elif blocked:
                state = "blocked"
            elif row["attempts"] >= _MAX_ATTEMPTS:
                state = "failed"
            else:
                state = "pending"
            retry_at = now + 60 * 2 ** (row["attempts"] - 1) if state == "pending" else now
            await conn.execute(
                f"""UPDATE {table} SET state=?,token=NULL,next_attempt_at=?
                   WHERE notice_id=? AND token=?""",
                (state, retry_at, notice_id, token),
            )
            if not review and state != "pending" and row["notice_type"] == "reminder":
                # One reminder after downtime, never a burst of missed periods.
                periods = (now - row["due_at"]) // _REMINDER_PERIOD + 1
                await self._enqueue(conn, row["request_id"], "reminder", row["due_at"] + periods * _REMINDER_PERIOD)
            return True

    async def _current(
        self, conn: aiosqlite.Connection, request_id: str, revision: int, now: int,
    ) -> dict:
        if not isinstance(request_id, str) or len(request_id) != 32 or type(revision) is not int or revision < 1:
            raise LeaveError("Проверьте номер и версию заявки.")
        row = await self._get(conn, request_id, now)
        if row["revision"] != revision or row["status"] not in ("pending", "approved"):
            raise LeaveError("Заявка уже изменилась или завершена.", "conflict")
        return row

    async def decide(
        self, actor_id: int, request_id: str, *, revision: int, approve: bool, comment: str = "",
    ) -> dict:
        _user_id(actor_id)
        if type(approve) is not bool:
            raise LeaveError("Выберите решение по заявке.")
        comment = _text(comment, 300)
        async with self.database.transaction() as conn:
            now = int(self.clock())
            row = await self._current(conn, request_id, revision, now)
            if row["user_id"] == str(actor_id):
                raise LeaveError("Свою заявку должен рассмотреть другой руководитель.", "forbidden")
            if row["status"] != "pending":
                raise LeaveError("Решение уже принято.", "conflict")
            detail = self.cipher.encrypt_mapping({"reason": row["reason"], "comment": comment})
            await conn.execute(
                """UPDATE family_leave_requests SET status=?,revision=revision+1,encrypted_detail=?
                   WHERE id=? AND guild_id=? AND revision=? AND status='pending'""",
                ("approved" if approve else "declined", detail, request_id, self.guild_id, revision),
            )
            await self._enqueue(conn, request_id, "decision", now)
            if approve and row["ends_at"] is None:
                await self._enqueue(conn, request_id, "reminder", max(now, row["starts_at"]) + _REMINDER_PERIOD)
            return await self._record(conn, request_id, actor_id, now)

    async def finish(self, user_id: int, request_id: str, *, revision: int) -> dict:
        return await self._finish(user_id, request_id, revision=revision, by_staff=False)

    async def finish_by_staff(self, actor_id: int, request_id: str, *, revision: int) -> dict:
        return await self._finish(actor_id, request_id, revision=revision, by_staff=True)

    async def _finish(self, actor_id: int, request_id: str, *, revision: int, by_staff: bool) -> dict:
        _user_id(actor_id)
        async with self.database.transaction() as conn:
            now = int(self.clock())
            row = await self._current(conn, request_id, revision, now)
            active = row["status"] == "approved" and row["starts_at"] <= now
            if by_staff:
                if row["user_id"] == str(actor_id):
                    raise LeaveError("Своё отсутствие завершите в разделе «Мои заявки».", "forbidden")
                if not active:
                    raise LeaveError("Завершить можно только действующий отпуск или АФК.", "conflict")
            elif row["user_id"] != str(actor_id):
                raise LeaveError("Закрыть можно только свою заявку.", "forbidden")
            await conn.execute(
                """UPDATE family_leave_requests SET status=?,revision=revision+1,ended_at=?
                   WHERE id=? AND guild_id=? AND revision=?""",
                ("finished" if active else "cancelled", now if active else None, request_id, self.guild_id, revision),
            )
            await conn.execute(
                """UPDATE family_leave_notifications SET state='cancelled',token=NULL
                   WHERE request_id=? AND state IN ('pending','sending')""", (request_id,),
            )
            if by_staff:
                # The existing schema accepts decisions and reminders. A finish
                # is a separate decision on a finished request, ignored by older
                # workers. Keep both records even if approved in this same second.
                await conn.execute(
                    """INSERT INTO family_leave_notifications
                       (notice_id,request_id,notice_type,state,due_at,next_attempt_at)
                       VALUES (:id,:request,'decision','pending',:now + EXISTS (
                           SELECT 1 FROM family_leave_notifications WHERE request_id=:request
                           AND notice_type='decision' AND due_at=:now
                       ),:now)""",
                    {"id": "finish:" + uuid.uuid4().hex, "request": request_id, "now": now},
                )
            return await self._record(conn, request_id, actor_id, now)
