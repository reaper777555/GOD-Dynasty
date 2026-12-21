"""Prove a technical FQ change without granting a role or admitting a new member."""
from __future__ import annotations

from dataclasses import dataclass
import time

from .outbox import MANUAL_ROLE_GRANT_TOPIC


@dataclass(frozen=True)
class ContinuityEvidence:
    user_id: int
    static_id: str
    binding: int
    removal: int
    grant: int


async def technical_change(connection, guild_id, case_id, visit, exit_at, family_role_id):
    """Read in one snapshot. Re-run under the final write lock after the live checks."""
    row = await (await connection.execute(
        """SELECT c.user_id,c.source_key,i.static_id,i.binding_revision
           FROM member_return_cases c
           JOIN member_return_memberships m USING(guild_id,user_id)
           JOIN member_identities i USING(guild_id,user_id)
           WHERE c.guild_id=:guild AND c.case_id=:case_id AND c.exit_at=:exit_at
             AND c.closed_at IS NULL AND c.exit_kind='fq_removed' AND c.requires_leadership=1
             AND c.current_joined_at=:visit AND c.former_joined_at=:visit AND c.returned_at IS NOT NULL
             AND m.joined_at=:visit AND m.family_confirmed=1 AND unixepoch(:visit)<=c.exit_at
             AND i.proof IN ('accepted','roster','admin') AND i.binding_changed_at<=c.exit_at
             AND c.actor_id IS NOT NULL AND c.source_key GLOB 'fq-audit:[0-9]*'
             AND EXISTS (SELECT 1 FROM member_return_exit_evidence e WHERE e.case_id=c.case_id
                 AND e.guild_id=c.guild_id AND e.user_id=c.user_id AND e.kind='fq_removed'
                 AND e.source_key=c.source_key AND e.exit_at=c.exit_at AND e.actor_id=c.actor_id)
             AND (SELECT count(*) FROM member_return_exit_evidence WHERE case_id=c.case_id)=1
             AND NOT EXISTS (SELECT 1 FROM member_return_cases p WHERE p.guild_id=c.guild_id
                 AND p.user_id=c.user_id AND p.case_id<c.case_id AND p.closed_at=c.exit_at)
             AND NOT EXISTS (SELECT 1 FROM member_return_applications WHERE case_id=c.case_id)
             AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.applicant_user_id=c.user_id
                 AND (a.closed_at IS NULL OR unixepoch(a.submitted_at)>=c.exit_at))
             AND NOT EXISTS (SELECT 1 FROM member_return_role_loss_checks x
                 WHERE x.guild_id=c.guild_id AND x.user_id=c.user_id)
             AND NOT EXISTS (SELECT 1 FROM application_static_reservations x WHERE x.guild_id=c.guild_id
                 AND (x.user_id=c.user_id OR x.static_id=i.static_id))
             AND NOT EXISTS (SELECT 1 FROM member_identity_transfer_claims x WHERE x.guild_id=c.guild_id
                 AND (x.source_case_id=c.case_id OR ((x.old_user_id=c.user_id OR x.new_user_id=c.user_id
                 OR x.static_id=i.static_id) AND (x.confirmed_at IS NULL OR x.confirmed_at>=c.exit_at))))
             AND NOT EXISTS (SELECT 1 FROM majestic_roster_links x WHERE x.guild_id=c.guild_id
                 AND x.status='pending' AND (x.discord_user_id=c.user_id OR x.static_id=i.static_id))
             AND NOT EXISTS (SELECT 1 FROM majestic_departure_reviews x WHERE x.guild_id=c.guild_id
                 AND (x.user_id=c.user_id OR x.static_id=i.static_id)
                 AND (x.status IN ('pending','warn') OR (x.updated_at>=c.exit_at AND x.status IN ('departure','returned'))))
             AND NOT EXISTS (SELECT 1 FROM majestic_membership_events x WHERE x.guild_id=c.guild_id
                 AND (x.user_id=c.user_id OR x.static_id=i.static_id OR x.static_id IN (
                     SELECT static_id FROM majestic_roster_secondary_characters
                     WHERE guild_id=c.guild_id AND discord_user_id=c.user_id))
                 AND x.action IN ('left','removed') AND x.occurred_at>=c.exit_at-60)
        """, {"guild": guild_id, "case_id": case_id, "visit": visit, "exit_at": exit_at},
    )).fetchone()
    if row is None:
        return None
    event = row["source_key"].removeprefix("fq-audit:")
    if not event.isascii() or not event.isdecimal() or len(event) > 19:
        return None
    removal = int(event)
    if ((removal >> 22) + 1420070400000) // 1000 != exit_at:
        return None
    # Use Discord event order, not the time at which the notification was sent.
    grants = await (await connection.execute(
        """SELECT CAST(aggregate_id AS INTEGER) FROM outbox o
           WHERE o.topic=? AND o.aggregate_type='manual_role_grant'
             AND o.aggregate_id NOT GLOB '*[^0-9]*' AND CAST(o.aggregate_id AS INTEGER)>?
             AND o.dedupe_key=o.topic||':'||json_extract(o.payload_json,'$.guild_id')||':'||o.aggregate_id
             AND json_extract(o.payload_json,'$.guild_id')=?
             AND json_extract(o.payload_json,'$.target_id')=?
             AND EXISTS (SELECT 1 FROM json_each(o.payload_json,'$.roles') j
                         WHERE json_extract(j.value,'$.id')=?)
           LIMIT 2""",
        (MANUAL_ROLE_GRANT_TOPIC, removal, guild_id, row["user_id"], family_role_id),
    )).fetchall()
    # Multiple grants imply that a further removal may be missing from the ledger.
    if len(grants) != 1 or ((grants[0][0] >> 22) + 1420070400000) > (time.time() + 5) * 1000:
        return None
    return ContinuityEvidence(row["user_id"], row["static_id"], row["binding_revision"], removal, grants[0][0])
