from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .applications import ApplicationRecord
    from .db import Database
    from .outbox import OutboxService


APPLICATION_DELIVERY_SCHEMA = """
    CREATE TABLE application_delivery_steps (
        application_id TEXT NOT NULL REFERENCES applications(application_id) ON DELETE CASCADE,
        application_version INTEGER NOT NULL CHECK (application_version > 0),
        guild_id INTEGER NOT NULL CHECK (guild_id > 0),
        step TEXT NOT NULL,
        status TEXT NOT NULL,
        confirmed_at TEXT NOT NULL,
        CHECK ((step='candidate' AND status IN ('delivered', 'blocked', 'recipient_unavailable'))
            OR (step='channel' AND status IN ('closed', 'archived'))),
        PRIMARY KEY (application_id, application_version, guild_id, step)
    ) WITHOUT ROWID;
    CREATE TRIGGER live_application_delivery_insert AFTER INSERT ON application_delivery_steps
    BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='applications'; END;
    CREATE TRIGGER live_application_delivery_update AFTER UPDATE ON application_delivery_steps
    BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='applications'; END;
    CREATE TRIGGER live_application_delivery_job_insert AFTER INSERT ON outbox
    WHEN NEW.topic='application.status_changed' AND NEW.aggregate_type='application'
      AND EXISTS (SELECT 1 FROM applications a WHERE a.application_id=NEW.aggregate_id AND a.redacted_at IS NULL
          AND a.closed_at IS NOT NULL AND NEW.dedupe_key='application-candidate-notice:' || a.application_id || ':v' || a.version)
    BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='applications'; END;
    -- Approver denial publishes its own revision only after checking the exact guild reservation.
    CREATE TRIGGER live_application_delivery_job_update AFTER UPDATE OF status,next_attempt_at ON outbox
    WHEN NEW.topic='application.status_changed' AND NEW.aggregate_type='application'
      AND (OLD.status<>NEW.status OR OLD.next_attempt_at<>NEW.next_attempt_at)
      AND NEW.last_error IS NOT 'application_approver_access_denied'
      AND EXISTS (SELECT 1 FROM applications a WHERE a.application_id=NEW.aggregate_id AND a.redacted_at IS NULL
          AND (a.status='accepted_pending_role' OR a.closed_at IS NOT NULL)
          AND NEW.dedupe_key IN ('application:' || a.application_id || ':v' || a.version,
                                 'application-candidate-notice:' || a.application_id || ':v' || a.version))
    BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='applications'; END;
"""

NOTICE_DECISIONS = frozenset({"accepted", "rejected", "check_refused"})
NOTICE_RETRY_ACTION = "candidate_notice_retry"
NOTICE_RECEIPT_STATES = frozenset({"delivered", "blocked", "recipient_unavailable"})
_RETRY_COOLDOWN = timedelta(minutes=1)


def notice_retry_key(application_id: str, version: int) -> str:
    return f"application-candidate-notice:{application_id}:v{version}"


async def record_application_delivery_step(
    database: Database, guild_id: int, application_id: str, version: int, step: str, status: str,
) -> None:
    await database.execute(
        """INSERT INTO application_delivery_steps
               (application_id, application_version, guild_id, step, status, confirmed_at)
           SELECT application_id,version,?,?,?,? FROM applications
           WHERE application_id=? AND version=? AND closed_at IS NOT NULL AND redacted_at IS NULL
           ON CONFLICT(application_id, application_version, guild_id, step) DO UPDATE SET
               status=excluded.status, confirmed_at=excluded.confirmed_at
           WHERE application_delivery_steps.status NOT IN ('delivered','closed')
             AND application_delivery_steps.status<>excluded.status""",
        (guild_id, step, status, datetime.now(UTC).isoformat(), application_id, version),
    )


async def application_delivery_step(
    database: Database, guild_id: int, application_id: str, version: int, step: str,
) -> Any:
    return await database.fetchone(
        """SELECT status,confirmed_at FROM application_delivery_steps
           WHERE application_id=? AND application_version=? AND guild_id=? AND step=?""",
        (application_id, version, guild_id, step),
    )


async def _original_job(connection: Any, application_id: str, version: int) -> Any:
    async with connection.execute(
        """SELECT o.message_id,o.status,o.next_attempt_at,o.attempts,o.payload_json FROM outbox o
           JOIN applications a ON a.application_id=o.aggregate_id
           WHERE a.application_id=? AND a.version=? AND a.redacted_at IS NULL
             AND o.dedupe_key='application:' || a.application_id || ':v' || a.version
             AND o.topic='application.status_changed' AND o.aggregate_type='application'
             AND CASE WHEN json_valid(o.payload_json) THEN
                 json_extract(o.payload_json, '$.application_id')=a.application_id
                 AND json_extract(o.payload_json, '$.applicant_user_id')=a.applicant_user_id
                 AND json_extract(o.payload_json, '$.status')=COALESCE(a.resolution,a.status)
             END""",
        (application_id, version),
    ) as cursor:
        return await cursor.fetchone()


async def original_application_notice(database: Database, application_id: str, version: int) -> Any:
    async with database.read_transaction() as connection:
        return await _original_job(connection, application_id, version)


async def _retry_job(connection: Any, application_id: str, version: int, origin_id: str) -> Any:
    async with connection.execute(
        """SELECT message_id,status,next_attempt_at,attempts,sent_at FROM outbox
           WHERE dedupe_key=? AND topic='application.status_changed' AND aggregate_type='application'
             AND aggregate_id=? AND CASE WHEN json_valid(payload_json) THEN
               json_extract(payload_json, '$.delivery_action')=?
               AND json_extract(payload_json, '$.original_message_id')=?
             END""",
        (notice_retry_key(application_id, version), application_id, NOTICE_RETRY_ACTION, origin_id),
    ) as cursor:
        return await cursor.fetchone()


def _attempt_state(job: Any) -> dict[str, Any]:
    if job is None or job["status"] == "sent":
        return {"status": "unconfirmed"}
    if job["status"] == "processing":
        return {"status": "processing"}
    if job["status"] == "dead":
        return {"status": "failed"}
    return {"status": "retrying" if job["attempts"] else "queued", "next_retry_at": job["next_attempt_at"]}


def _retry_available_at(job: Any) -> datetime | None:
    if job["status"] == "dead":
        return datetime.fromisoformat(job["next_attempt_at"])
    if job["status"] == "sent" and job["sent_at"] is not None:
        return datetime.fromisoformat(job["sent_at"]) + _RETRY_COOLDOWN
    return None


def _retry_available(job: Any, now: datetime) -> bool:
    if job is None:
        return True
    deadline = _retry_available_at(job)
    return deadline is not None and now >= deadline


async def read_application_delivery(
    database: Database, guild_id: int, application: ApplicationRecord, *, role_review_required: bool,
) -> dict[str, Any] | None:
    status = application.status
    waiting_for_role = status == "accepted_pending_role"
    if application.redacted_at is not None or not (waiting_for_role or application.closed_at):
        return None
    key = (application.application_id, application.version, guild_id)
    async with database.read_transaction() as connection:
        job = await _original_job(connection, application.application_id, application.version)
        retry = await _retry_job(connection, application.application_id, application.version, job["message_id"]) if job else None
        async with connection.execute(
            """SELECT step,status,confirmed_at FROM application_delivery_steps
               WHERE application_id=? AND application_version=? AND guild_id=?""", key,
        ) as cursor:
            steps = {row["step"]: {"status": row["status"], "confirmed_at": row["confirmed_at"]} for row in await cursor.fetchall()}
        async with connection.execute(
            "SELECT 1 FROM application_ticket_receipts WHERE application_id=? AND guild_id=?",
            (application.application_id, guild_id),
        ) as cursor:
            channel_known = bool(await cursor.fetchone())
    if waiting_for_role:
        role = {"status": "needs_review"} if role_review_required else _attempt_state(job)
        candidate = {"status": "waiting_role"}
        channel = {"status": "waiting_role"}
    else:
        role = {"status": "confirmed", "confirmed_at": application.closed_at.isoformat()} if status == "accepted" else {"status": "not_needed"}
        if application.closure_reason:
            candidate = {"status": "not_needed"}
        elif retry and retry["status"] in {"pending", "processing"}:
            candidate = _attempt_state(retry)
        else:
            candidate = steps.get("candidate", _attempt_state(job))
            if candidate["status"] == "blocked" and job and job["status"] in {"sent", "dead"} and status in NOTICE_DECISIONS:
                candidate["can_retry"] = _retry_available(retry, datetime.now(UTC))
                if retry and not candidate["can_retry"] and (deadline := _retry_available_at(retry)):
                    candidate["retry_available_at"] = deadline.isoformat()
        channel = steps.get("channel", {"status": "waiting_cleanup" if channel_known else "unconfirmed"})
    return {
        "decision": {"status": "saved", "confirmed_at": application.updated_at.isoformat()},
        "role": role, "candidate": candidate, "channel": channel,
    }


async def enqueue_candidate_notice_retry(
    database: Database, outbox: OutboxService, guild_id: int, application_id: str, version: int,
) -> bool:
    """Schedule only the blocked DM for the exact decision, with the original Discord delivery marker."""
    async with database.transaction() as connection:
        job = await _original_job(connection, application_id, version)
        if job is None or job["status"] not in {"sent", "dead"}:
            return False
        original = json.loads(job["payload_json"])
        if original["status"] not in NOTICE_DECISIONS or original.get("reason_code"):
            return False
        async with connection.execute(
            """SELECT 1 FROM application_delivery_steps WHERE application_id=? AND application_version=?
               AND guild_id=? AND step='candidate' AND status='blocked'""",
            (application_id, version, guild_id),
        ) as cursor:
            if not await cursor.fetchone():
                return False
        retry = await _retry_job(connection, application_id, version, job["message_id"])
        now = datetime.now(UTC)
        if not _retry_available(retry, now):
            return False
        if retry is not None:
            await connection.execute(
                """UPDATE outbox SET status='pending',attempts=0,next_attempt_at=?,last_error=NULL,sent_at=NULL
                   WHERE message_id=? AND status IN ('sent','dead') AND lock_token IS NULL AND locked_at IS NULL""",
                (now.isoformat(), retry["message_id"]),
            )
        else:
            await outbox.enqueue(
                "application.status_changed", "application", application_id,
                {"application_id": application_id, "status": original["status"], "version": version,
                 "delivery_action": NOTICE_RETRY_ACTION, "original_message_id": job["message_id"]},
                dedupe_key=notice_retry_key(application_id, version), connection=connection,
            )
        return True


def candidate_notice_details(original: Mapping[str, Any]) -> dict[str, str]:
    reason = original.get("public_reason")
    return {"public_reason": reason} if original.get("status") == "rejected" and isinstance(reason, str) else {}
