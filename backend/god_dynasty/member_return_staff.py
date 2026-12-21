"""Staff review and assignment for linked GOD return applications."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from .discord_access import can_decide_application, can_review_family_departure, can_review_restricted_return
from .majestic_family import SNAPSHOT_STALE_AFTER
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .majestic_roster_characters import list_roster_characters, resolve_roster_character
from .member_identity import _application_identity, normalize_static_id
from .security import PersonalDataError

if TYPE_CHECKING:
    import aiosqlite

    from .applications import ApplicationRecord, ApplicationService
    from .config import Settings
    from .db import Database


REVIEW_DEADLINE = timedelta(hours=24)
_ACTIVE_REVIEW_STATUS = "('new', 'in_review', 'needs_info', 'interview')"
_STAFF_RETURN_QUERY = """
    SELECT c.case_id,c.guild_id,c.user_id,c.exit_kind,c.exit_at,c.former_joined_at,
           c.current_joined_at,c.returned_at,c.closed_at,c.actor_id,c.reason,
           CASE WHEN t.application_id IS NOT NULL AND t.confirmed_at IS NULL THEN 1
                ELSE c.requires_leadership END AS requires_leadership,
           link.joined_at AS application_joined_at,
           (a.application_id = (
               SELECT latest.application_id FROM member_return_applications latest
               WHERE latest.case_id=c.case_id AND latest.joined_at=c.current_joined_at
               ORDER BY latest.created_at DESC, latest.rowid DESC LIMIT 1
           )) AS is_latest_application,
           a.applicant_user_id,a.reviewer_user_id,a.encrypted_personal_blob,
           r.reviewer_user_id AS routed_to,r.assigned_at,r.due_at,r.reassigned_count
    FROM member_return_applications link JOIN member_return_cases c USING(case_id)
    JOIN applications a USING(application_id)
    LEFT JOIN member_identity_transfer_claims t ON t.application_id=a.application_id AND t.new_user_id=a.applicant_user_id
    LEFT JOIN member_return_assignments r USING(application_id)
    WHERE a.application_id=?
"""
_RETURN_ROUTING_ROWS = f"""
    FROM applications a LEFT JOIN member_return_applications link USING(application_id)
    LEFT JOIN member_return_cases c USING(case_id)
    LEFT JOIN member_identity_transfer_claims t USING(application_id)
    LEFT JOIN member_return_assignments r USING(application_id)
    WHERE a.applicant_user_id=COALESCE(c.user_id,t.new_user_id)
      AND COALESCE(c.guild_id,t.guild_id)=?
      AND (
        (c.closed_at IS NULL AND c.current_joined_at=link.joined_at)
        OR (c.case_id IS NULL AND t.application_id IS NOT NULL AND t.confirmed_at IS NULL)
      )
      AND a.status IN {_ACTIVE_REVIEW_STATUS} AND a.redacted_at IS NULL
"""


@dataclass(frozen=True, slots=True)
class ReturnStaffRestriction:
    current: bool
    requires_leadership: bool


class ReturnReviewAccessDenied(PermissionError):
    pass


def _return_is_current(row: aiosqlite.Row) -> bool:
    return (
        row["closed_at"] is None and row["user_id"] == row["applicant_user_id"]
        and bool(row["current_joined_at"]) and row["current_joined_at"] == row["application_joined_at"]
        and bool(row["is_latest_application"])
    )


async def _needs_leadership(
    service: ApplicationService | None, row: aiosqlite.Row, connection: aiosqlite.Connection | None,
) -> bool:
    if row["requires_leadership"]:
        return True
    if service is None or row["encrypted_personal_blob"] is None:
        return False
    try:
        personal = service.cipher.decrypt_mapping(row["encrypted_personal_blob"])
    except PersonalDataError:
        return True
    _, static_id = _application_identity(personal)
    owner = await resolve_roster_character(service.identities, row["guild_id"], static_id, connection=connection)
    return owner is not None and owner.user_id != row["applicant_user_id"]


async def return_staff_restriction(
    database: Database, application_id: str, *, service: ApplicationService | None = None,
    connection: aiosqlite.Connection | None = None,
) -> ReturnStaffRestriction | None:
    if connection is None:
        async with database.read_transaction() as snapshot:
            return await return_staff_restriction(database, application_id, service=service, connection=snapshot)
    async with connection.execute(_STAFF_RETURN_QUERY, (application_id,)) as cursor:
        row = await cursor.fetchone()
    if row is None:
        async with connection.execute(
            """SELECT 1 FROM member_identity_transfer_claims t JOIN applications a USING(application_id)
               WHERE t.application_id=? AND t.new_user_id=a.applicant_user_id AND t.confirmed_at IS NULL""",
            (application_id,),
        ) as cursor:
            transfer_pending = await cursor.fetchone()
        return ReturnStaffRestriction(True, True) if transfer_pending else None
    return ReturnStaffRestriction(_return_is_current(row), await _needs_leadership(service, row, connection))


async def require_return_staff_action(
    database: Database, application_id: str, *, reviewer: bool, leadership: bool,
    service: ApplicationService | None = None, connection: aiosqlite.Connection | None = None,
) -> None:
    rule = await return_staff_restriction(database, application_id, service=service, connection=connection)
    if rule is None:
        return
    if not rule.current:
        raise ReturnReviewAccessDenied("Заявка относится к прежнему входу. Откройте актуальную заявку.")
    if rule.requires_leadership and not leadership:
        raise ReturnReviewAccessDenied("Эту заявку на возвращение рассматривает руководство.")
    if not reviewer:
        raise ReturnReviewAccessDenied("Заявки на возвращение рассматривают рекрутеры и руководство.")


async def has_return_reviews_to_route(database: Database, guild_id: int) -> bool:
    return bool(await database.fetchval(f"SELECT 1 {_RETURN_ROUTING_ROWS} LIMIT 1", (guild_id,)))


async def assign_return_reviews(
    service: ApplicationService, settings: Settings, staff_roles: Mapping[int, frozenset[int]], *, now: datetime,
) -> int:
    """Assign with a fresh, complete eligible staff list supplied by the Discord caller."""
    from .applications import ApplicationStatus, _iso, _parse

    staff = {
        user_id: (bool(roles & settings.recruiter_role_ids), can_review_family_departure(settings, user_id, roles))
        for user_id, roles in staff_roles.items() if can_decide_application(settings, user_id, roles)
    }
    if not staff or settings.shadow_mode:
        return 0
    updated = 0
    async with service.database.transaction() as connection:
        workloads = Counter({
            row["reviewer_user_id"]: row["open_count"]
            for row in await (await connection.execute(
                f"""SELECT reviewer_user_id,count(*) AS open_count FROM applications
                    WHERE status IN {_ACTIVE_REVIEW_STATUS} AND reviewer_user_id IS NOT NULL GROUP BY reviewer_user_id""",
            )).fetchall()
        })
        cases = await (await connection.execute(
            f"""SELECT a.application_id,a.applicant_user_id,a.reviewer_user_id,a.status,a.version,a.encrypted_personal_blob,
                       COALESCE(c.guild_id,t.guild_id) AS guild_id,
                       CASE WHEN t.application_id IS NOT NULL AND t.confirmed_at IS NULL THEN 1
                            ELSE c.requires_leadership END AS requires_leadership,
                       r.assigned_at,r.due_at,r.overdue_handoffs
                {_RETURN_ROUTING_ROWS}
                ORDER BY a.submitted_at,a.application_id""", (settings.guild_id,),
        )).fetchall()
        for row in cases:
            old_reviewer = row["reviewer_user_id"]
            requires_leadership = await _needs_leadership(service, row, connection)
            eligible = [user_id for user_id in staff if user_id != row["applicant_user_id"]]
            if requires_leadership:
                eligible = [user_id for user_id in eligible
                            if can_review_restricted_return(settings, user_id, staff_roles[user_id])]
                primary = [user_id for user_id in eligible
                           if staff_roles[user_id] & {settings.leader_role_id, settings.deputy_role_id}]
                eligible = primary or eligible
            leaders = [user_id for user_id in eligible if staff[user_id][1]]
            due_at = _parse(row["due_at"])
            overdue = due_at is not None and due_at <= now
            previous_handoffs = int(row["overdue_handoffs"] or 0)
            if old_reviewer in eligible and (not overdue or previous_handoffs >= 2):
                if row["assigned_at"] is None:
                    await connection.execute(
                        "INSERT INTO member_return_assignments(application_id,reviewer_user_id,assigned_at,due_at) VALUES (?,?,?,?)",
                        (row["application_id"], old_reviewer, _iso(now), _iso(now + REVIEW_DEADLINE)),
                    )
                continue

            available = [user_id for user_id in eligible if user_id != old_reviewer]
            if not available:
                continue
            candidates = available
            if not requires_leadership:
                candidate_leaders = [user_id for user_id in available if user_id in leaders]
                candidate_recruiters = [user_id for user_id in available if staff[user_id][0] and not staff[user_id][1]]
                if overdue and previous_handoffs >= 1 and candidate_leaders:
                    candidates = candidate_leaders
                elif candidate_recruiters:
                    candidates = candidate_recruiters
            reviewer = min(candidates, key=lambda actor: (workloads[actor], actor))
            old_status = ApplicationStatus(row["status"])
            new_status = ApplicationStatus.IN_REVIEW if old_status == ApplicationStatus.NEW else old_status
            await connection.execute(
                "UPDATE applications SET reviewer_user_id=?,status=?,version=version+1,updated_at=? WHERE application_id=?",
                (reviewer, new_status.value, _iso(now), row["application_id"]),
            )
            await connection.execute(
                """INSERT INTO member_return_assignments(application_id,reviewer_user_id,assigned_at,due_at)
                   VALUES (?,?,?,?) ON CONFLICT(application_id) DO UPDATE SET
                     reviewer_user_id=excluded.reviewer_user_id,assigned_at=excluded.assigned_at,due_at=excluded.due_at,
                     reassigned_count=reassigned_count+1,overdue_handoffs=overdue_handoffs+?""",
                (row["application_id"], reviewer, _iso(now), _iso(now + REVIEW_DEADLINE), int(overdue)),
            )
            await service._append_event(
                connection, application_id=row["application_id"], event_type="return_assignment",
                from_status=old_status, to_status=new_status, actor_user_id=None,
                detail={"reviewer_user_id": str(reviewer), "previous_reviewer_user_id": str(old_reviewer) if old_reviewer else None},
                created_at=now,
                reason_code="deadline_elapsed" if overdue else "reviewer_unavailable" if old_reviewer else "auto_assigned",
            )
            await service.outbox.enqueue(
                "application.status_changed", "application", row["application_id"],
                {"application_id": row["application_id"], "status": new_status.value, "return_reviewer_id": reviewer},
                dedupe_key=f"application:{row['application_id']}:v{int(row['version']) + 1}", connection=connection,
            )
            workloads[reviewer] += 1
            if old_reviewer is not None:
                workloads[old_reviewer] -= 1
            updated += 1
    return updated


async def staff_return_dossier(
    service: ApplicationService, settings: Settings, application: ApplicationRecord, *,
    actor_id: int, role_ids: frozenset[int], now: datetime,
) -> dict[str, Any] | None:
    row = await service.database.fetchone(_STAFF_RETURN_QUERY, (application.application_id,))
    if row is None or row["guild_id"] != settings.guild_id or row["user_id"] != application.applicant_user_id:
        return None
    previous_row = await service.database.fetchone(
        """SELECT previous.* FROM applications AS current JOIN applications AS previous USING(applicant_user_id)
           WHERE current.application_id=? AND previous.rowid<current.rowid AND previous.closed_at IS NOT NULL
           ORDER BY previous.rowid DESC LIMIT 1""", (application.application_id,),
    )
    previous = None
    differences = []
    current_name, current_static = _application_identity(application.personal_data or {})
    if previous_row is not None:
        previous = {"application_id": previous_row["application_id"], "status": service._logical_status(previous_row).value,
                    "closed_at": previous_row["closed_at"], "public_reason": previous_row["closure_reason"]}
        if previous["status"] == "rejected" and not previous_row["redacted_at"]:
            previous_event = await service.database.fetchval(
                """SELECT event_id FROM application_events WHERE application_id=?
                   AND event_type='status_changed' AND to_status='rejected' ORDER BY rowid DESC LIMIT 1""",
                (previous["application_id"],),
            )
            if previous_event:
                try:
                    previous["public_reason"] = await service.public_rejection_reason(previous["application_id"], event_id=previous_event)
                except PersonalDataError:
                    pass
        try:
            history = service._record_from_row(previous_row, include_personal=True).personal_data
        except PersonalDataError:
            history = None
        if history is not None:
            previous_name, previous_static = _application_identity(history)
            for field, before, after in (("character_name", previous_name, current_name),
                                         ("static_id", previous_static, current_static)):
                if before and after and before != after:
                    differences.append({"field": field, "before": before, "after": after})

    characters = await list_roster_characters(service.identities, settings.guild_id, application.applicant_user_id)
    owner = await resolve_roster_character(service.identities, settings.guild_id, current_static)
    conflict = owner is not None and owner.user_id != application.applicant_user_id
    source = settings.majestic_family_snapshot_path
    roster = await asyncio.to_thread(read_current_members, source.with_name(MEMBERS_FILE_NAME)) if source else None
    observed_at = roster.get("observed_at") if roster else None
    snapshot_time = datetime.fromisoformat(observed_at) if observed_at else None
    fresh = bool(roster and roster["status"] == "ready" and snapshot_time is not None
                 and timedelta(0) <= now - snapshot_time <= SNAPSHOT_STALE_AFTER)
    current_members = {normalize_static_id(member["static_id"]): member["name"] for member in roster["members"]} if roster else {}
    current_case = _return_is_current(row)
    needs_leadership = bool(row["requires_leadership"] or conflict)
    return {
        "case_id": row["case_id"], "exit_kind": row["exit_kind"], "exit_at": row["exit_at"],
        "exit_actor_id": str(row["actor_id"]) if row["actor_id"] else None, "exit_reason": row["reason"],
        "returned_at": row["returned_at"], "previous_joined_at": row["former_joined_at"],
        "current_joined_at": row["current_joined_at"], "current": current_case,
        "previous_decision": previous, "differences": differences,
        "requires_leadership": needs_leadership,
        "can_decide": current_case and actor_id != application.applicant_user_id
        and can_decide_application(settings, actor_id, role_ids)
        and (not needs_leadership or can_review_restricted_return(settings, actor_id, role_ids)),
        "reviewer_user_id": str(row["reviewer_user_id"]) if row["reviewer_user_id"] is not None else None,
        "assigned_at": row["assigned_at"], "due_at": row["due_at"], "reassigned_count": row["reassigned_count"] or 0,
        "roster_status": "ready" if fresh else "unverified", "roster_observed_at": observed_at,
        "submitted_static_id": current_static, "submitted_static_present": (current_static in current_members) if fresh and current_static else None,
        "conflicting_discord_id": str(owner.user_id) if conflict else None,
        "characters": [{"static_id": character.static_id, "secondary": character.is_secondary,
                        "name": current_members.get(character.static_id),
                        "present": character.static_id in current_members if fresh else None} for character in characters],
    }
