"""Authorize family access removal from two confirmed Majestic roster captures."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

import aiosqlite

from .majestic_family import SNAPSHOT_STALE_AFTER
from .majestic_departure_review import DepartureReview, DepartureReviewStore
from .majestic_roster_characters import list_roster_characters
from .member_identity import MemberIdentityStore, normalize_static_id


_APPLICATION_GRACE = timedelta(hours=1)
_MAX_CAPTURE_GAP = timedelta(minutes=4)


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


@dataclass(frozen=True, slots=True)
class RosterObservation:
    observed_at: datetime
    static_ids: frozenset[str]


class RosterWindow:
    def __init__(self) -> None:
        self.previous: RosterObservation | None = None
        self.current: RosterObservation | None = None
        self._newest_observed_at: datetime | None = None

    def ready(self, *, now: datetime) -> bool:
        return (
            self.previous is not None
            and self.current is not None
            and timedelta(0) <= now - self.current.observed_at <= SNAPSHOT_STALE_AFTER
        )

    def observe(self, snapshot: Mapping[str, object], *, now: datetime) -> bool:
        """Remember only consecutive, distinct complete captures from the native roster reader."""
        observed_at = _timestamp(snapshot.get("observed_at"))
        rows = snapshot.get("members")
        static_ids: set[str] = set()
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, Mapping) or (static_id := normalize_static_id(row.get("static_id"))) is None:
                    break
                static_ids.add(static_id)
        if (
            snapshot.get("status") != "ready"
            or observed_at is None
            or not timedelta(0) <= now - observed_at <= SNAPSHOT_STALE_AFTER
            or not isinstance(rows, list)
            or not static_ids
            or len(static_ids) != len(rows)
            or (self._newest_observed_at is not None and observed_at < self._newest_observed_at)
        ):
            self.previous = self.current = None
            return False
        sample = RosterObservation(observed_at, frozenset(static_ids))
        if observed_at == self._newest_observed_at:
            if self.current != sample:
                self.previous = self.current = None
                return False
            return self.ready(now=now)
        self._newest_observed_at = observed_at
        previous = self.current
        self.current = sample
        self.previous = (
            previous if previous and observed_at - previous.observed_at <= _MAX_CAPTURE_GAP else None
        )
        return self.ready(now=now)


async def application_grace_deadline(connection: aiosqlite.Connection, user_id: int) -> datetime | None:
    """Read the durable completion time of the latest accepted application."""
    async with connection.execute(
        """
        SELECT coalesce(
            (SELECT e.created_at FROM application_events e
                WHERE e.application_id=a.application_id AND e.event_type='status_changed' AND e.to_status='accepted'
                ORDER BY julianday(e.created_at) IS NULL DESC, julianday(e.created_at) DESC LIMIT 1),
            a.closed_at
        ) AS accepted_at
        FROM applications a
        WHERE a.applicant_user_id=? AND a.status='accepted'
        ORDER BY julianday(accepted_at) IS NULL DESC, julianday(accepted_at) DESC, a.application_id DESC LIMIT 1
        """, (user_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return None
    accepted_at = _timestamp(row["accepted_at"])
    if accepted_at is None:
        raise ValueError("accepted application has no trustworthy completion timestamp")
    return accepted_at + _APPLICATION_GRACE


async def has_pending_roster_approval(
    connection: aiosqlite.Connection, *, guild_id: int, user_id: int,
) -> bool:
    async with connection.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM applications WHERE applicant_user_id=? AND status='accepted_pending_role'
            UNION ALL
            SELECT 1 FROM majestic_roster_links WHERE guild_id=? AND discord_user_id=? AND status='pending'
        ) AS pending
        """, (user_id, guild_id, user_id),
    ) as cursor:
        row = await cursor.fetchone()
    return bool(row["pending"])


async def roster_access_decision(
    identities: MemberIdentityStore, *, guild_id: int, user_id: int, window: RosterWindow, now: datetime,
    joined_at: datetime | None = None, has_family_role: bool = False,
    reviews: DepartureReviewStore | None = None, display_name: str | None = None,
    on_departure_authorized: Callable[[DepartureReview], None] | None = None,
) -> str:
    """Return a reason for retaining access or permission to remove it for this account."""
    previous, current = window.previous, window.current
    if previous is None or current is None or not window.ready(now=now):
        return "roster_unconfirmed"
    if joined_at is not None and (joined_at.utcoffset() is None or previous.observed_at <= joined_at):
        return "roster_unconfirmed"
    async with identities.database.read_transaction() as connection:
        async with connection.execute(
            "SELECT 1 FROM member_identity_legacy_conflicts WHERE guild_id=? AND user_id=?", (guild_id, user_id),
        ) as cursor:
            if await cursor.fetchone() is not None:
                return "legacy_conflict"
        if await has_pending_roster_approval(connection, guild_id=guild_id, user_id=user_id):
            return "approval_in_progress"
        try:
            deadline = await application_grace_deadline(connection, user_id)
        except ValueError:
            return "application_time_unconfirmed"
        in_grace = deadline is not None and now < deadline
        awaiting_post_grace_capture = deadline is not None and not in_grace and current.observed_at <= deadline
        if reviews is None:
            if in_grace:
                return "application_grace"
            if awaiting_post_grace_capture:
                return "roster_unconfirmed"
        characters = await list_roster_characters(identities, guild_id, user_id, connection=connection)
        covered_ids = previous.static_ids | current.static_ids
        character_present = any(character.static_id in covered_ids for character in characters)
        if not character_present and not in_grace and any(
            previous.observed_at.timestamp() <= character.binding_changed_at for character in characters
        ):
            return "roster_unconfirmed"
        assigned_at = None
        if has_family_role:
            async with connection.execute(
                "SELECT assigned_at FROM family_member_observations WHERE user_id=?", (user_id,),
            ) as cursor:
                observation = await cursor.fetchone()
            if observation is not None and observation["assigned_at"] is not None:
                assigned_at = _timestamp(observation["assigned_at"])
                if not in_grace and not character_present and (assigned_at is None or previous.observed_at <= assigned_at):
                    return "roster_unconfirmed"
    if (window.previous, window.current) != (previous, current):
        return "roster_unconfirmed"
    can_remove = not in_grace and not awaiting_post_grace_capture and not character_present
    if reviews is not None:
        allowed, authorized_review = await reviews.observe_roster(
            identities=identities, guild_id=guild_id, user_id=user_id, characters=characters,
            previous_at=previous.observed_at, current_at=current.observed_at, now=now,
            current_ids=current.static_ids, covered_ids=covered_ids, can_remove=can_remove,
            admission_at=deadline - _APPLICATION_GRACE if deadline is not None else None,
            joined_at=joined_at, assigned_at=assigned_at, display_name=display_name,
        )
        if (window.previous, window.current) != (previous, current):
            return "roster_unconfirmed"
        if can_remove and not allowed:
            return "departure_review_required"
        if authorized_review is not None and on_departure_authorized is not None:
            on_departure_authorized(authorized_review)
    if in_grace:
        return "application_grace"
    if awaiting_post_grace_capture:
        return "roster_unconfirmed"
    if character_present:
        return "character_present"
    return "remove"
