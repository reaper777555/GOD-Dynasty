"""A manual admission receipt is valid for one form, identity binding and Discord visit."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

from .member_identity import MemberIdentityConflict
from .member_return import _open, same_discord_visit
from .security import PersonalDataError

EVENT = "identity_transfer_manual_review"
CHANGED = "Данные ручной проверки изменились. Нужна повторная сверка руководством GOD."


async def confirmed_game_exit(conn, claim, source, joined):
    """An in-game expulsion need not have a Discord departure or former_joined_at."""
    if (not source or source.exit_kind not in {"majestic_departure", "majestic_expulsion"}
            or source.former_joined_at is not None or source.application_id is not None
            or source.exit_at >= claim["created_at"] or not same_discord_visit(joined, source.current_joined_at)
            or datetime.fromisoformat(source.current_joined_at).timestamp() >= claim["created_at"]):
        return False
    return bool(await (await conn.execute(
        """SELECT 1 FROM member_return_memberships WHERE guild_id=? AND user_id=?
             AND joined_at=? AND family_confirmed=0""",
        (claim["guild_id"], claim["old_user_id"], source.current_joined_at),
    )).fetchone())


async def _evidence(conn, claim, head):
    guild, old, new = claim["guild_id"], claim["old_user_id"], claim["new_user_id"]
    static, created = claim["static_id"], claim["created_at"]
    if await (await conn.execute(
        """SELECT 1 FROM majestic_membership_events WHERE guild_id=? AND static_id=?
             AND action IN ('left','removed') AND (source_ordinal>? OR occurred_at>=?)
           UNION ALL SELECT 1 FROM majestic_departure_reviews WHERE guild_id=? AND (static_id=? OR user_id IN (?,?))
             AND status IN ('pending','warn','departure') AND updated_at>=?
           UNION ALL SELECT 1 FROM application_attachment_purges WHERE application_id=? LIMIT 1""",
        (guild, static, head, created, guild, static, old, new, created, claim["application_id"]),
    )).fetchone():
        raise MemberIdentityConflict(CHANGED)
    rows = await (await conn.execute(
        """SELECT e.case_id,e.source_key,e.kind,e.exit_at FROM member_return_exit_evidence e
           JOIN member_return_cases c USING(case_id) WHERE e.guild_id=? AND e.user_id IN (?,?)
           AND c.closed_at IS NULL ORDER BY e.case_id,e.source_key""", (guild, old, new),
    )).fetchall()
    if any(r["exit_at"] >= created and r["source_key"] not in (
            f"transfer-fq:{claim['application_id']}", f"transfer:{claim['application_id']}"
    ) for r in rows):
        raise MemberIdentityConflict(CHANGED)
    # Staff can see event details. Avoid copying the raw Discord exit keys into the form.
    snapshot = json.dumps([tuple(row) for row in rows], separators=(",", ":"))
    return hashlib.sha256(snapshot.encode()).hexdigest()


async def receipt(conn, claim, version, revision, head, source, current, old_joined):
    return {
        "application_id": claim["application_id"], "guild": str(claim["guild_id"]),
        "screenshot_checked": True, "identity_confirmed": True,
        "application_version": version, "static_id": claim["static_id"], "binding_revision": revision,
        "old": str(claim["old_user_id"]), "new": str(claim["new_user_id"]),
        "old_joined": old_joined, "source_case": source.case_id, "source_current": source.current_joined_at,
        "case": current.case_id, "joined": current.current_joined_at, "claim_joined": claim["new_joined_at"],
        "journal_head": head, "exit_digest": await _evidence(conn, claim, head),
    }


async def _latest(conn, service, application_id):
    # A different leader can repeat the review. The original transfer actor stays immutable.
    row = await (await conn.execute(
        """SELECT first_value(e.actor_user_id) OVER (ORDER BY e.rowid),s.encrypted_detail_blob
           FROM application_events e LEFT JOIN application_event_sensitive s USING(event_id)
           WHERE e.application_id=? AND e.event_type=? ORDER BY e.rowid DESC LIMIT 1""",
        (application_id, EVENT),
    )).fetchone()
    if not row:
        return None, None
    if not row[1]:
        raise MemberIdentityConflict(CHANGED)
    try:
        detail = service.cipher.decrypt_mapping(row[1])
    except PersonalDataError:
        raise MemberIdentityConflict(CHANGED) from None
    detail.pop("private_note", None)
    return row[0], detail


async def needs_recheck(service, application_id, version):
    async with service.database.read_transaction() as conn:
        _, detail = await _latest(conn, service, application_id)
        return bool(detail and detail["application_version"] < version)


async def manual_review(conn, service, application_id, version, static_id, revision, *, actor=None, recheck=False):
    """Recheck persisted evidence under the same transaction as the reservation or role write."""
    original_actor, detail = await _latest(conn, service, application_id)
    if detail is None:
        if recheck:
            raise MemberIdentityConflict(CHANGED)
        return None
    expected = version - 1
    if recheck:
        if detail["application_version"] >= expected:
            raise MemberIdentityConflict(CHANGED)
        expected = detail["application_version"]
        revision = detail["binding_revision"]
    claim = await (await conn.execute(
        """SELECT t.* FROM member_identity_transfer_claims t JOIN applications a USING(application_id)
           JOIN member_identities i ON i.guild_id=t.guild_id AND i.user_id=t.new_user_id
           JOIN member_return_memberships m ON m.guild_id=t.guild_id AND m.user_id=t.new_user_id
           JOIN member_return_applications l ON l.application_id=a.application_id AND l.joined_at=m.joined_at
           WHERE t.application_id=? AND t.guild_id=? AND t.confirmed_by=? AND t.confirmed_at IS NOT NULL
             AND t.new_user_id=a.applicant_user_id AND a.closed_at IS NULL AND a.redacted_at IS NULL
             AND i.static_id=t.static_id AND i.static_id=? AND i.binding_revision=? AND i.proof='admin'
             AND a.version + (a.status<>'accepted_pending_role')=?""",
        (application_id, service.identity_guild_id, original_actor, static_id, revision, version),
    )).fetchone()
    if not claim or actor in (claim["old_user_id"], claim["new_user_id"]):
        raise MemberIdentityConflict(CHANGED)

    guild = claim["guild_id"]
    source = await _open(conn, guild, claim["old_user_id"])
    current = await _open(conn, guild, claim["new_user_id"])
    if (not source or source.case_id != claim["source_case_id"] or not current or not current.requires_leadership
            or current.application_id != application_id or type(detail.get("journal_head")) is not int
            or detail != await receipt(conn, claim, expected, revision, detail["journal_head"], source, current,
                                       detail.get("old_joined"))):
        raise MemberIdentityConflict(CHANGED)
    return claim, detail
