from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
import json
import re
from typing import Any

import aiosqlite

from .db import Database
from .outbox import APPLICATION_INTERVIEW_RECOVERY_TOPIC


_IDENTIFIER = re.compile(r"[A-Za-z0-9_:.@+,-]{1,180}\Z", re.ASCII)
_KINDS = {
    "discord": frozenset({
        "member_joined", "member_left", "member_roles_changed", "member_kicked",
        "member_banned", "member_unbanned", "channel_permissions_changed",
        "family_roles_revoked", "family_departure_review",
    }),
    "interview": frozenset({"interview_invited", "interview_joined", "interview_left", "interview_decision"}),
    "moderation": frozenset({
        "moderation_flagged", "moderation_warned", "moderation_escalated", "moderation_dismissed",
        "moderation_timeout", "moderation_kick", "moderation_ban", "moderation_unban", "moderation_deleted",
    }),
}
_RESULT = frozenset({
    "success", "failure", "accepted", "rejected", "completed", "pending", "dismissed",
    "sent", "failed", "uncertain",
})
_DELIVERY = frozenset({"sent", "failed", "blocked", "skipped", "unavailable", "uncertain"})
_SOURCE = frozenset(_KINDS) | {"web", "application"}


def _id(value: object) -> str | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        value = int(value)
    return str(value) if type(value) is int and 0 < value < (1 << 64) else None


def _identifier(value: object) -> str | None:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def _stamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timeline event timestamps require a timezone")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _metadata(source: str, raw: Mapping[str, object]) -> dict[str, object]:
    # Enumerated values and opaque identifiers keep message text, attachments,
    # personal form answers and staff notes out of timeline projections.
    data: dict[str, object] = {}
    result = raw.get("result")
    if isinstance(result, str) and result in _RESULT:
        data["result"] = result
    if source == "discord" and raw.get("operation") == "majestic_departure":
        data["operation"] = "majestic_departure"
        reason = raw.get("reason_code")
        if _identifier(reason):
            data["reason_code"] = reason
        surface = raw.get("decision_surface")
        if isinstance(surface, str) and surface in {"discord", "web"}:
            data["decision_surface"] = surface
        deadline = raw.get("recheck_until")
        if reason == "roster_wait" and result == "pending" and type(deadline) is int and 0 < deadline <= 253_402_300_799:
            data["recheck_until"] = deadline
        for field in ("removed_roles", "blocked_roles", "expected_roles"):
            count = raw.get(field)
            if type(count) is int and 0 <= count <= 250:
                data[field] = count
    if source == "interview":
        interview_id = _identifier(raw.get("interview_id"))
        if interview_id is not None:
            data["interview_id"] = interview_id
        for field in ("dm_delivery", "ticket_delivery"):
            delivery = raw.get(field)
            if isinstance(delivery, str) and delivery in _DELIVERY:
                data[field] = delivery
        for field in ("dm_message_id", "ticket_message_id"):
            message_id = _id(raw.get(field))
            if message_id is not None:
                data[field] = message_id
    elif source == "moderation":
        case_id = _identifier(raw.get("case_id"))
        rule_id = _id(raw.get("rule_id")) or _identifier(raw.get("rule_id"))
        duration = raw.get("duration_seconds")
        if case_id is not None:
            data["case_id"] = case_id
        if rule_id is not None:
            data["rule_id"] = rule_id
        if type(duration) is int and 0 < duration <= 28 * 24 * 60 * 60:
            data["duration_seconds"] = duration
    return data


def _load_metadata(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _entry(row: Mapping[str, Any], *, case_view: bool = False) -> dict[str, Any]:
    item = dict(row)
    detail = _load_metadata(item.pop("detail_json"))
    if item["source"] == "interview":
        channel_id = _id(detail.get("voice_channel_id"))
        detail = _metadata("interview", detail)
        if channel_id is not None and not item.get("channel_id"):
            item["channel_id"] = channel_id
    if case_view and item["action"] == "application_role_grant":
        detail = _metadata("discord", detail)
    item["detail"] = detail
    return item


_TYPED_ENTRY = """
    SELECT source || ':' || source_id AS event_id, actor_user_id, kind AS action,
           CASE WHEN application_id IS NOT NULL THEN 'application'
                WHEN subject_user_id IS NOT NULL THEN 'user' ELSE 'channel' END AS target_type,
           COALESCE(application_id, subject_user_id, channel_id, source_id) AS target_id,
           facts_json AS detail_json, occurred_at AS created_at, source,
           subject_user_id, application_id, channel_id, reference_id
    FROM event_timeline
"""
_WEB_ENTRY = """
    SELECT w.event_id, w.actor_user_id, w.action, w.target_type, w.target_id,
           COALESCE(w.detail_json, '{}') AS detail_json, w.created_at,
           CASE WHEN w.action='application_interview_call' THEN 'interview'
                WHEN w.target_type='application' THEN 'application' ELSE 'web' END AS source,
           COALESCE(CAST(a.applicant_user_id AS TEXT), CASE WHEN w.target_type='user' THEN w.target_id END) AS subject_user_id,
           CASE WHEN w.target_type='application' THEN w.target_id END AS application_id,
           NULL AS channel_id, NULL AS reference_id
    FROM web_audit_events AS w
    LEFT JOIN applications AS a ON w.target_type='application' AND a.application_id=w.target_id
"""
_NOT_PROJECTED = """
    NOT EXISTS (SELECT 1 FROM event_timeline AS n
                WHERE n.guild_id=? AND n.source='interview' AND n.source_id=w.event_id
                  AND n.application_id=w.target_id AND w.action='application_interview_call')
"""


class EventTimeline:
    """Typed events and read projections for the already scoped GOD database."""

    def __init__(self, database: Database) -> None:
        self.database = database

    async def record(
        self,
        *,
        guild_id: int,
        source: str,
        source_id: str,
        kind: str,
        occurred_at: datetime,
        actor_user_id: int | None = None,
        subject_user_id: int | None = None,
        application_id: str | None = None,
        channel_id: int | None = None,
        reference_id: int | None = None,
        facts: Mapping[str, object] | None = None,
        connection: aiosqlite.Connection | None = None,
    ) -> bool:
        guild = _id(guild_id)
        subject = _id(subject_user_id)
        if not guild or not _identifier(source_id) or kind not in _KINDS.get(source, ()):
            raise ValueError("invalid timeline source or event type")
        if application_id is not None and (not _identifier(application_id) or not subject):
            raise ValueError("linked timeline events require an application and its applicant")
        if source == "interview" and not application_id:
            raise ValueError("interview timeline events require a case")
        # Insert only for the applicant that actually owns the case. A replay
        # leaves the first receipt in place, including the live version counter.
        statement = """
            INSERT INTO event_timeline(
                guild_id, source, source_id, kind, occurred_at, actor_user_id,
                subject_user_id, application_id, channel_id, reference_id, facts_json
            )
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            WHERE ? IS NULL OR EXISTS (
                SELECT 1 FROM applications WHERE application_id=? AND CAST(applicant_user_id AS TEXT)=?
            )
            ON CONFLICT(guild_id, source, source_id) DO NOTHING
        """
        parameters = (
            guild, source, source_id, kind, _stamp(occurred_at), _id(actor_user_id), subject,
            application_id, _id(channel_id), _id(reference_id), json.dumps(_metadata(source, facts or {})),
            application_id, application_id, subject,
        )
        if connection is None:
            added = await self.database.execute(statement, parameters)
        else:
            cursor = await connection.execute(statement, parameters)
            added = cursor.rowcount
        return added == 1

    async def record_application_interview(
        self,
        *,
        guild_id: int,
        event_id: str,
        occurred_at: datetime,
        actor_user_id: int,
        subject_user_id: int,
        application_id: str,
        channel_id: int,
        dm_delivery: str,
        ticket_delivery: str,
        dm_message_id: int | None = None,
        ticket_message_id: int | None = None,
        complete_intent: bool = False,
        lock_token: str | None = None,
        surface: str = "discord_select",
    ) -> bool:
        """Commit the audit receipt and its linked timeline event together."""
        actor = _id(actor_user_id)
        if not actor or not _id(channel_id) or not _identifier(event_id) or surface not in {"discord_select", "web"}:
            raise ValueError("invalid application interview receipt")
        if dm_delivery not in _DELIVERY or ticket_delivery not in _DELIVERY:
            raise ValueError("invalid application interview delivery result")
        deliveries = (dm_delivery, ticket_delivery)
        result = "uncertain" if "uncertain" in deliveries else "failure"
        details = {"dm_delivery": dm_delivery, "ticket_delivery": ticket_delivery,
                   "result": "success" if "sent" in deliveries else result}
        for name, delivery, message_id in (
            ("dm_message_id", dm_delivery, dm_message_id),
            ("ticket_message_id", ticket_delivery, ticket_message_id),
        ):
            if complete_intent and (delivery == "sent") != bool(_id(message_id)):
                raise ValueError("interview delivery has no exact Discord message receipt")
            if message_id is not None:
                details[name] = message_id
        audit = {
            **details, "voice_channel_id": channel_id, "source": surface,
        }
        timeline_timestamp = _stamp(occurred_at)
        audit_timestamp = occurred_at.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        audit_row = (actor, "application_interview_call", "application", application_id,
                     json.dumps(audit, separators=(",", ":")), audit_timestamp)
        facts = {**details, "interview_id": event_id}
        async with self.database.transaction() as connection:
            if complete_intent:
                cursor = await connection.execute(
                    """
                    UPDATE outbox
                    SET status='sent', sent_at=?, lock_token=NULL, locked_at=NULL, last_error=NULL
                    WHERE message_id=? AND topic=? AND aggregate_type='application' AND aggregate_id=?
                      AND ((? IS NULL AND status='pending' AND attempts=0 AND lock_token IS NULL)
                           OR (? IS NOT NULL AND status='processing' AND lock_token=?))
                    """,
                    (_stamp(datetime.now(UTC)), event_id, APPLICATION_INTERVIEW_RECOVERY_TOPIC, application_id,
                     lock_token, lock_token, lock_token),
                )
                if cursor.rowcount != 1:
                    return False
            cursor = await connection.execute(
                """
                INSERT INTO web_audit_events(event_id, actor_user_id, action, target_type, target_id,
                                             detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(event_id) DO NOTHING
                """,
                (event_id, *audit_row),
            )
            if cursor.rowcount != 1:
                existing_audit = await (await connection.execute(
                    "SELECT actor_user_id, action, target_type, target_id, detail_json, created_at "
                    "FROM web_audit_events WHERE event_id=?", (event_id,),
                )).fetchone()
                if existing_audit is None or tuple(existing_audit) != audit_row:
                    raise ValueError("application interview audit identity does not match")
            if await self.record(
                guild_id=guild_id, source="interview", source_id=event_id, kind="interview_invited",
                occurred_at=occurred_at, actor_user_id=actor_user_id, subject_user_id=subject_user_id,
                application_id=application_id, channel_id=channel_id, facts=facts, connection=connection,
            ):
                return True
            existing = await (await connection.execute(
                "SELECT kind, occurred_at, actor_user_id, subject_user_id, application_id, channel_id, facts_json "
                "FROM event_timeline WHERE guild_id=? AND source='interview' AND source_id=?",
                (_id(guild_id), event_id),
            )).fetchone()
            expected = ("interview_invited", timeline_timestamp, actor, _id(subject_user_id),
                        application_id, _id(channel_id), json.dumps(_metadata("interview", facts)))
            if existing is None or tuple(existing) != expected:
                raise ValueError("application interview timeline identity does not match")
            return True

    async def reconcile_interview_receipts(
        self, guild_id: int, *, application_id: str | None = None, subject_user_id: int | None = None,
        since: datetime | None = None,
    ) -> int:
        """Recover the linked timeline from prior confirmed Discord audit receipts."""
        guild = _id(guild_id)
        bound_identity = _identifier(application_id) if application_id is not None else _id(subject_user_id)
        if not guild or not bound_identity:
            raise ValueError("interview recovery requires a guild and an application or applicant")
        scope = "a.application_id=?" if application_id is not None else "a.applicant_user_id=?"
        scope_params = (application_id if application_id is not None else subject_user_id,)
        if since is not None:
            # Legacy audit timestamps contain UTC seconds, while typed events retain microseconds.
            # A whole-second floor can use the audit index. The active-session read applies the exact cutoff.
            scope += " AND w.created_at >= ?"
            scope_params += (_stamp(since)[:19],)
        rows = await self.database.fetchall(
            f"""
            SELECT w.event_id, w.actor_user_id, w.detail_json, w.created_at, a.application_id, a.applicant_user_id
            FROM web_audit_events AS w JOIN applications AS a ON a.application_id=w.target_id
            WHERE w.action='application_interview_call' AND w.target_type='application' AND {scope}
              AND CASE WHEN json_valid(w.detail_json) THEN
                  json_extract(w.detail_json, '$.source')='discord_select'
                  AND json_extract(w.detail_json, '$.result')='success'
                  AND json_type(w.detail_json, '$.voice_channel_id')='integer'
                  AND json_extract(w.detail_json, '$.voice_channel_id') > 0
                  AND (json_extract(w.detail_json, '$.dm_delivery')='sent'
                       OR json_extract(w.detail_json, '$.ticket_delivery')='sent')
              END
              AND NOT EXISTS (SELECT 1 FROM event_timeline AS e
                              WHERE e.guild_id=? AND e.source='interview' AND e.source_id=w.event_id)
            ORDER BY w.created_at DESC, w.event_id DESC LIMIT 25
            """,
            (*scope_params, guild),
        )
        if not rows:
            return 0
        added = 0
        async with self.database.transaction() as connection:
            for row in rows:
                receipt = _load_metadata(row["detail_json"])
                voice_channel_id = receipt.get("voice_channel_id")
                actor = _id(row["actor_user_id"])
                event_id = row["event_id"]
                if not actor or not _identifier(event_id) or type(voice_channel_id) is not int or not _id(voice_channel_id):
                    continue
                try:
                    occurred_at = datetime.fromisoformat(row["created_at"])
                    _stamp(occurred_at)
                except ValueError:
                    continue
                added += await self.record(
                    guild_id=guild_id, source="interview", source_id=event_id, kind="interview_invited",
                    occurred_at=occurred_at, actor_user_id=int(actor), subject_user_id=row["applicant_user_id"],
                    application_id=row["application_id"], channel_id=voice_channel_id,
                    facts={**receipt, "interview_id": event_id}, connection=connection,
                )
        return added

    async def active_interview(
        self,
        guild_id: int,
        subject_user_id: int,
        channel_id: int,
        *,
        as_of: datetime,
        max_age_seconds: int = 7200,
    ) -> dict[str, Any] | None:
        if not (_id(guild_id) and _id(subject_user_id) and _id(channel_id)):
            return None
        cutoff = as_of - timedelta(seconds=max(1, min(max_age_seconds, 7200)))
        await self.reconcile_interview_receipts(guild_id, subject_user_id=subject_user_id, since=cutoff)
        row = await self.database.fetchone(
            """
            SELECT e.application_id, e.source_id, e.facts_json, e.channel_id
            FROM event_timeline AS e JOIN applications AS a USING (application_id)
            WHERE e.guild_id=? AND e.source='interview' AND e.kind='interview_invited'
              AND e.subject_user_id=? AND e.occurred_at BETWEEN ? AND ?
              AND a.status IN ('new','in_review','needs_info','interview') AND a.redacted_at IS NULL
              AND (json_extract(e.facts_json, '$.dm_delivery')='sent'
                   OR json_extract(e.facts_json, '$.ticket_delivery')='sent')
            ORDER BY e.occurred_at DESC, e.source_id DESC LIMIT 1
            """,
            (_id(guild_id), _id(subject_user_id), _stamp(cutoff), _stamp(as_of)),
        )
        if row is None or not row["channel_id"] or row["channel_id"] != _id(channel_id):
            return None
        facts = _load_metadata(row["facts_json"])
        return {"application_id": row["application_id"], "interview_id": facts.get("interview_id") or row["source_id"]}

    async def for_application(
        self, guild_id: int, application_id: str, *, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Case facts available to existing reviewers; exclude moderation cases."""
        rows = await self.database.fetchall(
            f"""
            SELECT * FROM (
                SELECT e.event_id, CAST(e.actor_user_id AS TEXT) AS actor_user_id,
                       'application_' || e.event_type AS action, 'application' AS target_type,
                       e.application_id AS target_id, json_object('from_status', e.from_status,
                       'status', e.to_status) AS detail_json, e.created_at, 'application' AS source,
                       CAST(a.applicant_user_id AS TEXT) AS subject_user_id, e.application_id,
                       NULL AS channel_id, NULL AS reference_id
                FROM application_events AS e JOIN applications AS a USING (application_id)
                WHERE e.application_id=?
                UNION ALL
                {_WEB_ENTRY}
                WHERE w.target_type='application' AND w.target_id=?
                  AND w.action IN ('application_interview_call', 'application_role_grant') AND {_NOT_PROJECTED}
                UNION ALL
                {_TYPED_ENTRY} WHERE guild_id=? AND source='interview' AND application_id=?
            ) ORDER BY julianday(created_at) DESC, event_id DESC LIMIT ?
            """,
            (application_id, application_id, _id(guild_id), _id(guild_id), application_id, max(1, min(limit, 250))),
        )
        return [_entry(row, case_view=True) for row in rows]

    async def recent(
        self,
        guild_id: int,
        *,
        limit: int = 100,
        member_id: int | str | None = None,
        application_id: str | None = None,
        source: str | None = None,
        moderation_channels: frozenset[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Unified leadership journal ordered by time with bounded source reads."""
        if source is not None and source not in _SOURCE:
            raise ValueError("unknown timeline source")
        if member_id is not None and not _id(member_id):
            raise ValueError("invalid timeline member id")
        if application_id is not None and not _identifier(application_id):
            raise ValueError("invalid timeline application id")
        bounded = max(1, min(limit, 250))
        guild = _id(guild_id)
        member = _id(member_id)
        moderation_filter = ""
        moderation_args: tuple[str, ...] = ()
        if moderation_channels is not None:
            moderation_args = tuple(str(channel) for channel in sorted(moderation_channels))
            if moderation_args:
                placeholders = ",".join("?" for _ in moderation_args)
                moderation_filter = f"AND (source != 'moderation' OR channel_id IN ({placeholders}))"
            else:
                moderation_filter = "AND source != 'moderation'"
        rows = await self.database.fetchall(
            f"""
            WITH typed AS (
                {_TYPED_ENTRY}
                WHERE guild_id=? AND (? IS NULL OR source=?) AND (? IS NULL OR application_id=?)
                  AND (? IS NULL OR subject_user_id=? OR actor_user_id=?)
                  {moderation_filter}
                ORDER BY occurred_at DESC, source_id DESC LIMIT ?
            ), web_source AS (
                {_WEB_ENTRY} WHERE {_NOT_PROJECTED}
                  AND (? IS NULL OR source=?) AND (? IS NULL OR (w.target_type='application' AND w.target_id=?))
                  AND (? IS NULL OR subject_user_id=? OR w.actor_user_id=?)
                ORDER BY w.created_at DESC, w.event_id DESC LIMIT ?
            ) SELECT * FROM (SELECT * FROM typed UNION ALL SELECT * FROM web_source)
            ORDER BY julianday(created_at) DESC, event_id DESC LIMIT ?
            """,
            (guild, source, source, application_id, application_id, member, member, member, *moderation_args, bounded,
             guild, source, source, application_id, application_id, member, member, member, bounded, bounded),
        )
        return [_entry(row) for row in rows]
