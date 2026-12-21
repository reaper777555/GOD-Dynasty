from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

import aiosqlite

from .db import Database


LOG = logging.getLogger(__name__)
COMMUNITY_LOG_TOPIC = "community.log"
CAPTURE_REPLAY_NOTICE_TOPIC = "capture.replay_notice"
MANUAL_ROLE_GRANT_TOPIC = "discord.manual_role_grant"
KNOWLEDGE_TOPIC = "knowledge.publish"
MAJESTIC_EVENT_TOPIC = "majestic.family_event"
MAJESTIC_PRESENCE_TOPIC = "majestic.family_presence"
MAJESTIC_DEPARTURE_TOPIC = "majestic.family_departure"
MAJESTIC_DEPARTURE_NOTICE_TOPIC = "majestic.departure_review_notice"
FAMILY_REPORT_TOPIC = "family.report_manual"
FAMILY_REPORT_RESEND_TOPIC = "family.report_resend"
FAMILY_REPORT_TODAY_TOPIC = "family.report_today"
SUPPORT_NOTICE_TOPIC = "support.notice"
SUPPORT_FEEDBACK_ROLE_TOPIC = "support.feedback_role"
APPLICATION_INTERVIEW_REQUEST_TOPIC = "application.interview_requested"
OVERLAY_TAG_TOPIC = "god.overlay_tag"
GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC = "gathering.capture_announcement"
GATHERING_CAPTURE_PING_TOPIC = "gathering.capture_ping"
GATHERING_CAPTURE_TOPICS = (GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC, GATHERING_CAPTURE_PING_TOPIC)
GIVEAWAY_PUBLISH_TOPIC = "giveaway.publish"
GIVEAWAY_DRAWN_TOPIC = "giveaway.drawn"
GIVEAWAY_ITEM_AWARDED_TOPIC = "giveaway.item_awarded"
APPLICATION_INTERVIEW_RECOVERY_TOPIC = "application.interview_recovery"
APPLICATION_INTERVIEW_RECOVERY_DELAY = timedelta(seconds=90)
APPLICATION_TICKET_DELIVERY_INVALID = "application_ticket_delivery_invalid"
OUTBOX_INVALID_PAYLOAD = "invalid_outbox_payload"
APPLICATION_TICKET_RETRY_BLOCKERS = (APPLICATION_TICKET_DELIVERY_INVALID, OUTBOX_INVALID_PAYLOAD)
APPLICATION_TICKET_RETRY_SQL = """
    o.status = 'dead' AND o.topic = 'application.submitted' AND o.aggregate_type = 'application'
    AND o.aggregate_id = a.application_id AND o.dedupe_key = 'application:' || a.application_id || ':submitted'
    AND o.lock_token IS NULL AND o.locked_at IS NULL AND o.sent_at IS NULL
    AND o.last_error NOT IN (?, ?)
    AND CASE WHEN json_valid(o.payload_json) THEN
        json_type(o.payload_json) = 'object'
        AND (SELECT count(*) FROM json_each(o.payload_json)) = 3
        AND json_extract(o.payload_json, '$.application_id') = a.application_id
        AND json_type(o.payload_json, '$.applicant_user_id') = 'integer'
        AND json_extract(o.payload_json, '$.applicant_user_id') = a.applicant_user_id
        AND json_extract(o.payload_json, '$.status') = 'new'
    END
"""
APPLICATION_APPROVER_ACCESS_DENIED = "application_approver_access_denied"
APPLICATION_APPROVER_DENIAL_RECEIPTS = (
    APPLICATION_APPROVER_ACCESS_DENIED,
    # The first release with definite approver checks stored these exact messages.
    "Участник, принявший решение, больше не состоит на сервере.",
    "Участник больше не может принимать решения по заявкам.",
)
# Callers bind the current application as `a` and check its guild-scoped reservation.
APPLICATION_APPROVER_DENIAL_SQL = """
    EXISTS (
        SELECT 1 FROM outbox o WHERE o.dedupe_key='application:' || a.application_id || ':v' || a.version
          AND o.topic='application.status_changed' AND o.aggregate_type='application'
          AND o.aggregate_id=a.application_id AND o.status='dead' AND o.last_error IN (?, ?, ?)
          AND CASE WHEN json_valid(o.payload_json) THEN
            json_extract(o.payload_json, '$.status')='accepted_pending_role'
            AND json_extract(o.payload_json, '$.application_id')=a.application_id
            AND json_extract(o.payload_json, '$.applicant_user_id')=a.applicant_user_id
          END
    )
"""
_STALE_AFTER = timedelta(minutes=10)
_INVALID_PAYLOAD_QUARANTINE_LIMIT = 10
_IS_PAYLOAD_OBJECT = "CASE WHEN json_valid(payload_json) THEN json_type(payload_json) = 'object' ELSE 0 END"
_RECOVERABLE_DELIVERY_TOPICS = (
    CAPTURE_REPLAY_NOTICE_TOPIC, COMMUNITY_LOG_TOPIC, KNOWLEDGE_TOPIC, MAJESTIC_EVENT_TOPIC, MAJESTIC_PRESENCE_TOPIC,
    MAJESTIC_DEPARTURE_TOPIC, FAMILY_REPORT_TOPIC, FAMILY_REPORT_RESEND_TOPIC, FAMILY_REPORT_TODAY_TOPIC,
    SUPPORT_NOTICE_TOPIC, SUPPORT_FEEDBACK_ROLE_TOPIC, APPLICATION_INTERVIEW_RECOVERY_TOPIC,
    APPLICATION_INTERVIEW_REQUEST_TOPIC,
    MAJESTIC_DEPARTURE_NOTICE_TOPIC, MANUAL_ROLE_GRANT_TOPIC,
    OVERLAY_TAG_TOPIC, *GATHERING_CAPTURE_TOPICS, GIVEAWAY_PUBLISH_TOPIC, GIVEAWAY_DRAWN_TOPIC, GIVEAWAY_ITEM_AWARDED_TOPIC,
    "news.published", "news.unpublished", "shop.order.created", "shop.order",
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class OutboxMessage:
    message_id: str
    topic: str
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any]
    attempts: int
    lock_token: str
    dedupe_key: str = ""


class OutboxConflict(RuntimeError):
    """A dedupe key was reused for a different logical message."""


class OutboxService:
    """Transactional outbox used by Discord and web delivery workers."""

    def __init__(self, database: Database, *, clock=_utc_now) -> None:
        self.database = database
        self._clock = clock

    async def enqueue(
        self,
        topic: str,
        aggregate_type: str,
        aggregate_id: str,
        payload: Mapping[str, Any],
        *,
        dedupe_key: str,
        available_at: datetime | None = None,
        retain_existing_payload: bool = False,
        connection: aiosqlite.Connection | None = None,
    ) -> str:
        if not topic or not aggregate_type or not aggregate_id or not dedupe_key:
            raise ValueError("outbox routing fields must be non-empty")
        message_id = str(uuid.uuid4())
        now = _iso(self._clock())
        if available_at is not None and available_at.utcoffset() is None:
            raise ValueError("outbox availability must have a timezone")
        next_attempt = now if available_at is None else _iso(available_at)
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)

        async def insert(conn: aiosqlite.Connection) -> str:
            await conn.execute(
                """
                INSERT OR IGNORE INTO outbox(
                    message_id, topic, aggregate_type, aggregate_id, payload_json,
                    dedupe_key, next_attempt_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (message_id, topic, aggregate_type, aggregate_id, payload_json, dedupe_key, next_attempt, now),
            )
            row = await (
                await conn.execute(
                    """
                    SELECT message_id, topic, aggregate_type, aggregate_id, payload_json
                    FROM outbox WHERE dedupe_key = ?
                    """,
                    (dedupe_key,),
                )
            ).fetchone()
            if row is None:
                raise RuntimeError("failed to persist outbox message")
            if (
                str(row["topic"]) != topic
                or str(row["aggregate_type"]) != aggregate_type
                or str(row["aggregate_id"]) != aggregate_id
                or (not retain_existing_payload and str(row["payload_json"]) != payload_json)
            ):
                raise OutboxConflict("outbox dedupe key was reused with different content")
            return str(row["message_id"])

        if connection is not None:
            return await insert(connection)
        async with self.database.transaction() as owned_connection:
            return await insert(owned_connection)

    async def reserve_application_interview(
        self, application_id: str, interaction_id: int, payload: Mapping[str, Any],
    ) -> str | None:
        from .applications import ACTIVE_STATUSES

        dedupe_key = f"application:{application_id}:interview:{interaction_id}"
        statuses = tuple(sorted(ACTIVE_STATUSES))
        placeholders = ",".join("?" for _ in statuses)
        async with self.database.transaction() as connection:
            eligible = await (await connection.execute(
                f"""
                SELECT 1 FROM applications
                WHERE application_id=? AND applicant_user_id=? AND version=?
                  AND closed_at IS NULL AND redacted_at IS NULL
                  AND status IN ({placeholders})
                  AND NOT EXISTS (SELECT 1 FROM outbox WHERE dedupe_key=?)
                """,
                (application_id, payload["applicant_user_id"], payload["version"], *statuses, dedupe_key),
            )).fetchone()
            if eligible is None:
                return None
            event_id = await self.enqueue(
                APPLICATION_INTERVIEW_RECOVERY_TOPIC, "application", application_id, payload,
                dedupe_key=dedupe_key, connection=connection,
            )
            await connection.execute(
                "UPDATE outbox SET next_attempt_at=? WHERE message_id=?",
                (_iso(self._clock() + APPLICATION_INTERVIEW_RECOVERY_DELAY), event_id),
            )
            return event_id

    async def save_application_interview_observation(
        self, event_id: str, application_id: str, route: str, status: str, message_id: int | None,
        *, lock_token: str | None = None,
    ) -> bool:
        missing_message = status == "sent" and (type(message_id) is not int or message_id <= 0)
        unexpected_message = status != "sent" and message_id is not None
        if (route not in {"dm", "ticket"} or status not in {"sent", "blocked", "unavailable", "skipped"}
                or missing_message or unexpected_message):
            raise ValueError("invalid interview delivery observation")
        path = f"$.{route}_receipt"
        receipt = json.dumps({"status": status, "message_id": message_id}, separators=(",", ":"))
        return await self.database.execute(
            """
            UPDATE outbox SET payload_json=json_set(payload_json, ?, json(?))
            WHERE message_id=? AND topic=? AND aggregate_type='application' AND aggregate_id=?
              AND ((? IS NULL AND status='pending' AND attempts=0 AND lock_token IS NULL)
                   OR (? IS NOT NULL AND status='processing' AND lock_token=?))
              AND (json_type(payload_json, ?) IS NULL OR json_extract(payload_json, ?) = ?)
            """,
            (path, receipt, event_id, APPLICATION_INTERVIEW_RECOVERY_TOPIC, application_id,
             lock_token, lock_token, lock_token, path, path, receipt),
        ) == 1

    async def claim_batch(self, *, limit: int = 25, capture_only: bool = False) -> list[OutboxMessage]:
        if limit < 1 or limit > 100:
            raise ValueError("outbox claim limit must be between 1 and 100")
        current = self._clock()
        now = _iso(current)
        stale = _iso(current - _STALE_AFTER)
        lock_token = str(uuid.uuid4())
        recoverable = ",".join("?" for _ in _RECOVERABLE_DELIVERY_TOPICS)
        lane_filter = "IN" if capture_only else "NOT IN"
        capture_topics = ",".join("?" for _ in GATHERING_CAPTURE_TOPICS)
        ready = f"""
            SELECT * FROM (
                SELECT * FROM outbox WHERE status = 'pending' AND next_attempt_at <= ?
                UNION ALL
                SELECT * FROM outbox
                WHERE status = 'processing' AND topic IN ({recoverable}) AND locked_at < ?
            ) WHERE topic {lane_filter} ({capture_topics})
        """
        ready_args = (now, *_RECOVERABLE_DELIVERY_TOPICS, stale, *GATHERING_CAPTURE_TOPICS)
        # Idle polls should not compete with application writes for SQLite's lock.
        # Recheck under the write transaction when claiming or quarantining jobs.
        if await self.database.fetchone(f"SELECT 1 FROM ({ready}) LIMIT 1", ready_args) is None:
            return []
        claimed: list[OutboxMessage] = []
        async with self.database.transaction() as connection:
            parked = await connection.execute(
                f"""
                UPDATE outbox SET status = 'dead', lock_token = NULL, locked_at = NULL, last_error = ?
                WHERE message_id IN (
                    SELECT message_id FROM ({ready}) WHERE NOT ({_IS_PAYLOAD_OBJECT})
                    ORDER BY created_at, message_id LIMIT ?
                )
                """,
                (OUTBOX_INVALID_PAYLOAD, *ready_args, _INVALID_PAYLOAD_QUARANTINE_LIMIT),
            )
            invalid_count = parked.rowcount
            remaining_quarantine = _INVALID_PAYLOAD_QUARANTINE_LIMIT - invalid_count
            rows = await (
                await connection.execute(
                    f"""
                    SELECT * FROM ({ready}) WHERE {_IS_PAYLOAD_OBJECT}
                    ORDER BY (topic = ?), created_at, message_id LIMIT ?
                    """,
                    (*ready_args, COMMUNITY_LOG_TOPIC, limit + remaining_quarantine),
                )
            ).fetchall()
            invalid_ids: list[str] = []
            for row in rows:
                message_id = str(row["message_id"])
                try:
                    payload = json.loads(str(row["payload_json"]))
                except (ValueError, RecursionError):
                    # SQLite and Python can accept different depth and integer limits.
                    payload = None
                if not isinstance(payload, dict):
                    if len(invalid_ids) < remaining_quarantine:
                        invalid_ids.append(message_id)
                    continue
                claimed.append(OutboxMessage(
                    message_id=message_id, topic=str(row["topic"]), aggregate_type=str(row["aggregate_type"]),
                    aggregate_id=str(row["aggregate_id"]), payload=payload, attempts=int(row["attempts"]) + 1,
                    lock_token=lock_token, dedupe_key=str(row["dedupe_key"]),
                ))
                if len(claimed) == limit:
                    break
            if invalid_ids:
                await connection.executemany(
                    "UPDATE outbox SET status = 'dead', lock_token = NULL, locked_at = NULL, last_error = ? WHERE message_id = ?",
                    [(OUTBOX_INVALID_PAYLOAD, message_id) for message_id in invalid_ids],
                )
                invalid_count += len(invalid_ids)
            if claimed:
                placeholders = ",".join("?" for _ in claimed)
                await connection.execute(
                    f"""UPDATE outbox SET status = 'processing', lock_token = ?, locked_at = ?, attempts = attempts + 1
                        WHERE message_id IN ({placeholders})""",
                    (lock_token, now, *(message.message_id for message in claimed)),
                )
        if invalid_count:
            LOG.warning("Quarantined %d invalid outbox payloads", invalid_count)
        return claimed

    async def mark_sent(self, message_id: str, lock_token: str) -> bool:
        now = _iso(self._clock())
        changed = await self.database.execute(
            """
            UPDATE outbox
            SET status = 'sent', sent_at = ?, lock_token = NULL, locked_at = NULL, last_error = NULL
            WHERE message_id = ? AND status = 'processing' AND lock_token = ?
            """,
            (now, message_id, lock_token),
        )
        return changed == 1

    async def mark_application_approver_denied(self, message_id: str, lock_token: str, *, guild_id: int) -> bool:
        """Stop a denied approval and notify staff when it still describes the current reservation."""
        async with self.database.transaction() as connection:
            changed = await connection.execute(
                """UPDATE outbox
                   SET status='dead', lock_token=NULL, locked_at=NULL, last_error=?
                   WHERE message_id=? AND lock_token=? AND status='processing'
                     AND topic='application.status_changed' AND aggregate_type='application'""",
                (APPLICATION_APPROVER_ACCESS_DENIED, message_id, lock_token),
            )
            if changed.rowcount != 1:
                return False
            await connection.execute(
                """UPDATE live_topic_versions SET version=version+1 WHERE topic='applications' AND EXISTS (
                     SELECT 1 FROM outbox o JOIN applications a ON a.application_id=o.aggregate_id
                     JOIN application_static_reservations r USING(application_id)
                     WHERE o.message_id=? AND r.guild_id=? AND a.status='accepted_pending_role'
                       AND a.version=r.application_version AND a.applicant_user_id=r.user_id
                       AND o.dedupe_key='application:' || a.application_id || ':v' || a.version
                       AND CASE WHEN json_valid(o.payload_json) THEN
                         json_extract(o.payload_json, '$.status')='accepted_pending_role'
                         AND json_extract(o.payload_json, '$.application_id')=a.application_id
                         AND json_extract(o.payload_json, '$.applicant_user_id')=a.applicant_user_id
                       END
                   )""",
                (message_id, guild_id),
            )
            return True

    async def mark_failed(
        self,
        message_id: str,
        lock_token: str,
        error: str,
        *,
        max_attempts: int | None = 8,
        max_retry_delay_seconds: int = 3600,
    ) -> bool:
        now = self._clock()
        async with self.database.transaction() as connection:
            row = await (
                await connection.execute(
                    "SELECT attempts FROM outbox WHERE message_id = ? AND status = 'processing' AND lock_token = ?",
                    (message_id, lock_token),
                )
            ).fetchone()
            if row is None:
                return False
            attempts = int(row["attempts"])
            dead = max_attempts is not None and attempts >= max_attempts
            ceiling = max(15, min(max_retry_delay_seconds, 3600))
            delay_seconds = min(ceiling, 15 * (2 ** min(8, max(0, attempts - 1))))
            await connection.execute(
                """
                UPDATE outbox
                SET status = ?, next_attempt_at = ?, lock_token = NULL, locked_at = NULL, last_error = ?
                WHERE message_id = ? AND status = 'processing'
                """,
                (
                    "dead" if dead else "pending",
                    _iso(now + timedelta(seconds=delay_seconds)),
                    error[:1000],
                    message_id,
                ),
            )
            return True

    async def requeue_stale(self, *, older_than: timedelta = _STALE_AFTER) -> int:
        threshold = _iso(self._clock() - older_than)
        return await self.database.execute(
            """
            UPDATE outbox
            SET status = 'pending', lock_token = NULL, locked_at = NULL
            WHERE status = 'processing' AND locked_at < ?
            """,
            (threshold,),
        )

    async def requeue_application_ticket_deliveries(self, *, limit: int = 10) -> int:
        """Revive due submissions with an open application and the exact original receipt."""
        from .applications import ACTIVE_STATUSES

        if not 1 <= limit <= 100:
            raise ValueError("application ticket recovery limit must be between 1 and 100")
        statuses = tuple(sorted(ACTIVE_STATUSES))
        placeholders = ",".join("?" for _ in statuses)
        # Keep the original job, delivery marker and attempts. A repeated failure
        # still uses the ordinary bounded backoff instead of starting at 15 seconds.
        return await self.database.execute(
            f"""
            UPDATE outbox
            SET status = 'pending'
            WHERE status = 'dead' AND message_id IN (
                SELECT o.message_id
                FROM outbox o JOIN applications a ON a.application_id = o.aggregate_id
                WHERE o.next_attempt_at <= ? AND ({APPLICATION_TICKET_RETRY_SQL})
                    AND a.status IN ({placeholders}) AND a.closed_at IS NULL AND a.redacted_at IS NULL
                ORDER BY o.next_attempt_at, o.created_at, o.message_id
                LIMIT ?
            )
            """,
            (_iso(self._clock()), *APPLICATION_TICKET_RETRY_BLOCKERS, *statuses, limit),
        )
