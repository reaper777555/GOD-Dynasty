from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from statistics import median
from typing import TYPE_CHECKING, Any

from .applications import ACTIVE_STATUSES, ApplicationStatus
from .db import Database

if TYPE_CHECKING:
    from .activity import ActivityService
    from .event_timeline import EventTimeline
    from .family_reports import FamilyReports


_PANEL_KEY = "operations.dashboard.message"
_QUEUE_AGE = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class QueueSummary:
    counts: Mapping[str, int]
    new_older_than_day: int

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def count(self, status: ApplicationStatus) -> int:
        return self.counts.get(status.value, 0)


@dataclass(frozen=True, slots=True)
class ActivityOverview:
    day: date
    members: int | None
    messages: int | None
    voice_seconds: int | None


@dataclass(frozen=True, slots=True)
class FirstReview:
    start: date
    end: date
    submitted: int
    claimed: int
    median_minutes: int | None


@dataclass(frozen=True, slots=True)
class OperationsReport:
    day: date
    today_queue: QueueSummary
    primary: Mapping[str, Any]
    previous: Mapping[str, Any]
    first_review: FirstReview

    def daily_totals(self) -> dict[str, tuple[int | None, int | None]]:
        def metric(snapshot: Mapping[str, Any], field: str) -> int | None:
            value = snapshot.get(field)
            return value if type(value) is int else None

        return {
            key: (metric(self.primary, field), metric(self.previous, field))
            for key, field in (("F2", "accepted"), ("F3", "messages"),
                               ("F4", "voice_seconds"), ("F5", "active_members"))
        }

    def priority_facts(self) -> dict[str, tuple[int, ...]]:
        review = self.first_review
        values = {
            "F1": (self.today_queue.total, self.today_queue.count(ApplicationStatus.NEW),
                   self.today_queue.new_older_than_day),
            "F6": (review.claimed, review.submitted, review.median_minutes),
        }
        for key, (recent, earlier) in self.daily_totals().items():
            if recent is not None and earlier is not None:
                values[key] = (recent, earlier)
        return {key: metrics for key, metrics in sorted(values.items()) if None not in metrics}


class OperationsService:
    def __init__(
        self,
        database: Database,
        *,
        guild_id: int,
        activity: ActivityService,
        reports: FamilyReports,
        timeline: EventTimeline | None = None,
    ) -> None:
        self.database = database
        self.guild_id = guild_id
        self.activity = activity
        self.reports = reports
        self.timeline = timeline
        self.timezone = reports.timezone

    async def queue(self, now: datetime) -> QueueSummary:
        rows = await self.database.fetchall(
            """
            SELECT status, count(*) AS total,
                   sum(CASE WHEN status='new' AND julianday(submitted_at) < julianday(?) THEN 1 ELSE 0 END) AS old
            FROM applications
            WHERE status IN (SELECT value FROM json_each(?))
            GROUP BY status
            """,
            ((now - _QUEUE_AGE).isoformat(), json.dumps(sorted(ACTIVE_STATUSES))),
        )
        return QueueSummary(
            {str(row["status"]): int(row["total"]) for row in rows},
            sum(int(row["old"]) for row in rows),
        )

    async def next_applications(self, *, limit: int = 8) -> list[Mapping[str, Any]]:
        rows = await self.database.fetchall(
            """
            SELECT application_id, status, submitted_at, reviewer_user_id
            FROM applications WHERE status IN (SELECT value FROM json_each(?))
            ORDER BY CASE status WHEN 'new' THEN 0 ELSE 1 END, submitted_at, application_id
            LIMIT ?
            """,
            (json.dumps(sorted(ACTIVE_STATUSES)), limit),
        )
        return [dict(row) for row in rows]

    async def activity_today(self, now: datetime) -> ActivityOverview:
        day = now.astimezone(self.timezone).date()
        totals = await self.reports.daily_activity(day, self.activity)
        return ActivityOverview(day, totals["active_members"], totals["messages"], totals["voice_seconds"])

    async def _first_review(self, end: date) -> FirstReview:
        start = end - timedelta(days=7)
        period_start = self.reports.day_start(start).astimezone(UTC).isoformat()
        period_end = self.reports.day_start(end).astimezone(UTC).isoformat()
        rows = await self.database.fetchall(
            """
            SELECT (
                SELECT (min(julianday(e.created_at)) - julianday(a.submitted_at)) * 1440
                FROM application_events e
                WHERE e.application_id = a.application_id AND e.event_type = 'claimed'
                    AND julianday(e.created_at) >= julianday(a.submitted_at)
                    AND julianday(e.created_at) < julianday(?)
            ) AS delay_minutes
            FROM applications a
            WHERE julianday(a.submitted_at) >= julianday(?) AND julianday(a.submitted_at) < julianday(?)
            """,
            (period_end, period_start, period_end),
        )
        delays = [float(row["delay_minutes"]) for row in rows if row["delay_minutes"] is not None]
        return FirstReview(start, end - timedelta(days=1), len(rows), len(delays), round(median(delays)) if delays else None)

    async def report(self, now: datetime) -> OperationsReport:
        today = now.astimezone(self.timezone).date()
        queue, primary, previous, first_review = await asyncio.gather(
            self.queue(now), self.reports.daily_preview(today, self.activity),
            self.reports.daily_preview(today - timedelta(days=1), self.activity), self._first_review(today),
        )
        return OperationsReport(today - timedelta(days=1), queue, primary, previous, first_review)

    async def recent_journal(self, *, limit: int = 6) -> list[Mapping[str, Any]]:
        if self.timeline is not None:
            return await self.timeline.recent(self.guild_id, limit=limit)
        rows = await self.database.fetchall(
            "SELECT action, created_at, target_type, target_id FROM web_audit_events "
            "ORDER BY created_at DESC,event_id DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in rows]

    async def panel_message_id(self, channel_id: int) -> int | None:
        value = await self.database.fetchval("SELECT value_json FROM service_settings WHERE setting_key=?", (_PANEL_KEY,))
        if not value:
            return None
        try:
            stored = json.loads(value)
        except (TypeError, ValueError):
            return None
        if not isinstance(stored, dict) or stored.get("channel_id") != channel_id:
            return None
        message_id = stored.get("message_id")
        return message_id if isinstance(message_id, int) and message_id > 0 else None

    async def remember_panel(self, channel_id: int, message_id: int, observed_at: datetime) -> None:
        await self.database.execute(
            """
            INSERT INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES(?,?,0,?)
            ON CONFLICT(setting_key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
            """,
            (_PANEL_KEY, json.dumps({"channel_id": channel_id, "message_id": message_id}), observed_at.isoformat()),
        )
