"""Organizers' attendance records. Majestic presence and attendance are independent."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import aiosqlite

from .db import Database
from .gathering_leave import gathering_leaves
from .gathering_reminders import describe_reminders, normalize_reminder_minutes
from .gathering_voice_attendance import (
    VOICE_ATTENDANCE_WINDOW, record_gathering_voice_observation, record_published_gathering_voice_route,
)
from .outbox import GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC, GATHERING_CAPTURE_PING_TOPIC, OutboxService
from .overlay_tags import normalize_overlay_tag

if TYPE_CHECKING:
    from .telegram_majestic_notice import MajesticCaptureNotice


ATTENDANCE = frozenset({"unmarked", "attended", "absent"})
ACTIONS = frozenset({"save", "reopen", "update"})
TEMPLATES = frozenset({"capture", "bank", "drop", "meeting", "box_loading", "custom"})
GROUP_ID = re.compile(r"[A-Za-z0-9]{1,12}")
_OVERLAY_TEMPLATES = {
    "капт": "capture", "capture": "capture",
    "банк": "bank", "bank": "bank",
    "дроп": "drop", "drop": "drop",
    "общий сбор": "meeting", "meeting": "meeting",
}
RSVP_RESPONSES = ("going", "late", "declined")
GATHERING_ANNOUNCEMENT_TOPIC = "gathering.announcement"
TELEGRAM_CAPTURE_OPERATION = "telegram_capture"
_TELEGRAM_CAPTURE_PING_INTERVAL = timedelta(seconds=5)
_TELEGRAM_ACTOR = 0
# A Telegram notice may also publish a pre-existing, manually created capture.
# Only the immutable creation record identifies an automatic gathering.
_AUTO_CAPTURE_SQL = f"""EXISTS (
    SELECT 1 FROM family_gathering_changes origin
    WHERE origin.guild_id=g.guild_id AND origin.gathering_id=g.id AND origin.version=1
      AND origin.action='create' AND origin.operation_key='{TELEGRAM_CAPTURE_OPERATION}'
      AND origin.actor_user_id={_TELEGRAM_ACTOR}
)"""
_CAPTURE_RESULT_OPERATION = "capture-result:"
_CAPTURE_OPPONENT_TITLE = re.compile(r"^(Атака|Оборона|Капт)\s*·\s*(.+)$", re.IGNORECASE)
_CAPTURE_MANUAL_DELAY = timedelta(minutes=15)
_CAPTURE_MANUAL_DIRECTION_THRESHOLD = timedelta(minutes=5)
_CAPTURE_WAIT_AFTER = timedelta(minutes=15)
_MEMBER_GATHERING_WINDOW = timedelta(hours=3)
PAGE_SIZE = 30
DISCORD_SNAPSHOT_MAX_AGE = timedelta(minutes=2)
ScheduleValue = str | list[int] | None
_LINKED_CAPTURE_RESULTS_SQL = """
    SELECT l.gathering_id,d.match_id,d.discord_channel_id,d.discord_message_id,d.capture_direction,
           COALESCE(r.desired_json,d.result_json) AS result_json
    FROM family_gathering_capture_links l JOIN family_capture_result_deliveries d USING (guild_id, match_id)
    LEFT JOIN family_capture_result_revisions r USING (guild_id, match_id)
    WHERE l.guild_id=?
"""


class GatheringNotFound(LookupError):
    pass


class GatheringConflict(ValueError):
    def __init__(self, message: str, *, conflicts: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.conflicts = conflicts


class InvalidGatheringSchedule(ValueError):
    pass


class InvalidGatheringGroupId(InvalidGatheringSchedule):
    pass


@dataclass(frozen=True, slots=True)
class RosterSnapshot:
    status: str
    observed_at: str | None
    members: Mapping[str, Mapping[str, Any]]

    @classmethod
    def from_members_capture(cls, capture: Mapping[str, Any]) -> RosterSnapshot:
        return cls(capture["status"], capture.get("observed_at"), {
            member["static_id"]: member for member in capture.get("members", ())
        })

    def online(self, static_id: str) -> bool | None:
        member = self.members.get(static_id)
        return member["online"] if self.status == "ready" and member is not None else None


def _timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fingerprint(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _notice_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _contains_phrase(text: str, phrase: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text) is not None


def _capture_opponent(title: str) -> tuple[str | None, str]:
    title_parts = _CAPTURE_OPPONENT_TITLE.fullmatch(title)
    if title_parts is None:
        return None, "".join(_notice_text(title).split())
    kind, opponent = title_parts.groups()
    direction = {"атака": "attack", "оборона": "defense"}.get(kind.casefold())
    return direction, "".join(_notice_text(opponent).split())


def _counts(participants: list[dict[str, Any]], leaves: Mapping[str, Mapping[str, Any]]) -> dict[str, int]:
    attendance = Counter(
        row["attendance"] for row in participants
        if row["attendance"] == "attended" or not leaves.get(row["static_id"], {}).get("exempt")
    )
    return {
        "online": sum(row["online"] is True for row in participants),
        **{status: attendance[status] for status in ("attended", "absent", "unmarked")},
    }


def _capture_attendance_payload(
    static_ids: list[str] | None, names: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    if static_ids is None:
        return None
    result: dict[str, Any] = {"confirmed_count": len(static_ids) or None}
    if static_ids and names is not None:
        result["players"] = [{"static_id": static_id, "name": names.get(static_id)} for static_id in static_ids]
    return result


def normalize_group_id(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        code = value.strip()
        if GROUP_ID.fullmatch(code):
            return code.upper()
    raise InvalidGatheringGroupId("groupID должен содержать от 1 до 12 латинских букв или цифр.")


def _schedule_values(schedule: Mapping[str, ScheduleValue] | None) -> dict[str, ScheduleValue]:
    values = dict(schedule or {})
    if "group_id" in values:
        values["group_id"] = normalize_group_id(values["group_id"])
    if "reminder_minutes" in values:
        try:
            values["reminder_minutes"] = normalize_reminder_minutes(values["reminder_minutes"])
        except ValueError as error:
            raise InvalidGatheringSchedule(str(error)) from error
    return values


def _require_schedule_date(template: ScheduleValue, starts_at: ScheduleValue, reminders: ScheduleValue) -> None:
    if template == "box_loading" and not starts_at:
        raise InvalidGatheringSchedule("Укажите дату и время погрузки коробок.")
    if reminders and not starts_at:
        raise InvalidGatheringSchedule("Укажите дату и время начала сбора для напоминаний.")


def _template_key(row: aiosqlite.Row) -> str | None:
    template = row["template_key"]
    if template == "custom":
        if "template_activity" in row.keys() and row["template_activity"] is not None:
            return row["template_activity"]
        return row["template_extension"] or template
    return template


def _template_columns(template: str | None) -> tuple[str | None, str | None, str | None]:
    # Keep dedicated gathering types readable as custom by older releases.
    if template == "drop":
        return "custom", "drop", None
    if template == "box_loading":
        return "custom", None, "box_loading"
    return template, None, None


def _gathering_phase(template: str | None, starts_at: str | None, now: datetime) -> str:
    if starts_at is None:
        return "active"
    since_start = now - datetime.fromisoformat(starts_at)
    if since_start < timedelta(0):
        return "upcoming"
    if template == "capture":
        return "awaiting_result" if since_start >= _CAPTURE_WAIT_AFTER else "active"
    return "needs_close" if since_start >= _MEMBER_GATHERING_WINDOW else "active"


def _summary(row: aiosqlite.Row, counts: dict[str, int], now: datetime) -> dict[str, Any]:
    template = _template_key(row)
    if row["auto_capture"]:
        counts = {"online": counts["online"], "attended": 0, "absent": 0, "unmarked": 0}
    return {
        **{key: row[key] for key in (
            "id", "title", "status", "version", "created_at", "saved_at",
            "starts_at", "location", "voice_channel_id", "group_id", "group_tag",
        )},
        "template_key": template,
        "auto_capture": bool(row["auto_capture"]),
        "phase": "saved" if row["status"] == "saved" else _gathering_phase(template, row["starts_at"], now),
        "reminder_minutes": json.loads(row["reminder_minutes_json"]),
        "counts": counts,
    }


def _participant(static_id: str, name: str, *, rank: str | None = None, online: bool | None = None) -> dict[str, Any]:
    return {
        "static_id": static_id, "name": name, "rank": rank,
        "online": online, "attendance": "unmarked",
        "attendance_version": 0, "attendance_actor_user_id": None, "attendance_updated_at": None,
        "canonical_static_id": None, "characters_json": None,
        "voice_state": None, "voice_observed_at": None,
    }


def _source_participant(source: RosterSnapshot, static_id: str) -> dict[str, Any]:
    member = source.members[static_id]
    return _participant(static_id, member["name"], rank=member.get("rank"), online=source.online(static_id))


class Gatherings:
    def __init__(
        self, database: Database, guild_id: int, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.database = database
        self.guild_id = guild_id
        self.outbox = OutboxService(database)
        self.clock = clock
        self._voice_observer_id = uuid4().hex
        self._operation_voice_observed_at: int | None = None

    async def _event(self, connection: aiosqlite.Connection, gathering_id: str) -> aiosqlite.Row:
        async with connection.execute(
            f"SELECT g.*, {_AUTO_CAPTURE_SQL} AS auto_capture FROM family_gatherings g WHERE g.guild_id=? AND g.id=?",
            (self.guild_id, gathering_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise GatheringNotFound("Сбор не найден.")
        return row

    @staticmethod
    async def _participants(
        connection: aiosqlite.Connection, gathering_id: str,
    ) -> dict[str, dict[str, Any]]:
        async with connection.execute(
            "SELECT static_id,name,rank,online,attendance,attendance_version,attendance_actor_user_id,"
            "attendance_updated_at,canonical_static_id,characters_json,voice_state,voice_observed_at "
            "FROM family_gathering_participants "
            "WHERE gathering_id=?",
            (gathering_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return {
            row["static_id"]: {**dict(row), "online": None if row["online"] is None else bool(row["online"])}
            for row in rows
        }

    @staticmethod
    def _merge_online(participants: dict[str, dict[str, Any]], source: RosterSnapshot) -> None:
        for static_id, row in participants.items():
            row["online"] = source.online(static_id)
            if source.status == "ready" and static_id in source.members:
                member = source.members[static_id]
                row["name"] = member["name"]
                row["rank"] = member.get("rank") or row["rank"]
        if source.status == "ready":
            for static_id, entry in source.members.items():
                if entry["online"] and static_id not in participants:
                    participants[static_id] = _source_participant(source, static_id)

    async def _bindings(self, connection: aiosqlite.Connection) -> dict[str, aiosqlite.Row]:
        async with connection.execute(
            """
            WITH verified AS (
                SELECT * FROM member_identities WHERE guild_id=? AND proof IN ('accepted','roster','admin')
            )
            SELECT static_id,static_id AS primary_static_id,user_id,binding_revision,display_name FROM verified
            UNION ALL
            SELECT s.static_id,i.static_id,i.user_id,i.binding_revision,i.display_name FROM verified i
            JOIN majestic_roster_secondary_characters s ON s.guild_id=i.guild_id AND s.discord_user_id=i.user_id
                AND s.primary_binding_revision=i.binding_revision AND s.static_id<>i.static_id
            JOIN majestic_roster_links l ON l.id=s.link_id AND l.guild_id=s.guild_id AND l.static_id=s.static_id
                AND l.discord_user_id=s.discord_user_id AND l.character_kind='secondary' AND l.status='linked'
                AND l.binding_revision=i.binding_revision AND l.primary_static_id=i.static_id
            """, (self.guild_id,),
        ) as cursor:
            return {row["static_id"]: row for row in await cursor.fetchall()}

    @staticmethod
    async def _rsvps(
        connection: aiosqlite.Connection, event: aiosqlite.Row, bindings: Mapping[str, aiosqlite.Row],
        *, reopening: bool = False,
    ) -> dict[str, Mapping[str, Any]]:
        if event["status"] == "saved" and not reopening:
            return json.loads(event["rsvp_snapshot_json"]) if event["rsvp_snapshot_json"] else {}
        async with connection.execute(
            "SELECT * FROM family_gathering_rsvps WHERE gathering_id=?", (event["id"],),
        ) as cursor:
            result = await cursor.fetchall()
        valid = {}
        for row in result:
            binding = bindings.get(row["primary_static_id"])
            if binding is not None and (binding["user_id"], binding["binding_revision"], binding["primary_static_id"]) == (
                row["user_id"], row["binding_revision"], row["primary_static_id"],
            ):
                valid[row["primary_static_id"]] = {key: row[key] for key in ("response", "updated_at")}
        return valid

    @staticmethod
    def _character(row: Mapping[str, Any], *, is_secondary: bool) -> dict[str, Any]:
        return {**{key: row[key] for key in ("static_id", "name", "rank", "online")}, "is_secondary": is_secondary}

    async def _leaves(
        self, connection: aiosqlite.Connection, event: aiosqlite.Row, rsvps: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        if event["status"] == "saved":
            return {key: row["leave"] for key, row in rsvps.items() if "leave" in row}
        return await gathering_leaves(
            connection, self.guild_id, event["id"], event["starts_at"] or event["created_at"], event["created_at"],
        )

    def _canonical_participants(
        self, participants: dict[str, dict[str, Any]], source: RosterSnapshot,
        bindings: Mapping[str, aiosqlite.Row], rsvps: Mapping[str, Mapping[str, Any]],
        *, voice_users: frozenset[int] | None = None,
    ) -> dict[str, dict[str, Any]]:
        self._merge_online(participants, source)
        groups: dict[str, list[dict[str, Any]]] = {}
        for static_id, row in participants.items():
            binding = bindings.get(static_id)
            groups.setdefault(binding["primary_static_id"] if binding is not None else static_id, []).append(row)
        # A verified participant can answer that they are coming before entering the game.
        for static_id in rsvps:
            groups.setdefault(static_id, [])
        if source.status == "ready":
            for static_id, binding in bindings.items():
                primary_id = binding["primary_static_id"]
                if voice_users is not None and binding["user_id"] in voice_users and static_id in source.members:
                    groups.setdefault(primary_id, [])
                if primary_id in groups and static_id in source.members and static_id not in participants:
                    groups[primary_id].append(_source_participant(source, static_id))
        result = {}
        for primary_id, group in groups.items():
            row = next((item for item in group if item["static_id"] == primary_id), None)
            characters = group
            if (row is not None and row["characters_json"]
                    and (source.status != "ready" or primary_id not in source.members)):
                # A row persisted to carry the primary's mark is not evidence that its
                # character was present in a Majestic capture.
                if not any(item["static_id"] == primary_id for item in json.loads(row["characters_json"])):
                    characters = [item for item in group if item["static_id"] != primary_id]
            if row is None:
                # A verified responder can be shown without evidence from the game.
                row = _participant(primary_id, bindings[primary_id]["display_name"] or f"Участник #{primary_id}")
            values = {item["online"] for item in characters}
            characters = sorted(characters, key=lambda item: (item["static_id"] != primary_id, int(item["static_id"])))
            result[primary_id] = {
                **row, "online": True if True in values else False if values == {False} else None,
                "canonical_static_id": None,
                "characters_json": _json([self._character(item, is_secondary=item["static_id"] != primary_id) for item in characters]),
            }
        return result

    async def _voice_snapshot(
        self, connection: aiosqlite.Connection, channel_id: str | None,
    ) -> tuple[str | None, frozenset[int] | None]:
        if channel_id is None:
            return None, None
        async with connection.execute(
            "SELECT observed_at,user_ids_json FROM family_gathering_voice_snapshots WHERE guild_id=? AND channel_id=?",
            (self.guild_id, channel_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None, None
        seen = datetime.fromisoformat(row["observed_at"])
        if not timedelta(0) <= datetime.now(UTC) - seen <= DISCORD_SNAPSHOT_MAX_AGE:
            return row["observed_at"], None
        return row["observed_at"], frozenset(json.loads(row["user_ids_json"]))

    async def _actor_names(self, connection: aiosqlite.Connection, ids: Sequence[int]) -> dict[int, str]:
        if not ids:
            return {}
        async with connection.execute(
            """
            SELECT CAST(p.user_id AS INTEGER) AS user_id, p.display_name
            FROM member_profiles p JOIN json_each(?) ids ON p.user_id=CAST(ids.value AS TEXT)
            """, (json.dumps(sorted(set(ids))),),
        ) as cursor:
            return {row["user_id"]: row["display_name"] for row in await cursor.fetchall()}

    def _row_payload(
        self, row: Mapping[str, Any], bindings: Mapping[str, aiosqlite.Row], rsvps: Mapping[str, Mapping[str, Any]],
        actor_names: Mapping[int, str],
    ) -> dict[str, Any]:
        static_id = row["static_id"]
        binding = bindings.get(static_id)
        response = rsvps.get(static_id)
        actor_id = row["attendance_actor_user_id"]
        return {
            **{key: row[key] for key in ("static_id", "name", "rank", "online", "attendance", "attendance_version", "attendance_updated_at", "voice_observed_at")},
            "attendance_actor_user_id": str(actor_id) if actor_id is not None else None,
            "attendance_actor_name": actor_names.get(actor_id),
            "discord_user_id": str(binding["user_id"]) if binding is not None and binding["primary_static_id"] == static_id else None,
            "characters": json.loads(row["characters_json"]) if row["characters_json"] else [self._character(row, is_secondary=False)],
            "rsvp": response["response"] if response is not None else None,
            "rsvp_responded_at": response["updated_at"] if response is not None else None,
            "voice_state": row["voice_state"] or "unknown",
        }

    async def _detail(
        self, connection: aiosqlite.Connection, event: aiosqlite.Row, source: RosterSnapshot,
    ) -> dict[str, Any]:
        participants = await self._participants(connection, event["id"])
        bindings = await self._bindings(connection)
        rsvps = await self._rsvps(connection, event, bindings)
        if event["status"] == "active":
            voice = await self._voice_snapshot(connection, event["voice_channel_id"])
            participants = self._canonical_participants(participants, source, bindings, rsvps, voice_users=voice[1])
            source_status, observed_at = source.status, source.observed_at
            self._mark_voice(voice, participants, bindings)
        else:
            source_status, observed_at = event["source_status"], event["observed_at"]
            participants = {key: row for key, row in participants.items() if row["canonical_static_id"] is None}
        actors = await self._actor_names(connection, [row["attendance_actor_user_id"] for row in participants.values()
                                                     if row["attendance_actor_user_id"] is not None])
        rows = sorted(participants.values(), key=lambda row: (row["name"].casefold(), int(row["static_id"])))
        now = self.clock()
        leaves = await self._leaves(connection, event, rsvps)
        summary = _summary(event, _counts(rows, leaves), now)
        published = await self._published_fields(connection, event, rsvps)
        participant_rows = [self._row_payload(row, bindings, rsvps, actors) for row in rows]
        for participant in participant_rows:
            if leave := leaves.get(participant["static_id"]):
                participant["leave"] = leave
        capture_attendance = await self._capture_attendance(connection, [event["id"]]) if summary["template_key"] == "capture" else {}
        capture_ids = capture_attendance.get(event["id"])
        character_names = {
            character["static_id"]: character["name"] for participant in participant_rows
            for character in participant["characters"]
        } if capture_ids else {}
        return {
            **summary,
            "source_status": source_status,
            "observed_at": observed_at,
            "participants": participant_rows,
            **published,
            "capture_attendance": _capture_attendance_payload(capture_ids, character_names),
            "capture_progress": await self._capture_progress(connection, event, now, published["publication"]["status"])
            if summary["template_key"] == "capture" else None,
            "reminders": await describe_reminders(
                connection, gathering_id=event["id"], starts_at=event["starts_at"], offsets=summary["reminder_minutes"],
                active=event["status"] == "active", has_announcement=published["publication"]["status"] == "published",
                now=now,
            ),
        }

    @staticmethod
    def _mark_voice(
        voice: tuple[str | None, frozenset[int] | None],
        participants: Mapping[str, dict[str, Any]], bindings: Mapping[str, aiosqlite.Row],
    ) -> None:
        observed_at, users = voice
        for static_id, row in participants.items():
            binding = bindings.get(static_id)
            row["voice_observed_at"] = observed_at
            if users is None or binding is None:
                row["voice_state"] = "unknown"
            else:
                row["voice_state"] = "in_channel" if binding["user_id"] in users else "outside"

    async def _publication(self, connection: aiosqlite.Connection, gathering_id: str) -> aiosqlite.Row | None:
        async with connection.execute(
            """
            SELECT p.*,o.status AS outbox_status FROM family_gathering_publications p
            LEFT JOIN outbox o ON o.dedupe_key='gathering:' || p.gathering_id || ':announcement:' || p.revision
            WHERE p.gathering_id=?
            """, (gathering_id,),
        ) as cursor:
            return await cursor.fetchone()

    async def _capture_link(self, connection: aiosqlite.Connection, gathering_id: str) -> dict[str, Any] | None:
        async with connection.execute(
            _LINKED_CAPTURE_RESULTS_SQL + " AND l.gathering_id=?", (self.guild_id, gathering_id),
        ) as cursor:
            row = await cursor.fetchone()
        return self._capture_result_fields(row) if row is not None else None

    async def _capture_attendance(
        self, connection: aiosqlite.Connection, gathering_ids: Sequence[str],
    ) -> dict[str, list[str]]:
        if not gathering_ids:
            return {}
        rows = await connection.execute_fetchall(
            _LINKED_CAPTURE_RESULTS_SQL + " AND l.gathering_id IN (SELECT value FROM json_each(?))",
            (self.guild_id, _json(gathering_ids)),
        )
        attendance: dict[str, list[str]] = {}
        for row in rows:
            result = json.loads(row["result_json"])
            players = result.get("player_static_ids")
            static_ids = []
            if result.get("match_id") == row["match_id"] and isinstance(players, list):
                static_ids = [str(player) for player in sorted({player for player in players if type(player) is int and player > 0})]
            attendance[row["gathering_id"]] = static_ids
        return attendance

    async def _capture_progress(
        self, connection: aiosqlite.Connection, event: aiosqlite.Row, now: datetime, publication_status: str,
    ) -> dict[str, Any] | None:
        gathering_id = event["id"]
        async with connection.execute(
            """
            SELECT received_at,created_at,EXISTS (
                SELECT 1 FROM family_gathering_changes c WHERE c.gathering_id=? AND c.guild_id=?
                    AND c.operation_key=? AND json_extract(c.detail_json,'$.publication')='requested'
            ) AS auto_publication
            FROM family_telegram_capture_receipts WHERE guild_id=? AND gathering_id=?
            ORDER BY created_at,message_key LIMIT 1
            """, (gathering_id, self.guild_id, TELEGRAM_CAPTURE_OPERATION, self.guild_id, gathering_id),
        ) as cursor:
            receipt = await cursor.fetchone()
        if receipt is None:
            return None

        async with connection.execute(
            """
            SELECT d.match_id,d.queued_at AS observed_at,l.linked_at
            FROM family_gathering_capture_links l JOIN family_capture_result_deliveries d USING (guild_id,match_id)
            WHERE l.guild_id=? AND l.gathering_id=?
            """, (self.guild_id, gathering_id),
        ) as cursor:
            linked_result = await cursor.fetchone()

        pings: list[dict[str, Any]] = []
        if receipt["auto_publication"]:
            async with connection.execute(
                "SELECT number,discord_channel_id,discord_message_id,sent_at "
                "FROM family_gathering_capture_ping_receipts WHERE gathering_id=?", (gathering_id,),
            ) as cursor:
                confirmed = {item["number"]: item for item in await cursor.fetchall()}
            keys = {f"gathering:{gathering_id}:capture_ping:{number}": number for number in range(2, 6)}
            async with connection.execute(
                "SELECT dedupe_key,status,next_attempt_at FROM outbox WHERE dedupe_key IN (?,?,?,?)", tuple(keys),
            ) as cursor:
                queued = {keys[item["dedupe_key"]]: item for item in await cursor.fetchall()}

            deadline_passed = event["starts_at"] is None or now >= datetime.fromisoformat(event["starts_at"])
            for number in range(1, 6):
                ping, job = confirmed.get(number), queued.get(number)
                if ping is not None:
                    url = f"https://discord.com/channels/{self.guild_id}/{ping['discord_channel_id']}/{ping['discord_message_id']}"
                    pings.append({"number": number, "state": "sent", "sent_at": ping["sent_at"], "url": url})
                elif (not deadline_passed and event["status"] == "active" and publication_status != "failed"
                      and (job is None or job["status"] in {"pending", "processing"})):
                    pings.append({"number": number, "state": "pending", "retry_at": job["next_attempt_at"] if job else None})
                else:
                    pings.append({"number": number, "state": "unconfirmed"})

        return {"received_at": receipt["received_at"], "processed_at": receipt["created_at"],
                "pings": pings, "result": dict(linked_result) if linked_result is not None else None}

    def _capture_result_fields(self, row: aiosqlite.Row) -> dict[str, Any]:
        result = json.loads(row["result_json"])
        return {
            "match_id": row["match_id"], "direction": row["capture_direction"],
            **{key: result[key] for key in ("played_at", "finished_at", "opponent", "outcome")},
            "discord_channel_id": row["discord_channel_id"], "discord_message_id": row["discord_message_id"],
            "discord_url": f"https://discord.com/channels/{self.guild_id}/{row['discord_channel_id']}/{row['discord_message_id']}"
            if row["discord_message_id"] is not None else None,
        }

    async def _capture_pairs(
        self, connection: aiosqlite.Connection, now: datetime, *, gathering_id: str | None = None,
        manual: bool = False,
    ) -> list[aiosqlite.Row]:
        async with connection.execute(
            """
            WITH results AS (
                SELECT d.match_id,d.discord_channel_id,d.discord_message_id,d.capture_direction,d.queued_at,
                       COALESCE(r.desired_json,d.result_json) AS result_json
                FROM family_capture_result_deliveries d
                LEFT JOIN family_capture_result_revisions r USING (guild_id, match_id)
                LEFT JOIN family_gathering_capture_links l USING (guild_id, match_id)
                WHERE d.guild_id=? AND l.gathering_id IS NULL
            ), times AS (
                SELECT results.*,json_extract(result_json,'$.played_at') AS played_at
                FROM results
            )
            SELECT g.id,g.title,g.version,g.status,g.starts_at,
                   COALESCE(unixepoch(d.queued_at),unixepoch(g.starts_at)) AS ready_at,
                   strftime('%s',g.starts_at)=strftime('%s',d.played_at) AS exact_start,
                   strftime('%Y-%m-%dT%H:%M',g.starts_at)=strftime('%Y-%m-%dT%H:%M',d.played_at) AS same_minute,
                   CASE WHEN ? AND strftime('%s',g.starts_at)<>strftime('%s',d.played_at) THEN (
                       SELECT json_group_array(other.title)
                       FROM family_gatherings other
                       LEFT JOIN family_gathering_capture_links linked ON linked.gathering_id=other.id
                       WHERE other.guild_id=g.guild_id AND other.id<>g.id AND other.template_key='capture'
                         AND linked.gathering_id IS NULL AND strftime('%s',other.starts_at)=strftime('%s',d.played_at)
                   ) ELSE '[]' END AS exact_reservations,
                   d.*
            FROM family_gatherings g
            JOIN times d ON strftime('%Y-%m-%dT%H:%M',g.starts_at)=strftime('%Y-%m-%dT%H:%M',d.played_at)
                OR (? AND unixepoch(d.played_at) BETWEEN unixepoch(g.starts_at) AND unixepoch(g.starts_at) + ?)
            LEFT JOIN family_gathering_capture_links l ON l.gathering_id=g.id
            WHERE g.guild_id=? AND g.template_key='capture' AND l.gathering_id IS NULL
              AND (? IS NULL OR g.id=?)
              AND julianday(json_extract(d.result_json,'$.finished_at'))<=julianday(?)
              AND julianday(g.starts_at)<=julianday(?)
            ORDER BY g.id,d.match_id
            """, (self.guild_id, manual, manual, int(_CAPTURE_MANUAL_DELAY.total_seconds()) + 1,
                  self.guild_id, gathering_id, gathering_id, now.isoformat(), now.isoformat()),
        ) as cursor:
            return await cursor.fetchall()

    @staticmethod
    def _capture_direction_matches(title: str, known_direction: str | None, *, require_known: bool = False) -> bool:
        direction, _ = _capture_opponent(title)
        if require_known:
            return direction is not None and direction == known_direction
        return direction is None or known_direction is None or direction == known_direction

    @staticmethod
    def _capture_opponent_matches(row: aiosqlite.Row, title: str | None = None) -> bool:
        _, opponent = _capture_opponent(row["title"] if title is None else title)
        return opponent == "".join(_notice_text(json.loads(row["result_json"])["opponent"]).split())

    def _capture_reserved_elsewhere(self, row: aiosqlite.Row) -> bool:
        # An unstructured title may describe this match. Only explicit conflicting evidence releases it.
        return any(
            self._capture_direction_matches(title, row["capture_direction"])
            and (not _CAPTURE_OPPONENT_TITLE.fullmatch(title) or self._capture_opponent_matches(row, title))
            for title in json.loads(row["exact_reservations"])
        )

    @staticmethod
    def _capture_delay(row: aiosqlite.Row) -> timedelta:
        return datetime.fromisoformat(row["played_at"]) - datetime.fromisoformat(row["starts_at"])

    async def _manual_capture_pairs(
        self, connection: aiosqlite.Connection, now: datetime, *, gathering_id: str | None = None,
    ) -> list[aiosqlite.Row]:
        rows = await self._capture_pairs(connection, now, gathering_id=gathering_id, manual=True)
        candidates = []
        for row in rows:
            # SQL prefilters to whole seconds. Compare the actual timestamps at the window boundaries.
            delay = self._capture_delay(row)
            if not row["same_minute"] and not (timedelta(0) < delay <= _CAPTURE_MANUAL_DELAY):
                continue
            if (self._capture_direction_matches(
                row["title"], row["capture_direction"], require_known=delay > _CAPTURE_MANUAL_DIRECTION_THRESHOLD,
            ) and (row["same_minute"] or self._capture_opponent_matches(row))
                    and not self._capture_reserved_elsewhere(row)):
                candidates.append(row)
        return candidates

    async def capture_result_reviews(self, connection: aiosqlite.Connection, now: datetime) -> list[dict[str, Any]]:
        reviews: dict[str, dict[str, Any]] = {}
        for row in await self._manual_capture_pairs(connection, now):
            review = reviews.setdefault(row["id"], {
                "id": row["id"], "title": row["title"], "status": row["status"],
                "ready_at": row["ready_at"], "candidate_count": 0,
            })
            review["ready_at"] = min(review["ready_at"], row["ready_at"])
            review["candidate_count"] += 1
        return sorted(reviews.values(), key=lambda review: (review["ready_at"], review["id"]))

    async def capture_result(self, gathering_id: str) -> dict[str, Any]:
        async with self.database.read_transaction() as connection:
            event = await self._event(connection, gathering_id)
            if _template_key(event) != "capture":
                return {"result": None, "candidates": []}
            result = await self._capture_link(connection, gathering_id)
            candidates = [] if result is not None else [
                self._capture_result_fields(row)
                for row in await self._manual_capture_pairs(connection, self.clock(), gathering_id=gathering_id)
            ]
            return {"result": result, "candidates": candidates}

    async def reconcile_capture_results(
        self, connection: aiosqlite.Connection, now: datetime, source: RosterSnapshot, *,
        unconfirmed_captures: Collection[tuple[int, str, str, str]] = (), archive_observed_at: datetime | None = None,
    ) -> None:
        by_gathering: dict[str, list[aiosqlite.Row]] = {}
        by_match: dict[int, int] = {}
        for row in await self._capture_pairs(connection, now):
            if not row["exact_start"] or not self._capture_direction_matches(row["title"], row["capture_direction"]):
                continue
            if not self._capture_opponent_matches(row):
                continue
            by_gathering.setdefault(row["id"], []).append(row)
            by_match[row["match_id"]] = by_match.get(row["match_id"], 0) + 1
        for candidates in by_gathering.values():
            if len(candidates) == 1 and by_match[candidates[0]["match_id"]] == 1:
                row = candidates[0]
                await self._link_capture_result(
                    connection, row, actor_user_id=_TELEGRAM_ACTOR, idempotency_key=str(row["match_id"]), source=source,
                )

        delayed_at = min(now, archive_observed_at) if archive_observed_at is not None else now
        delayed = await self._delayed_capture_links(
            connection, delayed_at, exact_gatherings=by_gathering, exact_matches=by_match,
            unconfirmed_captures=unconfirmed_captures,
        )
        for row in delayed:
            await self._link_capture_result(
                connection, row, actor_user_id=_TELEGRAM_ACTOR, idempotency_key=str(row["match_id"]), source=source,
            )

    async def _delayed_capture_links(
        self, connection: aiosqlite.Connection, now: datetime, *, exact_gatherings: Collection[str],
        exact_matches: Collection[int], unconfirmed_captures: Collection[tuple[int, str, str, str]] = (),
    ) -> list[aiosqlite.Row]:
        # An unresolved exact candidate keeps both endpoints reserved for the organizer.
        manual_pairs = await self._manual_capture_pairs(connection, now)
        gathering_counts = Counter(row["id"] for row in manual_pairs)
        match_counts = Counter(row["match_id"] for row in manual_pairs)
        links = []
        for row in manual_pairs:
            if (row["id"] in exact_gatherings or row["match_id"] in exact_matches
                    or gathering_counts[row["id"]] != 1 or match_counts[row["match_id"]] != 1):
                continue
            starts_at = datetime.fromisoformat(row["starts_at"])
            latest_start = starts_at + _CAPTURE_MANUAL_DELAY
            if not (now >= latest_start and starts_at < datetime.fromisoformat(row["played_at"]) <= latest_start
                    and self._capture_direction_matches(row["title"], row["capture_direction"], require_known=True)
                    and self._capture_opponent_matches(row)):
                continue
            _, opponent = _capture_opponent(row["title"])
            if any(
                match_id != row["match_id"] and direction == row["capture_direction"]
                and opponent == "".join(_notice_text(name).split())
                and starts_at <= datetime.fromisoformat(played_at) <= latest_start
                for match_id, played_at, name, direction in unconfirmed_captures
            ):
                continue
            if await self._has_original_telegram_capture(connection, row["id"], row["starts_at"]):
                links.append(row)
        return links

    async def _has_original_telegram_capture(
        self, connection: aiosqlite.Connection, gathering_id: str, starts_at: str,
    ) -> bool:
        async with connection.execute(
            """
            SELECT 1 FROM family_gathering_changes original
            JOIN family_telegram_capture_receipts receipt ON receipt.gathering_id=original.gathering_id
               AND receipt.guild_id=original.guild_id AND receipt.message_key=original.idempotency_key
               AND receipt.event_key=original.request_hash
            WHERE original.guild_id=? AND original.gathering_id=? AND original.version=1
              AND original.action='create' AND original.actor_user_id=? AND original.operation_key=?
              AND json_extract(original.detail_json,'$.schedule.starts_at.to')=?
              AND NOT EXISTS (
                  SELECT 1 FROM family_gathering_changes later
                  WHERE later.gathering_id=original.gathering_id AND later.guild_id=original.guild_id AND later.version>1
                    AND (later.action='reopen' OR json_type(later.detail_json,'$.schedule.title') IS NOT NULL
                         OR json_type(later.detail_json,'$.schedule.starts_at') IS NOT NULL
                         OR json_type(later.detail_json,'$.schedule.template_key') IS NOT NULL)
              )
            """, (self.guild_id, gathering_id, _TELEGRAM_ACTOR, TELEGRAM_CAPTURE_OPERATION, starts_at),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def choose_capture_result(
        self, gathering_id: str, *, match_id: int, version: int, actor_user_id: int, idempotency_key: str,
        source: RosterSnapshot,
    ) -> dict[str, Any]:
        async with self.database.transaction() as connection:
            event = await self._event(connection, gathering_id)
            existing = await self._capture_link(connection, gathering_id)
            if existing is not None and existing["match_id"] == match_id:
                return existing
            if existing is not None or event["version"] != version:
                raise GatheringConflict("Сбор уже изменён. Обновите его перед привязкой итога.")
            for row in await self._manual_capture_pairs(connection, self.clock(), gathering_id=gathering_id):
                if row["match_id"] == match_id:
                    await self._link_capture_result(
                        connection, row, actor_user_id=actor_user_id, idempotency_key=idempotency_key, source=source,
                    )
                    return self._capture_result_fields(row)
            raise GatheringConflict("Этот подтверждённый итог уже связан с другим сбором или больше не подходит.")

    async def _link_capture_result(
        self, connection: aiosqlite.Connection, result: aiosqlite.Row, *, actor_user_id: int, idempotency_key: str,
        source: RosterSnapshot,
    ) -> None:
        gathering_id, match_id = result["id"], result["match_id"]
        now = _timestamp()
        await connection.execute(
            """
            INSERT INTO family_gathering_capture_links(gathering_id,guild_id,match_id,linked_at,actor_user_id)
            VALUES(?,?,?,?,?)
            """, (gathering_id, self.guild_id, match_id, now, actor_user_id),
        )
        key = f"{_CAPTURE_RESULT_OPERATION}{match_id}:{idempotency_key}"
        if result["status"] == "active":
            await self._update(
                connection, gathering_id, version=result["version"], action="save", marks={},
                actor_user_id=actor_user_id, idempotency_key=key, source=source, capture_match_id=match_id,
            )
        else:
            await connection.execute(
                "UPDATE family_gatherings SET version=version+1 WHERE id=? AND guild_id=?",
                (gathering_id, self.guild_id),
            )
            if publication := await self._publication(connection, gathering_id):
                await self._queue_announcement(connection, gathering_id, publication["discord_channel_id"])
            await self._record_change(
                connection, gathering_id=gathering_id, version=result["version"] + 1, actor_user_id=actor_user_id,
                action="update", operation_key=gathering_id, idempotency_key=key,
                request_hash=_fingerprint({"capture_match_id": match_id}), detail={"capture_match_id": match_id}, created_at=now,
            )

    async def capture_result_delivered(self, connection: aiosqlite.Connection, match_id: int) -> None:
        async with connection.execute(
            """
            SELECT l.gathering_id,p.discord_channel_id
            FROM family_gathering_capture_links l JOIN family_gathering_publications p USING (gathering_id)
            WHERE l.guild_id=? AND l.match_id=?
            """, (self.guild_id, match_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is not None:
            await self._queue_announcement(connection, row["gathering_id"], row["discord_channel_id"])

    def _publication_payload(self, row: aiosqlite.Row | None) -> dict[str, Any]:
        if row is None:
            return {"status": "not_requested", "channel_id": None, "message_id": None, "url": None}
        channel_id, message_id = row["discord_channel_id"], row["discord_message_id"]
        status = "published" if row["delivered_revision"] == row["revision"] else (
            "failed" if row["outbox_status"] == "dead" else "queued"
        )
        return {"status": status, "channel_id": channel_id, "message_id": message_id,
                "url": f"https://discord.com/channels/{self.guild_id}/{channel_id}/{message_id}" if message_id else None}

    async def _published_fields(
        self, connection: aiosqlite.Connection, event: aiosqlite.Row, rsvps: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        voice_channel_id = event["voice_channel_id"]
        return {
            "publication": self._publication_payload(await self._publication(connection, event["id"])),
            **self._response_counts(event, rsvps),
            "voice_channel_url": f"https://discord.com/channels/{self.guild_id}/{voice_channel_id}" if voice_channel_id else None,
        }

    @staticmethod
    def _response_counts(event: aiosqlite.Row, rsvps: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, int]]:
        if event["auto_capture"]:
            return {}
        return {"rsvp_counts": {
            value: sum(row["response"] == value for row in rsvps.values()) for value in RSVP_RESPONSES
        }}

    async def detail(self, gathering_id: str, source: RosterSnapshot) -> dict[str, Any]:
        async with self.database.read_transaction() as connection:
            event = await self._event(connection, gathering_id)
            return await self._detail(connection, event, source)

    async def list(self, *, offset: int, source: RosterSnapshot) -> dict[str, Any]:
        async with self.database.read_transaction() as connection:
            async with connection.execute(
                f"""
                WITH page AS (
                    SELECT g.*, {_AUTO_CAPTURE_SQL} AS auto_capture FROM family_gatherings g WHERE g.guild_id=?
                    ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
                )
                SELECT page.*,
                    COUNT(CASE WHEN p.online = 1 THEN 1 END) AS online_count,
                    COUNT(CASE WHEN p.attendance = 'attended' THEN 1 END) AS attended_count,
                    COUNT(CASE WHEN p.attendance = 'absent' THEN 1 END) AS absent_count,
                    COUNT(CASE WHEN p.attendance = 'unmarked' THEN 1 END) AS unmarked_count
                FROM page LEFT JOIN family_gathering_participants p ON p.gathering_id=page.id AND p.canonical_static_id IS NULL
                GROUP BY page.id ORDER BY page.created_at DESC, page.id DESC
                """,
                (self.guild_id, PAGE_SIZE + 1, offset),
            ) as cursor:
                rows = await cursor.fetchall()

            summaries = []
            now = self.clock()
            bindings = await self._bindings(connection)
            page = rows[:PAGE_SIZE]
            capture_attendance = await self._capture_attendance(
                connection, [row["id"] for row in page if _template_key(row) == "capture"],
            )
            for row in page:
                rsvps = await self._rsvps(connection, row, bindings)
                leaves = await self._leaves(connection, row, rsvps)
                if row["status"] == "active":
                    participants = await self._participants(connection, row["id"])
                    _, voice_users = await self._voice_snapshot(connection, row["voice_channel_id"])
                    participants = self._canonical_participants(participants, source, bindings, rsvps, voice_users=voice_users)
                    counts = _counts(list(participants.values()), leaves)
                elif leaves:
                    saved = await self._participants(connection, row["id"])
                    counts = _counts([p for p in saved.values() if p["canonical_static_id"] is None], leaves)
                else:
                    counts = {
                        key: row[f"{key}_count"]
                        for key in ("online", "attended", "absent", "unmarked")
                    }
                summaries.append({
                    **_summary(row, counts, now), **await self._published_fields(connection, row, rsvps),
                    "capture_attendance": _capture_attendance_payload(capture_attendance.get(row["id"])),
                })
        return {
            "gatherings": summaries,
            "next_offset": offset + PAGE_SIZE if len(rows) > PAGE_SIZE else None,
        }

    async def history(self, gathering_id: str, *, offset: int) -> dict[str, Any]:
        async with self.database.read_transaction() as connection:
            await self._event(connection, gathering_id)
            async with connection.execute(
                """
                SELECT version,actor_user_id,action,detail_json,created_at,idempotency_key FROM family_gathering_changes
                WHERE gathering_id=? AND guild_id=? ORDER BY version DESC LIMIT ? OFFSET ?
                """, (gathering_id, self.guild_id, PAGE_SIZE + 1, offset),
            ) as cursor:
                rows = await cursor.fetchall()
            actors = await self._actor_names(connection, [row["actor_user_id"] for row in rows])
        return {
            "history": [{
                **{key: row[key] for key in ("version", "action", "created_at")},
                "actor_user_id": str(row["actor_user_id"]), "actor_name": (
                    ("Majestic API" if row["idempotency_key"].startswith(_CAPTURE_RESULT_OPERATION) else "Majestic · Telegram")
                    if row["actor_user_id"] == _TELEGRAM_ACTOR else actors.get(row["actor_user_id"])
                ),
                "detail": {key: value for key, value in json.loads(row["detail_json"]).items()
                           if key in {"changes", "schedule", "publication", "capture_match_id"}},
            } for row in rows[:PAGE_SIZE]],
            "next_offset": offset + PAGE_SIZE if len(rows) > PAGE_SIZE else None,
        }

    async def replace_voice_channels(
        self, options: Sequence[tuple[int, str]], *, text_options: Sequence[tuple[int, str]] = (),
    ) -> None:
        now = _timestamp()
        entries = [(self.guild_id, kind, str(channel_id), name, now)
                   for kind, channels in (("voice", options), ("text", text_options))
                   for channel_id, name in channels]
        async with self.database.transaction() as connection:
            await connection.execute("DELETE FROM family_gathering_channels WHERE guild_id=?", (self.guild_id,))
            await connection.executemany(
                "INSERT INTO family_gathering_channels VALUES (?,?,?,?,?)", entries,
            )
            await connection.execute(
                """
                DELETE FROM family_gathering_voice_snapshots AS v WHERE v.guild_id=? AND NOT EXISTS (
                    SELECT 1 FROM family_gathering_channels c WHERE c.guild_id=v.guild_id
                        AND c.kind='voice' AND c.channel_id=v.channel_id
                )
                """, (self.guild_id,),
            )

    async def channels(self) -> dict[str, Any]:
        cutoff = (datetime.now(UTC) - DISCORD_SNAPSHOT_MAX_AGE).isoformat().replace("+00:00", "Z")
        rows = await self.database.fetchall(
            """
            SELECT kind,channel_id,name,observed_at FROM family_gathering_channels
            WHERE guild_id=? AND observed_at>=? ORDER BY name COLLATE NOCASE,channel_id
            """, (self.guild_id, cutoff),
        )
        return {
            **{f"{kind}_channels": [{"id": row["channel_id"], "name": row["name"]} for row in rows if row["kind"] == kind]
               for kind in ("voice", "text")},
            "observed_at": max((row["observed_at"] for row in rows), default=None),
        }

    async def _require_channel(self, connection: aiosqlite.Connection, channel_id: str, kind: str) -> None:
        cutoff = (datetime.now(UTC) - DISCORD_SNAPSHOT_MAX_AGE).isoformat().replace("+00:00", "Z")
        async with connection.execute(
            "SELECT 1 FROM family_gathering_channels WHERE guild_id=? AND channel_id=? AND kind=? AND observed_at>=?",
            (self.guild_id, channel_id, kind, cutoff),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise GatheringConflict("Канал Discord недоступен. Дождитесь обновления списка каналов.")

    async def active_voice_channel_ids(self) -> list[int]:
        rows = await self.database.fetchall(
            "SELECT DISTINCT voice_channel_id FROM family_gatherings WHERE guild_id=? AND status='active' AND voice_channel_id IS NOT NULL",
            (self.guild_id,),
        )
        return [int(row["voice_channel_id"]) for row in rows]

    async def record_voice_presence(self, channel_id: int, users: Sequence[int], observed_at: str) -> None:
        seen = datetime.fromisoformat(observed_at)
        if seen.tzinfo is None or seen > datetime.now(UTC):
            raise ValueError("voice observation requires a past timestamp with an offset")
        observed_at = seen.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        channel = str(channel_id)
        users_json = _json(sorted(set(users)))
        await self.database.execute(
            """
            INSERT INTO family_gathering_voice_snapshots(guild_id,channel_id,observed_at,user_ids_json)
            SELECT ?,?,?,? WHERE EXISTS(
                SELECT 1 FROM family_gathering_channels WHERE guild_id=? AND kind='voice' AND channel_id=?
            )
            ON CONFLICT(guild_id,channel_id) DO UPDATE SET observed_at=excluded.observed_at,user_ids_json=excluded.user_ids_json
            WHERE excluded.observed_at >= family_gathering_voice_snapshots.observed_at
            """, (self.guild_id, channel, observed_at, users_json, self.guild_id, channel),
        )

    async def record_operation_voice_presence(self, users: Sequence[int], observed_at: str) -> None:
        """Record one observation of all eligible members in the guild's regular voice rooms."""
        seen = datetime.fromisoformat(observed_at)
        if seen.tzinfo is None or seen > datetime.now(UTC):
            raise ValueError("voice observation requires a past timestamp with an offset")
        observed_epoch = int(seen.timestamp())
        previous = self._operation_voice_observed_at
        if previous is not None and observed_epoch <= previous:
            return
        # A confirmed voice window lies inside [scheduled_at, scheduled_at + VOICE_ATTENDANCE_WINDOW].
        # Keep this precheck broader than the write: a pending ACK can commit before the transaction.
        may_have_window = users and await self.database.fetchval(
            """SELECT 1 FROM family_operations
               WHERE state='published' AND starts_at<=:at AND ends_at>=:at AND EXISTS (
                   SELECT 1 FROM family_gatherings g WHERE g.guild_id=:guild
                     AND unixepoch(g.starts_at) BETWEEN :earliest AND :at
               ) LIMIT 1""",
            {"at": observed_epoch, "earliest": observed_epoch - VOICE_ATTENDANCE_WINDOW, "guild": self.guild_id},
        )
        if may_have_window:
            async with self.database.transaction() as connection:
                previous = self._operation_voice_observed_at
                if previous is not None and observed_epoch <= previous:
                    return
                await record_gathering_voice_observation(
                    connection, guild_id=self.guild_id, users_json=_json(sorted(set(users))),
                    observed_at=observed_epoch, previous_at=previous, observer_id=self._voice_observer_id,
                )
        self._operation_voice_observed_at = max(observed_epoch, self._operation_voice_observed_at or 0)

    async def _queue_announcement(
        self, connection: aiosqlite.Connection, gathering_id: str, channel_id: str, *, from_telegram: bool = False,
    ) -> None:
        async with connection.execute(
            """
            INSERT INTO family_gathering_publications(gathering_id,revision,discord_channel_id) VALUES (?,1,?)
            ON CONFLICT(gathering_id) DO UPDATE SET revision=family_gathering_publications.revision+1
            RETURNING revision,discord_message_id
            """, (gathering_id, channel_id),
        ) as cursor:
            publication = await cursor.fetchone()
        revision = publication["revision"]
        if not from_telegram and revision > 1 and publication["discord_message_id"] is None:
            async with connection.execute(
                "SELECT topic FROM outbox WHERE dedupe_key=?",
                (f"gathering:{gathering_id}:announcement:{revision - 1}",),
            ) as cursor:
                previous = await cursor.fetchone()
            from_telegram = previous is not None and previous["topic"] == GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC
        topic = GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC if from_telegram else GATHERING_ANNOUNCEMENT_TOPIC
        await self.outbox.enqueue(
            topic, "gathering", gathering_id, {"guild_id": self.guild_id, "revision": revision},
            dedupe_key=f"gathering:{gathering_id}:announcement:{revision}", connection=connection,
        )

    async def get_announcement(self, gathering_id: str) -> dict[str, Any] | None:
        async with self.database.read_transaction() as connection:
            try:
                event = await self._event(connection, gathering_id)
            except GatheringNotFound:
                return None
            publication = await self._publication(connection, gathering_id)
            if publication is None:
                return None
            rsvps = await self._rsvps(connection, event, await self._bindings(connection))
            async with connection.execute(
                """
                WITH requests AS (
                    SELECT created_at,operation_key,version FROM family_gathering_changes
                    WHERE gathering_id=? AND guild_id=? AND json_extract(detail_json, '$.publication')='requested'
                )
                SELECT (SELECT created_at FROM requests ORDER BY version LIMIT 1) AS first_requested_at,
                       (SELECT operation_key FROM requests ORDER BY version DESC LIMIT 1) AS latest_operation_key
                """, (gathering_id, self.guild_id),
            ) as cursor:
                requests = await cursor.fetchone()
            return {
                **{key: event[key] for key in (
                    "id", "title", "status", "created_at", "starts_at", "location", "voice_channel_id", "group_id", "group_tag",
                )},
                "template_key": _template_key(event),
                "reminder_minutes": json.loads(event["reminder_minutes_json"]),
                **{key: publication[key] for key in ("revision", "delivered_revision", "discord_channel_id", "discord_message_id")},
                "publication_status": self._publication_payload(publication)["status"],
                "publication_requested_at": requests["first_requested_at"] or event["created_at"],
                "publication_requested_by_telegram": requests["latest_operation_key"] == TELEGRAM_CAPTURE_OPERATION,
                "auto_capture": bool(event["auto_capture"]),
                **self._response_counts(event, rsvps),
                "capture_result": await self._capture_link(connection, gathering_id)
                if event["status"] == "saved" and _template_key(event) == "capture" else None,
            }

    async def save_announcement_receipt(
        self, gathering_id: str, revision: int, discord_channel_id: int, discord_message_id: int,
        *, capture_ping_at: datetime | None = None, capture_starts_at: str | None = None,
    ) -> bool:
        # Keep the first message ID if an edit queued a newer revision while Discord was sending.
        async with self.database.transaction() as connection:
            starts_at = None
            if capture_ping_at is not None:
                async with connection.execute(
                    """
                    SELECT 1 FROM family_gatherings g
                    JOIN family_gathering_publications p ON p.gathering_id=g.id
                    WHERE g.id=? AND g.guild_id=? AND g.status='active' AND p.discord_message_id IS NULL
                      AND g.starts_at=?
                    """, (gathering_id, self.guild_id, capture_starts_at),
                ) as cursor:
                    capture = await cursor.fetchone()
                if capture is not None:
                    starts_at = capture_starts_at
            async with connection.execute(
                """
                UPDATE family_gathering_publications SET delivered_revision=?,discord_message_id=?
                WHERE gathering_id=? AND revision>=? AND discord_channel_id=?
                  AND (revision=? OR discord_message_id IS NULL)
                  AND EXISTS (SELECT 1 FROM family_gatherings WHERE id=? AND guild_id=?)
                  AND (discord_message_id IS NULL OR discord_message_id=?)
                """, (revision, str(discord_message_id), gathering_id, revision, str(discord_channel_id), revision,
                        gathering_id, self.guild_id, str(discord_message_id)),
            ) as cursor:
                saved = cursor.rowcount == 1
            if saved:
                await record_published_gathering_voice_route(
                    connection, gathering_id=gathering_id, publication_revision=revision,
                    published_at=int(self.clock().timestamp()),
                )
            if saved and starts_at is not None:
                assert capture_ping_at is not None
                await connection.execute(
                    """
                    INSERT INTO family_gathering_capture_ping_receipts(
                        gathering_id,number,discord_channel_id,discord_message_id,sent_at
                    ) VALUES (?,1,?,?,?) ON CONFLICT(gathering_id,number) DO NOTHING
                    """, (gathering_id, str(discord_channel_id), str(discord_message_id), capture_ping_at.isoformat()),
                )
                for number in range(2, 6):
                    await self.outbox.enqueue(
                        GATHERING_CAPTURE_PING_TOPIC, "gathering", gathering_id,
                        {"guild_id": self.guild_id, "number": number, "starts_at": starts_at},
                        dedupe_key=f"gathering:{gathering_id}:capture_ping:{number}",
                        available_at=capture_ping_at + _TELEGRAM_CAPTURE_PING_INTERVAL * (number - 1),
                        connection=connection,
                    )
            return saved

    async def confirmed_capture_ping(self, gathering_id: str, number: int) -> int | None:
        value = await self.database.fetchval(
            """
            SELECT r.discord_message_id FROM family_gathering_capture_ping_receipts r
            JOIN family_gatherings g ON g.id=r.gathering_id
            WHERE g.guild_id=? AND r.gathering_id=? AND r.number=?
            """, (self.guild_id, gathering_id, number),
        )
        return int(value) if value is not None else None

    async def save_capture_ping_receipt(
        self, gathering_id: str, number: int, channel_id: int, announcement_id: int, message_id: int,
        sent_at: datetime,
    ) -> bool:
        changed = await self.database.execute(
            """
            INSERT INTO family_gathering_capture_ping_receipts(
                gathering_id,number,discord_channel_id,discord_message_id,sent_at
            )
            SELECT p.gathering_id,?,?,?,? FROM family_gathering_publications p
            JOIN family_gatherings g ON g.id=p.gathering_id
            WHERE g.guild_id=? AND p.gathering_id=? AND p.discord_channel_id=? AND p.discord_message_id=?
            ON CONFLICT(gathering_id,number) DO UPDATE SET sent_at=family_gathering_capture_ping_receipts.sent_at
            WHERE family_gathering_capture_ping_receipts.discord_channel_id=excluded.discord_channel_id
              AND family_gathering_capture_ping_receipts.discord_message_id=excluded.discord_message_id
            """, (number, str(channel_id), str(message_id), sent_at.isoformat(),
                  self.guild_id, gathering_id, str(channel_id), str(announcement_id)),
        )
        return changed == 1

    async def schedule_for_member(self, user_id: int, *, upcoming_id: str | None = None) -> dict[str, dict[str, Any]]:
        now = self.clock()
        query = f"""
            WITH candidates AS (
                SELECT g.id,g.title,g.created_at,coalesce(g.template_activity,g.template_key) AS template_key,
                       {_AUTO_CAPTURE_SQL} AS auto_capture,
                       g.starts_at,g.location,g.voice_channel_id,c.name AS voice_channel_name,
                       p.discord_channel_id,p.discord_message_id,p.revision AS publication_revision,
                       i.user_id IS NOT NULL AS has_binding,r.response,
                       julianday(g.starts_at) AS scheduled_at,julianday(?) AS checked_at
                FROM family_gatherings g
                JOIN family_gathering_publications p ON p.gathering_id=g.id
                LEFT JOIN family_gathering_channels c ON c.guild_id=g.guild_id
                    AND c.kind='voice' AND c.channel_id=g.voice_channel_id
                LEFT JOIN member_identities i ON i.guild_id=g.guild_id AND i.user_id=?
                    AND i.proof IN ('accepted','roster','admin')
                LEFT JOIN family_gathering_rsvps r ON r.gathering_id=g.id AND r.user_id=i.user_id
                    AND r.primary_static_id=i.static_id AND r.binding_revision=i.binding_revision
                WHERE g.guild_id=? AND g.status='active'
                    AND p.discord_message_id IS NOT NULL AND p.delivered_revision=p.revision
                    AND (g.template_key='capture' OR julianday(g.starts_at)>julianday(?))
                    AND NOT EXISTS (SELECT 1 FROM family_gathering_capture_links l WHERE l.gathering_id=g.id)
            ), current_card AS (
                SELECT * FROM candidates WHERE scheduled_at<=checked_at ORDER BY scheduled_at DESC,id LIMIT 1
            ), upcoming_card AS (
                SELECT * FROM candidates WHERE scheduled_at>checked_at AND id=coalesce(?,id)
                ORDER BY scheduled_at,id LIMIT 1
            )
            SELECT 'current' AS phase,* FROM current_card
            UNION ALL
            SELECT 'upcoming' AS phase,* FROM upcoming_card
            """
        async with self.database.read_transaction() as connection:
            rows = await connection.execute_fetchall(
                query, (now.isoformat(), user_id, self.guild_id, (now - _MEMBER_GATHERING_WINDOW).isoformat(), upcoming_id),
            )
            cards = {}
            for row in rows:
                card = dict(row)
                card["auto_capture"] = bool(row["auto_capture"])
                if card["auto_capture"]:
                    card["response"] = None
                created_at = card.pop("created_at")
                card["awaiting_result"] = _gathering_phase(row["template_key"], row["starts_at"], now) == "awaiting_result"
                if row["has_binding"]:
                    leaves = await gathering_leaves(
                        connection, self.guild_id, row["id"], row["starts_at"], created_at, user_id=user_id,
                    )
                    if leaves:
                        card["leave"] = next(iter(leaves.values()))
                cards[row["phase"]] = card
            return cards

    async def next_for_member(self, user_id: int) -> dict[str, Any] | None:
        cards = await self.schedule_for_member(user_id)
        current = cards.get("current")
        if current is not None and current["scheduled_at"] == current["checked_at"]:
            return current
        return cards.get("upcoming") or current

    async def set_rsvp(
        self, gathering_id: str, user_id: int, response: str, *, channel_id: int, message_id: int,
        publication_revision: int | None = None,
    ) -> bool:
        if response not in RSVP_RESPONSES:
            raise ValueError("unknown RSVP response")
        async with self.database.transaction() as connection:
            cursor = await connection.execute(
                f"""
                INSERT INTO family_gathering_rsvps(gathering_id,user_id,primary_static_id,binding_revision,response,updated_at)
                SELECT g.id,i.user_id,i.static_id,i.binding_revision,?,? FROM family_gatherings g
                JOIN family_gathering_publications p ON p.gathering_id=g.id
                JOIN member_identities i ON i.guild_id=g.guild_id AND i.user_id=?
                WHERE g.id=? AND g.guild_id=? AND g.status='active' AND i.proof IN ('accepted','roster','admin')
                  AND NOT {_AUTO_CAPTURE_SQL}
                  AND p.discord_channel_id=? AND p.discord_message_id=? AND p.delivered_revision=p.revision
                  AND (? IS NULL OR p.revision=?)
                  AND (g.template_key='capture' OR g.starts_at IS NULL OR julianday(g.starts_at)>julianday(?))
                  AND NOT EXISTS (SELECT 1 FROM family_gathering_capture_links l WHERE l.gathering_id=g.id)
                ON CONFLICT(gathering_id,user_id) DO UPDATE SET response=excluded.response,
                    primary_static_id=excluded.primary_static_id,binding_revision=excluded.binding_revision,
                    updated_at=CASE WHEN (response,primary_static_id,binding_revision)
                        IS (excluded.response,excluded.primary_static_id,excluded.binding_revision)
                        THEN updated_at ELSE excluded.updated_at END
                """, (response, _timestamp(), user_id, gathering_id, self.guild_id, str(channel_id), str(message_id),
                      publication_revision, publication_revision, (self.clock() - _MEMBER_GATHERING_WINDOW).isoformat()),
            )
            return cursor.rowcount == 1

    async def _receipt(
        self, connection: aiosqlite.Connection, *, actor_user_id: int,
        operation_key: str, idempotency_key: str, request_hash: str,
    ) -> str | None:
        async with connection.execute(
            """
            SELECT gathering_id, request_hash FROM family_gathering_changes
            WHERE guild_id=? AND actor_user_id=? AND operation_key=? AND idempotency_key=?
            """,
            (self.guild_id, actor_user_id, operation_key, idempotency_key),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        if not hmac.compare_digest(row["request_hash"], request_hash):
            raise GatheringConflict("Ключ запроса уже использован для другого изменения.")
        return row["gathering_id"]

    async def _record_change(
        self, connection: aiosqlite.Connection, *, gathering_id: str, version: int,
        actor_user_id: int, action: str, operation_key: str, idempotency_key: str,
        request_hash: str, detail: Mapping[str, Any], created_at: str,
    ) -> None:
        await connection.execute(
            """
            INSERT INTO family_gathering_changes(
                gathering_id,guild_id,version,actor_user_id,action,operation_key,
                idempotency_key,request_hash,detail_json,created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                gathering_id, self.guild_id, version, actor_user_id, action, operation_key,
                idempotency_key, request_hash, _json(detail), created_at,
            ),
        )

    @staticmethod
    async def _persist_participants(
        connection: aiosqlite.Connection, gathering_id: str,
        participants: dict[str, dict[str, Any]],
    ) -> None:
        await connection.executemany(
            """
            INSERT INTO family_gathering_participants(
                gathering_id,static_id,name,rank,online,attendance,attendance_version,attendance_actor_user_id,
                attendance_updated_at,canonical_static_id,characters_json,voice_state,voice_observed_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(gathering_id,static_id) DO UPDATE SET
                name=excluded.name,rank=excluded.rank,online=excluded.online,attendance=excluded.attendance,
                attendance_version=excluded.attendance_version,attendance_actor_user_id=excluded.attendance_actor_user_id,
                attendance_updated_at=excluded.attendance_updated_at,canonical_static_id=excluded.canonical_static_id,
                characters_json=excluded.characters_json,voice_state=excluded.voice_state,voice_observed_at=excluded.voice_observed_at
            """,
            [
                (gathering_id, *(row[key] for key in (
                    "static_id", "name", "rank", "online", "attendance", "attendance_version", "attendance_actor_user_id",
                    "attendance_updated_at", "canonical_static_id", "characters_json", "voice_state", "voice_observed_at",
                )))
                for row in participants.values()
            ],
        )

    async def create(
        self, *, title: str, actor_user_id: int, idempotency_key: str, source: RosterSnapshot,
        schedule: Mapping[str, ScheduleValue] | None = None,
        publish_channel_id: str | None = None,
    ) -> dict[str, Any]:
        schedule = _schedule_values(schedule)
        _require_schedule_date(schedule.get("template_key"), schedule.get("starts_at"), schedule.get("reminder_minutes"))
        request = {"title": title, **schedule}
        if publish_channel_id is not None:
            request["publish_channel_id"] = publish_channel_id
        request_hash = _fingerprint(request)
        async with self.database.transaction() as connection:
            gathering_id = await self._receipt(
                connection, actor_user_id=actor_user_id, operation_key="create",
                idempotency_key=idempotency_key, request_hash=request_hash,
            )
            if gathering_id is None:
                gathering_id = await self._create(
                    connection, title=title, actor_user_id=actor_user_id, idempotency_key=idempotency_key,
                    source=source, schedule=schedule, publish_channel_id=publish_channel_id,
                    operation_key="create", request_hash=request_hash,
                )
            event = await self._event(connection, gathering_id)
            return await self._detail(connection, event, source)

    async def _create(
        self, connection: aiosqlite.Connection, *, title: str, actor_user_id: int, idempotency_key: str,
        source: RosterSnapshot, schedule: Mapping[str, ScheduleValue], publish_channel_id: str | None,
        operation_key: str, request_hash: str,
    ) -> str:
        gathering_id, now = uuid4().hex, _timestamp()
        voice_channel_id = schedule.get("voice_channel_id")
        if voice_channel_id is not None:
            await self._require_channel(connection, voice_channel_id, "voice")
        if publish_channel_id is not None:
            await self._require_channel(connection, publish_channel_id, "text")
        await connection.execute(
            """
            INSERT INTO family_gatherings(
                id,guild_id,title,status,version,created_at,observed_at,source_status,
                template_key,template_extension,template_activity,starts_at,location,voice_channel_id,group_id,reminder_minutes_json
            ) VALUES (?,?,?,'active',1,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (gathering_id, self.guild_id, title, now, source.observed_at, source.status,
             *_template_columns(schedule.get("template_key")), schedule.get("starts_at"), schedule.get("location"),
             voice_channel_id, schedule.get("group_id"), _json(schedule.get("reminder_minutes", []))),
        )
        participants: dict[str, dict[str, Any]] = {}
        self._merge_online(participants, source)
        await self._persist_participants(connection, gathering_id, participants)
        detail = {
            "source_status": source.status, "observed_at": source.observed_at,
            "added_static_ids": sorted(participants),
            "schedule": {key: {"from": None, "to": value} for key, value in schedule.items() if value is not None},
        }
        if publish_channel_id is not None:
            await self._queue_announcement(
                connection, gathering_id, publish_channel_id, from_telegram=operation_key == TELEGRAM_CAPTURE_OPERATION,
            )
            detail["publication"] = "requested"
        await self._record_change(
            connection, gathering_id=gathering_id, version=1, actor_user_id=actor_user_id,
            action="create", operation_key=operation_key, idempotency_key=idempotency_key,
            request_hash=request_hash, created_at=now, detail=detail,
        )
        return gathering_id

    async def _telegram_manual_candidates(
        self, connection: aiosqlite.Connection, starts_at: datetime,
    ) -> list[aiosqlite.Row]:
        async with connection.execute(
            """
            SELECT g.id, g.status, g.title, g.location, g.version, g.voice_channel_id
            FROM family_gatherings g
            WHERE g.guild_id=? AND g.template_key='capture' AND strftime('%Y-%m-%dT%H:%M', g.starts_at)=?
              AND NOT EXISTS (
                SELECT 1 FROM family_telegram_capture_receipts r WHERE r.guild_id=g.guild_id AND r.gathering_id=g.id
              )
            """, (self.guild_id, starts_at.strftime("%Y-%m-%dT%H:%M")),
        ) as cursor:
            return await cursor.fetchall()

    async def _publish_linked_telegram_gathering(
        self, connection: aiosqlite.Connection, event: aiosqlite.Row, *, channel_id: str,
        voice_channel_id: str, message_key: str, event_key: str,
    ) -> None:
        gathering_id = event["id"]
        if event["status"] != "active" or await self._publication(connection, gathering_id) is not None:
            return
        await self._require_channel(connection, channel_id, "text")
        detail: dict[str, Any] = {"publication": "requested"}
        if event["voice_channel_id"] is None:
            await self._require_channel(connection, voice_channel_id, "voice")
            detail["schedule"] = {"voice_channel_id": {"from": None, "to": voice_channel_id}}
        await connection.execute(
            "UPDATE family_gatherings SET version=version+1,voice_channel_id=COALESCE(voice_channel_id,?) WHERE id=?",
            (voice_channel_id, gathering_id),
        )
        await self._queue_announcement(connection, gathering_id, channel_id, from_telegram=True)
        await self._record_change(
            connection, gathering_id=gathering_id, version=event["version"] + 1, actor_user_id=_TELEGRAM_ACTOR,
            action="update", operation_key=TELEGRAM_CAPTURE_OPERATION, idempotency_key=message_key,
            request_hash=event_key, created_at=_timestamp(), detail=detail,
        )

    async def _save_started_telegram_captures(
        self, connection: aiosqlite.Connection, *, next_gathering_id: str, now: datetime, source: RosterSnapshot,
    ) -> None:
        async with connection.execute(
            """
            SELECT g.id, g.version FROM family_gatherings g
            JOIN family_gathering_changes created ON created.gathering_id=g.id AND created.guild_id=g.guild_id
                AND created.version=1 AND created.action='create'
            WHERE g.guild_id=? AND g.status='active' AND g.template_key='capture' AND g.id<>?
              AND created.operation_key=? AND created.actor_user_id=?
              AND julianday(g.starts_at)<=julianday(?)
              AND NOT EXISTS (
                  SELECT 1 FROM family_gathering_changes reopened
                  WHERE reopened.gathering_id=g.id AND reopened.action='reopen'
              )
            """, (self.guild_id, next_gathering_id, TELEGRAM_CAPTURE_OPERATION, _TELEGRAM_ACTOR, now.isoformat()),
        ) as cursor:
            started = await cursor.fetchall()
        for gathering in started:
            await self._update(
                connection, gathering["id"], version=gathering["version"], action="save", marks={},
                actor_user_id=_TELEGRAM_ACTOR, idempotency_key=f"next-telegram-capture:{next_gathering_id}", source=source,
            )

    async def ingest_telegram_capture(
        self, notice: MajesticCaptureNotice, *, message_key: str, channel_id: str, voice_channel_id: str,
        source: RosterSnapshot, reminder_minutes: Sequence[int] = (), received_at: datetime | None = None,
    ) -> dict[str, str | None]:
        """Publish a verified future capture and its Telegram receipt in one transaction."""
        starts_at = notice.starts_at.astimezone(UTC)
        start_label = starts_at.isoformat(timespec="seconds").replace("+00:00", "Z")
        message_key = hashlib.sha256(message_key.encode("utf-8")).hexdigest()
        event_key = _fingerprint({
            "starts_at": start_label, "server": _notice_text(notice.server), "direction": notice.direction,
            "opponent": "".join(_notice_text(notice.opponent).split()), "square_code": notice.square_code,
        })
        async with self.database.transaction() as connection:
            async with connection.execute(
                "SELECT gathering_id FROM family_telegram_capture_receipts WHERE guild_id=? AND message_key=?",
                (self.guild_id, message_key),
            ) as cursor:
                receipt = await cursor.fetchone()
            if receipt is not None:
                return {"status": "duplicate", "gathering_id": receipt["gathering_id"]}
            now = self.clock()
            if starts_at <= now:
                return {"status": "expired", "gathering_id": None}

            async with connection.execute(
                "SELECT gathering_id FROM family_telegram_capture_receipts WHERE guild_id=? AND event_key=? LIMIT 1",
                (self.guild_id, event_key),
            ) as cursor:
                prior = await cursor.fetchone()
            if prior is not None:
                status, gathering_id = "duplicate", prior["gathering_id"]
            else:
                candidates = await self._telegram_manual_candidates(connection, starts_at)
                status, gathering_id = "ambiguous", None
                if candidates:
                    matches = []
                    for candidate in candidates:
                        summary = _notice_text(f"{candidate['title']} {candidate['location'] or ''}")
                        if _contains_phrase(summary, _notice_text(notice.square_code)) or (
                            _contains_phrase(summary, _notice_text(notice.opponent))
                            and _contains_phrase(summary, _notice_text(notice.square_name))
                        ):
                            matches.append(candidate)
                    if len(matches) == 1:
                        status, gathering_id = "matched", matches[0]["id"]
                        await self._publish_linked_telegram_gathering(
                            connection, matches[0], channel_id=channel_id, voice_channel_id=voice_channel_id,
                            message_key=message_key, event_key=event_key,
                        )
                else:
                    title_prefix = "Атака" if notice.direction == "attack" else "Оборона"
                    schedule = _schedule_values({
                        "template_key": "capture", "starts_at": start_label,
                        "location": f"{notice.square_name} · {notice.square_code}"[:200],
                        "voice_channel_id": voice_channel_id, "reminder_minutes": list(reminder_minutes),
                    })
                    status, gathering_id = "created", await self._create(
                        connection, title=f"{title_prefix} · {notice.opponent}"[:120], actor_user_id=_TELEGRAM_ACTOR,
                        idempotency_key=message_key, source=source, schedule=schedule, publish_channel_id=channel_id,
                        operation_key=TELEGRAM_CAPTURE_OPERATION, request_hash=event_key,
                    )
                    await self._save_started_telegram_captures(
                        connection, next_gathering_id=gathering_id, now=now, source=source,
                    )
            await connection.execute(
                """
                INSERT INTO family_telegram_capture_receipts(guild_id,message_key,event_key,gathering_id,created_at,received_at)
                VALUES (?,?,?,?,?,?)
                """, (self.guild_id, message_key, event_key, gathering_id, _timestamp(),
                      received_at.astimezone(UTC).isoformat() if received_at is not None else None),
            )
            return {"status": status, "gathering_id": gathering_id}

    async def publish(
        self, gathering_id: str, *, version: int, channel_id: str | None,
        actor_user_id: int, idempotency_key: str, source: RosterSnapshot,
    ) -> dict[str, Any]:
        request_hash = _fingerprint({"version": version, "action": "publish"})
        async with self.database.transaction() as connection:
            event = await self._event(connection, gathering_id)
            replay = await self._receipt(
                connection, actor_user_id=actor_user_id, operation_key=gathering_id,
                idempotency_key=idempotency_key, request_hash=request_hash,
            )
            if replay is not None:
                return await self._detail(connection, event, source)
            if event["version"] != version or event["status"] != "active":
                raise GatheringConflict("Сбор уже изменён. Откройте актуальную карточку перед публикацией.")
            previous = await self._publication(connection, gathering_id)
            destination = previous["discord_channel_id"] if previous is not None else channel_id
            if destination is None:
                raise GatheringConflict("Канал для объявлений о сборах ещё не настроен.")
            await self._require_channel(connection, destination, "text")
            await self._queue_announcement(connection, gathering_id, destination)
            await connection.execute("UPDATE family_gatherings SET version=version+1 WHERE id=?", (gathering_id,))
            await self._record_change(
                connection, gathering_id=gathering_id, version=version + 1, actor_user_id=actor_user_id,
                action="update", operation_key=gathering_id, idempotency_key=idempotency_key,
                request_hash=request_hash, created_at=_timestamp(), detail={"publication": "requested"},
            )
            return await self._detail(connection, await self._event(connection, gathering_id), source)

    async def apply_overlay_tag(
        self, *, actor_user_id: int, channel_id: str, request_id: str, group_id: str, tag_label: str,
        gathering_id: str | None = None, allow_other_organizers: bool = False,
    ) -> str:
        code = normalize_group_id(group_id)
        if code is None:
            raise InvalidGatheringGroupId("Укажите groupID.")
        tag = normalize_overlay_tag({
            "request_id": request_id, "group_code": code, "tag_label": tag_label, "channel_id": channel_id,
        })
        if gathering_id is not None and (not isinstance(gathering_id, str) or not re.fullmatch(r"[0-9a-f]{32}", gathering_id)):
            raise ValueError("Некорректный идентификатор сбора.")
        values = {"group_id": code, "group_tag": tag.tag_label}
        request_hash = _fingerprint({**values, "channel_id": tag.channel_id, "gathering_id": gathering_id})
        label = tag.tag_label.casefold()
        template = _OVERLAY_TEMPLATES.get(label)
        async with self.database.transaction() as connection:
            replay = await self._receipt(
                connection, actor_user_id=actor_user_id, operation_key="overlay",
                idempotency_key=tag.request_id, request_hash=request_hash,
            )
            if replay is not None:
                return replay

            async with connection.execute(
                """
                SELECT g.id,g.title,g.template_key,g.template_extension,g.template_activity,g.version,g.group_id,g.group_tag
                FROM family_gatherings g JOIN family_gathering_publications p ON p.gathering_id=g.id
                LEFT JOIN outbox o ON o.dedupe_key='gathering:' || g.id || ':announcement:' || p.revision
                WHERE g.guild_id=? AND g.status='active' AND p.discord_channel_id=?
                  AND (p.delivered_revision=p.revision OR o.status IN ('pending','processing'))
                  AND (? IS NULL OR g.id=?)
                  AND (? OR EXISTS (
                    SELECT 1 FROM family_gathering_changes c WHERE c.gathering_id=g.id AND c.guild_id=g.guild_id
                      AND c.version=1 AND c.action='create' AND (c.actor_user_id=? OR c.operation_key=?)
                  ))
                """, (self.guild_id, tag.channel_id, gathering_id, gathering_id,
                       allow_other_organizers, actor_user_id, TELEGRAM_CAPTURE_OPERATION),
            ) as cursor:
                event = None
                async for candidate in cursor:
                    candidate_template = _template_key(candidate)
                    if (gathering_id is not None or (template is not None and candidate_template == template)
                            or (candidate_template in {None, "custom"} and candidate["title"].casefold() == label)):
                        if event is not None:
                            raise GatheringConflict("Под тег подходят несколько сборов. Укажите идентификатор нужного сбора.")
                        event = candidate
            if event is None:
                raise GatheringConflict("Подходящий активный сбор не найден. Сначала создайте и опубликуйте сбор.")

            changes = {key: {"from": event[key], "to": value} for key, value in values.items() if event[key] != value}
            await connection.execute(
                "UPDATE family_gatherings SET group_id=?,group_tag=?,version=version+1 WHERE id=? AND guild_id=?",
                (code, tag.tag_label, event["id"], self.guild_id),
            )
            if changes:
                await self._queue_announcement(connection, event["id"], tag.channel_id)
            await self._record_change(
                connection, gathering_id=event["id"], version=event["version"] + 1,
                actor_user_id=actor_user_id, action="update", operation_key="overlay", idempotency_key=tag.request_id,
                request_hash=request_hash, created_at=_timestamp(), detail={"schedule": changes},
            )
            return event["id"]

    async def update(
        self, gathering_id: str, *, version: int, action: str, marks: Mapping[str, str],
        actor_user_id: int, idempotency_key: str, source: RosterSnapshot,
        mark_versions: Mapping[str, int] | None = None, schedule: Mapping[str, ScheduleValue] | None = None,
    ) -> dict[str, Any]:
        async with self.database.transaction() as connection:
            event = await self._update(
                connection, gathering_id, version=version, action=action, marks=marks, actor_user_id=actor_user_id,
                idempotency_key=idempotency_key, source=source, mark_versions=mark_versions, schedule=schedule,
            )
            return await self._detail(connection, event, source)

    async def _update(
        self, connection: aiosqlite.Connection, gathering_id: str, *, version: int, action: str, marks: Mapping[str, str],
        actor_user_id: int, idempotency_key: str, source: RosterSnapshot,
        mark_versions: Mapping[str, int] | None = None, schedule: Mapping[str, ScheduleValue] | None = None,
        capture_match_id: int | None = None,
    ) -> aiosqlite.Row:
        schedule = _schedule_values(schedule)
        request = {"version": version, "action": action, "marks": dict(marks)}
        if schedule:
            request["schedule"] = schedule
        if mark_versions is not None:
            request["mark_versions"] = dict(mark_versions)
        request_hash = _fingerprint(request)
        event = await self._event(connection, gathering_id)
        if event["auto_capture"] and marks:
            raise GatheringConflict("Участников автоматического капта определяет официальный итог Majestic.")
        replay = await self._receipt(
            connection, actor_user_id=actor_user_id, operation_key=gathering_id,
            idempotency_key=idempotency_key, request_hash=request_hash,
        )
        if replay is not None:
            return event
        current_version = event["version"]
        if current_version != version:
            if version > current_version or action != "update" or schedule or not marks or mark_versions is None:
                raise GatheringConflict("Сбор уже изменён. Обновите его перед сохранением.")
            async with connection.execute(
                "SELECT 1 FROM family_gathering_changes WHERE gathering_id=? AND version>? AND action IN ('save','reopen') LIMIT 1",
                (gathering_id, version),
            ) as cursor:
                if await cursor.fetchone() is not None:
                    raise GatheringConflict("Сбор успели закрыть или открыть заново. Обновите его перед сохранением.")
        if (action == "save" and event["status"] == "saved"
                or action == "reopen" and event["status"] == "active"):
            raise GatheringConflict("Действие недоступно для текущего состояния сбора.")
        if event["auto_capture"] and action == "reopen" and await self._capture_link(connection, gathering_id):
            raise GatheringConflict("У автоматического капта уже есть официальный итог. Открыть сбор заново нельзя.")

        previous_reminders = json.loads(event["reminder_minutes_json"])
        starts_at = schedule.get("starts_at", event["starts_at"])
        reminder_minutes = schedule.get("reminder_minutes", previous_reminders)
        previous_template = _template_key(event)
        template = schedule.get("template_key", previous_template)
        if event["auto_capture"]:
            if "template_key" in schedule and template != "capture":
                raise GatheringConflict("Изменить формат автоматического капта нельзя. Создайте отдельный сбор.")
            if "starts_at" in schedule and not starts_at:
                raise GatheringConflict("Удалить время начала автоматического капта нельзя. Укажите дату и время.")
        _require_schedule_date(template, starts_at, reminder_minutes)
        if (previous_template != template and "box_loading" in (previous_template, template)
                and (event["status"] == "saved" or previous_template == "capture" or template == "capture")):
            raise GatheringConflict("Создайте отдельный сбор для погрузки коробок.")
        participants = await self._participants(connection, gathering_id)
        original_ids = set(participants)
        use_live_source = event["status"] == "active" or action == "reopen"
        bindings = await self._bindings(connection)
        rsvps = await self._rsvps(connection, event, bindings, reopening=action == "reopen")
        voice_channel_id = schedule.get("voice_channel_id", event["voice_channel_id"])
        if voice_channel_id is not None and voice_channel_id != event["voice_channel_id"]:
            await self._require_channel(connection, voice_channel_id, "voice")
        if use_live_source:
            for static_id in marks:
                if static_id not in participants and static_id in source.members:
                    participants[static_id] = _source_participant(source, static_id)
            voice = await self._voice_snapshot(connection, voice_channel_id)
            editable = self._canonical_participants(participants, source, bindings, rsvps, voice_users=voice[1])
            self._mark_voice(voice, editable, bindings)
        else:
            editable = {key: row for key, row in participants.items() if row["canonical_static_id"] is None}

        leaves = {}
        protected = set()
        marking_absent = "absent" in marks.values()
        moving = starts_at != event["starts_at"] and (
            not starts_at or not event["starts_at"]
            or datetime.fromisoformat(starts_at) != datetime.fromisoformat(event["starts_at"])
        )
        original_start = event["starts_at"] or event["created_at"]
        moving_started = moving and datetime.fromisoformat(original_start) <= self.clock()
        frozen = {}
        if event["status"] == "saved" and (marking_absent or moving_started):
            # Corrections must also respect the archived decision after a
            # cancellation or rebind, even when reopening in this same write.
            snapshot = await self._rsvps(connection, event, bindings) if action == "reopen" else rsvps
            frozen = await self._leaves(connection, event, snapshot)
        if moving_started:
            # Check a schedule-only request too: otherwise a later attendance
            # edit could erase an exemption by moving the start out of leave.
            original = await gathering_leaves(
                connection, self.guild_id, gathering_id, original_start, event["created_at"],
            ) if use_live_source else {}
            if any(leave["exempt"] for leave in (*original.values(), *frozen.values())):
                raise GatheringConflict(
                    "Сбор уже начался. Чтобы изменить обязательную явку, создайте новый сбор. Освобождения сохранятся."
                )
        if action == "save" or marking_absent or (
            use_live_source and any(row["attendance"] == "absent" for row in participants.values())
        ):
            leaves = await gathering_leaves(
                connection, self.guild_id, gathering_id, starts_at or event["created_at"], event["created_at"],
            )
            protected.update(key for key, leave in leaves.items() if leave["exempt"])
            protected.update(key for key, leave in frozen.items() if leave["exempt"])
        changes = {}
        now = _timestamp()
        conflicts = []

        def change_mark(participant: dict[str, Any], attendance: str) -> None:
            if participant["attendance"] != attendance:
                changes[participant["static_id"]] = {"from": participant["attendance"], "to": attendance}
                participant["attendance"] = attendance
                participant["attendance_version"] = current_version + 1
                participant["attendance_actor_user_id"] = actor_user_id
                participant["attendance_updated_at"] = now

        for static_id, attendance in marks.items():
            participant = editable.get(static_id)
            if participant is None:
                raise GatheringConflict("Состав изменился. Обновите список участников.")
            binding = bindings.get(static_id)
            primary_id = binding["primary_static_id"] if binding is not None else static_id
            if attendance == "absent" and (static_id in protected or primary_id in protected):
                raise GatheringConflict(
                    f"Участник #{static_id} освобождён от обязательной явки. Пропуск поставить нельзя."
                )
            if mark_versions is not None and participant["attendance_version"] != mark_versions[static_id]:
                conflicts.append(participant)
                continue
            change_mark(participant, attendance)
        if conflicts:
            actors = await self._actor_names(connection, [row["attendance_actor_user_id"] for row in conflicts
                                                         if row["attendance_actor_user_id"] is not None])
            fields = ("static_id", "attendance", "attendance_version", "attendance_updated_at",
                      "attendance_actor_user_id", "attendance_actor_name")
            raise GatheringConflict("Некоторые отметки уже изменил другой организатор.", conflicts=[
                {key: value for key, value in self._row_payload(row, bindings, rsvps, actors).items() if key in fields}
                for row in conflicts
            ])

        status = "saved" if action == "save" else "active" if action == "reopen" else event["status"]
        saved_at = now if action == "save" else event["saved_at"] if status == "saved" else None
        observed_at = source.observed_at if use_live_source else event["observed_at"]
        source_status = source.status if use_live_source else event["source_status"]
        # Freeze the public leave alongside each real participant's response.
        # Older readers ignore the extra field and never count a null response.
        if action == "save":
            for static_id in editable.keys() & leaves.keys():
                rsvps[static_id] = {
                    "response": None, "updated_at": None, **rsvps.get(static_id, {}), "leave": leaves[static_id],
                }
        rsvp_snapshot = _json(rsvps) if action == "save" else event["rsvp_snapshot_json"] if status == "saved" else None
        cursor = await connection.execute(
            """
            UPDATE family_gatherings SET status=?,saved_at=?,version=version+1,observed_at=?,source_status=?,
                title=?,template_key=?,template_extension=?,template_activity=?,starts_at=?,location=?,voice_channel_id=?,group_id=?,
                reminder_minutes_json=?,rsvp_snapshot_json=?
            WHERE id=? AND guild_id=? AND version=?
            """,
            (status, saved_at, observed_at, source_status, schedule.get("title", event["title"]),
             *_template_columns(template), starts_at,
             schedule.get("location", event["location"]), voice_channel_id, schedule.get("group_id", event["group_id"]),
             _json(reminder_minutes), rsvp_snapshot,
             gathering_id, self.guild_id, current_version),
        )
        if cursor.rowcount != 1:
            raise GatheringConflict("Сбор уже изменён. Обновите его перед сохранением.")
        if use_live_source:
            for static_id, row in participants.items():
                binding = bindings.get(static_id)
                primary = binding["primary_static_id"] if binding is not None else static_id
                row["canonical_static_id"] = primary if primary != static_id and primary in editable else None
        participants.update(editable)
        if use_live_source and leaves:
            # A prior absence (including on a secondary) would otherwise
            # override voice evidence even though it no longer counts here.
            for static_id, participant in participants.items():
                primary_id = participant["canonical_static_id"] or static_id
                if participant["attendance"] == "absent" and leaves.get(primary_id, {}).get("exempt"):
                    change_mark(participant, "unmarked")
        await self._persist_participants(connection, gathering_id, participants)
        previous_schedule = {**dict(event), "template_key": previous_template, "reminder_minutes": previous_reminders}
        schedule_changes = {key: {"from": previous_schedule[key], "to": value}
                            for key, value in schedule.items() if value != previous_schedule[key]}
        if status != event["status"] or schedule_changes:
            publication = await self._publication(connection, gathering_id)
            if publication is not None:
                await self._queue_announcement(connection, gathering_id, publication["discord_channel_id"])
        await self._record_change(
            connection, gathering_id=gathering_id, version=current_version + 1, actor_user_id=actor_user_id,
            action=action, operation_key=gathering_id, idempotency_key=idempotency_key,
            request_hash=request_hash, created_at=now,
            detail={
                "changes": changes, "added_static_ids": sorted(participants.keys() - original_ids),
                "source_status": source_status, "observed_at": observed_at, "schedule": schedule_changes,
                **({"capture_match_id": capture_match_id} if capture_match_id is not None else {}),
            },
        )
        return await self._event(connection, gathering_id)
