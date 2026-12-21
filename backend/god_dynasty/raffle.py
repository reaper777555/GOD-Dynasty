from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Mapping, Protocol, Sequence
from uuid import uuid4
from zoneinfo import ZoneInfo


class Database(Protocol):
    async def fetchone(self, sql: str, parameters: Sequence[Any] = ()) -> Any: ...

    def transaction(self, *, immediate: bool = True) -> Any: ...


class OutboxWriter(Protocol):
    async def enqueue(
        self,
        topic: str,
        aggregate_type: str,
        aggregate_id: str,
        payload: Mapping[str, Any],
        *,
        dedupe_key: str,
        connection: Any | None = None,
    ) -> str: ...


class RaffleError(RuntimeError):
    pass


class MemberNotEligible(RaffleError):
    pass


class ActivityNotSettled(RaffleError):
    pass


class ScoreTooLow(RaffleError):
    pass


class DrawDayError(RaffleError):
    pass


class DrawConflict(RaffleError):
    pass


class PrizeNotConfigured(RaffleError):
    pass


class NoEntrants(RaffleError):
    pass


class RaffleDisabled(RaffleError):
    pass


class RaffleClosed(RaffleError):
    pass


class DrawTimeError(RaffleError):
    pass


@dataclass(frozen=True, slots=True)
class RaffleTicket:
    ticket_id: str
    user_id: int
    activity_date: date
    week_start: date
    created_at: str

    @property
    def id(self) -> str:
        return self.ticket_id


@dataclass(frozen=True, slots=True)
class RaffleDraw:
    draw_id: str
    week_start: date
    draw_date: date
    winning_ticket_id: str | None
    winner_user_id: int | None
    ticket_count: int
    prize_title: str
    prize_amount: int
    state: str
    drawn_at: str


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | str) -> str:
    if isinstance(value, str):
        return value
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _value(row: Any, key: str, index: int) -> Any:
    if isinstance(row, Mapping):
        return row[key]
    try:
        return row[key]
    except (IndexError, KeyError, TypeError):
        return row[index]


def _ticket(row: Any) -> RaffleTicket:
    week_start = date.fromisoformat(str(_value(row, "week_key", 3)))
    return RaffleTicket(
        ticket_id=str(_value(row, "ticket_id", 0)),
        user_id=int(_value(row, "user_id", 1)),
        activity_date=date.fromisoformat(str(_value(row, "activity_date", 2))),
        week_start=week_start,
        created_at=str(_value(row, "created_at", 4)),
    )


def _draw(row: Any) -> RaffleDraw:
    week_start = date.fromisoformat(str(_value(row, "week_key", 1)))
    winner = _value(row, "winner_user_id", 2)
    return RaffleDraw(
        draw_id=str(_value(row, "draw_id", 0)),
        week_start=week_start,
        draw_date=week_start + timedelta(days=6),
        winner_user_id=None if winner is None else int(winner),
        winning_ticket_id=_value(row, "winning_ticket_id", 3),
        prize_title=str(_value(row, "prize_title", 4)),
        prize_amount=int(_value(row, "prize_amount", 5)),
        ticket_count=int(_value(row, "ticket_count", 6)),
        state="no_entries" if winner is None else "drawn",
        drawn_at=str(_value(row, "drawn_at", 7)),
    )


@dataclass(frozen=True, slots=True)
class RaffleWeekConfig:
    week_start: date
    draw_date: date
    prize_title: str
    prize_amount: int
    enabled: bool
    updated_by: int
    updated_at: str


def _week_config(row: Any) -> RaffleWeekConfig:
    return RaffleWeekConfig(
        week_start=date.fromisoformat(str(_value(row, "week_key", 0))),
        draw_date=date.fromisoformat(str(_value(row, "draw_date", 1))),
        prize_title=str(_value(row, "prize_title", 2)),
        prize_amount=int(_value(row, "prize_amount", 3)),
        enabled=bool(_value(row, "enabled", 4)),
        updated_by=int(_value(row, "updated_by", 5)),
        updated_at=str(_value(row, "updated_at", 6)),
    )


class RaffleService:
    """One earned ticket per eligible member/day and one Sunday draw/week."""

    def __init__(
        self,
        database: Database,
        outbox: OutboxWriter,
        *,
        score_threshold: int = 10,
        timezone: str = "Europe/Moscow",
        rng: random.Random | None = None,
        clock: Any = _utc_now,
    ) -> None:
        if score_threshold <= 0:
            raise ValueError("score_threshold must be positive")
        self._db = database
        self._outbox = outbox
        self._threshold = score_threshold
        self._timezone = ZoneInfo(timezone)
        self._rng = rng or random.SystemRandom()
        self._clock = clock

    async def issue_daily_ticket(
        self,
        user_id: int,
        activity_date: date,
        *,
        eligible: bool,
    ) -> RaffleTicket:
        if not eligible:
            raise MemberNotEligible("member role is required for a raffle ticket")
        if int(user_id) <= 0:
            raise ValueError("user_id must be positive")

        day = activity_date.isoformat()
        week_start = activity_date - timedelta(days=activity_date.weekday())
        async with self._db.transaction() as connection:
            existing = await self._fetchone_conn(
                connection,
                "SELECT * FROM raffle_tickets WHERE user_id = ? AND activity_date = ?",
                (user_id, day),
            )
            if existing is not None:
                return _ticket(existing)
            drawn = await self._fetchone_conn(
                connection,
                "SELECT 1 FROM raffle_draws WHERE week_key = ?",
                (week_start.isoformat(),),
            )
            if drawn is not None:
                raise RaffleClosed("raffle week has already been drawn")

            score_row = await self._fetchone_conn(
                connection,
                """
                SELECT total_score, settled_at
                FROM activity_daily
                WHERE user_id = ? AND activity_date = ?
                """,
                (user_id, day),
            )
            if score_row is None or _value(score_row, "settled_at", 1) is None:
                raise ActivityNotSettled("daily activity has not been settled")
            if int(_value(score_row, "total_score", 0)) < self._threshold:
                raise ScoreTooLow(f"daily score must be at least {self._threshold}")

            ticket_id = str(uuid4())
            await connection.execute(
                """
                INSERT INTO raffle_tickets(ticket_id, user_id, activity_date, week_key, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ticket_id, user_id, day, week_start.isoformat(), _iso(self._clock())),
            )
            row = await self._fetchone_conn(
                connection,
                "SELECT * FROM raffle_tickets WHERE ticket_id = ?",
                (ticket_id,),
            )
        assert row is not None
        return _ticket(row)

    async def configure_week(
        self,
        draw_date: date,
        *,
        prize_title: str,
        prize_amount: int,
        enabled: bool,
        updated_by: int,
        connection: Any | None = None,
    ) -> RaffleWeekConfig:
        if draw_date.weekday() != 6:
            raise DrawDayError("raffle draw date must be Sunday")
        if updated_by <= 0:
            raise ValueError("raffle configuration actor must be positive")
        clean_title = prize_title.strip()
        if prize_amount < 0:
            raise ValueError("prize_amount cannot be negative")
        if enabled and (not clean_title or prize_amount <= 0):
            raise PrizeNotConfigured("enabled raffle requires a title and positive prize")
        if connection is None:
            async with self._db.transaction() as owned_connection:
                return await self.configure_week(
                    draw_date,
                    prize_title=prize_title,
                    prize_amount=prize_amount,
                    enabled=enabled,
                    updated_by=updated_by,
                    connection=owned_connection,
                )
        week_key = (draw_date - timedelta(days=6)).isoformat()
        now = _iso(self._clock())
        drawn = await self._fetchone_conn(
            connection, "SELECT 1 FROM raffle_draws WHERE week_key = ?", (week_key,)
        )
        if drawn is not None:
            raise DrawConflict("drawn raffle configuration is immutable")
        await connection.execute(
            """
            INSERT INTO raffle_weeks(
                week_key, draw_date, prize_title, prize_amount, enabled, updated_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(week_key) DO UPDATE SET
                draw_date = excluded.draw_date,
                prize_title = excluded.prize_title,
                prize_amount = excluded.prize_amount,
                enabled = excluded.enabled,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (week_key, draw_date.isoformat(), clean_title, prize_amount, int(enabled), updated_by, now),
        )
        row = await self._fetchone_conn(
            connection, "SELECT * FROM raffle_weeks WHERE week_key = ?", (week_key,)
        )
        assert row is not None
        return _week_config(row)

    async def get_week_config(self, week_start: date) -> RaffleWeekConfig | None:
        row = await self._db.fetchone(
            "SELECT * FROM raffle_weeks WHERE week_key = ?", (week_start.isoformat(),)
        )
        return None if row is None else _week_config(row)

    async def draw_sunday(
        self,
        draw_date: date,
        *,
        prize_amount: int | None = None,
    ) -> RaffleDraw:
        if draw_date.weekday() != 6:
            raise DrawDayError("raffle can only be drawn on Sunday")
        week_start = draw_date - timedelta(days=6)
        week_key = week_start.isoformat()

        async with self._db.transaction() as connection:
            existing = await self._fetchone_conn(
                connection,
                "SELECT * FROM raffle_draws WHERE week_key = ?",
                (week_key,),
            )
            if existing is not None:
                draw = _draw(existing)
                if prize_amount is not None and draw.prize_amount != prize_amount:
                    raise DrawConflict("this week was already drawn with another prize")
                return draw
            now = self._clock()
            if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
                raise DrawTimeError("raffle draw clock must be a timezone-aware datetime")
            local_now = now.astimezone(self._timezone)
            if local_now.date() != draw_date or (local_now.hour, local_now.minute) < (21, 0):
                raise DrawTimeError("raffle draw opens Sunday at 21:00 local time")

            config_row = await self._fetchone_conn(
                connection, "SELECT * FROM raffle_weeks WHERE week_key = ?", (week_key,)
            )
            if config_row is None or not bool(_value(config_row, "enabled", 4)):
                raise RaffleDisabled("raffle is disabled until staff configures a prize")
            config = _week_config(config_row)
            if not config.prize_title or config.prize_amount <= 0:
                raise PrizeNotConfigured("a positive raffle prize must be configured")
            if prize_amount is not None and prize_amount != config.prize_amount:
                raise DrawConflict("requested prize differs from persisted raffle configuration")
            prize_amount = config.prize_amount

            rows = await (
                await connection.execute(
                    "SELECT * FROM raffle_tickets WHERE week_key = ? ORDER BY ticket_id",
                    (week_key,),
                )
            ).fetchall()
            if not rows:
                raise NoEntrants("raffle has no entrants for this week")
            winning_ticket = _ticket(rows[self._rng.randrange(len(rows))])
            draw_id = str(uuid4())
            drawn_at = _iso(self._clock())
            await connection.execute(
                """
                INSERT INTO raffle_draws(
                    draw_id, week_key, winner_user_id, winning_ticket_id,
                    prize_title, prize_amount, ticket_count, drawn_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draw_id,
                    week_key,
                    winning_ticket.user_id,
                    winning_ticket.ticket_id,
                    config.prize_title,
                    prize_amount,
                    len(rows),
                    drawn_at,
                ),
            )

            await connection.execute(
                """
                INSERT INTO wallet_ledger(
                    entry_id, user_id, amount, reason, reference_type, reference_id, created_at
                ) VALUES (?, ?, ?, 'raffle_prize', 'raffle_draw', ?, ?)
                """,
                (
                    str(uuid4()),
                    winning_ticket.user_id,
                    prize_amount,
                    week_key,
                    drawn_at,
                ),
            )

            payload = {
                "week_start": week_key,
                "draw_date": draw_date.isoformat(),
                "winner_user_id": winning_ticket.user_id,
                "winning_ticket_id": winning_ticket.ticket_id,
                "ticket_count": len(rows),
                "prize_amount": prize_amount,
                "prize_title": config.prize_title,
                "state": "drawn",
            }
            await self._outbox.enqueue(
                "raffle.drawn",
                "raffle_draw",
                week_key,
                payload,
                dedupe_key=f"raffle-draw:{week_key}",
                connection=connection,
            )
            row = await self._fetchone_conn(
                connection, "SELECT * FROM raffle_draws WHERE draw_id = ?", (draw_id,)
            )
        assert row is not None
        return _draw(row)

    async def get_draw(self, week_start: date) -> RaffleDraw | None:
        row = await self._db.fetchone(
            "SELECT * FROM raffle_draws WHERE week_key = ?", (week_start.isoformat(),)
        )
        return None if row is None else _draw(row)

    @staticmethod
    async def _fetchone_conn(
        connection: Any, sql: str, parameters: Sequence[Any]
    ) -> Any:
        return await (await connection.execute(sql, parameters)).fetchone()


__all__ = [
    "ActivityNotSettled",
    "DrawConflict",
    "DrawDayError",
    "DrawTimeError",
    "MemberNotEligible",
    "NoEntrants",
    "PrizeNotConfigured",
    "RaffleDraw",
    "RaffleDisabled",
    "RaffleClosed",
    "RaffleService",
    "RaffleTicket",
    "RaffleWeekConfig",
    "ScoreTooLow",
]
