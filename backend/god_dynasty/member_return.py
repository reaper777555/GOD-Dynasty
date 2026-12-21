"""Durable links between a confirmed departure, a fresh Discord visit and a new application."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import aiosqlite

from .db import Database


EXIT_KINDS = frozenset({"discord_departure", "discord_kick", "discord_ban", "majestic_departure", "majestic_expulsion", "fq_removed"})
DISCORD_EXITS = frozenset({"discord_departure", "discord_kick", "discord_ban"})
RESTRICTED_EXITS = frozenset({"discord_kick", "discord_ban", "majestic_expulsion", "fq_removed"})


class ReturnCaseConflict(ValueError):
    """The request belongs to a different or incomplete return cycle."""


@dataclass(frozen=True, slots=True)
class ReturnCase:
    case_id: int
    guild_id: int
    user_id: int
    source_key: str
    exit_kind: str
    exit_at: int
    former_joined_at: str | None
    current_joined_at: str | None
    returned_at: int | None
    closed_at: int | None
    requires_leadership: bool
    application_id: str | None
    actor_id: int | None
    reason: str | None


def joined_key(joined_at: datetime | str | None) -> str | None:
    if isinstance(joined_at, str):
        try:
            joined_at = datetime.fromisoformat(joined_at)
        except ValueError:
            return None
    if not isinstance(joined_at, datetime) or joined_at.utcoffset() is None:
        return None
    return joined_at.astimezone(UTC).isoformat(timespec="microseconds")


def is_truncated_visit(reported: str | None, precise: str | None) -> bool:
    """Only accept the exact millisecond truncation of a more precise UTC visit."""
    if not reported or not precise or reported == precise or joined_key(precise) != precise:
        return False
    dt = datetime.fromisoformat(precise)
    return reported == joined_key(dt.replace(microsecond=dt.microsecond // 1000 * 1000))


def same_discord_visit(a: str | None, b: str | None) -> bool:
    """Only for observations from Discord, never for stored draft or decision keys."""
    return bool(a and b and (a == b or is_truncated_visit(a, b) or is_truncated_visit(b, a)))


async def visit_matches(database: Database, case: ReturnCase, reported: str | None) -> bool:
    """A shortened REST timestamp needs the same active case AND gateway membership."""
    if not reported or case.returned_at is None or not case.current_joined_at:
        return False
    if reported == case.current_joined_at:
        return True
    if not same_discord_visit(reported, case.current_joined_at):
        return False
    return bool(await database.fetchval(
        """SELECT 1 FROM member_return_cases c JOIN member_return_memberships m USING(guild_id,user_id)
           WHERE c.guild_id=? AND c.user_id=? AND c.case_id=? AND c.closed_at IS NULL
             AND c.current_joined_at=? AND c.returned_at IS NOT NULL AND m.joined_at=c.current_joined_at""",
        (case.guild_id, case.user_id, case.case_id, case.current_joined_at),
    ))


_CASE_COLUMNS = """c.*, (SELECT a.application_id FROM member_return_applications a
    WHERE a.case_id=c.case_id AND a.joined_at=c.current_joined_at
    ORDER BY a.created_at DESC,a.rowid DESC LIMIT 1) AS application_id"""


def _case(row: aiosqlite.Row | None) -> ReturnCase | None:
    if row is None:
        return None
    return ReturnCase(
        row["case_id"], row["guild_id"], row["user_id"], row["source_key"], row["exit_kind"], row["exit_at"],
        row["former_joined_at"], row["current_joined_at"], row["returned_at"], row["closed_at"],
        bool(row["requires_leadership"]), row["application_id"], row["actor_id"], row["reason"],
    )


async def _open(connection: aiosqlite.Connection, guild_id: int, user_id: int) -> ReturnCase | None:
    async with connection.execute(
        f"SELECT {_CASE_COLUMNS} FROM member_return_cases c WHERE guild_id=? AND user_id=? AND closed_at IS NULL",
        (guild_id, user_id),
    ) as cursor:
        return _case(await cursor.fetchone())


async def load_open_return(database: Database, guild_id: int, user_id: int) -> ReturnCase | None:
    async with database.read_transaction() as connection:
        return await _open(connection, guild_id, user_id)


async def application_return_case(database: Database, application_id: str) -> ReturnCase | None:
    return _case(await database.fetchone(
        f"""SELECT {_CASE_COLUMNS} FROM member_return_applications link
            JOIN member_return_cases c USING (case_id) WHERE link.application_id=?""", (application_id,),
    ))


async def record_return_exit(
    connection: aiosqlite.Connection, *, guild_id: int, user_id: int, source_key: str, kind: str,
    exit_at: datetime, former_joined_at: datetime | str | None = None, actor_id: int | None = None,
    reason: str | None = None,
) -> ReturnCase | None:
    """Record confirmed exit evidence in the same transaction as the caller's receipt."""
    if kind not in EXIT_KINDS:
        raise ValueError("unsupported membership departure reason")
    stamp = int(exit_at.timestamp())
    former = joined_key(former_joined_at)
    seen = await (await connection.execute(
        "SELECT case_id,kind FROM member_return_exit_evidence WHERE guild_id=? AND user_id=? AND source_key=?",
        (guild_id, user_id, source_key),
    )).fetchone()
    current = await _open(connection, guild_id, user_id)
    if seen:
        if kind in RESTRICTED_EXITS and seen["kind"] not in RESTRICTED_EXITS:
            await connection.execute(
                """UPDATE member_return_exit_evidence SET kind=?,actor_id=?,reason=?
                   WHERE guild_id=? AND user_id=? AND source_key=?""",
                (kind, actor_id, reason, guild_id, user_id, source_key),
            )
            if current is None or current.requires_leadership:
                return current
            if current.case_id == seen["case_id"]:
                await connection.execute(
                    """UPDATE member_return_cases SET exit_kind=?,requires_leadership=1,actor_id=?,reason=?
                       WHERE case_id=?""", (kind, actor_id, reason, current.case_id),
                )
            else:
                # Replacements close their predecessor at the exact new exit time.
                # An admission breaks that chain, so a late audit cannot affect a later return.
                await connection.execute(
                    """UPDATE member_return_cases SET requires_leadership=1 WHERE case_id=?
                       AND NOT EXISTS (
                           SELECT 1 FROM (
                               SELECT closed_at, lead(exit_at) OVER (ORDER BY case_id) AS next_exit
                               FROM member_return_cases
                               WHERE guild_id=? AND user_id=? AND case_id BETWEEN ? AND ?
                           ) WHERE next_exit IS NOT NULL AND closed_at IS NOT next_exit
                       )""", (current.case_id, guild_id, user_id, seen["case_id"], current.case_id),
                )
            current = await _open(connection, guild_id, user_id)
        return current

    latest = await (await connection.execute(
        "SELECT case_id,exit_at,closed_at FROM member_return_cases WHERE guild_id=? AND user_id=? ORDER BY case_id DESC LIMIT 1",
        (guild_id, user_id),
    )).fetchone()
    if current is None and latest and latest["closed_at"] is not None and stamp <= latest["closed_at"]:
        # A technical correction is not a new admission. A delayed real exit during
        # that interval must still open a case. Replayed source keys were handled above.
        if stamp < latest["exit_at"] or not await (await connection.execute(
            """SELECT 1 FROM web_audit_events WHERE event_id=? AND action='member_return.confirm_continuity'
               AND target_type='member_return_case' AND target_id=?""",
            (f"technical-fq:{latest['case_id']}", str(latest["case_id"])),
        )).fetchone():
            return None
    if current is not None and stamp < current.exit_at and not (
        kind in RESTRICTED_EXITS and former is not None and former == current.former_joined_at
    ):
        return current

    restricted = kind in RESTRICTED_EXITS
    repeat_discord_exit = bool(current and kind in DISCORD_EXITS and former is not None
                               and former == current.current_joined_at)
    repeat_game_exit = bool(current and current.application_id and kind in {"majestic_departure", "majestic_expulsion"}
                            and current.returned_at is not None and stamp > current.returned_at)
    exited_during_return = bool(current and current.returned_at is not None and stamp >= current.returned_at
                                and (repeat_discord_exit or repeat_game_exit))
    if exited_during_return:
        # Preserve unresolved leadership review across visits until admission.
        restricted = restricted or current.requires_leadership
        await connection.execute("UPDATE member_return_cases SET closed_at=? WHERE case_id=?", (stamp, current.case_id))
        current = None
    elif current is not None:
        if restricted and not current.requires_leadership:
            await connection.execute(
                """UPDATE member_return_cases SET exit_kind=?,requires_leadership=1,actor_id=?,reason=?
                   WHERE case_id=? AND closed_at IS NULL""", (kind, actor_id, reason, current.case_id),
            )
    if current is None:
        await connection.execute(
            """INSERT INTO member_return_cases
               (guild_id,user_id,source_key,exit_kind,exit_at,former_joined_at,requires_leadership,actor_id,reason)
               VALUES (?,?,?,?,?,?,?,?,?)""", (guild_id, user_id, source_key, kind, stamp, former, restricted, actor_id, reason),
        )
        current = await _open(connection, guild_id, user_id)
    assert current is not None
    await connection.execute(
        """INSERT INTO member_return_exit_evidence (guild_id,user_id,source_key,case_id,kind,exit_at,actor_id,reason)
           VALUES (?,?,?,?,?,?,?,?)""", (guild_id, user_id, source_key, current.case_id, kind, stamp, actor_id, reason),
    )
    return await _open(connection, guild_id, user_id)


async def _recover_majestic_exit(
    connection: aiosqlite.Connection, guild_id: int, user_id: int, *, now: datetime,
) -> None:
    """Recover pre-release departures from existing confirmed role-removal receipts."""
    row = await (await connection.execute(
        """WITH latest_exit AS (
               SELECT 'majestic-journal:' || e.source_ordinal AS source_key,e.occurred_at AS exit_at,
                      e.action='removed' AS restricted,NULL AS actor_id
               FROM majestic_membership_events e
               WHERE e.guild_id=:guild AND e.user_id=:user AND e.action IN ('left','removed')
                 AND e.result IN ('applied','already_clear')
               UNION ALL
               SELECT 'majestic-review:' || r.review_id,r.first_missing_at,
                      r.source IN ('admin_removed','family_removed'),r.resolved_by
               FROM majestic_departure_reviews r
               WHERE r.guild_id=:guild AND r.user_id=:user AND r.status='departure' AND EXISTS (
                  SELECT 1 FROM event_timeline t WHERE t.guild_id=cast(:guild AS TEXT) AND t.source='discord'
                     AND t.source_id IN ('majestic-roster-role-removal:' || r.review_id || ':' || r.revision || ':applied',
                                        'majestic-roster-role-removal:' || r.review_id || ':' || r.revision || ':already_clear')
               )
           )
           SELECT l.* FROM latest_exit l WHERE l.exit_at<=:now AND NOT EXISTS (
               SELECT 1 FROM applications a WHERE a.applicant_user_id=:user AND a.status='accepted'
                 AND unixepoch(coalesce(a.closed_at,a.updated_at))>=l.exit_at
           ) ORDER BY l.exit_at DESC,l.restricted DESC LIMIT 1""",
        {"guild": guild_id, "user": user_id, "now": int(now.timestamp())},
    )).fetchone()
    if row is not None:
        await record_return_exit(
            connection, guild_id=guild_id, user_id=user_id, source_key=row["source_key"],
            kind="majestic_expulsion" if row["restricted"] else "majestic_departure",
            exit_at=datetime.fromtimestamp(row["exit_at"], UTC), actor_id=row["actor_id"],
        )


async def _observe(
    connection: aiosqlite.Connection, guild_id: int, user_id: int, joined_at: datetime | str | None, *, now: datetime,
    family_role: bool = False,
) -> ReturnCase | None:
    key = joined_key(joined_at)
    if key is None or datetime.fromisoformat(key) > now:
        return await _open(connection, guild_id, user_id)
    existing = await (await connection.execute(
        "SELECT joined_at,family_confirmed FROM member_return_memberships WHERE guild_id=? AND user_id=?",
        (guild_id, user_id),
    )).fetchone()
    # REST can drop the last three digits. Preserve the stored key and every
    # dependent draft, admission and role-loss receipt, whichever arrived first.
    if existing is not None and same_discord_visit(key, existing["joined_at"]):
        key = existing["joined_at"]
    if existing is not None and existing["joined_at"] > key:
        return await _open(connection, guild_id, user_id)
    if existing is not None and existing["family_confirmed"] and existing["joined_at"] < key:
        await record_return_exit(
            connection, guild_id=guild_id, user_id=user_id, source_key=f"discord:{existing['joined_at']}",
            kind="discord_departure", exit_at=datetime.fromisoformat(key), former_joined_at=existing["joined_at"],
        )
    elif existing is None and not family_role and await _open(connection, guild_id, user_id) is None:
        await _recover_majestic_exit(connection, guild_id, user_id, now=now)
        # A previous accepted application proves this account already had access before this Discord visit.
        previous = await (await connection.execute(
            """SELECT application_id FROM applications WHERE applicant_user_id=? AND status='accepted'
               AND julianday(coalesce(closed_at,updated_at))<julianday(?)
               ORDER BY updated_at DESC LIMIT 1""", (user_id, key),
        )).fetchone()
        if previous is not None and await _open(connection, guild_id, user_id) is None:
            await record_return_exit(
                connection, guild_id=guild_id, user_id=user_id, source_key=f"admission-rejoin:{previous['application_id']}:{key}",
                kind="discord_departure", exit_at=datetime.fromisoformat(key),
            )
    await connection.execute(
        """INSERT INTO member_return_memberships VALUES (?,?,?,?)
           ON CONFLICT(guild_id,user_id) DO UPDATE SET joined_at=excluded.joined_at,
           family_confirmed=CASE WHEN joined_at=excluded.joined_at THEN max(family_confirmed,excluded.family_confirmed)
                                 ELSE excluded.family_confirmed END
           WHERE joined_at<excluded.joined_at OR family_confirmed<excluded.family_confirmed""",
        (guild_id, user_id, key, family_role),
    )
    current = await _open(connection, guild_id, user_id)
    if (current and (current.current_joined_at is None or key > current.current_joined_at)
            and (current.exit_kind not in DISCORD_EXITS or current.former_joined_at is None or (
                key > current.former_joined_at and not same_discord_visit(key, current.former_joined_at)))):
        await connection.execute(
            "UPDATE member_return_cases SET returned_at=?,current_joined_at=? WHERE case_id=? AND closed_at IS NULL",
            (int(now.timestamp()), key, current.case_id),
        )
        current = await _open(connection, guild_id, user_id)
    return current


async def observe_return_presence(
    database: Database, guild_id: int, user_id: int, joined_at: datetime | str | None, *, now: datetime,
    family_role: bool = False,
) -> ReturnCase | None:
    async with database.transaction() as connection:
        return await _observe(connection, guild_id, user_id, joined_at, now=now, family_role=family_role)


async def _changed_memberships(
    connection: aiosqlite.Connection, guild_id: int, observations: list[tuple[int, datetime, bool]],
) -> list[tuple[int, datetime, bool]]:
    async with connection.execute(
        """SELECT m.user_id,m.joined_at,m.family_confirmed,
                  c.case_id,c.current_joined_at AS case_joined_at
           FROM member_return_memberships m
           LEFT JOIN member_return_cases c
             ON c.guild_id=m.guild_id AND c.user_id=m.user_id AND c.closed_at IS NULL
           WHERE m.guild_id=?""", (guild_id,),
    ) as cursor:
        known = {row["user_id"]: row for row in await cursor.fetchall()}
    async with connection.execute(
        "SELECT user_id FROM member_return_cases WHERE guild_id=? AND closed_at IS NULL", (guild_id,),
    ) as cursor:
        returning = {row["user_id"] for row in await cursor.fetchall()}
    changed = []
    for user_id, joined_at, has_role in observations:
        previous = known.get(user_id)
        if not has_role and user_id not in returning and previous is None:
            continue
        current_key = joined_key(joined_at)
        if (previous is not None and same_discord_visit(current_key, previous["joined_at"])
                and (not has_role or previous["family_confirmed"])
                and (previous["case_id"] is None or previous["case_joined_at"] == previous["joined_at"])):
            continue
        changed.append((user_id, joined_at, has_role))
    return changed


async def observe_family_memberships(
    database: Database, guild_id: int, observations: list[tuple[int, datetime, bool]], *, now: datetime,
) -> None:
    """Reconcile positive gateway observations, including visits missed during a restart."""
    async with database.read_transaction() as snapshot:
        if not await _changed_memberships(snapshot, guild_id, observations):
            return
    async with database.transaction() as connection:
        for user_id, joined_at, has_role in await _changed_memberships(connection, guild_id, observations):
            await _observe(connection, guild_id, user_id, joined_at, now=now, family_role=has_role)


async def record_discord_return_departure(
    database: Database, guild_id: int, user_id: int, *, now: datetime, event_joined_at: datetime | None,
    event_had_family: bool, kind: str = "discord_departure", actor_id: int | None = None, reason: str | None = None,
) -> ReturnCase | None:
    async with database.transaction() as connection:
        saved = await (await connection.execute(
            "SELECT joined_at,family_confirmed FROM member_return_memberships WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        )).fetchone()
        joined = joined_key(event_joined_at)
        if saved and same_discord_visit(joined, saved["joined_at"]):
            joined = saved["joined_at"]
        if joined is not None and saved is not None and joined < saved["joined_at"]:
            if kind not in RESTRICTED_EXITS:
                return None
            old_evidence = await (await connection.execute(
                """SELECT 1 FROM member_return_exit_evidence WHERE guild_id=? AND user_id=? AND source_key=?""",
                (guild_id, user_id, f"discord:{joined}"),
            )).fetchone()
            if old_evidence is None:
                # A new join can be observed before the audit log answers. Only
                # enrich an unambiguous, previously recorded Discord exit.
                prefix = "discord:" + joined[:23]
                rows = await (await connection.execute(
                    """SELECT source_key FROM member_return_exit_evidence
                       WHERE guild_id=? AND user_id=? AND source_key GLOB ?
                         AND kind IN ('discord_departure','discord_kick','discord_ban') LIMIT 2""",
                    (guild_id, user_id, prefix + "*"),
                )).fetchall()
                if len(rows) != 1:
                    return None
                former = rows[0]["source_key"].removeprefix("discord:")
                if not same_discord_visit(joined, former):
                    return None
                joined = former
        current = await _open(connection, guild_id, user_id)
        if joined is None and saved:
            joined = saved["joined_at"]
        if joined is None:
            historical = await (await connection.execute(
                "SELECT membership_key FROM family_roster_snapshots WHERE user_id=?", (user_id,),
            )).fetchone()
            joined = joined_key(historical["membership_key"]) if historical else None
            event_had_family = bool(historical) or event_had_family
        if joined is None or not (event_had_family or (saved and saved["family_confirmed"]) or current):
            return None
        return await record_return_exit(
            connection, guild_id=guild_id, user_id=user_id, source_key=f"discord:{joined}", kind=kind,
            exit_at=now, former_joined_at=joined, actor_id=actor_id, reason=reason,
        )


async def require_return_generation(
    connection: aiosqlite.Connection, guild_id: int, user_id: int,
    *, expected_case_id: int | None = None, expected_joined_at: datetime | str | None = None,
) -> ReturnCase | None:
    current = await _open(connection, guild_id, user_id)
    if current is None and expected_case_id is None:
        return None
    if (current is None or current.case_id != expected_case_id or current.returned_at is None
            or current.current_joined_at is None
            or (expected_joined_at is not None and joined_key(expected_joined_at) != current.current_joined_at)):
        raise ReturnCaseConflict("Случай возвращения изменился. Откройте актуальную анкету.")
    return current


async def bind_return_application(
    connection: aiosqlite.Connection, guild_id: int, user_id: int, application_id: str, now: datetime,
    *, expected_case_id: int | None = None, expected_joined_at: datetime | str | None = None,
) -> None:
    current = await require_return_generation(
        connection, guild_id, user_id, expected_case_id=expected_case_id, expected_joined_at=expected_joined_at,
    )
    if current is None:
        return
    await connection.execute(
        "INSERT INTO member_return_applications VALUES (?,?,?,?)",
        (application_id, current.case_id, current.current_joined_at, int(now.timestamp())),
    )


async def complete_return_application(
    connection: aiosqlite.Connection, guild_id: int, user_id: int, application_id: str, now: datetime,
) -> None:
    current = await _open(connection, guild_id, user_id)
    linked = await (await connection.execute(
        "SELECT * FROM member_return_applications WHERE application_id=?", (application_id,),
    )).fetchone()
    if current is None and linked is None:
        return
    if (current is None or linked is None or linked["case_id"] != current.case_id or linked["joined_at"] != current.current_joined_at
            or current.application_id != application_id):
        raise ReturnCaseConflict("Это решение связано с прошлым входом участника. Откройте новую заявку.")
    await connection.execute("UPDATE member_return_cases SET closed_at=? WHERE case_id=? AND closed_at IS NULL",
                             (int(now.timestamp()), current.case_id))


async def check_return_application(
    connection: aiosqlite.Connection, guild_id: int, user_id: int, application_id: str,
    member_joined_at: datetime | str | None,
) -> ReturnCase | None:
    current = await _open(connection, guild_id, user_id)
    linked = await (await connection.execute(
        "SELECT case_id,joined_at FROM member_return_applications WHERE application_id=?", (application_id,),
    )).fetchone()
    if current is None and linked is None:
        return None
    if (current is None or linked is None or linked["case_id"] != current.case_id
            or current.application_id != application_id or current.current_joined_at != linked["joined_at"]):
        raise ReturnCaseConflict("Это решение связано с прошлым входом участника. Откройте новую заявку.")
    reported = joined_key(member_joined_at)
    if reported != linked["joined_at"]:
        # Ordinary returns have no transfer row. If one exists, it must still
        # be confirmed for this application, user and visit.
        if not same_discord_visit(reported, linked["joined_at"]) or not await (await connection.execute(
            """SELECT 1 FROM member_return_memberships m
               LEFT JOIN member_identity_transfer_claims t ON t.application_id=?
               WHERE m.guild_id=? AND m.user_id=? AND m.joined_at=? AND (
                 t.application_id IS NULL OR (t.guild_id=m.guild_id AND t.new_user_id=m.user_id
                 AND t.confirmed_at IS NOT NULL AND t.new_joined_at IN (?,m.joined_at)))""",
            (application_id, guild_id, user_id, linked["joined_at"], reported),
        )).fetchone():
            raise ReturnCaseConflict("Это решение связано с прошлым входом участника. Откройте новую заявку.")
    return current


async def require_current_return_application(
    database: Database, guild_id: int, user_id: int, application_id: str, member_joined_at: datetime | str | None,
) -> ReturnCase | None:
    async with database.read_transaction() as connection:
        return await check_return_application(connection, guild_id, user_id, application_id, member_joined_at)
