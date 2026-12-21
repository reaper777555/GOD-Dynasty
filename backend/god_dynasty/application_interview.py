"""Durable interview requests submitted by the staff website."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from .applications import (
    SELF_REVIEW_DENIED, ApplicationConflictError, ApplicationDecisionPermissionError, ApplicationNotFoundError, ApplicationStatus,
)
from .config import Settings
from .outbox import APPLICATION_INTERVIEW_REQUEST_TOPIC, OutboxMessage, OutboxService


INTERVIEW_REQUEST_STATUSES = frozenset({
    ApplicationStatus.NEW, ApplicationStatus.IN_REVIEW, ApplicationStatus.NEEDS_INFO, ApplicationStatus.INTERVIEW,
})


class WebInterviewRejected(RuntimeError):
    """A queued invitation can no longer be sent."""


def interview_voice_allowed(settings: Settings, channel_id: int, name: str, category_id: int | None) -> bool:
    return (
        (channel_id in settings.interview_channel_ids or category_id in settings.interview_category_ids)
        and "обзвон" in name.casefold()
    )


def _receipt(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    states = {destination: payload.get(destination, {}).get("status", "pending") for destination in ("dm", "ticket")}
    status = row["status"]
    return {
        "id": row["message_id"],
        "status": "finished" if status == "sent" else "failed" if status == "dead" else "pending",
        "queued_at": row["created_at"],
        "voice_channel_id": str(payload["voice_channel_id"]),
        "dm_delivery": ("uncertain" if status == "dead" else "checking") if states["dm"] == "dispatching" else states["dm"],
        "ticket_delivery": ("uncertain" if status == "dead" else "checking") if states["ticket"] == "dispatching" else states["ticket"],
        "reason": payload.get("reason"),
    }


class WebInterviews:
    def __init__(self, outbox: OutboxService, guild_id: int) -> None:
        self.outbox = outbox
        self.database = outbox.database
        self.guild_id = guild_id

    async def receipt(self, application_id: str, receipt_id: str | None = None) -> dict[str, Any] | None:
        row = await self.database.fetchone(
            """
            SELECT message_id, payload_json, status, created_at FROM outbox
            WHERE topic=? AND aggregate_type='application' AND aggregate_id=?
              AND json_extract(payload_json,'$.guild_id')=? AND (? IS NULL OR message_id=?)
            ORDER BY created_at DESC, rowid DESC LIMIT 1
            """, (APPLICATION_INTERVIEW_REQUEST_TOPIC, application_id, self.guild_id, receipt_id, receipt_id),
        )
        return _receipt(row) if row is not None else None

    async def queue(self, application_id: str, actor_id: int, voice_channel_id: int,
                    version: int, key: str) -> dict[str, Any]:
        digest = hashlib.sha256(key.encode()).hexdigest()
        dedupe_key = f"application:{application_id}:web-interview:{actor_id}:{digest}"
        async with self.database.transaction() as connection:
            existing = await (await connection.execute(
                "SELECT message_id, payload_json, status, created_at FROM outbox WHERE dedupe_key=?",
                (dedupe_key,),
            )).fetchone()
            if existing is not None:
                payload = json.loads(existing["payload_json"])
                if (payload["guild_id"], payload["version"], payload["voice_channel_id"]) != (
                    self.guild_id, version, voice_channel_id,
                ):
                    raise ApplicationConflictError("Повтор запроса не совпадает с сохранённым вызовом.")
                return _receipt(existing)
            row = await (await connection.execute(
                "SELECT applicant_user_id, status, version, redacted_at, closed_at FROM applications WHERE application_id=?",
                (application_id,),
            )).fetchone()
            if row is None:
                raise ApplicationNotFoundError(application_id)
            if int(row["applicant_user_id"]) == actor_id:
                raise ApplicationDecisionPermissionError(SELF_REVIEW_DENIED)
            if (row["version"] != version or row["redacted_at"] is not None or row["closed_at"] is not None
                    or row["status"] not in INTERVIEW_REQUEST_STATUSES):
                raise ApplicationConflictError("Заявка изменилась. Откройте актуальную карточку.")
            inflight = await (await connection.execute(
                """
                SELECT 1 FROM outbox WHERE topic=? AND aggregate_type='application' AND aggregate_id=?
                  AND json_extract(payload_json,'$.guild_id')=? AND json_extract(payload_json,'$.version')=?
                  AND (status IN ('pending','processing') OR json_extract(payload_json,'$.dm.status') IN ('dispatching','uncertain')
                       OR json_extract(payload_json,'$.ticket.status') IN ('dispatching','uncertain'))
                LIMIT 1
                """, (APPLICATION_INTERVIEW_REQUEST_TOPIC, application_id, self.guild_id, version),
            )).fetchone()
            if inflight is not None:
                raise ApplicationConflictError("Проверьте доставку предыдущего вызова в карточке заявки.")
            message_id = await self.outbox.enqueue(
                APPLICATION_INTERVIEW_REQUEST_TOPIC, "application", application_id,
                {"guild_id": self.guild_id, "actor_user_id": actor_id, "applicant_user_id": row["applicant_user_id"],
                 "version": version, "voice_channel_id": voice_channel_id},
                dedupe_key=dedupe_key, connection=connection,
            )
            queued = await (await connection.execute(
                "SELECT message_id, payload_json, status, created_at FROM outbox WHERE message_id=?", (message_id,),
            )).fetchone()
        return _receipt(queued)

    async def update(self, message: OutboxMessage, payload: dict[str, Any], *, before_dispatch: bool = False) -> None:
        statuses = tuple(sorted(INTERVIEW_REQUEST_STATUSES))
        eligible = ""
        eligibility_parameters: tuple[object, ...] = ()
        if before_dispatch:
            eligible = f"""
              AND EXISTS (SELECT 1 FROM applications a WHERE a.application_id=outbox.aggregate_id
                AND a.applicant_user_id=? AND a.version=? AND a.closed_at IS NULL AND a.redacted_at IS NULL
                AND a.status IN ({','.join('?' for _ in statuses)}))
            """
            eligibility_parameters = (payload["applicant_user_id"], payload["version"], *statuses)
        if await self.database.execute(
            f"""
            UPDATE outbox SET payload_json=? WHERE message_id=? AND topic=? AND aggregate_type='application'
              AND aggregate_id=? AND status='processing' AND lock_token=?
              {eligible}
            """, (json.dumps(payload, ensure_ascii=False, separators=(",", ":")), message.message_id,
                    APPLICATION_INTERVIEW_REQUEST_TOPIC, message.aggregate_id, message.lock_token, *eligibility_parameters),
        ) != 1:
            if before_dispatch:
                raise WebInterviewRejected("application_changed")
            raise RuntimeError("GOD interview delivery no longer owns its queue item")


def interview_dispatch_record(channel_id: int) -> dict[str, Any]:
    return {"status": "dispatching", "channel_id": channel_id, "started_at": datetime.now(UTC).isoformat()}
