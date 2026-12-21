from __future__ import annotations

import json
import math
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from aiosqlite import Connection

from .db import Database
from .economy import EconomyService
from .ranking_credits import ranking_adjustments


_SCORING_KEY_PREFIX = "activity.scoring:"
_MARATHON_LIMIT_KEY_PREFIX = "activity.marathon_limits:"
LIVE_ACCRUAL_SETTING_KEY = "activity.live_accrual"
_MARK_UNSETTLED_DAY = """
INSERT OR IGNORE INTO activity_pending_closures (activity_date)
SELECT :activity_date
WHERE NOT EXISTS (
    SELECT 1 FROM activity_settlements WHERE activity_date = :activity_date
)
"""
# The reset receipts and ledger are durable. Daily activity remains immutable history.
_RESET_TIME_MS = "CAST(ROUND((julianday(created_at) - 2440587.5) * 86400000) AS INTEGER)"
_ACTIVITY_RESET_CTES = """
WITH family_activity_reset AS (
    SELECT COALESCE(MAX({reset_time}), 0) AS reset_ms
    FROM web_economy_mutation_receipts
    WHERE route_key = 'economy.reset'
      AND json_extract(response_json, '$.reset.scope') = 'family'
      AND json_extract(response_json, '$.reset.ledger') = '{ledger}'{family_cutoff}
), activity_reset_events AS (
    SELECT user_id, {reset_time} AS reset_ms
    FROM {table}
    WHERE reference_type IN ('idempotency:staff_reset', 'idempotency:family_departure_reset') AND amount < 0
    UNION ALL
    SELECT user_id, confirmed_at * 1000 FROM god_departure_balance_resets
), user_activity_reset AS (
    SELECT user_id, MAX(reset_ms) AS reset_ms FROM activity_reset_events{member_cutoff} GROUP BY user_id
)
"""


def _activity_reset_ctes(ledger: Literal["score", "wallet"], *, as_of_cutoff: bool = False) -> str:
    return _ACTIVITY_RESET_CTES.format(
        ledger=ledger, table="points_ledger" if ledger == "score" else "wallet_ledger",
        reset_time=_RESET_TIME_MS,
        family_cutoff=f" AND {_RESET_TIME_MS} < :cutoff_ms" if as_of_cutoff else "",
        member_cutoff=" WHERE reset_ms < :cutoff_ms" if as_of_cutoff else "",
    )


SCORE_ACTIVITY_RESET_CTES = _activity_reset_ctes("score")
_WALLET_ACTIVITY_RESET_CTES = _activity_reset_ctes("wallet")
SCORE_ACTIVITY_RESET_JOINS = """
    CROSS JOIN family_activity_reset family_reset
    LEFT JOIN user_activity_reset personal_reset ON personal_reset.user_id = a.user_id
"""
SCORE_ACTIVITY_RESET_MS = "MAX(family_reset.reset_ms, COALESCE(personal_reset.reset_ms, 0))"
SCORE_ACTIVITY_AFTER_RESET = (
    "CAST(ROUND((julianday(a.settled_at) - 2440587.5) * 86400000) AS INTEGER) "
    f"> {SCORE_ACTIVITY_RESET_MS}"
)

ACTIVITY_SCORING_BOUNDS = {
    "text_messages_per_award": (1, 10_000),
    "text_points_per_award": (0, 10_000),
    "text_daily_cap": (0, 100_000),
    "voice_minutes_per_award": (1, 1_440),
    "voice_points_per_award": (0, 10_000),
    "voice_daily_cap": (0, 100_000),
    "marathon_photo_points": (0, 10_000),
    "marathon_video_points": (0, 10_000),
}

MARATHON_DAILY_LIMIT_FIELDS = ("marathon_photo_daily_limit", "marathon_video_daily_limit")


@dataclass(frozen=True, slots=True)
class ActivityScoringRules:
    text_messages_per_award: int = 3
    text_points_per_award: int = 1
    text_daily_cap: int = 10
    voice_minutes_per_award: int = 15
    voice_points_per_award: int = 1
    voice_daily_cap: int = 10
    marathon_photo_points: int = 10
    marathon_video_points: int = 0
    marathon_photo_daily_limit: int | None = None
    marathon_video_daily_limit: int | None = None

    def validate(self) -> None:
        for key, (minimum, maximum) in ACTIVITY_SCORING_BOUNDS.items():
            value = getattr(self, key)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"invalid activity scoring rule: {key}")
        limits = [getattr(self, field) for field in MARATHON_DAILY_LIMIT_FIELDS]
        if all(value is None for value in limits):
            return  # Historical rules keep their shared rolling 24-hour policy.
        for field, value in zip(MARATHON_DAILY_LIMIT_FIELDS, limits):
            if type(value) is not int or not 0 <= value <= 1_000:
                raise ValueError(f"invalid activity scoring rule: {field}; configure both daily limits from 0 to 1000")


def _ensure_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("activity timestamps must be timezone-aware")
    return value


def _epoch(value: datetime) -> int:
    return int(_ensure_aware(value).timestamp())


def _iso(value: datetime) -> str:
    return _ensure_aware(value).astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class VoiceParticipant:
    user_id: int
    has_family_role: bool
    is_bot: bool = False
    is_afk: bool = False
    is_waiting: bool = False
    is_interview: bool = False
    self_muted: bool = False
    self_deafened: bool = False
    server_muted: bool = False
    server_deafened: bool = False

    @property
    def is_eligible(self) -> bool:
        return (
            self.has_family_role
            and not self.is_bot
            and not self.is_afk
            and not self.is_waiting
            and not self.is_interview
            and not self.self_muted
            and not self.self_deafened
            and not self.server_muted
            and not self.server_deafened
        )


@dataclass(frozen=True, slots=True)
class ActivityTotals:
    user_id: int
    activity_date: date
    text_score: int
    voice_score: int
    total_score: int
    text_messages: int
    voice_seconds: int


@dataclass(frozen=True, slots=True)
class ActivityAwardProgress:
    eligible: int
    earned: int
    daily_cap: int
    remaining_points: int
    units_per_award: int
    next_units: int | None
    next_points: int
    enabled: bool

    @classmethod
    def from_totals(
        cls, eligible: int, earned: int, units_per_award: int, points_per_award: int, cap: int,
    ) -> ActivityAwardProgress:
        remaining = max(0, cap - earned)
        enabled = cap > 0 and points_per_award > 0
        can_earn = enabled and remaining > 0
        return cls(eligible, earned, cap, remaining, units_per_award,
                   units_per_award - eligible % units_per_award if can_earn else None,
                   min(remaining, points_per_award) if can_earn else 0, enabled)


@dataclass(frozen=True, slots=True)
class DailyActivity(ActivityTotals):
    settled_at: datetime


@dataclass(frozen=True, slots=True)
class ActivityRanking:
    user_id: int
    total_score: int
    text_score: int
    voice_score: int
    active_days: int


class ActivityService:
    """Records eligible raw activity and settles immutable local-day scores."""

    def __init__(
        self,
        database: Database,
        *,
        timezone: str = "Europe/Moscow",
        text_cooldown_seconds: int = 60,
        text_window_minutes: int = 15,
        text_daily_cap: int = 10,
        voice_minutes_per_point: int = 15,
        voice_daily_cap: int = 10,
        afk_channel_id: int | None = None,
        waiting_channel_ids: frozenset[int] = frozenset(),
        interview_channel_ids: frozenset[int] = frozenset(),
        interview_category_ids: frozenset[int] = frozenset(),
        clock=lambda: datetime.now(UTC),
    ) -> None:
        if min(
            text_cooldown_seconds,
            text_window_minutes,
            text_daily_cap,
            voice_minutes_per_point,
            voice_daily_cap,
        ) <= 0:
            raise ValueError("activity cooldowns, windows, conversion and caps must be positive")
        self.database = database
        self._economy = EconomyService(database, clock=clock)
        self.timezone = ZoneInfo(timezone)
        self.text_cooldown_seconds = text_cooldown_seconds
        self.text_window_seconds = text_window_minutes * 60
        self.default_rules = ActivityScoringRules(
            text_daily_cap=text_daily_cap,
            voice_minutes_per_award=voice_minutes_per_point,
            voice_daily_cap=voice_daily_cap,
        )
        self.afk_channel_id = afk_channel_id
        self.waiting_channel_ids = waiting_channel_ids
        self.interview_channel_ids = interview_channel_ids
        self.interview_category_ids = interview_category_ids
        self._clock = clock

    def local_date(self) -> date:
        return self._clock().astimezone(self.timezone).date()

    async def scoring_rules_for(
        self, activity_date: date, *, connection: Connection
    ) -> tuple[ActivityScoringRules, date | None]:
        row = await (await connection.execute(
            """
            SELECT setting_key, value_json FROM service_settings
            WHERE setting_key BETWEEN ? AND ?
            ORDER BY setting_key DESC LIMIT 1
            """,
            (_SCORING_KEY_PREFIX, _SCORING_KEY_PREFIX + activity_date.isoformat()),
        )).fetchone()
        quota = await (await connection.execute(
            """SELECT setting_key, value_json FROM service_settings
               WHERE setting_key BETWEEN ? AND ? ORDER BY setting_key DESC LIMIT 1""",
            (_MARATHON_LIMIT_KEY_PREFIX, _MARATHON_LIMIT_KEY_PREFIX + activity_date.isoformat()),
        )).fetchone()
        values = json.loads(row["value_json"]) if row is not None else asdict(self.default_rules)
        effective_dates = [date.fromisoformat(row["setting_key"].removeprefix(_SCORING_KEY_PREFIX))] if row is not None else []
        if quota is not None:
            limits = json.loads(quota["value_json"])
            if not isinstance(limits, dict) or set(limits) != set(MARATHON_DAILY_LIMIT_FIELDS):
                raise ValueError("invalid marathon daily limit settings")
            values.update(limits)
            effective_dates.append(date.fromisoformat(quota["setting_key"].removeprefix(_MARATHON_LIMIT_KEY_PREFIX)))
        rules = ActivityScoringRules(**values)
        rules.validate()
        return rules, max(effective_dates) if effective_dates else None

    async def schedule_scoring_rules(
        self,
        rules: ActivityScoringRules,
        *,
        actor_user_id: int,
        connection: Connection,
        effective_date: date | None = None,
    ) -> date:
        """Apply a changed rate starting at the next local midnight."""
        rules.validate()
        if effective_date is None:
            effective_date = self.local_date() + timedelta(days=1)
        values = asdict(rules)
        # Keep the original eight-field document readable by a rolled-back
        # release. Quotas use their own additive namespace in the same transaction.
        documents = (
            (_SCORING_KEY_PREFIX, {field: values[field] for field in ACTIVITY_SCORING_BOUNDS}),
            (_MARATHON_LIMIT_KEY_PREFIX, {field: values[field] for field in MARATHON_DAILY_LIMIT_FIELDS}),
        )
        updated_at = _iso(self._clock())
        for prefix, document in documents:
            await connection.execute(
                """INSERT INTO service_settings(setting_key, value_json, updated_by, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(setting_key) DO UPDATE SET value_json = excluded.value_json,
                       updated_by = excluded.updated_by, updated_at = excluded.updated_at""",
                (prefix + effective_date.isoformat(), json.dumps(document, separators=(",", ":")), actor_user_id, updated_at),
            )
        return effective_date

    async def record_text_message(
        self,
        *,
        event_id: str,
        user_id: int,
        channel_id: int,
        occurred_at: datetime,
        has_family_role: bool,
        is_bot: bool = False,
        is_webhook: bool = False,
    ) -> bool:
        """Count eligible human messages and return whether this one can earn points."""
        if not event_id or user_id <= 0 or channel_id <= 0:
            raise ValueError("event, user and channel identifiers are required")
        if is_bot or is_webhook or not has_family_role:
            return False
        occurred_epoch = _epoch(occurred_at)
        local = occurred_at.astimezone(self.timezone)
        activity_date = local.date().isoformat()
        window_start = occurred_epoch - (occurred_epoch % self.text_window_seconds)
        now = _iso(self._clock())
        async with self.database.transaction() as connection:
            duplicate = await (
                await connection.execute(
                    "SELECT 1 FROM text_activity_events WHERE event_id = ?", (event_id,)
                )
            ).fetchone()
            if duplicate is not None:
                return False
            scores = await (
                await connection.execute(
                    """
                    SELECT 1 FROM text_activity_events
                    WHERE user_id = ? AND scoring_eligible = 1
                      AND occurred_at > ? AND occurred_at < ?
                    LIMIT 1
                    """,
                    (user_id, occurred_epoch - self.text_cooldown_seconds,
                     occurred_epoch + self.text_cooldown_seconds),
                )
            ).fetchone()
            scoring_eligible = scores is None
            await connection.execute(
                """
                INSERT INTO text_activity_events(
                    event_id, user_id, channel_id, occurred_at, activity_date, window_start,
                    created_at, scoring_eligible
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, user_id, channel_id, occurred_epoch, activity_date, window_start,
                 now, int(scoring_eligible)),
            )
            await connection.execute(_MARK_UNSETTLED_DAY, {"activity_date": activity_date})
            return scoring_eligible

    async def record_voice_interval(
        self,
        *,
        interval_id: str,
        channel_id: int,
        category_id: int | None,
        started_at: datetime,
        ended_at: datetime,
        participants: list[VoiceParticipant] | tuple[VoiceParticipant, ...],
    ) -> int:
        """Persist one stable channel interval; return number of credited humans."""
        if not interval_id or channel_id <= 0:
            raise ValueError("interval and channel identifiers are required")
        started_epoch = _epoch(started_at)
        ended_epoch = _epoch(ended_at)
        if ended_epoch <= started_epoch:
            raise ValueError("voice interval end must be after its start")
        if (
            (self.afk_channel_id is not None and channel_id == self.afk_channel_id)
            or channel_id in self.waiting_channel_ids
            or channel_id in self.interview_channel_ids
            or (category_id is not None and category_id in self.interview_category_ids)
        ):
            return 0
        eligible_by_id = {participant.user_id: participant for participant in participants if participant.is_eligible}
        if len(eligible_by_id) < 2:
            return 0
        now = _iso(self._clock())
        async with self.database.transaction() as connection:
            inserted = 0
            for user_id in sorted(eligible_by_id):
                cursor = await connection.execute(
                    """
                    INSERT OR IGNORE INTO voice_activity_segments(
                        segment_id, user_id, channel_id, started_at, ended_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (f"{interval_id}:{user_id}", user_id, channel_id, started_epoch, ended_epoch, now),
                )
                inserted += max(0, cursor.rowcount)
            if inserted:
                first_day = started_at.astimezone(self.timezone).date()
                last_day = datetime.fromtimestamp(ended_epoch - 1, self.timezone).date()
                await connection.executemany(
                    _MARK_UNSETTLED_DAY,
                    (
                        {"activity_date": (first_day + timedelta(days=offset)).isoformat()}
                        for offset in range((last_day - first_day).days + 1)
                    ),
                )
            return inserted

    def _day_bounds(self, activity_date: date) -> tuple[int, int]:
        start = datetime.combine(activity_date, time.min, tzinfo=self.timezone)
        end = datetime.combine(activity_date + timedelta(days=1), time.min, tzinfo=self.timezone)
        return int(start.timestamp()), int(end.timestamp())

    async def _activity_totals(
        self,
        activity_date: date,
        *,
        connection: Connection,
        user_id: int | None = None,
        ledger: Literal["score", "wallet"] = "score",
        observed_until: datetime | None = None,
        live_credit: bool = False,
        scoring_counts: dict[int, tuple[int, int]] | None = None,
        rules: ActivityScoringRules | None = None,
    ) -> tuple[list[ActivityTotals], dict[int, int]]:
        day_start, day_end = self._day_bounds(activity_date)
        reset_ctes = SCORE_ACTIVITY_RESET_CTES if ledger == "score" else _WALLET_ACTIVITY_RESET_CTES
        if observed_until is not None:
            cutoff = min(day_end, _ensure_aware(observed_until).timestamp())
            if cutoff < day_start or (cutoff == day_start and not live_credit):
                return [], {}
            day_end = math.floor(cutoff)
            if live_credit:
                text_cutoff = " AND a.occurred_at <= :text_cutoff"
            else:
                reset_ctes = _activity_reset_ctes(ledger, as_of_cutoff=True)
                text_cutoff = " AND a.occurred_at < :text_cutoff"
        else:
            cutoff = day_end
            text_cutoff = ""
        if rules is None:
            rules, _ = await self.scoring_rules_for(activity_date, connection=connection)
        user_predicate = " AND a.user_id = :user_id" if user_id is not None else ""
        parameters = {
            "activity_date": activity_date.isoformat(), "day_start": day_start, "day_end": day_end,
            "cutoff_ms": cutoff * 1000, "text_cutoff": cutoff, "user_id": user_id,
        }
        text_rows = await (await connection.execute(
            reset_ctes + f"""
            SELECT a.user_id, COUNT(*) AS message_count, {SCORE_ACTIVITY_RESET_MS} AS reset_ms,
                   SUM(CASE WHEN a.occurred_at * 1000 > {SCORE_ACTIVITY_RESET_MS}
                            THEN a.scoring_eligible ELSE 0 END) AS scoring_count
            FROM text_activity_events a
            {SCORE_ACTIVITY_RESET_JOINS}
            WHERE a.activity_date = :activity_date{text_cutoff}{user_predicate}
            GROUP BY a.user_id
            """,
            parameters,
        )).fetchall()
        text_by_user = {int(row["user_id"]): row for row in text_rows}
        reset_epochs = {int(row["user_id"]): int(row["reset_ms"]) for row in text_rows}
        voice_rows = await (await connection.execute(
            reset_ctes + f"""
            SELECT a.user_id, a.started_at, a.ended_at, {SCORE_ACTIVITY_RESET_MS} AS reset_ms
            FROM voice_activity_segments a
            {SCORE_ACTIVITY_RESET_JOINS}
            WHERE a.started_at < :day_end AND a.ended_at > :day_start{user_predicate}
            ORDER BY a.user_id, a.started_at
            """,
            parameters,
        )).fetchall()
        voice_intervals: dict[int, list[tuple[int, int]]] = {}
        for row in voice_rows:
            uid = int(row["user_id"])
            start = max(day_start, int(row["started_at"]))
            end = min(day_end, int(row["ended_at"]))
            intervals = voice_intervals.setdefault(uid, [])
            reset_epochs[uid] = int(row["reset_ms"])
            if intervals and start <= intervals[-1][1]:
                previous_start, previous_end = intervals[-1]
                intervals[-1] = (previous_start, max(previous_end, end))
            else:
                intervals.append((start, end))

        results = []
        for uid in text_by_user.keys() | voice_intervals.keys():
            text_row = text_by_user.get(uid)
            messages = int(text_row["message_count"]) if text_row is not None else 0
            scoring_messages = int(text_row["scoring_count"]) if text_row is not None else 0
            intervals = voice_intervals.get(uid, ())
            seconds = sum(end - start for start, end in intervals)
            voice_reset = (reset_epochs[uid] + 999) // 1000
            scoring_seconds = sum(max(0, end - max(start, voice_reset)) for start, end in intervals)
            text_score = min(
                rules.text_daily_cap,
                (scoring_messages // rules.text_messages_per_award) * rules.text_points_per_award,
            )
            voice_score = min(
                rules.voice_daily_cap,
                (scoring_seconds // (rules.voice_minutes_per_award * 60)) * rules.voice_points_per_award,
            )
            if scoring_counts is not None:
                scoring_counts[uid] = scoring_messages, scoring_seconds
            results.append(
                ActivityTotals(uid, activity_date, text_score, voice_score,
                               text_score + voice_score, messages, seconds)
            )
        return sorted(results, key=lambda row: (-row.total_score, row.user_id)), reset_epochs

    async def preview_progress(
        self, activity_date: date, *, user_id: int, connection: Connection,
    ) -> tuple[ActivityTotals, dict[str, ActivityAwardProgress]]:
        rules, _ = await self.scoring_rules_for(activity_date, connection=connection)
        counts: dict[int, tuple[int, int]] = {}
        totals, _ = await self._activity_totals(
            activity_date, user_id=user_id, connection=connection, scoring_counts=counts, rules=rules,
        )
        total = totals[0] if totals else ActivityTotals(user_id, activity_date, 0, 0, 0, 0, 0)
        messages, seconds = counts.get(user_id, (0, 0))
        return total, {
            "text": ActivityAwardProgress.from_totals(
                messages, total.text_score, rules.text_messages_per_award, rules.text_points_per_award, rules.text_daily_cap,
            ),
            "voice": ActivityAwardProgress.from_totals(
                seconds, total.voice_score, rules.voice_minutes_per_award * 60, rules.voice_points_per_award, rules.voice_daily_cap,
            ),
        }

    async def preview_day(
        self, activity_date: date, *, user_id: int | None = None, observed_until: datetime | None = None,
        connection: Connection | None = None,
    ) -> list[ActivityTotals]:
        """Read full-day totals or reconstruct a partial day from retained activity."""
        if connection is None:
            async with self.database.read_transaction() as owned:
                return await self.preview_day(
                    activity_date, user_id=user_id, observed_until=observed_until, connection=owned,
                )
        if observed_until is not None:
            totals, _ = await self._activity_totals(
                activity_date, connection=connection, user_id=user_id, observed_until=observed_until,
            )
            return totals
        settled = await (await connection.execute(
            "SELECT 1 FROM activity_settlements WHERE activity_date = ?",
            (activity_date.isoformat(),),
        )).fetchone()
        if settled:
            if user_id is None:
                rows = await (await connection.execute(
                    "SELECT * FROM activity_daily WHERE activity_date = ? "
                    "ORDER BY total_score DESC, user_id",
                    (activity_date.isoformat(),),
                )).fetchall()
            else:
                rows = await (await connection.execute(
                    "SELECT * FROM activity_daily WHERE activity_date = ? AND user_id = ?",
                    (activity_date.isoformat(), user_id),
                )).fetchall()
            return [self._daily_from_row(row) for row in rows]
        totals, _ = await self._activity_totals(
            activity_date, connection=connection, user_id=user_id
        )
        return totals

    async def live_accrual_enabled(self, *, connection: Connection | None = None) -> bool:
        query = "SELECT value_json FROM service_settings WHERE setting_key=?"
        if connection is None:
            row = await self.database.fetchone(query, (LIVE_ACCRUAL_SETTING_KEY,))
        else:
            row = await (await connection.execute(query, (LIVE_ACCRUAL_SETTING_KEY,))).fetchone()
        if row is None:
            return False
        try:
            value = json.loads(row["value_json"])
        except (json.JSONDecodeError, TypeError):
            return False
        return isinstance(value, dict) and value.get("enabled") is True

    @staticmethod
    async def _live_credit_totals(
        connection: Connection, day: str, ledger: Literal["score", "wallet"], user_id: int | None = None,
    ) -> dict[tuple[int, int], int]:
        user_filter = " AND user_id=:user_id" if user_id is not None else ""
        rows = await (await connection.execute(
            f"""SELECT user_id, reset_ms, credited_total FROM activity_live_credits
                WHERE activity_date=:day AND ledger=:ledger{user_filter}""",
            {"day": day, "ledger": ledger, "user_id": user_id},
        )).fetchall()
        return {(int(row["user_id"]), int(row["reset_ms"])): int(row["credited_total"]) for row in rows}

    async def credit_live_activity(
        self, *, user_id: int | None = None, connection: Connection | None = None,
    ) -> int:
        """Credit only new, presently earned amounts in each ledger and reset epoch."""
        if not await self.live_accrual_enabled(connection=connection):
            return 0
        if connection is None:
            async with self.database.transaction() as owned:
                return await self.credit_live_activity(user_id=user_id, connection=owned)
        now = _ensure_aware(self._clock())
        today = now.astimezone(self.timezone).date()
        # The last voice checkpoint or text event for yesterday may arrive after midnight.
        days = await (await connection.execute(
            """WITH candidates AS (
                SELECT :today AS activity_date
                UNION ALL
                SELECT activity_date FROM activity_pending_closures WHERE activity_date=:yesterday
            )
            SELECT activity_date FROM candidates
            WHERE NOT EXISTS (
                SELECT 1 FROM activity_settlements AS settled
                WHERE settled.activity_date = candidates.activity_date
            )
            ORDER BY activity_date""",
            {"today": today.isoformat(), "yesterday": (today - timedelta(days=1)).isoformat()},
        )).fetchall()

        credited = 0
        for (day,) in days:
            activity_date = date.fromisoformat(day)
            for ledger, append in (("score", self._economy.adjust_points), ("wallet", self._economy.adjust_wallet)):
                totals, reset_epochs = await self._activity_totals(
                    activity_date, connection=connection, user_id=user_id, ledger=ledger,
                    observed_until=now, live_credit=True,
                )
                existing = await self._live_credit_totals(connection, day, ledger, user_id)
                for row in totals:
                    reset_ms = reset_epochs[row.user_id]
                    delta = row.total_score - existing.get((row.user_id, reset_ms), 0)
                    if delta <= 0:
                        continue
                    await append(
                        row.user_id, delta, reason="daily_activity", reference_type="activity_live",
                        idempotency_key=f"{day}:{reset_ms}:{row.total_score}", connection=connection,
                    )
                    await connection.execute(
                        """INSERT INTO activity_live_credits(activity_date,ledger,user_id,reset_ms,credited_total,updated_at)
                           VALUES (?,?,?,?,?,?)
                           ON CONFLICT(activity_date,ledger,user_id,reset_ms) DO UPDATE SET
                               credited_total=excluded.credited_total, updated_at=excluded.updated_at""",
                        (day, ledger, row.user_id, reset_ms, row.total_score, _iso(now)),
                    )
                    credited += 1
        return credited

    async def open_activity_dates(
        self, as_of: date, *, connection: Connection, since: date | None = None,
    ) -> list[date]:
        """Find current and tracked days whose final archive is still open."""
        async with connection.execute(
            """WITH open_days AS (
                SELECT :today AS activity_date
                UNION SELECT :yesterday
                UNION SELECT activity_date FROM activity_pending_closures
                    WHERE activity_date >= :since AND activity_date < :yesterday
            )
            SELECT pending.activity_date FROM open_days AS pending
            WHERE pending.activity_date >= :since AND NOT EXISTS (
                SELECT 1 FROM activity_settlements AS settled
                WHERE settled.activity_date = pending.activity_date
            )
            ORDER BY pending.activity_date""",
            {
                "today": as_of.isoformat(), "yesterday": (as_of - timedelta(days=1)).isoformat(),
                "since": since.isoformat() if since else "",
            },
        ) as cursor:
            return [date.fromisoformat(row["activity_date"]) for row in await cursor.fetchall()]

    async def open_ranking_scores(
        self, as_of: date, *, connection: Connection, since: date | None = None,
    ) -> list[tuple[str, int, int]]:
        """Project scores for current and tracked days until settlement takes over."""
        scores = []
        for day in await self.open_activity_dates(as_of, connection=connection, since=since):
            totals, _ = await self._activity_totals(day, connection=connection)
            for row in totals:
                if row.total_score > 0:
                    scores.append((day.isoformat(), row.user_id, row.total_score))
        return scores

    async def pending_closure_date(self, through: date) -> date | None:
        day = await self.database.fetchval(
            """SELECT activity_date FROM activity_pending_closures
               WHERE activity_date <= ? ORDER BY activity_date LIMIT 1""",
            (through.isoformat(),),
        )
        return None if day is None else date.fromisoformat(str(day))

    async def settle_day(self, activity_date: date, *, scheduled: bool = False) -> list[DailyActivity]:
        """Settle a local day once; repeated calls return the original immutable result."""
        day = activity_date.isoformat()
        async with self.database.transaction() as connection:
            settled_at = self._clock()
            settled_iso = _iso(settled_at)
            expected_day = settled_at.astimezone(self.timezone).date() - timedelta(days=1)
            already = await (
                await connection.execute(
                    "SELECT 1 FROM activity_settlements WHERE activity_date = ?", (day,)
                )
            ).fetchone()
            if activity_date > expected_day:
                raise ValueError(f"historic/future settlement is disabled; expected {expected_day.isoformat()}")
            if activity_date < expected_day and already is None:
                pending = scheduled and await (await connection.execute(
                    "SELECT 1 FROM activity_pending_closures WHERE activity_date = ?", (day,),
                )).fetchone()
                if not pending:
                    raise ValueError(f"historic/future settlement is disabled; expected {expected_day.isoformat()}")
            if scheduled and (already is None or activity_date == expected_day):
                await connection.execute(
                    "INSERT OR IGNORE INTO activity_pending_closures (activity_date) VALUES (?)", (day,),
                )
            if already is not None:
                rows = await (
                    await connection.execute(
                        "SELECT * FROM activity_daily WHERE activity_date = ? ORDER BY total_score DESC, user_id",
                        (day,),
                    )
                ).fetchall()
                return [self._daily_from_row(row) for row in rows]
            totals, score_epochs = await self._activity_totals(activity_date, connection=connection)
            wallet_totals, wallet_epochs = await self._activity_totals(activity_date, connection=connection, ledger="wallet")
            wallet_points = {row.user_id: row.total_score for row in wallet_totals}
            live_scores = await self._live_credit_totals(connection, day, "score")
            live_wallet = await self._live_credit_totals(connection, day, "wallet")
            results: list[DailyActivity] = []
            for row in totals:
                await connection.execute(
                    """
                    INSERT INTO activity_daily(
                        user_id, activity_date, text_score, voice_score, total_score,
                        text_messages, voice_seconds, settled_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row.user_id,
                        day,
                        row.text_score,
                        row.voice_score,
                        row.total_score,
                        row.text_messages,
                        row.voice_seconds,
                        settled_iso,
                    ),
                )
                score_award = row.total_score - live_scores.get((row.user_id, score_epochs[row.user_id]), 0)
                if score_award > 0:
                    await connection.execute(
                        """
                        INSERT INTO points_ledger(
                            entry_id, user_id, amount, reason, reference_type, reference_id, created_at
                        ) VALUES (?, ?, ?, 'daily_activity', 'activity_daily', ?, ?)
                        """,
                        (str(uuid.uuid4()), row.user_id, score_award, day, settled_iso),
                    )
                wallet_award = wallet_points[row.user_id] - live_wallet.get((row.user_id, wallet_epochs[row.user_id]), 0)
                if wallet_award > 0:
                    await connection.execute(
                        """
                        INSERT INTO wallet_ledger(
                            entry_id, user_id, amount, reason, reference_type, reference_id, created_at
                        ) VALUES (?, ?, ?, 'daily_activity', 'activity_daily', ?, ?)
                        """,
                        (str(uuid.uuid4()), row.user_id, wallet_award, day, settled_iso),
                    )
                results.append(
                    DailyActivity(**asdict(row), settled_at=settled_at)
                )
            await connection.execute(
                "INSERT INTO activity_settlements(activity_date, settled_at) VALUES (?, ?)",
                (day, settled_iso),
            )
            return results

    async def get_daily(self, user_id: int, activity_date: date) -> DailyActivity | None:
        row = await self.database.fetchone(
            "SELECT * FROM activity_daily WHERE user_id = ? AND activity_date = ?",
            (user_id, activity_date.isoformat()),
        )
        return None if row is None else self._daily_from_row(row)

    async def leaderboard(self, activity_date: date, *, limit: int = 10) -> list[DailyActivity]:
        if limit < 1 or limit > 100:
            raise ValueError("leaderboard limit must be between 1 and 100")
        rows = await self.database.fetchall(
            SCORE_ACTIVITY_RESET_CTES + f"""
            SELECT a.* FROM activity_daily a
            {SCORE_ACTIVITY_RESET_JOINS}
            WHERE a.activity_date = ? AND a.total_score > 0 AND {SCORE_ACTIVITY_AFTER_RESET}
            ORDER BY a.total_score DESC, a.voice_score DESC, a.text_score DESC, a.user_id
            LIMIT ?
            """,
            (activity_date.isoformat(), limit),
        )
        return [self._daily_from_row(row) for row in rows]

    async def rankings(
        self,
        *,
        period: Literal["7d", "30d", "all"],
        as_of: date,
        limit: int = 100,
    ) -> list[ActivityRanking]:
        """Return settled 7-day, 30-day, or all-time permanent-score rankings."""
        if limit < 1 or limit > 500:
            raise ValueError("ranking limit must be between 1 and 500")
        if period not in {"7d", "30d", "all"}:
            raise ValueError("period must be 7d, 30d or all")
        conditions = ["a.activity_date <= ?", SCORE_ACTIVITY_AFTER_RESET]
        parameters: list[object] = [as_of.isoformat()]
        if period != "all":
            days = 7 if period == "7d" else 30
            conditions.append("a.activity_date >= ?")
            parameters.append((as_of - timedelta(days=days - 1)).isoformat())
        since = as_of - timedelta(days=(7 if period == "7d" else 30) - 1) if period != "all" else None
        async with self.database.read_transaction() as connection:
            extras = await self.ranking_adjustments(as_of, connection=connection, since=since)
            rows = await (await connection.execute(
                SCORE_ACTIVITY_RESET_CTES + f"""
            , contributions AS (
                SELECT a.user_id,a.activity_date,a.total_score,a.text_score,a.voice_score FROM activity_daily a
                {SCORE_ACTIVITY_RESET_JOINS}
                WHERE {' AND '.join(conditions)}
                UNION ALL
                SELECT json_extract(p.value,'$[1]'),json_extract(p.value,'$[0]'),json_extract(p.value,'$[2]'),0,0
                FROM json_each(?) p
            )
            SELECT a.user_id,
                   SUM(a.total_score) AS total_score,
                   SUM(a.text_score) AS text_score,
                   SUM(a.voice_score) AS voice_score,
                   COUNT(DISTINCT CASE WHEN a.total_score > 0 THEN a.activity_date END) AS active_days
            FROM contributions a
            GROUP BY a.user_id
            HAVING SUM(a.total_score) > 0
            ORDER BY total_score DESC, voice_score DESC, text_score DESC, a.user_id
            LIMIT ?
            """,
                (*parameters, json.dumps(extras), limit),
            )).fetchall()
        return [
            ActivityRanking(
                user_id=int(row["user_id"]),
                total_score=int(row["total_score"]),
                text_score=int(row["text_score"]),
                voice_score=int(row["voice_score"]),
                active_days=int(row["active_days"]),
            )
            for row in rows
        ]

    async def ranking_adjustments(
        self, as_of: date, *, connection: Connection, since: date | None = None,
        open_scores: Sequence[tuple[str, int, int]] = (),
    ) -> list[tuple[str, int, int]]:
        settled = await (await connection.execute(SCORE_ACTIVITY_RESET_CTES + f"""
            SELECT a.activity_date,a.user_id FROM activity_daily a
            {SCORE_ACTIVITY_RESET_JOINS}
            WHERE a.total_score>0 AND {SCORE_ACTIVITY_AFTER_RESET}
        """)).fetchall()
        days = {(str(row["activity_date"]), int(row["user_id"])) for row in settled}
        days.update((day, user) for day, user, amount in open_scores if amount>0)
        return await ranking_adjustments(connection, as_of=as_of, since=since,
                                         timezone=self.timezone, reset_ctes=SCORE_ACTIVITY_RESET_CTES, activity_days=days)

    @staticmethod
    def _daily_from_row(row) -> DailyActivity:
        return DailyActivity(
            user_id=int(row["user_id"]),
            activity_date=date.fromisoformat(str(row["activity_date"])),
            text_score=int(row["text_score"]),
            voice_score=int(row["voice_score"]),
            total_score=int(row["total_score"]),
            text_messages=int(row["text_messages"]),
            voice_seconds=int(row["voice_seconds"]),
            settled_at=datetime.fromisoformat(str(row["settled_at"]).replace("Z", "+00:00")),
        )
