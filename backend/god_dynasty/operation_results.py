"""Score family operations and record separately confirmed in-game prizes."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from .capture_results import _read_results
from .db import Database
from .gatherings import Gatherings
from .family_operations import PRIZE_SLOTS, operation_voice_seconds
from .gathering_voice_attendance import VOICE_ATTENDANCE_MINIMUM, VOICE_ATTENDANCE_WINDOW
from .majestic_captures import STALE_AFTER, read_capture_history_gaps


REVIEW_LIMITS = {
    "challenge_evenings": 2, "duo": 1, "frame": 1, "market": 1, "site": 1,
    "market_merit": 100, "site_merit": 100,
}
REVIEW_FLAGS = frozenset({"duo", "frame", "market", "site"})
FINALIZATION_DELAY_SECONDS = 120
_MOSCOW = ZoneInfo("Europe/Moscow")

# The result is authoritative as soon as the collector stores it. The optional card only adds context.
_CAPTURE_RESULTS_SQL = """
    SELECT COALESCE(g.id,'majestic-capture-' || d.match_id) AS id,g.id AS gathering_id,d.match_id,
           d.capture_direction,d.discord_channel_id,d.discord_message_id,r.observed_at,
           COALESCE(r.desired_json,d.result_json) AS result_json
    FROM family_capture_result_deliveries d
    LEFT JOIN family_capture_result_revisions r USING (guild_id,match_id)
    LEFT JOIN family_gathering_capture_links l USING (guild_id,match_id)
    LEFT JOIN family_gatherings g ON g.id=l.gathering_id AND g.guild_id=l.guild_id
        AND g.template_key='capture' AND g.status='saved'
    WHERE d.guild_id=:guild
"""
_CONFIRMED_CAPTURE_CTE = f"""
    capture_results AS ({_CAPTURE_RESULTS_SQL}), confirmed_captures AS (
        SELECT *,unixepoch(json_extract(result_json,'$.played_at')) AS attended_at FROM capture_results
        WHERE json_extract(result_json,'$.match_id')=match_id
          AND unixepoch(json_extract(result_json,'$.played_at'))>=:starts
          AND unixepoch(json_extract(result_json,'$.played_at'))<:cutoff
          AND unixepoch(json_extract(result_json,'$.finished_at'))
              BETWEEN unixepoch(json_extract(result_json,'$.played_at')) AND :now
          AND json_type(result_json,'$.player_static_ids')='array'
    )
"""


@dataclass(frozen=True, slots=True)
class _AttendanceEvidence:
    source: str
    attended_at: int
    box_loading: bool = False

    @property
    def day(self) -> str:
        return datetime.fromtimestamp(self.attended_at, _MOSCOW).date().isoformat()


class OperationResultError(ValueError):
    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _iso(timestamp: int | None) -> str | None:
    return datetime.fromtimestamp(timestamp, UTC).isoformat() if timestamp is not None else None


def _standings_key(row: Mapping[str, Any]) -> tuple[int, int, str, int]:
    return -row["score"], -row["gatherings"], row["submitted_at"] or "~", int(row["user_id"])


def _qualification_issues(*, submitted: bool, reviewed: bool, gatherings: int, approved_evidence: bool) -> list[str]:
    issues = ["confirmed_gathering_missing"] if gatherings < 1 else []
    if not submitted:
        issues.append("submission_missing")
    elif not approved_evidence:
        issues.append("evidence_not_approved" if reviewed else "submission_awaiting_review")
    return issues


def member_qualification_issues(operation: Mapping[str, Any], row: Mapping[str, Any]) -> list[str]:
    if operation["state"] == "cancelled":
        return ["operation_cancelled"]
    if operation["state"] == "scheduled":
        return ["operation_not_started"]
    if row["qualified"]:
        return []
    issues = _qualification_issues(
        submitted=row["ticket_id"] is not None, reviewed=row["reviewed"], gatherings=row["gatherings"],
        approved_evidence=bool(row["market"] or row["site"]),
    )
    if operation["state"] == "finalized" and not issues:
        # Finalization can disqualify an otherwise qualifying row using the confirmed family-role roster.
        return ["family_role_not_confirmed_at_finalization"]
    return issues


def _review_values(previous: Mapping[str, Any] | None, changes: Mapping[str, Any]) -> dict[str, int]:
    if not changes or changes.keys() - REVIEW_LIMITS.keys():
        raise OperationResultError("Проверьте поля проверки заданий.")
    result = {key: int(previous[key]) if previous is not None else 0 for key in REVIEW_LIMITS}
    for key, raw in changes.items():
        value = int(raw) if key in REVIEW_FLAGS and type(raw) is bool else raw
        if type(value) is not int or not 0 <= value <= REVIEW_LIMITS[key]:
            raise OperationResultError("Значение проверки задания вне допустимого диапазона.")
        result[key] = value
    for key in ("market", "site"):
        if result[key] == 0:
            result[f"{key}_merit"] = 0
    return result


def _winner_payload(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "slot": row["slot"], "user_id": str(row["user_id"]), "amount": row["amount"],
        "paid_at": _iso(row["paid_at"]), "paid_by": str(row["paid_by"]) if row["paid_by"] is not None else None,
    }


def _capture_static_ids(value: object) -> frozenset[int]:
    if not isinstance(value, list):
        return frozenset()
    return frozenset(item for item in value if type(item) is int and item > 0)


def _attendance_owner_at(
    current_user_id: int | None, attended_at: int, transfers: Sequence[aiosqlite.Row],
) -> int | None:
    if current_user_id is None:
        # A later transfer proves the account on its old side even after the current binding is gone.
        return next((row["old_user_id"] for row in reversed(transfers) if row["confirmed_at"] >= attended_at), None)
    owner = current_user_id
    for row in transfers:
        if row["confirmed_at"] >= attended_at and row["new_user_id"] == owner:
            owner = row["old_user_id"]
    return owner


class OperationResults:
    def __init__(
        self, database: Database, guild_id: int, *, clock: Callable[[], float] = time.time,
        capture_archive: Path | None = None, capture_publish_from: datetime | None = None,
        marathon_channel_id: int | None = None,
    ) -> None:
        self.database = database
        self.guild_id = guild_id
        self._clock = clock
        self._gatherings = Gatherings(database, guild_id)
        self._capture_archive = capture_archive
        self._capture_publish_from = capture_publish_from
        self._marathon_channel_id = marathon_channel_id

    @staticmethod
    async def _operation(connection: aiosqlite.Connection, operation_id: str) -> aiosqlite.Row:
        async with connection.execute("SELECT * FROM family_operations WHERE id=?", (operation_id,)) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise OperationResultError("Мероприятие не найдено.", status=404)
        return row

    async def _transfer_history(
        self, connection: aiosqlite.Connection, since: int,
    ) -> dict[str, list[aiosqlite.Row]]:
        transfers: dict[str, list[aiosqlite.Row]] = {}
        for row in await connection.execute_fetchall(
            """SELECT static_id,old_user_id,new_user_id,confirmed_at FROM member_identity_transfer_claims
               WHERE guild_id=? AND confirmed_at>=? ORDER BY confirmed_at DESC,created_at DESC,application_id DESC""",
            (self.guild_id, since),
        ):
            transfers.setdefault(row["static_id"], []).append(row)
        return transfers

    async def _attendance_sources(
        self, connection: aiosqlite.Connection, *, channels: list[int], starts_at: int, cutoff: int, now: int,
        viewer_id: int | None = None,
    ) -> dict[int, dict[str, _AttendanceEvidence]]:
        if cutoff <= starts_at:
            return {}
        async with connection.execute(
            f"""WITH {_CONFIRMED_CAPTURE_CTE}, voice_windows AS (
                    SELECT g.*, min(:cutoff,g.voice_ended_at) AS evidence_end
                    FROM family_gathering_operation_voice_windows g
                    WHERE g.guild_id=:guild AND g.scheduled_at>=:starts AND g.scheduled_at<:cutoff
                      AND min(:cutoff,g.voice_ended_at)>=g.voice_started_at+:voice_minimum
                ), sampled AS (
                    SELECT e.id,e.scheduled_at,e.voice_started_at,e.evidence_end,a.user_id,a.seconds,
                           a.observed_at,a.observed_intervals_json
                    FROM voice_windows e JOIN family_gathering_voice_attendance a
                        ON a.gathering_id=e.id AND a.starts_at=e.starts_at AND a.channel_id=e.route_channel_id
                       AND a.routing_revision=e.routing_revision
                    WHERE (:viewer IS NULL OR a.user_id=:viewer)
                ), voice_intervals AS (
                    SELECT e.id,e.scheduled_at,s.user_id,max(e.voice_started_at,s.started_at) AS overlap_start,
                           min(e.evidence_end,s.ended_at) AS overlap_end
                    FROM voice_windows e JOIN voice_activity_segments s
                      ON s.started_at<e.evidence_end AND s.ended_at>e.voice_started_at
                    WHERE (:viewer IS NULL OR s.user_id=:viewer)
                    UNION ALL
                    SELECT e.id,e.scheduled_at,e.user_id,max(e.voice_started_at,json_extract(i.value,'$[0]')),
                           min(e.evidence_end,json_extract(i.value,'$[1]'))
                    FROM sampled e JOIN json_each(e.observed_intervals_json) i
                    WHERE json_extract(i.value,'$[0]')<e.evidence_end AND json_extract(i.value,'$[1]')>e.voice_started_at
                ), voice_union AS (
                    SELECT *,max(overlap_end) OVER (
                        PARTITION BY id,user_id ORDER BY overlap_start,overlap_end
                        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                    ) AS previous_end
                    FROM voice_intervals
                )
                SELECT g.id,p.static_id,p.canonical_static_id,NULL AS user_id,unixepoch(g.starts_at) AS attended_at,
                       CASE WHEN p.attendance='absent' THEN 'absent' ELSE 'manual' END AS source,
                       g.template_activity IS NOT NULL AS box_loading
                FROM family_gatherings g JOIN family_gathering_participants p ON p.gathering_id=g.id
                LEFT JOIN family_gathering_publications publication ON publication.gathering_id=g.id
                WHERE g.guild_id=:guild AND g.status='saved' AND g.template_key IS NOT 'capture'
                  AND p.attendance IN ('attended','absent')
                  AND unixepoch(g.starts_at)>=:starts AND unixepoch(g.starts_at)<:cutoff
                  AND (g.voice_channel_id IN (SELECT value FROM json_each(:channels))
                       OR publication.discord_message_id IS NOT NULL OR g.template_activity='box_loading')
                  AND (g.template_activity IS NULL OR p.attendance_actor_user_id>0)
                UNION ALL
                SELECT c.id,CAST(player.atom AS TEXT),NULL,NULL,c.attended_at,'capture',0
                FROM confirmed_captures c JOIN json_each(c.result_json, '$.player_static_ids') player
                WHERE player.type='integer' AND player.atom>0
                UNION ALL
                SELECT id,NULL,NULL,user_id,scheduled_at,'voice',0 FROM voice_union
                GROUP BY id,user_id,scheduled_at
                HAVING sum(max(0,overlap_end-max(overlap_start,COALESCE(previous_end,overlap_start))))>=:voice_minimum
                UNION ALL
                SELECT id,NULL,NULL,user_id,scheduled_at,'voice',0
                FROM sampled WHERE seconds>=:voice_minimum AND observed_at<=evidence_end""",
            {
                "guild": self.guild_id, "starts": starts_at, "cutoff": cutoff, "now": now,
                "channels": json.dumps([str(channel) for channel in channels]),
                "viewer": viewer_id,
                "voice_minimum": VOICE_ATTENDANCE_MINIMUM,
            },
        ) as cursor:
            attended = await cursor.fetchall()
        if not attended:
            return {}
        bindings = await self._gatherings._bindings(connection)
        transfers = await self._transfer_history(connection, starts_at)
        by_user: dict[int, dict[str, _AttendanceEvidence]] = {}
        explicitly_absent: set[tuple[int, str]] = set()
        priority = {"voice": 0, "manual": 1, "capture": 2}
        for row in attended:
            user_id = row["user_id"]
            source = row["source"]
            if user_id is None:
                static_id = row["static_id"]
                binding = bindings.get(static_id)
                if binding is None and source != "capture":
                    continue
                if binding is not None and row["canonical_static_id"] not in (None, binding["primary_static_id"]):
                    continue
                user_id = _attendance_owner_at(
                    int(binding["user_id"]) if binding is not None else None,
                    row["attended_at"], transfers.get(static_id, ()),
                )
                if user_id is None:
                    continue
            if viewer_id is not None and user_id != viewer_id:
                continue
            event_id = row["id"]
            if source == "absent":
                explicitly_absent.add((user_id, event_id))
                continue
            items = by_user.setdefault(user_id, {})
            previous = items.get(event_id)
            if previous is None or priority[source] > priority[previous.source]:
                items[event_id] = _AttendanceEvidence(source, row["attended_at"], bool(row["box_loading"]))
        for user_id, event_id in explicitly_absent:
            previous = by_user.get(user_id, {}).get(event_id)
            if previous is not None and previous.source == "voice":
                del by_user[user_id][event_id]
        return {user_id: items for user_id, items in by_user.items() if items}

    async def unlinked_capture_attendance(self, operation_id: str) -> list[dict[str, Any]]:
        async with self.database.read_transaction() as connection:
            operation = await self._operation(connection, operation_id)
            if operation["state"] != "published":
                return []
            now = int(self._clock())
            rows = await connection.execute_fetchall(
                f"""WITH {_CONFIRMED_CAPTURE_CTE}
                   SELECT DISTINCT c.match_id,c.attended_at,c.discord_channel_id,c.discord_message_id,
                          json_extract(c.result_json,'$.opponent') AS opponent,player.atom AS static_id
                   FROM confirmed_captures c JOIN json_each(c.result_json,'$.player_static_ids') player
                   WHERE player.type='integer' AND player.atom>0
                   ORDER BY c.attended_at DESC,c.match_id,player.atom""",
                {"guild": self.guild_id, "starts": operation["starts_at"],
                 "cutoff": min(now, operation["ends_at"]), "now": now},
            )
            if not rows:
                return []
            bindings = await self._gatherings._bindings(connection)
            transfers = await self._transfer_history(connection, operation["starts_at"])

        matches: dict[int, dict[str, Any]] = {}
        for row in rows:
            static_id = str(row["static_id"])
            if static_id in bindings or _attendance_owner_at(None, row["attended_at"], transfers.get(static_id, ())) is not None:
                continue
            channel, message = row["discord_channel_id"], row["discord_message_id"]
            match = matches.setdefault(row["match_id"], {
                "match_id": row["match_id"], "starts_at": _iso(row["attended_at"]),
                "opponent": row["opponent"], "static_ids": [],
                "discord_url": f"https://discord.com/channels/{self.guild_id}/{channel}/{message}"
                if channel and str(channel).isdigit() and message and str(message).isdigit() else None,
            })
            match["static_ids"].append(static_id)
        return list(matches.values())

    @staticmethod
    def _box_days(operation: aiosqlite.Row, attendance: Mapping[str, _AttendanceEvidence]) -> set[str]:
        if not operation["box_loading_points_per_day"]:
            return set()
        enabled_at = operation["box_loading_enabled_at"] or operation["starts_at"]
        return {item.day for item in attendance.values() if item.box_loading and item.attended_at >= enabled_at}

    async def _progress_events(
        self, connection: aiosqlite.Connection, operation: aiosqlite.Row, channels: list[int],
        *, confirmed_ids: set[str],
    ) -> list[aiosqlite.Row]:
        return await connection.execute_fetchall(
            f"""WITH capture_results AS ({_CAPTURE_RESULTS_SQL})
               SELECT g.id,g.title,g.starts_at,g.status,g.template_activity,g.voice_channel_id,
                      p.discord_message_id,p.discord_channel_id,v.name AS voice_name,g.id AS gathering_id
               FROM family_gatherings g LEFT JOIN family_gathering_publications p ON p.gathering_id=g.id
               LEFT JOIN family_gathering_channels v ON v.guild_id=g.guild_id AND v.kind='voice'
                   AND v.channel_id=g.voice_channel_id
               WHERE g.guild_id=:guild AND (
                    (unixepoch(g.starts_at)>=:starts AND unixepoch(g.starts_at)<:ends
                     AND (p.discord_message_id IS NOT NULL OR g.voice_channel_id IN (SELECT value FROM json_each(:channels))
                          OR g.template_activity='box_loading'))
                    OR g.id IN (SELECT value FROM json_each(:confirmed))
               )
               UNION ALL
               SELECT id,CASE capture_direction WHEN 'attack' THEN 'Атака' WHEN 'defense' THEN 'Оборона' ELSE 'Капт' END
                        || COALESCE(' · ' || NULLIF(json_extract(result_json,'$.opponent'),''),''),
                      json_extract(result_json,'$.played_at'),'saved',NULL,NULL,discord_message_id,discord_channel_id,NULL,NULL
               FROM capture_results
               WHERE gathering_id IS NULL AND id IN (SELECT value FROM json_each(:confirmed))""",
            {
                "guild": self.guild_id, "starts": operation["starts_at"], "ends": operation["ends_at"],
                "channels": json.dumps([str(channel) for channel in channels]), "confirmed": json.dumps(sorted(confirmed_ids)),
            },
        )

    def _gathering_progress(
        self, operation: aiosqlite.Row, events: list[aiosqlite.Row],
        attendance: Mapping[str, _AttendanceEvidence], now: int,
    ) -> list[dict[str, Any]]:
        ordered = sorted(attendance, key=lambda event_id: (attendance[event_id].attended_at, event_id))
        regular = [event_id for event_id in ordered if not attendance[event_id].box_loading]
        counted = dict.fromkeys(regular[:3], 10)
        box_days = self._box_days(operation, attendance)
        enabled_at = operation["box_loading_enabled_at"] or operation["starts_at"]
        for event_id in ordered:
            item = attendance[event_id]
            if item.box_loading and item.attended_at >= enabled_at and item.day in box_days:
                counted[event_id] = operation["box_loading_points_per_day"]
                box_days.remove(item.day)

        receipts = []
        for event in events:
            item = attendance.get(event["id"])
            if item is None and event["starts_at"] is None:
                continue
            start = item.attended_at if item is not None else int(datetime.fromisoformat(event["starts_at"]).timestamp())
            box_loading = event["template_activity"] == "box_loading"
            if box_loading and (not operation["box_loading_points_per_day"] or start < enabled_at):
                continue
            points = counted.get(event["id"], 0)
            if item is not None:
                status = "confirmed" if points else "limit_reached"
            elif start > now or (now < operation["ends_at"] and event["status"] == "active"
                                 and now < start + VOICE_ATTENDANCE_WINDOW):
                status = "pending"
            else:
                status = "not_confirmed"
            channel, message = event["discord_channel_id"], event["discord_message_id"]
            voice_channel = event["voice_channel_id"]
            receipts.append({
                "id": event["id"], "title": event["title"], "starts_at": _iso(start),
                "gathering_id": event["gathering_id"],
                "status": status, "points": points, "source": item.source if item is not None else None,
                "kind": "box_loading" if box_loading else "gathering",
                "discord_url": f"https://discord.com/channels/{self.guild_id}/{channel}/{message}"
                if channel and str(channel).isdigit() and message and str(message).isdigit() else None,
                "voice_name": event["voice_name"],
                "voice_url": f"https://discord.com/channels/{self.guild_id}/{voice_channel}"
                if voice_channel and str(voice_channel).isdigit() else None,
            })
        return sorted(receipts, key=lambda receipt: (receipt["starts_at"], receipt["id"]))

    async def member_gathering_progress(self, operation: Mapping[str, Any], user_id: int) -> list[dict[str, Any]]:
        async with self.database.read_transaction() as connection:
            current = await self._operation(connection, operation["id"])
            if current["state"] == "finalized":
                async with connection.execute(
                    "SELECT result FROM family_operation_results WHERE operation_id=? AND user_id=?",
                    (current["id"], user_id),
                ) as cursor:
                    row = await cursor.fetchone()
                return json.loads(row["result"]).get("gathering_progress", []) if row is not None else []
            if current["state"] != "published":
                return []
            channels = [int(value) for value in json.loads(current["channel_ids"])]
            now = int(self._clock())
            attendance = (await self._attendance_sources(
                connection, channels=channels, starts_at=current["starts_at"], cutoff=min(now, current["ends_at"]), now=now,
                viewer_id=int(user_id),
            )).get(int(user_id), {})
            events = await self._progress_events(connection, current, channels, confirmed_ids=set(attendance))
            return self._gathering_progress(current, events, attendance, now)

    async def _calculate(
        self, connection: aiosqlite.Connection, operation: aiosqlite.Row, now: int,
        *, user_id: int | None = None, freeze_progress: bool = False,
    ) -> list[dict[str, Any]]:
        channels = [int(value) for value in json.loads(operation["channel_ids"])]
        starts_at, ends_at = int(operation["starts_at"]), int(operation["ends_at"])
        voice = await operation_voice_seconds(
            connection, starts_at=starts_at, ends_at=ends_at, channel_ids=channels, now=now,
        )
        attendance = await self._attendance_sources(
            connection, channels=channels, starts_at=starts_at, cutoff=min(now, ends_at), now=now,
            viewer_id=user_id,
        )
        async with connection.execute(
            """SELECT s.*, r.challenge_evenings, r.duo, r.frame, r.market, r.site, r.market_merit, r.site_merit, r.reviewed_at,
                      m.version AS marathon_evidence_version, m.pending AS marathon_evidence_pending
               FROM family_operation_submissions s
               JOIN support_tickets t ON t.ticket_id=s.ticket_id AND t.author_user_id=s.user_id
               JOIN support_feedback f ON f.ticket_id=t.ticket_id
               LEFT JOIN family_operation_reviews r ON r.operation_id=s.operation_id AND r.user_id=s.user_id
               LEFT JOIN (
                   SELECT user_id, MAX(support_message_id) AS version, MAX(reviewed_at IS NULL) AS pending
                   FROM family_operation_marathon_posts WHERE operation_id=? AND guild_id=? GROUP BY user_id
               ) m ON m.user_id=s.user_id
               WHERE s.operation_id=? AND t.guild_id=? AND t.application_id IS NULL
                 AND s.submitted_at>=? AND s.submitted_at<?""",
            (operation["id"], self.guild_id, operation["id"], self.guild_id, starts_at, ends_at),
        ) as cursor:
            submitted = {int(row["user_id"]): row for row in await cursor.fetchall()}
        participants = {user_id} if user_id is not None else voice.keys() | attendance.keys() | submitted.keys()
        events = await self._progress_events(
            connection, operation, channels, confirmed_ids={event_id for items in attendance.values() for event_id in items},
        ) if freeze_progress else []
        rows = []
        for participant in participants:
            entry = submitted.get(participant)
            tasks = {key: int(entry[key] or 0) if entry is not None else 0 for key in REVIEW_LIMITS}
            attended = attendance.get(participant, {})
            gatherings = sum(not item.box_loading for item in attended.values())
            row = self._row(operation, participant, entry, voice.get(participant, 0), gatherings, tasks,
                            box_loading_days=len(self._box_days(operation, attended)))
            if entry is not None and entry["marathon_evidence_version"] is not None:
                row["marathon_evidence_version"] = str(entry["marathon_evidence_version"])
                row["marathon_evidence_pending"] = bool(entry["marathon_evidence_pending"])
            if freeze_progress:
                row["gathering_progress"] = self._gathering_progress(operation, events, attended, now)
            rows.append(row)
        return sorted(rows, key=_standings_key)

    @staticmethod
    def _row(
        operation: aiosqlite.Row, user_id: int, entry: aiosqlite.Row | None,
        voice_seconds: int, gatherings: int, tasks: Mapping[str, int], *, box_loading_days: int = 0,
    ) -> dict[str, Any]:
        voice_points = min(operation["voice_max_points"], voice_seconds // (60 * operation["voice_step_minutes"]))
        gathering_points = 10 * min(3, gatherings)
        box_loading_points = box_loading_days * operation["box_loading_points_per_day"]
        challenge_points = 5 * tasks["challenge_evenings"]
        evidence_points = 10 * (tasks["duo"] + tasks["frame"]) + 20 * (tasks["market"] + tasks["site"])
        reviewed = entry is not None and entry["reviewed_at"] is not None
        issues = _qualification_issues(submitted=entry is not None, reviewed=reviewed, gatherings=gatherings,
                                       approved_evidence=bool(tasks["market"] or tasks["site"]))
        return {
            "user_id": str(user_id), "voice_seconds": voice_seconds, "voice_points": voice_points,
            "gatherings": gatherings, "gathering_points": gathering_points,
            "box_loading_days": box_loading_days, "box_loading_points": box_loading_points,
            **{key: bool(value) if key in REVIEW_FLAGS else value for key, value in tasks.items()},
            "score": voice_points + gathering_points + box_loading_points + challenge_points + evidence_points,
            "qualified": not issues,
            "reviewed": reviewed,
            "submitted_at": _iso(entry["submitted_at"]) if entry is not None else None,
            "ticket_id": entry["ticket_id"] if entry is not None else None,
        }

    async def standings(
        self, operation: Mapping[str, Any], include_unqualified: bool = False, user_id: int | None = None,
    ) -> list[dict[str, Any]]:
        user_id = int(user_id) if user_id is not None else None
        async with self.database.read_transaction() as connection:
            current = await self._operation(connection, operation["id"])
            if current["state"] == "finalized":
                async with connection.execute(
                    """SELECT result FROM family_operation_results
                       WHERE operation_id=? AND (? IS NULL OR user_id=?)""",
                    (current["id"], user_id, user_id),
                ) as cursor:
                    rows = sorted((json.loads(row["result"]) for row in await cursor.fetchall()), key=_standings_key)
                for row in rows:
                    row.pop("gathering_progress", None)
                    row.setdefault("box_loading_days", 0)
                    row.setdefault("box_loading_points", 0)
                if user_id is not None and not rows:
                    rows = [self._row(current, user_id, None, 0, 0, dict.fromkeys(REVIEW_LIMITS, 0))]
            elif current["state"] == "published":
                rows = await self._calculate(connection, current, int(self._clock()), user_id=user_id)
            else:
                rows = [self._row(current, user_id, None, 0, 0, dict.fromkeys(REVIEW_LIMITS, 0))] if user_id is not None else []
        return rows if include_unqualified or user_id is not None else [row for row in rows if row["qualified"]]

    async def review(
        self, operation_id: str, user_id: int, actor_id: int, payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        user_id = int(user_id)
        async with self.database.transaction() as connection:
            operation = await self._operation(connection, operation_id)
            now = int(self._clock())
            if operation["state"] != "published" or now < operation["starts_at"]:
                raise OperationResultError("Проверка заявок сейчас недоступна.", status=409)
            async with connection.execute(
                """SELECT r.challenge_evenings,r.duo,r.frame,r.market,r.site,r.market_merit,r.site_merit,
                          r.reviewed_by,r.reviewed_at
                   FROM family_operation_submissions s
                   JOIN support_tickets t ON t.ticket_id=s.ticket_id AND t.author_user_id=s.user_id
                   JOIN support_feedback f ON f.ticket_id=t.ticket_id
                   LEFT JOIN family_operation_reviews r ON r.operation_id=s.operation_id AND r.user_id=s.user_id
                   WHERE s.operation_id=? AND s.user_id=? AND t.guild_id=? AND t.application_id IS NULL
                     AND s.submitted_at>=? AND s.submitted_at<?""",
                (operation_id, user_id, self.guild_id, operation["starts_at"], operation["ends_at"]),
            ) as cursor:
                previous = await cursor.fetchone()
            if previous is None:
                raise OperationResultError("У участника нет заявки на это мероприятие.", status=404)
            evidence, = await connection.execute_fetchall(
                """SELECT MAX(support_message_id) AS version FROM family_operation_marathon_posts
                   WHERE operation_id=? AND guild_id=? AND user_id=?""", (operation_id, self.guild_id, user_id),
            )
            expected_version = str(evidence["version"]) if evidence["version"] is not None else None
            changes = dict(payload)
            if changes.pop("marathon_evidence_version", None) != expected_version:
                raise OperationResultError("Поступили новые материалы из «Марафона». Откройте проверку заново.", status=409)
            reviewed_at = now
            reviewed = previous["reviewed_at"] is not None
            values = _review_values(previous if reviewed else None, changes)
            if reviewed and all(previous[key] == value for key, value in values.items()):
                actor_id, now = previous["reviewed_by"], previous["reviewed_at"]
            else:
                await connection.execute(
                    """INSERT INTO family_operation_reviews
                       (operation_id,user_id,challenge_evenings,duo,frame,market,site,market_merit,site_merit,reviewed_by,reviewed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(operation_id,user_id) DO UPDATE SET
                         challenge_evenings=excluded.challenge_evenings,duo=excluded.duo,frame=excluded.frame,
                         market=excluded.market,site=excluded.site,market_merit=excluded.market_merit,
                         site_merit=excluded.site_merit,reviewed_by=excluded.reviewed_by,reviewed_at=excluded.reviewed_at""",
                    (operation_id, user_id, *values.values(), actor_id, now),
                )
            if expected_version is not None:
                await connection.execute(
                    """UPDATE family_operation_marathon_posts SET reviewed_at=?
                       WHERE operation_id=? AND guild_id=? AND user_id=? AND reviewed_at IS NULL""",
                    (reviewed_at, operation_id, self.guild_id, user_id),
                )
        return {"user_id": str(user_id), **values, "reviewed_by": str(actor_id), "reviewed_at": _iso(now)}

    @staticmethod
    async def _winners(connection: aiosqlite.Connection, operation_id: str) -> list[dict[str, Any]]:
        async with connection.execute(
            "SELECT * FROM family_operation_winners WHERE operation_id=?", (operation_id,),
        ) as cursor:
            rows = {row["slot"]: _winner_payload(row) for row in await cursor.fetchall()}
        return [rows[slot] for slot in PRIZE_SLOTS if slot in rows]

    @staticmethod
    def _award(rows: list[dict[str, Any]], prizes: Mapping[str, int]) -> list[tuple[str, int, int]]:
        remaining = [row for row in rows if row["qualified"]]
        winners = []
        for slot in PRIZE_SLOTS:
            amount = prizes.get(slot, 0)
            if not amount or not remaining:
                continue
            if slot in ("market", "site"):
                candidates = [row for row in remaining if row[slot]]
                if not candidates:
                    continue
                chosen = max(candidates, key=lambda row: row[f"{slot}_merit"])
            else:
                chosen = remaining[0]
            remaining.remove(chosen)
            winners.append((slot, int(chosen["user_id"]), amount))
        return winners

    async def _require_capture_results(
        self, connection: aiosqlite.Connection, operation: aiosqlite.Row, now: int,
    ) -> None:
        if self._capture_archive is None:
            return
        starts_at, ends_at = int(operation["starts_at"]), int(operation["ends_at"])
        activation = await connection.execute_fetchall(
            "SELECT unixepoch(publish_from) FROM family_capture_results_state WHERE guild_id=?",
            (self.guild_id,),
        )
        publish_from = [row[0] for row in activation if row[0] is not None]
        if self._capture_publish_from is not None:
            publish_from.append(int(self._capture_publish_from.timestamp()))
        if publish_from:
            starts_at = max(starts_at, min(publish_from))
        if starts_at >= ends_at:
            return

        unavailable = "Ждём свежие данные о каптах Majestic перед подведением итогов."
        try:
            history_gaps = await asyncio.to_thread(read_capture_history_gaps, self._capture_archive)
            archive = await asyncio.to_thread(_read_results, self._capture_archive, include_scheduled=False)
            # A restored window becomes visible in the archive before its gap is cleared.
            latest_gaps = await asyncio.to_thread(read_capture_history_gaps, self._capture_archive)
        except (OSError, ValueError, TypeError, RecursionError) as error:
            raise OperationResultError(unavailable, status=503) from error
        if archive is None or history_gaps != latest_gaps:
            raise OperationResultError(unavailable, status=503)
        observed_at, official_results, unconfirmed = archive
        observed = datetime.fromisoformat(observed_at)
        observed_second = int(observed.timestamp())
        if not max(ends_at, now - STALE_AFTER) <= observed_second <= now:
            raise OperationResultError(unavailable, status=503)
        if any(
            datetime.fromisoformat(gap_start).timestamp() < ends_at
            and starts_at < datetime.fromisoformat(gap_end).timestamp()
            for gap_start, gap_end in history_gaps
        ):
            raise OperationResultError(
                "Ждём данные Majestic за пропущенный период каптов. После загрузки можно подвести итоги.",
                status=409,
            )

        def in_window(played_at: str) -> bool:
            return starts_at <= datetime.fromisoformat(played_at).timestamp() < ends_at

        pending = {match_id for match_id, played_at, _, _ in unconfirmed if in_window(played_at)}
        expected = {item["match_id"]: item for item in official_results if in_window(item["played_at"])}
        if not pending and not expected:
            return
        rows = await connection.execute_fetchall(
            f"""WITH capture_results AS ({_CAPTURE_RESULTS_SQL})
               SELECT match_id,observed_at,result_json,
                      unixepoch(json_extract(result_json,'$.played_at')) AS played_at,
                      unixepoch(json_extract(result_json,'$.finished_at')) AS finished_at
               FROM capture_results WHERE match_id IN (SELECT value FROM json_each(:matches))""",
            {"guild": self.guild_id, "matches": json.dumps(sorted(pending | expected.keys()))},
        )
        stored = {}
        superseded = set()
        for row in rows:
            match_id, played, finished = row["match_id"], row["played_at"], row["finished_at"]
            detail = json.loads(row["result_json"])
            players = _capture_static_ids(detail.get("player_static_ids"))
            if detail.get("match_id") != match_id or not players or played is None or finished is None or not played <= finished <= now:
                continue
            stored[match_id] = (played, players)
            if row["observed_at"] is not None and datetime.fromisoformat(row["observed_at"]) > observed:
                superseded.add(match_id)

        if pending - superseded:
            raise OperationResultError("Ждём официальные итоги капта Majestic. Повторите после обновления.", status=409)
        for match_id, result in expected.items():
            if match_id in superseded:
                continue
            played = int(datetime.fromisoformat(result["played_at"]).timestamp())
            players = _capture_static_ids(result.get("player_static_ids"))
            if not players or stored.get(match_id) != (played, players):
                raise OperationResultError("Ждём импорт явки каптов из Majestic. Повторите после обновления.", status=409)

    async def finalize(
        self, operation_id: str, actor_id: int, eligible_user_ids: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        del actor_id  # Staff authorization and the actor's audit belong to the caller.
        async with self.database.transaction() as connection:
            operation = await self._operation(connection, operation_id)
            if operation["state"] == "finalized":
                return await self._winners(connection, operation_id)
            now = int(self._clock())
            if operation["state"] != "published" or now < operation["ends_at"] + FINALIZATION_DELAY_SECONDS:
                raise OperationResultError("Итоги доступны через две минуты после завершения мероприятия.", status=409)
            if operation["marathon_evidence_enabled"]:
                scans = await connection.execute_fetchall(
                    """SELECT 1 FROM family_operation_marathon_scans
                       WHERE operation_id=? AND guild_id=? AND channel_id=? AND covered_until>=?""",
                    (operation_id, self.guild_id, self._marathon_channel_id, operation["ends_at"]),
                )
                if not scans:
                    raise OperationResultError("Ждём все работы из «Марафона». Повторите после обновления.", status=409)
            await self._require_capture_results(connection, operation, now)
            rows = await self._calculate(connection, operation, now, freeze_progress=True)
            pending = any(
                row["ticket_id"] is not None and (not row["reviewed"] or row.get("marathon_evidence_pending"))
                and (eligible_user_ids is None or int(row["user_id"]) in eligible_user_ids)
                for row in rows
            )
            if pending:
                raise OperationResultError("Проверьте все заявки действующих участников перед подведением итогов.", status=409)
            if eligible_user_ids is not None:
                for row in rows:
                    row["qualified"] = row["qualified"] and int(row["user_id"]) in eligible_user_ids
            await connection.executemany(
                "INSERT INTO family_operation_results (operation_id,user_id,result) VALUES (?,?,?)",
                [(operation_id, int(row["user_id"]), json.dumps(row, ensure_ascii=False)) for row in rows],
            )
            awards = self._award(rows, json.loads(operation["prizes"]))
            await connection.executemany(
                "INSERT INTO family_operation_winners (operation_id,slot,user_id,amount) VALUES (?,?,?,?)",
                [(operation_id, *award) for award in awards],
            )
            await connection.execute(
                "UPDATE family_operations SET state='finalized', finalized_at=?, updated_at=? WHERE id=?",
                (now, now, operation_id),
            )
            return await self._winners(connection, operation_id)

    async def winners(self, operation_id: str) -> list[dict[str, Any]]:
        async with self.database.read_transaction() as connection:
            await self._operation(connection, operation_id)
            return await self._winners(connection, operation_id)

    async def mark_paid(self, operation_id: str, slot: str, actor_id: int) -> dict[str, Any]:
        if slot not in PRIZE_SLOTS:
            raise OperationResultError("Приз не найден.", status=404)
        async with self.database.transaction() as connection:
            operation = await self._operation(connection, operation_id)
            if operation["state"] != "finalized":
                raise OperationResultError("Сначала подведите итоги мероприятия.", status=409)
            await connection.execute(
                """UPDATE family_operation_winners SET paid_at=?, paid_by=?
                   WHERE operation_id=? AND slot=? AND paid_at IS NULL""",
                (int(self._clock()), actor_id, operation_id, slot),
            )
            async with connection.execute(
                "SELECT * FROM family_operation_winners WHERE operation_id=? AND slot=?", (operation_id, slot),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                raise OperationResultError("Приз не найден.", status=404)
            return _winner_payload(row)
