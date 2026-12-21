"""Private support conversations and transactional Discord notifications."""

from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from uuid import UUID, uuid4

import aiosqlite

from .db import Database
from .browser_notifications import BrowserNotifications
from .economy import EconomyService
from .member_identity import MemberIdentity, MemberIdentityConflict, MemberIdentityStore, normalize_static_id
from .member_identity_application_names import latest_review_application_name
from .outbox import OutboxService, SUPPORT_FEEDBACK_ROLE_TOPIC, SUPPORT_NOTICE_TOPIC
from .security import PersonalDataCipher, PersonalDataError


CATEGORIES = frozenset({"site", "access", "static_id", "other", "feedback"})
STATUSES = frozenset({"new", "in_progress", "waiting", "closed"})
FEEDBACK_DECISIONS = frozenset({"approve_feedback", "decline_feedback"})
FEEDBACK_REWARD_POINTS = 10
PAGE_SIZE = 30
MAX_OPEN_TICKETS = 10
MAX_IMAGE_BYTES = 4 * 1024 * 1024
_TICKET_SELECT = """
    SELECT t.*, f.ticket_id AS feedback_ticket_id, f.decision AS feedback_decision,
           f.role_status AS feedback_role_status
    FROM support_tickets t LEFT JOIN support_feedback f ON f.ticket_id=t.ticket_id
"""


class SupportNotFound(LookupError):
    pass


class SupportConflict(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class LegacyReviewTarget:
    author: int
    static_id: str
    joined_at: str
    source_given_name: str


async def _one(connection: aiosqlite.Connection, query: str, parameters: tuple):
    async with connection.execute(query, parameters) as cursor:
        return await cursor.fetchone()


class SupportStore:
    def __init__(
        self, database: Database, cipher: PersonalDataCipher, outbox: OutboxService, *, guild_id: int,
        browser_notifications: BrowserNotifications | None = None,
    ) -> None:
        self.database = database
        self.cipher = cipher
        self.outbox = outbox
        self.browser_notifications = browser_notifications
        self.guild_id = guild_id
        self.identities = MemberIdentityStore(database, cipher, application_guild_id=guild_id)
        self.economy = EconomyService(database, outbox)

    async def application_context(self, actor: int, *, connection: aiosqlite.Connection | None = None) -> str | None:
        return await self.identities.application_identity_context(self.guild_id, actor, connection=connection)

    async def legacy_review_marker(self, author: int, *, connection: aiosqlite.Connection | None = None) -> int | None:
        query = "SELECT detected_at FROM member_identity_legacy_conflicts WHERE guild_id=? AND user_id=?"
        parameters = (self.guild_id, author)
        if connection is None:
            return await self.database.fetchval(query, parameters)
        row = await _one(connection, query, parameters)
        return row["detected_at"] if row is not None else None

    async def _open_static_reviews(self, connection: aiosqlite.Connection, author: int) -> list[aiosqlite.Row]:
        return list(await connection.execute_fetchall(
            """SELECT ticket_id, application_id, encrypted_details FROM support_tickets
               WHERE guild_id=? AND author_user_id=? AND category='static_id'
                 AND status!='closed' AND static_decision IS NULL LIMIT 2""",
            (self.guild_id, author),
        ))

    async def _matches_static_review(
        self, connection: aiosqlite.Connection, row: aiosqlite.Row, author: int, static_id: str,
        current: MemberIdentity | None, legacy_marker: int, *, joined_at: str | None = None,
    ) -> bool:
        if row["application_id"] is not None and row["application_id"] != await self.application_context(
            author, connection=connection,
        ):
            return False
        try:
            if str(UUID(row["ticket_id"])) != row["ticket_id"]:
                return False
            details = self.cipher.decrypt_mapping(row["encrypted_details"])
        except (ValueError, PersonalDataError):
            return False
        revision = current.binding_revision if current else None
        return (
            details.get("proposed_static_id") == static_id
            and details.get("expected_static_id") == (current.static_id if current else None)
            and details.get("expected_binding_revision", revision) == revision
            and details.get("legacy_conflict_detected_at", legacy_marker) == legacy_marker
            and (joined_at is None or details.get("discord_joined_at", joined_at) == joined_at)
        )

    async def legacy_review_status(self, author: int, static_id: str) -> tuple[str | None, bool]:
        async with self.database.read_transaction() as connection:
            marker = await self.legacy_review_marker(author, connection=connection)
            if marker is None:
                return None, False
            rows = await self._open_static_reviews(connection, author)
            if not rows:
                try:
                    await self._check_legacy_admission(connection, author, static_id)
                except (SupportConflict, MemberIdentityConflict):
                    return None, False
                return None, True
            if len(rows) == 1:
                current = await self.identities.get(self.guild_id, author, connection=connection)
                if await self._matches_static_review(connection, rows[0], author, static_id, current, marker):
                    return str(rows[0]["ticket_id"]), False
        return None, False

    async def _check_legacy_admission(self, connection: aiosqlite.Connection, author: int, static_id: str) -> None:
        await self.identities._require_primary_static(connection, self.guild_id, author, static_id)
        other = await self.identities.resolve_static(self.guild_id, static_id, connection=connection)
        if other is not None and other.user_id != author:
            raise SupportConflict("Этот Static ID уже закреплён за другим участником.")
        if (await self.application_context(author, connection=connection) is not None
                or await self.identities.has_static_reservation(connection, self.guild_id, author, static_id)
                or await self.identities.has_legacy_pending_claim(connection, self.guild_id, "", static_id)
                or await self.identities.has_active_submitted_static_claim(connection, self.guild_id, author, static_id)):
            raise SupportConflict("Сначала завершите проверку действующей заявки на вступление.")

    async def legacy_open_receipt(self, *, actor: int, author: int, key: str, static_id: str) -> str | None:
        async with self.database.read_transaction() as connection:
            return await self._legacy_open_receipt(connection, actor=actor, author=author, key=key, static_id=static_id)

    async def _legacy_open_receipt(
        self, connection: aiosqlite.Connection, *, actor: int, author: int, key: str, static_id: str,
    ) -> str | None:
        row = await _one(connection, """
            SELECT t.ticket_id, t.author_user_id, t.guild_id, t.category, t.encrypted_details,
                   o.fingerprint, receipt.request_fingerprint
            FROM support_operations AS o
            JOIN support_tickets AS t ON t.ticket_id=o.ticket_id
            LEFT JOIN support_legacy_review_receipts AS receipt ON receipt.guild_id=o.guild_id
                AND receipt.actor_user_id=o.actor_user_id AND receipt.operation_key=o.operation_key
            WHERE o.guild_id=? AND o.actor_user_id=? AND o.operation_key=?
            """, (self.guild_id, actor, key))
        if row is None:
            return None
        if row["guild_id"] != self.guild_id or row["author_user_id"] != author or row["category"] != "static_id":
            raise SupportConflict("Этот ключ уже использован для другого действия.")
        saved_request = row["request_fingerprint"]
        if saved_request is not None:
            if saved_request != _fingerprint("open_legacy_review_request", author, static_id, image=None):
                raise SupportConflict("Этот ключ уже использован для другого действия.")
            return row["ticket_id"]

        # Dedicated tickets from older releases retain the evidence used in their original digest.
        try:
            details = self.cipher.decrypt_mapping(row["encrypted_details"])
        except (ValueError, PersonalDataError):
            raise SupportConflict("Не удалось подтвердить сохранённую операцию.") from None
        if details.get("proposed_static_id") != static_id:
            raise SupportConflict("Этот ключ уже использован для другого действия.")
        marker = details.get("legacy_conflict_detected_at")
        joined_at = details.get("discord_joined_at")
        if marker is None and joined_at is None:
            return None  # Older operations could reuse an ordinary ticket without storing this evidence.
        if (type(marker) is not int or not isinstance(joined_at, str)
                or row["fingerprint"] != _fingerprint("open_legacy_review", author, static_id, joined_at, marker, image=None)):
            raise SupportConflict("Этот ключ уже использован для другого действия.")
        return row["ticket_id"]

    async def _record_legacy_open_receipt(
        self, connection: aiosqlite.Connection, *, actor: int, author: int, key: str, static_id: str,
    ) -> None:
        await connection.execute("""
            INSERT INTO support_legacy_review_receipts (guild_id, actor_user_id, operation_key, request_fingerprint)
            VALUES (?, ?, ?, ?)
            """, (self.guild_id, actor, key, _fingerprint("open_legacy_review_request", author, static_id, image=None)))

    async def open_legacy_review(
        self, connection: aiosqlite.Connection, *, actor: int, author: int, key: str,
        static_id: str, joined_at: str, legacy_marker: int, source_given_name: str,
    ) -> tuple[str, bool]:
        prior = await self._legacy_open_receipt(connection, actor=actor, author=author, key=key, static_id=static_id)
        if prior is not None:
            return prior, False
        if await self.legacy_review_marker(author, connection=connection) != legacy_marker:
            raise SupportConflict("Данные старой привязки изменились. Проверьте аккаунт заново.")
        fingerprint = _fingerprint("open_legacy_review", author, static_id, joined_at, legacy_marker, image=None)
        prior = await self._prior(connection, actor, key, fingerprint)
        current = await self.identities.get(self.guild_id, author, connection=connection)
        rows = await self._open_static_reviews(connection, author)
        if rows or prior is not None:
            if (len(rows) != 1 or (prior is not None and rows[0]["ticket_id"] != prior)
                    or not await self._matches_static_review(
                        connection, rows[0], author, static_id, current, legacy_marker, joined_at=joined_at,
                    )):
                raise SupportConflict("Открытые обращения по Static ID нужно сверить в очереди техподдержки.")
            ticket_id = str(rows[0]["ticket_id"])
            if prior is None:
                await self._record(connection, actor, key, fingerprint, ticket_id)
            await self._record_legacy_open_receipt(connection, actor=actor, author=author, key=key, static_id=static_id)
            return ticket_id, False

        await self._check_legacy_admission(connection, author, static_id)
        count = await _one(connection, "SELECT COUNT(*) FROM support_tickets WHERE guild_id=? AND author_user_id=? AND status!='closed'",
                           (self.guild_id, author))
        if count[0] >= MAX_OPEN_TICKETS:
            raise SupportConflict("У участника уже слишком много открытых обращений.")

        ticket_id = str(uuid4())
        now = datetime.now(UTC).isoformat()
        details = self.cipher.encrypt_mapping({
            "title": "Сверка Static ID в составе Majestic",
            "expected_static_id": current.static_id if current else None,
            "expected_binding_revision": current.binding_revision if current else None,
            "proposed_static_id": static_id,
            "legacy_conflict_detected_at": legacy_marker,
            "discord_joined_at": joined_at,
            "source_given_name": source_given_name,
        })
        await connection.execute(
            """INSERT INTO support_tickets
               (ticket_id,guild_id,author_user_id,category,status,encrypted_details,created_at,updated_at,version)
               VALUES(?,?,?,'static_id','new',?,?,?,1)""",
            (ticket_id, self.guild_id, author, details, now, now),
        )
        await self._message(connection, ticket_id, actor, "agent", "reply", now,
                            "Сотрудник открыл обращение для сверки Static ID по составу Majestic и профилю Discord.")
        await self._record(connection, actor, key, fingerprint, ticket_id)
        await self._record_legacy_open_receipt(connection, actor=actor, author=author, key=key, static_id=static_id)
        return ticket_id, True

    @staticmethod
    def _legacy_review_target(author: int, details: dict) -> LegacyReviewTarget | None:
        if "legacy_conflict_detected_at" not in details:
            return None
        return LegacyReviewTarget(author, details["proposed_static_id"], details["discord_joined_at"],
                                  details["source_given_name"])

    async def legacy_review_approval_target(self, ticket_id: str, version: int) -> LegacyReviewTarget | None:
        row = await self.database.fetchone(
            """SELECT author_user_id,encrypted_details FROM support_tickets
               WHERE guild_id=? AND ticket_id=? AND version=? AND category='static_id'
                 AND status!='closed' AND static_decision IS NULL""",
            (self.guild_id, ticket_id, version),
        )
        if row is None:
            return None
        return self._legacy_review_target(row["author_user_id"], self.cipher.decrypt_mapping(row["encrypted_details"]))

    async def candidate_author(self, ticket_id: str) -> str | None:
        actor = await self.database.fetchval(
            "SELECT author_user_id FROM support_tickets WHERE guild_id=? AND ticket_id=? AND application_id IS NOT NULL",
            (self.guild_id, ticket_id),
        )
        return str(actor) if actor is not None else None

    async def has_static_approval_receipt(
        self, ticket_id: str, actor: int, key: str, *, version: int, reason: str,
    ) -> bool:
        fingerprint = _fingerprint(ticket_id, True, "approve_static", version, reason, image=None)
        async with self.database.read_transaction() as connection:
            await self._access(connection, ticket_id, actor, staff=True)
            return await self._prior(connection, actor, key, fingerprint) == ticket_id

    async def list_tickets(
        self, actor: int, *, staff: bool, status: str = "open", status_assignee: str = "all",
        number: str = "", offset: int = 0, application_id: str | None = None, category: str | None = None,
    ) -> dict:
        where = ["guild_id=?"]
        values = [self.guild_id]
        if not staff:
            where.append("author_user_id=?")
            values.append(actor)
        if application_id is not None:
            where.extend(("category='static_id'", "application_id=?"))
            values.append(application_id)
        if status == "open":
            where.append("status!='closed'")
        elif status in STATUSES:
            where.append("status=?")
            values.append(status)
        if category == "feedback":
            where.append("f.ticket_id IS NOT NULL")
        elif category is not None:
            where.append("t.category=? AND f.ticket_id IS NULL")
            values.append(category)
        if staff and status_assignee == "mine":
            where.append("assignee_user_id=?")
            values.append(actor)
        elif staff and status_assignee == "unassigned":
            where.append("assignee_user_id IS NULL")
        if number:
            where.append("t.ticket_id LIKE ?")
            values.append(f"{number}%")
        async with self.database.read_transaction() as connection:
            if application_id is not None and await self.application_context(actor, connection=connection) != application_id:
                raise SupportNotFound("Действующая заявка не найдена.")
            rows = await connection.execute_fetchall(
                f"{_TICKET_SELECT} WHERE {' AND '.join(where)} "
                "ORDER BY updated_at DESC,t.ticket_id DESC LIMIT ? OFFSET ?",
                (*values, PAGE_SIZE + 1, offset),
            )
        return {
            "tickets": [self._ticket(row, staff=staff) for row in rows[:PAGE_SIZE]],
            "next_offset": offset + PAGE_SIZE if len(rows) > PAGE_SIZE else None,
        }

    def _ticket(self, row: aiosqlite.Row, *, staff: bool) -> dict:
        details = self.cipher.decrypt_mapping(row["encrypted_details"])
        return {
            "id": row["ticket_id"], "category": "feedback" if row["feedback_ticket_id"] else row["category"],
            "status": row["status"],
            "author_id": str(row["author_user_id"]),
            "assignee_id": str(row["assignee_user_id"]) if row["assignee_user_id"] else None,
            "title": details["title"], "created_at": row["created_at"], "updated_at": row["updated_at"],
            "version": row["version"], "static_decision": row["static_decision"],
            "feedback_decision": row["feedback_decision"], "feedback_role_status": row["feedback_role_status"],
            "current_static_id": details.get("expected_static_id") if staff else None,
            "proposed_static_id": details.get("proposed_static_id"),
        }

    async def _access(
        self, connection: aiosqlite.Connection, ticket_id: str, actor: int, *, staff: bool,
        application_id: str | None = None,
    ) -> aiosqlite.Row:
        row = await _one(connection, _TICKET_SELECT + " WHERE guild_id=? AND t.ticket_id=?",
                         (self.guild_id, ticket_id))
        if row is None or (not staff and row["author_user_id"] != actor):
            raise SupportNotFound("Обращение не найдено.")
        if application_id is not None and (
            row["category"] != "static_id" or row["application_id"] != application_id
            or await self.application_context(actor, connection=connection) != application_id
        ):
            raise SupportNotFound("Обращение не найдено.")
        return row

    async def detail(
        self, ticket_id: str, actor: int, *, staff: bool, before: int | None = None, application_id: str | None = None,
    ) -> dict:
        async with self.database.transaction(immediate=False) as connection:
            ticket = await self._access(connection, ticket_id, actor, staff=staff, application_id=application_id)
            rows = await connection.execute_fetchall(
                """SELECT m.*,a.media_type FROM support_messages m
                LEFT JOIN support_attachments a ON a.sequence=m.sequence
                WHERE m.ticket_id=? AND (? IS NULL OR m.sequence<?)
                ORDER BY m.sequence DESC LIMIT ?""", (ticket_id, before, before, PAGE_SIZE + 1),
            )
        messages = [{
            "id": row["sequence"], "side": row["side"], "kind": row["kind"],
            "author_id": str(row["author_user_id"]) if staff or row["side"] == "member" else None,
            "created_at": row["created_at"],
            "body": self.cipher.decrypt_mapping(row["encrypted_body"])["body"] if row["encrypted_body"] else None,
            "has_attachment": row["media_type"] is not None,
        } for row in reversed(rows[:PAGE_SIZE])]
        return {"ticket": self._ticket(ticket, staff=staff), "messages": messages,
                "before": messages[0]["id"] if len(rows) > PAGE_SIZE else None}

    async def attachment(
        self, ticket_id: str, message_id: int, actor: int, *, staff: bool, application_id: str | None = None,
    ) -> tuple[str, bytes]:
        async with self.database.transaction(immediate=False) as connection:
            await self._access(connection, ticket_id, actor, staff=staff, application_id=application_id)
            row = await _one(
                connection, """SELECT a.media_type,a.encrypted_data FROM support_attachments a
                JOIN support_messages m ON m.sequence=a.sequence WHERE m.ticket_id=? AND m.sequence=?""",
                (ticket_id, message_id),
            )
        if row is None:
            raise SupportNotFound("Вложение не найдено.")
        return row["media_type"], b64decode(self.cipher.decrypt_mapping(row["encrypted_data"])["data"], validate=True)

    async def _message(
        self, connection: aiosqlite.Connection, ticket_id: str, actor: int, side: str, kind: str,
        now: str, body: str | None = None, image: tuple[str, bytes] | None = None,
    ) -> None:
        content = self.cipher.encrypt_mapping({"body": body}) if body is not None else None
        cursor = await connection.execute(
            """INSERT INTO support_messages(ticket_id,author_user_id,side,kind,encrypted_body,created_at)
            VALUES(?,?,?,?,?,?)""", (ticket_id, actor, side, kind, content, now),
        )
        if image is not None:
            media_type, data = image
            encrypted = self.cipher.encrypt_mapping({"data": b64encode(data).decode("ascii")})
            await connection.execute(
                "INSERT INTO support_attachments(sequence,media_type,encrypted_data) VALUES(?,?,?)",
                (cursor.lastrowid, media_type, encrypted),
            )

    async def _prior(self, connection: aiosqlite.Connection, actor: int, key: str, fingerprint: str) -> str | None:
        row = await _one(connection, """SELECT ticket_id, fingerprint FROM support_operations
                         WHERE guild_id=? AND actor_user_id=? AND operation_key=?""", (self.guild_id, actor, key))
        if row is not None and row["fingerprint"] != fingerprint:
            raise SupportConflict("Этот ключ уже использован для другого действия.")
        return row["ticket_id"] if row is not None else None

    async def _record(
        self, connection: aiosqlite.Connection, actor: int, key: str, fingerprint: str, ticket_id: str,
    ) -> None:
        await connection.execute(
            "INSERT INTO support_operations VALUES(?,?,?,?,?)", (self.guild_id, actor, key, fingerprint, ticket_id),
        )

    async def _notice(
        self, connection: aiosqlite.Connection, ticket_id: str, author: int, version: int, kind: str,
        *, actor: int, feedback: bool, candidate: bool,
    ) -> None:
        event_key = f"support:{ticket_id}:{version}:{kind}"
        await self.outbox.enqueue(
            SUPPORT_NOTICE_TOPIC, "support_ticket", ticket_id,
            {"kind": kind, "author_id": str(author), "guild_id": str(self.guild_id)},
            dedupe_key=event_key, connection=connection,
        )
        push = self.browser_notifications
        if push is None or not push.settings.enabled:
            return
        prefix = "feedback" if feedback else "support"
        if kind == "staff_new" and actor == author and not candidate:
            await push.enqueue(
                author, category=f"{prefix}_reply", event_key=f"{event_key}:author-receipt",
                path=f"/dashboard/support/{ticket_id}", connection=connection,
            )
        if kind in {"staff_new", "staff_reply"}:
            event_category = prefix + ("_new" if kind == "staff_new" else "_reply")
            for recipient in await push.subscribed_staff_candidates(event_category, connection=connection):
                if int(recipient) != actor:
                    await push.enqueue(
                        recipient, category=event_category, event_key=event_key,
                        path=f"/staff/support/{ticket_id}", staff_only=True, connection=connection,
                    )
        elif not candidate and actor != author and kind in {"member_reply", "member_feedback_decision"}:
            event_category = prefix + "_reply" if kind == "member_reply" else "feedback_decision"
            await push.enqueue(
                author, category=event_category, event_key=event_key,
                path=f"/dashboard/support/{ticket_id}", connection=connection,
            )

    async def owned_operation_ticket(self, actor: int, key: str, *, application_id: str | None) -> str | None:
        async with self.database.transaction(immediate=False) as connection:
            operation = await _one(connection, """SELECT ticket_id FROM support_operations
                WHERE guild_id=? AND actor_user_id=? AND operation_key=?""", (self.guild_id, actor, key))
            if operation is None:
                return None
            ticket_id = operation["ticket_id"]
            try:
                await self._access(connection, ticket_id, actor, staff=False, application_id=application_id)
            except SupportNotFound:
                return None
            return ticket_id

    async def create(
        self, actor: int, key: str, *, category: str, title: str, body: str,
        proposed_static_id: str | None, image: tuple[str, bytes] | None, application_id: str | None = None,
        operation_id: str | None = None,
    ) -> str:
        if category not in CATEGORIES:
            raise ValueError("Выберите категорию обращения.")
        if category == "static_id":
            proposed_static_id = normalize_static_id(proposed_static_id)
            if proposed_static_id is None:
                raise ValueError("Введите новый Static ID.")
        elif proposed_static_id is not None:
            raise ValueError("Новый Static ID указывается в заявке на его смену.")
        scope = (application_id,) if application_id is not None else ()
        if operation_id is not None:
            if category != "feedback" or application_id is not None:
                raise ValueError("Заявка на мероприятие подаётся как обратная связь участника семьи.")
            scope += ("operation", operation_id)
        fingerprint = _fingerprint("create", category, title, body, proposed_static_id, *scope, image=image)
        async with self.database.transaction() as connection:
            if application_id is not None and (
                category != "static_id" or await self.application_context(actor, connection=connection) != application_id
            ):
                raise SupportConflict("Обращение можно открыть только для действующей заявки на вступление.")
            if prior := await self._prior(connection, actor, key, fingerprint):
                return prior
            now = datetime.now(UTC)
            if operation_id is not None:
                timestamp_seconds = int(now.timestamp())
                open_operation = await _one(connection, """
                    SELECT 1 FROM family_operations
                    WHERE id=? AND state='published' AND starts_at<=? AND ends_at>?
                    """, (operation_id, timestamp_seconds, timestamp_seconds))
                if open_operation is None:
                    raise SupportConflict("Приём заданий на мероприятие сейчас закрыт.")
                existing_submission = await _one(connection, """
                    SELECT 1 FROM family_operation_submissions WHERE operation_id=? AND user_id=?
                    """, (operation_id, actor))
                if existing_submission is not None:
                    raise SupportConflict("Заявка уже есть. Добавьте материалы в это обращение.")
            row = await _one(connection, """SELECT COUNT(*) FROM support_tickets
                WHERE guild_id=? AND author_user_id=? AND status!='closed'
                  AND (? IS NULL OR application_id=?)""", (self.guild_id, actor, application_id, application_id))
            if row[0] >= MAX_OPEN_TICKETS:
                raise SupportConflict("Слишком много открытых обращений. Дополните одно из них.")
            if category == "static_id" and await _one(connection, """SELECT 1 FROM support_tickets
                WHERE guild_id=? AND author_user_id=? AND category='static_id' AND status!='closed'
                  AND application_id IS ?""", (self.guild_id, actor, application_id)):
                raise SupportConflict("У вас уже есть открытая заявка на смену Static ID.")
            expected = await self.identities.get(self.guild_id, actor, connection=connection) if proposed_static_id else None
            current = expected.static_id if expected else None
            if (expected is not None and expected.verified and proposed_static_id == current
                    and not await self.identities._legacy_conflict(connection, self.guild_id, actor)):
                raise SupportConflict("Этот Static ID уже подтверждён.")
            ticket_id = str(uuid4())
            timestamp = now.isoformat()
            details = self.cipher.encrypt_mapping({"title": title, "expected_static_id": current,
                                                   "proposed_static_id": proposed_static_id})
            await connection.execute("""INSERT INTO support_tickets
                (ticket_id,guild_id,author_user_id,category,status,encrypted_details,created_at,updated_at,version,application_id)
                VALUES(?,?,?,?,'new',?,?,?,1,?)""",
                (ticket_id, self.guild_id, actor, "other" if category == "feedback" else category,
                 details, timestamp, timestamp, application_id))
            if category == "feedback":
                await connection.execute("INSERT INTO support_feedback(ticket_id) VALUES(?)", (ticket_id,))
            if operation_id is not None:
                await connection.execute("""
                    INSERT INTO family_operation_submissions(operation_id,user_id,ticket_id,submitted_at)
                    VALUES(?,?,?,?)
                    """, (operation_id, actor, ticket_id, timestamp_seconds))
            await self._message(connection, ticket_id, actor, "member", "reply", timestamp, body, image)
            await self._record(connection, actor, key, fingerprint, ticket_id)
            await self._notice(
                connection, ticket_id, actor, 1, "staff_new",
                actor=actor, feedback=category == "feedback", candidate=application_id is not None,
            )
            return ticket_id

    async def feedback_approval_target(
        self, ticket_id: str, actor: int, key: str, *, version: int, reason: str,
    ) -> int | None:
        fingerprint = _fingerprint(ticket_id, True, "approve_feedback", version, reason, image=None)
        async with self.database.read_transaction() as connection:
            ticket = await self._access(connection, ticket_id, actor, staff=True)
            if await self._prior(connection, actor, key, fingerprint):
                return None
            if not ticket["feedback_ticket_id"] or ticket["feedback_decision"] is not None or ticket["status"] == "closed":
                raise SupportConflict("Предложение уже рассмотрено или обращение относится к другой категории.")
            if version != ticket["version"]:
                raise SupportConflict("Обращение уже обновилось. Повторите действие после обновления.")
            return int(ticket["author_user_id"])

    async def _decide_feedback(
        self, connection: aiosqlite.Connection, ticket: aiosqlite.Row, actor: int, *,
        action: str, now: str, reward_role_id: int | None, confirmed_feedback_author: int | None,
    ) -> None:
        decision = "approved" if action == "approve_feedback" else "declined"
        ticket_id, author = ticket["ticket_id"], int(ticket["author_user_id"])
        if decision == "approved":
            if type(reward_role_id) is not int or reward_role_id <= 0 or confirmed_feedback_author != author:
                raise SupportConflict("Перед одобрением подтвердите роль семьи участника и настройку награды.")
            reward = {
                "reason": "Одобренная обратная связь GOD",
                "idempotency_key": f"support-feedback:{ticket_id}:award",
                "reference_type": "support_feedback",
                "reference_id": ticket_id,
                "connection": connection,
            }
            await self.economy.adjust_points(author, FEEDBACK_REWARD_POINTS, **reward)
            await self.economy.adjust_wallet(author, FEEDBACK_REWARD_POINTS, **reward)
            await self.outbox.enqueue(
                SUPPORT_FEEDBACK_ROLE_TOPIC, "support_ticket", ticket_id,
                {"guild_id": str(self.guild_id), "author_id": str(author), "role_id": str(reward_role_id)},
                dedupe_key=f"support-feedback:{ticket_id}:role", connection=connection,
            )
        await connection.execute(
            """UPDATE support_feedback SET decision=?,reviewed_by=?,reviewed_at=?,
               reward_role_id=?,role_status=? WHERE ticket_id=?""",
            (decision, actor, now, reward_role_id if decision == "approved" else None,
             "pending" if decision == "approved" else None, ticket_id),
        )

    async def change(
        self, ticket_id: str, actor: int, key: str, *, staff: bool, admin: bool, action: str,
        version: int | None = None, body: str | None = None, image: tuple[str, bytes] | None = None,
        application_id: str | None = None, confirmed_legacy_target: LegacyReviewTarget | None = None,
        reward_role_id: int | None = None, confirmed_feedback_author: int | None = None,
    ) -> None:
        fingerprint = _fingerprint(ticket_id, staff, action, version, body, image=image)
        async with self.database.transaction() as connection:
            ticket = await self._access(connection, ticket_id, actor, staff=staff, application_id=application_id)
            if await self._prior(connection, actor, key, fingerprint):
                return
            previous = ticket["status"]
            assignee = ticket["assignee_user_id"]
            decision = ticket["static_decision"]
            feedback = bool(ticket["feedback_ticket_id"])
            if action != "reply":
                if not staff or action not in {"take", "release", "work", "wait", "close", "reopen",
                                                "approve_static", "decline_static", *FEEDBACK_DECISIONS}:
                    raise ValueError("Действие недоступно.")
                if version != ticket["version"]:
                    raise SupportConflict("Обращение уже обновилось. Повторите действие после обновления.")
            if previous == "closed" and action != "reopen":
                raise SupportConflict("Обращение закрыто.")
            if action == "reopen" and (previous != "closed" or decision is not None or ticket["feedback_decision"] is not None):
                raise SupportConflict("Это обращение нельзя открыть повторно.")
            now = datetime.now(UTC).isoformat()
            new_status = previous
            notice = None
            if action == "reply":
                cutoff = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
                recent = await _one(connection, """SELECT COUNT(*) FROM support_messages
                    WHERE ticket_id=? AND author_user_id=? AND side!='system' AND created_at>?""", (ticket_id, actor, cutoff))
                if recent[0] >= 5:
                    raise SupportConflict("Сообщения отправляются слишком часто. Подождите несколько секунд.")
                new_status = "waiting" if staff else "in_progress" if previous == "waiting" else previous
                notice = "member_reply" if staff else "staff_reply"
            elif action == "take":
                if assignee is not None and assignee != actor and not admin:
                    raise SupportConflict("Обращение уже в работе у другого агента.")
                assignee, new_status = actor, "in_progress"
            elif action == "release":
                if assignee != actor and not admin:
                    raise SupportConflict("Снять назначение может текущий агент или администратор.")
                assignee = None
            elif action == "close":
                if ticket["category"] == "static_id":
                    raise SupportConflict("Для закрытия заявки на Static ID подтвердите или отклоните смену.")
                if feedback:
                    raise SupportConflict("Чтобы закрыть обратную связь, одобрите её или отклоните.")
                new_status, notice = "closed", "member_closed"
            elif action in {"work", "reopen"}:
                new_status = "in_progress"
                if action == "reopen":
                    notice = "member_reopened"
            elif action == "wait":
                new_status = "waiting"
            elif action in FEEDBACK_DECISIONS:
                if not admin or not feedback or ticket["feedback_decision"] is not None or not body:
                    raise SupportConflict("Решение по обратной связи недоступно.")
                await self._decide_feedback(
                    connection, ticket, actor, action=action, now=now, reward_role_id=reward_role_id,
                    confirmed_feedback_author=confirmed_feedback_author,
                )
                new_status, notice = "closed", "member_feedback_decision"
            else:
                if not admin or ticket["category"] != "static_id" or decision is not None or not body:
                    raise SupportConflict("Решение по Static ID недоступно.")
                decision = "approved" if action == "approve_static" else "declined"
                if decision == "approved":
                    details = self.cipher.decrypt_mapping(ticket["encrypted_details"])
                    author = ticket["author_user_id"]
                    legacy = self._legacy_review_target(author, details)
                    verified_display_name = None
                    if legacy is not None:
                        current = await self.identities.get(self.guild_id, author, connection=connection)
                        current_revision = current.binding_revision if current else None
                        if (legacy != confirmed_legacy_target or current_revision != details["expected_binding_revision"]
                                or await self.legacy_review_marker(author, connection=connection)
                                != details["legacy_conflict_detected_at"]):
                            raise SupportConflict("Данные старой привязки изменились. Нужна повторная сверка.")
                        await self._check_legacy_admission(connection, author, legacy.static_id)
                        verified_display_name = legacy.source_given_name
                        first_name = await latest_review_application_name(connection, self.cipher, user_id=author)
                        if first_name is not None:
                            name_with_first = f"{verified_display_name} | {first_name}"
                            max_units = 32 - len(f" · #{legacy.static_id}")
                            if len(name_with_first.encode("utf-16-le")) <= 2 * max_units:
                                verified_display_name = name_with_first
                    await self.identities.approve_change(
                        connection, guild_id=self.guild_id, user_id=author,
                        proposed_static_id=details["proposed_static_id"], expected_static_id=details["expected_static_id"],
                        actor_user_id=actor, ticket_id=ticket_id, reason=body, application_id=ticket["application_id"],
                        verified_display_name=verified_display_name,
                    )
                new_status, notice = "closed", "member_static_decision"
            await self._message(connection, ticket_id, actor, "agent" if staff and action == "reply" else
                                "member" if action == "reply" else "system", action, now, body, image)
            current_version = ticket["version"] + 1
            await connection.execute("""UPDATE support_tickets SET status=?,assignee_user_id=?,static_decision=?,
                updated_at=?,version=? WHERE ticket_id=?""", (new_status, assignee, decision, now, current_version, ticket_id))
            await self._record(connection, actor, key, fingerprint, ticket_id)
            if notice:
                await self._notice(
                    connection, ticket_id, ticket["author_user_id"], current_version, notice,
                    actor=actor, feedback=feedback, candidate=ticket["application_id"] is not None,
                )


def _fingerprint(*values, image: tuple[str, bytes] | None) -> str:
    attachment = (image[0], sha256(image[1]).hexdigest()) if image else None
    payload = json.dumps((*values, attachment), ensure_ascii=False, separators=(",", ":"))
    return sha256(payload.encode("utf-8")).hexdigest()
