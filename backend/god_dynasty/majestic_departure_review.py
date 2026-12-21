"""Persist uncertain Majestic exits before either worker may remove Discord roles."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterable

import aiosqlite

from .db import Database
from .departure_accounting import settle_departed_membership
from .event_timeline import EventTimeline
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .majestic_roster_characters import RosterCharacter, list_roster_characters
from .member_identity import MemberIdentityStore
from .member_return import record_return_exit


_ROSTER_GAP_SECONDS = 240
_JOURNAL_MAX_AGE_SECONDS = 180
_REMINDER_SECONDS = 86_400
_NOTICE_TOPIC = "majestic.departure_review_notice"
_JOURNAL_SOURCES = {"left", "family_removed", "admin_removed"}
_RETURN_RECEIPT_PREFIX = "majestic-departure-return:"
_RETURN_NOTICE_ELIGIBLE = f"""
    r.status='returned' AND r.resolved_by IS NULL
    AND EXISTS (
        SELECT 1 FROM event_timeline receipt
        WHERE receipt.guild_id=CAST(r.guild_id AS TEXT) AND receipt.source='discord'
          AND receipt.source_id='{_RETURN_RECEIPT_PREFIX}' || r.review_id || ':' || r.revision
          AND receipt.kind='family_departure_review' AND receipt.subject_user_id=CAST(r.user_id AS TEXT)
          AND receipt.reference_id=CAST(r.review_id AS TEXT)
    )
    AND NOT EXISTS (
        SELECT 1 FROM majestic_departure_reviews newer
        WHERE newer.guild_id=r.guild_id AND newer.user_id=r.user_id AND newer.review_id>r.review_id
    )
"""
ROSTER_ROLE_RECEIPT_PREFIX = "majestic-roster-role-removal:"
DEPARTURE_REVIEW_WEB_PATH = "/staff/departure-reviews"
DEPARTURE_REVIEW_API_PATH = "/api/admin/departure-reviews"
_HISTORICAL_CLEAR_ELIGIBLE = f"""
    r.status='departure' AND r.resolved_by IS NOT NULL AND r.discord_joined_at IS NOT NULL
    AND r.binding_key<>'[]'
    AND NOT EXISTS(SELECT 1 FROM god_departure_balance_jobs job WHERE job.review_id=r.review_id)
    AND NOT EXISTS(SELECT 1 FROM god_departure_balance_resets done WHERE done.review_id=r.review_id)
    AND NOT EXISTS(SELECT 1 FROM majestic_departure_reviews newer WHERE newer.guild_id=r.guild_id
        AND newer.user_id=r.user_id AND newer.review_id>r.review_id)
    AND NOT EXISTS(SELECT 1 FROM event_timeline receipt
        WHERE receipt.guild_id=CAST(r.guild_id AS TEXT) AND receipt.source='discord'
          AND receipt.source_id IN (
              '{ROSTER_ROLE_RECEIPT_PREFIX}' || r.review_id || ':' || r.revision || ':applied',
              '{ROSTER_ROLE_RECEIPT_PREFIX}' || r.review_id || ':' || r.revision || ':already_clear'
          ))
    AND NOT EXISTS(SELECT 1 FROM majestic_membership_events journal JOIN event_timeline receipt
        ON receipt.guild_id=CAST(r.guild_id AS TEXT) AND receipt.source='discord'
           AND receipt.source_id='majestic-family-departure:' || journal.source_ordinal
           AND receipt.subject_user_id=CAST(r.user_id AS TEXT) AND receipt.kind='family_roles_revoked'
        WHERE journal.guild_id=r.guild_id AND journal.source_ordinal=r.source_ordinal
          AND journal.user_id=r.user_id AND journal.static_id=r.static_id AND journal.action IN ('left','removed')
          AND journal.result IN ('applied','already_clear') AND unixepoch(receipt.occurred_at)>=r.updated_at
          AND json_extract(receipt.facts_json, '$.reason_code')=journal.result)
"""


@dataclass(frozen=True, slots=True)
class DepartureReview:
    review_id: int
    guild_id: int
    user_id: int
    status: str
    source: str
    static_id: str | None
    display_name: str | None
    source_ordinal: int | None
    first_missing_at: int
    opened_at: int
    updated_at: int
    revision: int
    resolved_by: int | None
    discord_joined_at: int | None = field(default=None, compare=False)


def _review(row: aiosqlite.Row | None) -> DepartureReview | None:
    if row is None:
        return None
    return DepartureReview(
        review_id=row["review_id"], guild_id=row["guild_id"], user_id=row["user_id"],
        status=row["status"], source=row["source"], static_id=row["static_id"],
        display_name=row["display_name"], source_ordinal=row["source_ordinal"],
        first_missing_at=row["first_missing_at"], opened_at=row["opened_at"],
        updated_at=row["updated_at"], revision=row["revision"], resolved_by=row["resolved_by"],
        discord_joined_at=row["discord_joined_at"],
    )


def binding_key(characters: Iterable[RosterCharacter]) -> str:
    return json.dumps(
        sorted((item.static_id, item.binding_revision, item.binding_changed_at, item.link_id) for item in characters),
        separators=(",", ":"),
    )


def _stamp(value: datetime) -> int:
    if value.utcoffset() is None:
        raise ValueError("departure review requires an aware timestamp")
    return int(value.timestamp())


class DepartureReviewStore:
    def __init__(
        self, database: Database, *, snapshot_path: Path | None = None, identities: MemberIdentityStore | None = None,
    ) -> None:
        self.database = database
        self.timeline = EventTimeline(database)
        self.roster_path = snapshot_path.with_name(MEMBERS_FILE_NAME) if snapshot_path else None
        self.identities = identities

    async def get(self, guild_id: int, review_id: int) -> DepartureReview | None:
        row = await self.database.fetchone(
            "SELECT * FROM majestic_departure_reviews WHERE guild_id=? AND review_id=?", (guild_id, review_id),
        )
        return _review(row)

    async def get_return_notice(self, guild_id: int, review_id: int, *, now: datetime) -> DepartureReview | None:
        row = await self.database.fetchone(
            f"""SELECT r.* FROM majestic_departure_reviews r
                WHERE r.guild_id=? AND r.review_id=? AND r.updated_at>? AND ({_RETURN_NOTICE_ELIGIBLE})""",
            (guild_id, review_id, _stamp(now) - _REMINDER_SECONDS),
        )
        return _review(row)

    async def list_open(self, guild_id: int, *, limit: int = 25) -> list[DepartureReview]:
        rows = await self.database.fetchall(
            "SELECT * FROM majestic_departure_reviews WHERE guild_id=? AND status IN ('pending','warn') "
            "ORDER BY opened_at,review_id LIMIT ?", (guild_id, limit),
        )
        return [_review(row) for row in rows]

    async def close_pending_returns(
        self, guild_id: int, identities: MemberIdentityStore, *,
        current_at: datetime, current_ids: frozenset[str],
    ) -> None:
        """Close unresolved reviews from a trusted roster independently of Discord roles."""
        if not await self.database.fetchval(
            "SELECT 1 FROM majestic_departure_reviews WHERE guild_id=? AND status='pending' LIMIT 1", (guild_id,),
        ):
            return
        observed_at = _stamp(current_at)

        async def eligible(connection: aiosqlite.Connection, *, first_only: bool = False) -> list[aiosqlite.Row]:
            rows = await connection.execute_fetchall(
                """SELECT r.* FROM majestic_departure_reviews r
                   WHERE r.guild_id=? AND r.status='pending' AND r.first_missing_at<?
                     AND NOT EXISTS (
                         SELECT 1 FROM majestic_departure_reviews newer
                         WHERE newer.guild_id=r.guild_id AND newer.user_id=r.user_id AND newer.review_id>r.review_id
                     )""", (guild_id, observed_at),
            )
            matches = []
            for row in rows:
                characters = await list_roster_characters(identities, guild_id, row["user_id"], connection=connection)
                if (row["binding_key"] == binding_key(characters)
                        and any(character.static_id in current_ids for character in characters)
                        and observed_at > await _return_evidence_floor(connection, row)
                ):
                    matches.append(row)
                    if first_only:
                        break
            return matches

        async with self.database.read_transaction() as reader:
            if not await eligible(reader, first_only=True):
                return
        # A binding, departure or staff decision can change after the read snapshot.
        async with self.database.transaction() as connection:
            for row in await eligible(connection):
                await self._close(connection, row, status="returned", complete_at=observed_at)

    async def page(
        self, guild_id: int, *, open_only: bool, before: int | None, limit: int,
    ) -> list[DepartureReview]:
        rows = await self.database.fetchall(
            """
            SELECT * FROM majestic_departure_reviews WHERE guild_id=?
              AND (status IN ('pending','warn'))=? AND (? IS NULL OR review_id<?)
            ORDER BY review_id DESC LIMIT ?
            """, (guild_id, open_only, before, before, limit),
        )
        return [_review(row) for row in rows]

    async def list_alerts(
        self, guild_id: int, *, now: datetime, limit: int = 50, after_review_id: int = 0,
        notice_kind: str = "initial",
    ) -> list[DepartureReview]:
        if notice_kind not in {"initial", "reminder", "confirmed", "returned"}:
            raise ValueError("invalid departure notice kind")
        rows = await self.database.fetchall(
            f"""
            SELECT r.* FROM majestic_departure_reviews r
            WHERE r.guild_id=:guild_id AND r.review_id>:after_review_id
              AND (
                (r.status='pending' AND (:kind='initial' OR (:kind='reminder' AND r.opened_at<=:cutoff)))
                OR (r.status='departure' AND :kind='confirmed' AND r.updated_at>:cutoff)
                OR (:kind='returned' AND r.updated_at>:cutoff AND ({_RETURN_NOTICE_ELIGIBLE}))
              )
              AND NOT EXISTS (
                SELECT 1 FROM outbox o WHERE o.topic=:topic AND o.aggregate_type='departure_review:' || :kind
                    AND o.aggregate_id=CAST(r.review_id AS TEXT)
              )
            ORDER BY r.review_id LIMIT :limit
            """,
            {"guild_id": guild_id, "after_review_id": after_review_id, "kind": notice_kind,
             "cutoff": _stamp(now) - _REMINDER_SECONDS, "topic": _NOTICE_TOPIC, "limit": limit},
        )
        return [_review(row) for row in rows]

    async def resolve(
        self, guild_id: int, review_id: int, *, expected_revision: int, actor_id: int, decision: str, now: datetime,
        surface: str = "discord",
    ) -> DepartureReview | None:
        if decision not in {"warn", "departure"} or actor_id <= 0 or surface not in {"web", "discord"}:
            raise ValueError("invalid departure review resolution")
        roster = await asyncio.to_thread(read_current_members, self.roster_path) if self.roster_path else None
        async with self.database.transaction() as connection:
            row = await (await connection.execute(
                "SELECT * FROM majestic_departure_reviews WHERE guild_id=? AND review_id=?", (guild_id, review_id),
            )).fetchone()
            if (row is None or row["user_id"] == actor_id or row["revision"] != expected_revision
                    or row["status"] not in {"pending", "warn"} or row["status"] == decision):
                return None
            if self.identities is not None:
                characters = await list_roster_characters(self.identities, guild_id, row["user_id"], connection=connection)
                if binding_key(characters) != row["binding_key"]:
                    await self._close(connection, row, status="superseded", complete_at=_stamp(now))
                    return None
                if roster is not None and roster["status"] == "ready":
                    observed = datetime.fromisoformat(roster["observed_at"])
                    bound_ids = {item.static_id for item in characters}
                    if (observed <= now and any(member["static_id"] in bound_ids for member in roster["members"])
                            and _stamp(observed) > await _return_evidence_floor(connection, row)):
                        await self._close(connection, row, status="returned", complete_at=_stamp(observed))
                        return None
            changed = await connection.execute(
                """
                UPDATE majestic_departure_reviews SET status=?, resolved_by=?, updated_at=?, revision=revision+1
                WHERE guild_id=? AND review_id=? AND revision=? AND status IN ('pending','warn') AND status!=?
                """,
                (decision, actor_id, _stamp(now), guild_id, review_id, expected_revision, decision),
            )
            if changed.rowcount != 1:
                return None
            row = await (await connection.execute(
                "SELECT * FROM majestic_departure_reviews WHERE guild_id=? AND review_id=?", (guild_id, review_id),
            )).fetchone()
            if decision == "departure":
                await connection.execute(
                    "INSERT INTO god_departure_balance_jobs(review_id,revision,started_at) VALUES (?,?,?)",
                    (review_id, row["revision"], _stamp(now)),
                )
            await self.timeline.record(
                guild_id=guild_id, source="discord", source_id=f"majestic-departure-review:{review_id}:{row['revision']}",
                kind="family_departure_review", occurred_at=now, actor_user_id=actor_id,
                subject_user_id=row["user_id"], reference_id=review_id,
                facts={"operation": "majestic_departure", "reason_code": f"review_{decision}_confirmed",
                       "result": "completed", "decision_surface": surface},
                connection=connection,
            )
            return _review(row)

    @staticmethod
    async def _latest(connection: aiosqlite.Connection, guild_id: int, user_id: int) -> aiosqlite.Row | None:
        return await (await connection.execute(
            "SELECT * FROM majestic_departure_reviews WHERE guild_id=? AND user_id=? ORDER BY review_id DESC LIMIT 1",
            (guild_id, user_id),
        )).fetchone()

    async def permits_journal_removal(
        self, connection: aiosqlite.Connection, *, guild_id: int, user_id: int, scope: str,
        occurred_at: int, roster_at: datetime, verified_joined_at: datetime | None = None,
    ) -> bool:
        """A final role request binds the verified Discord membership in the caller's write transaction."""
        row = await self._latest(connection, guild_id, user_id)
        permitted = (
            row is not None and row["status"] == "departure" and row["binding_key"] == scope
            and row["resolved_by"] is not None and row["updated_at"] >= occurred_at
            and _stamp(roster_at) > row["updated_at"]
        )
        if not permitted or verified_joined_at is None:
            return permitted
        joined_stamp = _stamp(verified_joined_at)
        if row["discord_joined_at"] is not None:
            return row["discord_joined_at"] == joined_stamp
        changed = await connection.execute(
            """UPDATE majestic_departure_reviews SET discord_joined_at=?
               WHERE review_id=? AND revision=? AND discord_joined_at IS NULL""",
            (joined_stamp, row["review_id"], row["revision"]),
        )
        return changed.rowcount == 1

    async def _close(self, connection: aiosqlite.Connection, row: aiosqlite.Row, *, status: str, complete_at: int) -> None:
        await connection.execute(
            "UPDATE majestic_departure_reviews SET status=?,updated_at=?,revision=revision+1 WHERE review_id=?",
            (status, complete_at, row["review_id"]),
        )
        if status == "returned" and row["status"] == "pending":
            await self.timeline.record(
                guild_id=row["guild_id"], source="discord",
                source_id=f"{_RETURN_RECEIPT_PREFIX}{row['review_id']}:{row['revision'] + 1}",
                kind="family_departure_review", occurred_at=datetime.fromtimestamp(complete_at, UTC),
                subject_user_id=row["user_id"], reference_id=row["review_id"],
                facts={"operation": "majestic_departure", "reason_code": "review_member_returned", "result": "completed"},
                connection=connection,
            )

    @staticmethod
    async def _insert(
        connection: aiosqlite.Connection, *, guild_id: int, user_id: int, source: str, missing_at: int,
        now: int, scope: str, static_id: str | None, display_name: str | None,
        ordinal: int | None = None, joined_at: int | None = None, assigned_at: int | None = None,
    ) -> None:
        await connection.execute(
            """
            INSERT INTO majestic_departure_reviews (
                guild_id,user_id,status,source,static_id,display_name,source_ordinal,first_missing_at,
                opened_at,updated_at,binding_key,discord_joined_at,role_assigned_at
            ) VALUES (?,?,'pending',?,?,?,?,?,?,?,?,?,?)
            """,
            (guild_id, user_id, source, static_id, display_name, ordinal, missing_at, now, now, scope,
             joined_at, assigned_at),
        )

    async def record_journal(
        self, connection: aiosqlite.Connection, *, guild_id: int, user_id: int, source: str,
        static_id: str, display_name: str | None, ordinal: int, occurred: datetime, now: datetime, scope: str,
    ) -> None:
        if source not in _JOURNAL_SOURCES:
            raise ValueError("not a departure journal source")
        evidence_at, recorded_at = _stamp(occurred), _stamp(now)
        row = await self._latest(connection, guild_id, user_id)
        if row is not None and row["status"] == "returned" and evidence_at <= row["updated_at"]:
            return
        if row is not None and row["status"] in {"pending", "warn", "departure"}:
            if row["binding_key"] != scope:
                await self._close(connection, row, status="superseded", complete_at=recorded_at)
            elif row["status"] == "departure" and evidence_at + 60 > row["updated_at"] and (
                row["source_ordinal"] is None or ordinal > row["source_ordinal"]
            ):
                await self._close(connection, row, status="superseded", complete_at=recorded_at)
            else:
                if row["source_ordinal"] is None or (
                    ordinal > row["source_ordinal"] and
                    (source == "admin_removed" or row["source"] != "admin_removed")
                ):
                    await connection.execute(
                        """
                        UPDATE majestic_departure_reviews
                        SET source=?,static_id=?,display_name=coalesce(?,display_name),source_ordinal=?,
                            first_missing_at=min(first_missing_at,?),revision=revision+1
                        WHERE review_id=?
                        """,
                        (source, static_id, display_name, ordinal, evidence_at, row["review_id"]),
                    )
                return
        await self._insert(
            connection, guild_id=guild_id, user_id=user_id, source=source, missing_at=evidence_at, now=recorded_at,
            scope=scope, static_id=static_id, display_name=display_name, ordinal=ordinal,
        )

    async def _observed_admission(
        self, connection: aiosqlite.Connection, *, guild_id: int, user_id: int, scope: str,
        accepted_at: int, previous_at: int, current_at: int, present: bool, during_grace: bool, now: int,
    ) -> bool:
        """Auto-expire only a new admission observed continuously from its grace window."""
        row = await (await connection.execute(
            """
            SELECT * FROM majestic_departure_admission_observations
            WHERE guild_id=? AND user_id=? AND accepted_at=? AND binding_key=?
            """, (guild_id, user_id, accepted_at, scope),
        )).fetchone()
        if row is None and (not during_grace or previous_at < accepted_at):
            return False
        journal = await (await connection.execute(
            """
            SELECT c.status,c.checkpoint_observed_at,d.last_ordinal,
                   (SELECT max(ordinal) FROM majestic_history_entries WHERE section='journal') AS head
            FROM majestic_journal_checkpoints c JOIN majestic_departure_checkpoints d ON d.guild_id=?
            WHERE c.section='journal'
            """, (guild_id,),
        )).fetchone()
        checkpoint = journal["checkpoint_observed_at"] if journal else None
        continuous_journal = bool(
            checkpoint and journal["status"] in {"new", "repeat"} and journal["last_ordinal"] == journal["head"]
            and 0 <= now - _stamp(datetime.fromisoformat(checkpoint)) <= _JOURNAL_MAX_AGE_SECONDS
        )
        if row is None:
            continuous = continuous_journal and 0 <= previous_at - accepted_at <= _ROSTER_GAP_SECONDS
            saw_character = present
        else:
            continuous = (
                bool(row["continuous"]) and continuous_journal and
                0 <= current_at - row["observed_at"] <= _ROSTER_GAP_SECONDS
            )
            saw_character = present or bool(row["saw_character"])
        if row is None or row["observed_at"] != current_at or bool(row["saw_character"]) != saw_character or (
            bool(row["continuous"]) != continuous
        ):
            await connection.execute(
                """
                INSERT INTO majestic_departure_admission_observations
                  (guild_id,user_id,accepted_at,binding_key,observed_at,saw_character,continuous)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT (guild_id,user_id) DO UPDATE SET
                  accepted_at=excluded.accepted_at,binding_key=excluded.binding_key,observed_at=excluded.observed_at,
                  saw_character=excluded.saw_character,continuous=excluded.continuous
                """, (guild_id, user_id, accepted_at, scope, current_at, int(saw_character), int(continuous)),
            )
        if during_grace or not continuous or saw_character:
            return False
        static_ids = [item[0] for item in json.loads(scope)]
        event = await (await connection.execute(
            """
            SELECT 1 FROM majestic_membership_events WHERE guild_id=? AND occurred_at>=?
              AND (user_id=? OR static_id IN (SELECT value FROM json_each(?))) LIMIT 1
            """, (guild_id, accepted_at - accepted_at % 60, user_id, json.dumps(static_ids)),
        )).fetchone()
        return event is None

    async def observe_roster(
        self, *, identities: MemberIdentityStore, guild_id: int, user_id: int, characters: tuple[RosterCharacter, ...],
        previous_at: datetime, current_at: datetime, now: datetime,
        current_ids: frozenset[str], covered_ids: frozenset[str], can_remove: bool,
        admission_at: datetime | None, joined_at: datetime | None, assigned_at: datetime | None,
        display_name: str | None = None,
    ) -> tuple[bool, DepartureReview | None]:
        scope = binding_key(characters)
        old_at, seen_at, now_at = map(_stamp, (previous_at, current_at, now))
        joined_stamp = _stamp(joined_at) if joined_at is not None else None
        assigned_stamp = _stamp(assigned_at) if assigned_at is not None else None
        accepted_stamp = _stamp(admission_at) if admission_at is not None else None
        present = any(item.static_id in current_ids for item in characters)
        covered = any(item.static_id in covered_ids for item in characters)
        grace = accepted_stamp is not None and seen_at <= accepted_stamp + 3_600
        if not can_remove and not grace:
            if not present:
                return False, None
            active = await self.database.fetchval(
                "SELECT status FROM majestic_departure_reviews WHERE guild_id=? AND user_id=? ORDER BY review_id DESC LIMIT 1",
                (guild_id, user_id),
            )
            if active not in {"pending", "warn", "departure"}:
                return False, None
        async with self.database.transaction() as connection:
            if binding_key(await list_roster_characters(identities, guild_id, user_id, connection=connection)) != scope:
                return False, None
            row = await self._latest(connection, guild_id, user_id)
            if row is not None and row["status"] in {"returned", "superseded"}:
                row = None
            if row is not None and (
                row["binding_key"] != scope or
                (row["discord_joined_at"] is not None and row["discord_joined_at"] != joined_stamp) or
                (assigned_stamp is not None and assigned_stamp >
                 (row["role_assigned_at"] if row["role_assigned_at"] is not None else row["opened_at"]))
            ):
                await self._close(connection, row, status="superseded", complete_at=now_at)
                row = None
            if row is not None and present:
                if seen_at > await _return_evidence_floor(connection, row):
                    await self._close(connection, row, status="returned", complete_at=seen_at)
                return False, None
            if row is not None:
                if row["discord_joined_at"] is None and joined_stamp is not None:
                    await connection.execute(
                        "UPDATE majestic_departure_reviews SET discord_joined_at=?,role_assigned_at=? WHERE review_id=?",
                        (joined_stamp, assigned_stamp, row["review_id"]),
                    )
                # can_remove already requires absence from both trusted captures.
                # The newer capture must also confirm the absence after the decision.
                allowed = can_remove and row["status"] == "departure" and seen_at > row["updated_at"]
                return allowed, _review(row) if allowed else None
            if accepted_stamp is not None and await self._observed_admission(
                connection, guild_id=guild_id, user_id=user_id, scope=scope, accepted_at=accepted_stamp,
                previous_at=old_at, current_at=seen_at, present=covered, during_grace=grace, now=now_at,
            ):
                return can_remove, None
            if not can_remove:
                return False, None
            await self._insert(
                connection, guild_id=guild_id, user_id=user_id, source="roster_missing", missing_at=old_at,
                now=now_at, scope=scope, static_id=characters[0].static_id if characters else None,
                display_name=display_name, joined_at=joined_stamp, assigned_at=assigned_stamp,
            )
            return False, None

    async def prepare_roster_role_removal(self, review: DepartureReview, now: datetime) -> bool:
        async with self.database.transaction() as connection:
            current = _review(await self._latest(connection, review.guild_id, review.user_id))
            if current != review or review.status != "departure" or review.resolved_by is None:
                return False
            await connection.execute(
                """INSERT INTO god_departure_balance_jobs(review_id,revision,started_at) VALUES (?,?,?)
                   ON CONFLICT(review_id) DO UPDATE SET revision=excluded.revision,started_at=excluded.started_at
                   WHERE god_departure_balance_jobs.revision<>excluded.revision""",
                (review.review_id, review.revision, _stamp(now)),
            )
            return True

    async def pending_balance_resets(self, guild_id: int, *, after_review_id: int = 0, limit: int = 5) -> list[DepartureReview]:
        rows = await self.database.fetchall(
            """SELECT review.* FROM god_departure_balance_jobs job
                   JOIN majestic_departure_reviews review ON review.review_id=job.review_id AND review.revision=job.revision
               WHERE review.guild_id=? AND review.status='departure' AND review.review_id>?
                 AND NOT EXISTS(SELECT 1 FROM god_departure_balance_resets done WHERE done.review_id=review.review_id)
                 AND NOT EXISTS(SELECT 1 FROM god_departure_accounting done WHERE done.review_id=review.review_id)
                 AND NOT EXISTS(SELECT 1 FROM majestic_departure_reviews newer WHERE newer.guild_id=review.guild_id
                       AND newer.user_id=review.user_id AND newer.review_id>review.review_id)
               ORDER BY review.review_id LIMIT ?""", (guild_id, after_review_id, limit),
        )
        return [review for row in rows if (review := _review(row)) is not None]

    async def historical_role_checks(self, guild_id: int, *, after_review_id: int = 0, limit: int = 2) -> list[DepartureReview]:
        rows = await self.database.fetchall(
            f"""SELECT r.* FROM majestic_departure_reviews r
                WHERE r.guild_id=? AND r.review_id>? AND ({_HISTORICAL_CLEAR_ELIGIBLE})
                ORDER BY r.review_id LIMIT ?""",
            (guild_id, after_review_id, limit),
        )
        return [review for row in rows if (review := _review(row)) is not None]

    async def record_historical_role_clear(
        self, review: DepartureReview, checked_at: datetime, *, joined_at: datetime,
        identities: MemberIdentityStore,
    ) -> None:
        """Persist a current Discord observation without settling an old departure."""
        from .majestic_roster_access import has_pending_roster_approval

        if _stamp(checked_at) <= review.updated_at or _stamp(joined_at) != review.discord_joined_at:
            return
        async with self.database.transaction() as connection:
            row = await (await connection.execute(
                f"""SELECT r.* FROM majestic_departure_reviews r
                    WHERE r.guild_id=? AND r.review_id=? AND r.discord_joined_at=? AND ({_HISTORICAL_CLEAR_ELIGIBLE})""",
                (review.guild_id, review.review_id, review.discord_joined_at),
            )).fetchone()
            if _review(row) != review:
                return
            characters = await list_roster_characters(identities, review.guild_id, review.user_id, connection=connection)
            if not characters or binding_key(characters) != row["binding_key"]:
                return
            if await has_pending_roster_approval(connection, guild_id=review.guild_id, user_id=review.user_id):
                return
            await self.timeline.record(
                guild_id=review.guild_id, source="discord",
                source_id=f"{ROSTER_ROLE_RECEIPT_PREFIX}{review.review_id}:{review.revision}:already_clear",
                kind="family_roles_revoked", occurred_at=checked_at, subject_user_id=review.user_id,
                reference_id=review.review_id,
                facts={"operation": "majestic_departure", "reason_code": "already_clear", "result": "completed"},
                connection=connection,
            )

    async def record_roster_role_removal(
        self, review: DepartureReview, checked_at: datetime, *, family_roles_remaining: bool,
    ) -> None:
        if review.status != "departure" or review.resolved_by is None or _stamp(checked_at) <= review.updated_at:
            return
        result = "partial" if family_roles_remaining else "applied"
        async with self.database.transaction() as connection:
            current = _review(await self._latest(connection, review.guild_id, review.user_id))
            if current != review:
                return
            if not family_roles_remaining and current is not None:
                await record_return_exit(
                    connection, guild_id=current.guild_id, user_id=current.user_id,
                    source_key=f"majestic-review:{current.review_id}",
                    kind="majestic_expulsion" if current.source in {"admin_removed", "family_removed"} else "majestic_departure",
                    exit_at=datetime.fromtimestamp(current.first_missing_at, UTC), actor_id=current.resolved_by,
                )
                await self._clear_departed_account(connection, current, checked_at)
            await self.timeline.record(
                guild_id=review.guild_id, source="discord",
                source_id=f"{ROSTER_ROLE_RECEIPT_PREFIX}{review.review_id}:{review.revision}:{result}",
                kind="family_roles_revoked", occurred_at=checked_at, subject_user_id=review.user_id,
                reference_id=review.review_id,
                facts={"operation": "majestic_departure", "reason_code": result, "result": "completed"},
                connection=connection,
            )

    async def clear_confirmed_journal_departure(
        self, connection: aiosqlite.Connection, *, guild_id: int, user_id: int,
        occurred_at: int, checked_at: datetime,
    ) -> None:
        review = _review(await self._latest(connection, guild_id, user_id))
        if (review is None or review.status != "departure" or review.resolved_by is None
                or not occurred_at <= review.updated_at < _stamp(checked_at)):
            return
        await self._clear_departed_account(connection, review, checked_at)

    async def _clear_departed_account(
        self, connection: aiosqlite.Connection, review: DepartureReview, checked_at: datetime,
    ) -> None:
        await settle_departed_membership(self.database, connection, review, checked_at)


async def _return_evidence_floor(connection: aiosqlite.Connection, row: aiosqlite.Row) -> int:
    first_missing = row["first_missing_at"]
    if row["source_ordinal"] is None:
        return first_missing
    # The displayed source may remain an earlier admin removal. Check the latest
    # verified exit for any character in the same binding before accepting a return.
    latest, = await (await connection.execute(
        """SELECT max(e.occurred_at) FROM json_each(?) AS character
           JOIN majestic_membership_events AS e ON e.static_id=json_extract(character.value,'$[0]')
           WHERE e.guild_id=? AND e.user_id=? AND e.action IN ('left','removed')
             AND e.identity_revision=json_extract(character.value,'$[1]')
             AND e.occurred_at>json_extract(character.value,'$[2]') AND e.occurred_at>=?
             AND e.result NOT IN ('duplicate','legacy_conflict','binding_changed')""",
        (row["binding_key"], row["guild_id"], row["user_id"], first_missing),
    )).fetchone()
    # Majestic journal times are rounded to the minute.
    return (latest if latest is not None else first_missing) + 60
