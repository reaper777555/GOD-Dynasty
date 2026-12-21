from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import aiosqlite

from .activity import ActivityService
from .db import Database
from .outbox import FAMILY_REPORT_RESEND_TOPIC, FAMILY_REPORT_TODAY_TOPIC, FAMILY_REPORT_TOPIC, OutboxService
from .security import PersonalDataCipher, PersonalDataError


_SETTINGS_KEY = "family_reports"
_SCHEDULE_EFFECTIVE_AT = "schedule_effective_at"
_RECIPIENT_EFFECTIVE_AT = "recipient_effective_at"
_SNOWFLAKE = re.compile(r"[1-9][0-9]{14,19}\Z")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")
MANUAL_REPORT_REVISION = "manual"
_RESEND_REVISION = re.compile(r"resend-[0-9a-f]{32}\Z")
_BIRTHDAY_CACHE_SIZE = 256
_APPLICATION_PREVIEW_MAX_BYTES = 2048
_FIRST_ACCEPTANCES = """
    SELECT application_id, actor_user_id, created_at
    FROM (
        SELECT application_id, actor_user_id, created_at,
               row_number() OVER (
                   PARTITION BY application_id ORDER BY replace(replace(created_at,'Z',''),'+00:00',''), rowid
               ) AS acceptance_order
        FROM application_events WHERE event_type='status_changed' AND to_status='accepted'
    )
    WHERE acceptance_order=1
"""


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _receipt_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def report_notification_key(guild_id: int, day: date, recipient_id: str, revision: str | None, *, include_today: bool = False) -> str:
    base = f"report:{guild_id}:{day.isoformat()}:{recipient_id}"
    if include_today:
        base += ":today"
    return f"{base}:revision:{revision}" if revision is not None else base


def valid_manual_report_revision(value: object) -> bool:
    return isinstance(value, str) and (value == MANUAL_REPORT_REVISION or bool(_RESEND_REVISION.fullmatch(value)))


def _manual_report_key(guild_id: int, day: date, revision: str = MANUAL_REPORT_REVISION, *, include_today: bool = False) -> str:
    kind = "today" if include_today else "manual"
    key = f"family-report-{kind}:{guild_id}:{day.isoformat()}"
    return key if revision == MANUAL_REPORT_REVISION else f"{key}:{revision}"


def _birthday(value: object) -> tuple[int, int] | None:
    raw = str(value or "").strip()
    try:
        if len(raw) == 10:
            parsed = date.fromisoformat(raw)
        else:
            match = re.fullmatch(r"([0-9]{1,2})[./-]([0-9]{1,2})", raw)
            if not match:
                return None
            day, month = map(int, match.groups())
            parsed = date(2000, month, day)
    except ValueError:
        return None
    return parsed.day, parsed.month


def _birthday_from_answers(answers: object) -> tuple[int, int] | None:
    if not isinstance(answers, Mapping):
        return None
    return _birthday(answers.get("birthday")) or _birthday(
        f"{answers.get('birthday_day', '')}.{answers.get('birthday_month', '')}"
    )


@dataclass(frozen=True, slots=True)
class FamilyReportSettings:
    enabled: bool = False
    delivery_time: str = "07:00"
    recipient_ids: tuple[str, ...] = ()
    voice_idle_days: int = 7
    birthday_horizon_days: int = 14
    recruiter_idle_days: int = 14

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> FamilyReportSettings:
        enabled = payload.get("enabled")
        delivery_time = payload.get("delivery_time")
        recipient_ids = payload.get("recipient_ids")
        idle = payload.get("voice_idle_days")
        horizon = payload.get("birthday_horizon_days")
        recruiter_idle = payload.get("recruiter_idle_days", 14)
        if type(enabled) is not bool:
            raise ValueError("Укажите, включена ли сводка.")
        if not isinstance(delivery_time, str) or not _CLOCK.fullmatch(delivery_time):
            raise ValueError("Время указывается в формате ЧЧ:ММ.")
        if not isinstance(recipient_ids, list) or len(recipient_ids) > 20 or any(
            not isinstance(value, str) or not _SNOWFLAKE.fullmatch(value) or int(value) >= 2**63
            for value in recipient_ids
        ):
            raise ValueError("Укажите до 20 действительных Discord ID.")
        unique_ids = tuple(dict.fromkeys(recipient_ids))
        if enabled and not unique_ids:
            raise ValueError("Добавьте хотя бы одного получателя.")
        if type(idle) is not int or not 1 <= idle <= 90:
            raise ValueError("Порог отсутствия в голосе: от 1 до 90 дней.")
        if type(horizon) is not int or not 1 <= horizon <= 60:
            raise ValueError("Период ближайших дней рождения: от 1 до 60 дней.")
        if type(recruiter_idle) is not int or not 1 <= recruiter_idle <= 90:
            raise ValueError("Порог давности последнего приёма: от 1 до 90 дней.")
        return cls(enabled, delivery_time, unique_ids, idle, horizon, recruiter_idle)


@dataclass(frozen=True, slots=True)
class ScheduledReportDispatch:
    day: date
    scheduled_at: datetime
    effective_at: datetime
    settings: FamilyReportSettings


def _schedule_identity(settings: FamilyReportSettings) -> tuple[bool, str]:
    return settings.enabled, settings.delivery_time


def _scheduling_timestamp(value: object) -> datetime:
    timestamp = datetime.fromisoformat(str(value))
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("Family report schedule timestamp must have a timezone")
    return timestamp


@dataclass(frozen=True, slots=True)
class Birthday:
    user_id: int
    day: int
    month: int
    public_greeting: bool = False

    def next_on_or_after(self, today: date) -> date:
        def in_year(year: int) -> date:
            try:
                return date(year, self.month, self.day)
            except ValueError:
                # 29 February is the only validated date missing in some years.
                return date(year, 2, 28)

        candidate = in_year(today.year)
        return candidate if candidate >= today else in_year(today.year + 1)


class FamilyReports:
    def __init__(self, database: Database, cipher: PersonalDataCipher, *, timezone: str) -> None:
        self.database = database
        self.cipher = cipher
        self.timezone = ZoneInfo(timezone)
        self._application_birthdays: OrderedDict[tuple[str, int, bytes], bytes] = OrderedDict()

    def day_start(self, day: date) -> datetime:
        return datetime.combine(day, time.min, tzinfo=self.timezone)

    def report_window(self, dispatch_day: date, now: datetime, *, include_today: bool) -> tuple[date, datetime, datetime]:
        day = dispatch_day if include_today else dispatch_day - timedelta(days=1)
        end = self.day_start(day + timedelta(days=1))
        return day, self.day_start(day), min(now, end) if include_today else end

    async def settings(self, *, connection: aiosqlite.Connection | None = None) -> FamilyReportSettings:
        query = "SELECT value_json FROM service_settings WHERE setting_key=?"
        if connection is None:
            row = await self.database.fetchone(query, (_SETTINGS_KEY,))
        else:
            async with connection.execute(query, (_SETTINGS_KEY,)) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return FamilyReportSettings()
        return FamilyReportSettings.from_payload(json.loads(str(row["value_json"])))

    async def save_settings(
        self, settings: FamilyReportSettings, *, actor_user_id: int, connection: aiosqlite.Connection,
        now: datetime | None = None,
    ) -> None:
        previous = await (await connection.execute(
            "SELECT value_json,updated_at FROM service_settings WHERE setting_key=?", (_SETTINGS_KEY,),
        )).fetchone()
        updated = now if now is not None else datetime.now(UTC)
        if updated.tzinfo is None or updated.utcoffset() is None:
            raise ValueError("Family report schedule timestamp must have a timezone")
        updated_at = updated.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        effective_at = updated_at
        previous_recipients: dict[str, str] = {}
        if previous is not None:
            old = json.loads(str(previous["value_json"]))
            old_settings = FamilyReportSettings.from_payload(old)
            if _schedule_identity(old_settings) == _schedule_identity(settings):
                effective_at = old.get(_SCHEDULE_EFFECTIVE_AT, str(previous["updated_at"]))
                recorded = old.get(_RECIPIENT_EFFECTIVE_AT, {})
                previous_recipients = {
                    recipient_id: recorded.get(recipient_id, effective_at) for recipient_id in old_settings.recipient_ids
                }
        recipient_effective_at = {
            recipient_id: previous_recipients.get(recipient_id, updated_at) for recipient_id in settings.recipient_ids
        }
        await connection.execute(
            """
            INSERT INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES(?,?,?,?)
            ON CONFLICT(setting_key) DO UPDATE SET value_json=excluded.value_json,
                updated_by=excluded.updated_by, updated_at=excluded.updated_at
            """,
            (_SETTINGS_KEY, json.dumps({
                **asdict(settings),
                _SCHEDULE_EFFECTIVE_AT: effective_at,
                _RECIPIENT_EFFECTIVE_AT: recipient_effective_at,
            }), actor_user_id, updated_at),
        )

    async def due_dispatches(
        self, now: datetime, *, connection: aiosqlite.Connection | None = None,
    ) -> tuple[ScheduledReportDispatch, ...]:
        """Return due dispatches up to one local day back, keeping original receipt dates."""
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Family report clock must have a timezone")
        query = "SELECT value_json,updated_at FROM service_settings WHERE setting_key=?"
        if connection is None:
            row = await self.database.fetchone(query, (_SETTINGS_KEY,))
        else:
            async with connection.execute(query, (_SETTINGS_KEY,)) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return ()
        values = json.loads(str(row["value_json"]))
        settings = FamilyReportSettings.from_payload(values)
        if not settings.enabled:
            return ()
        effective_at = _scheduling_timestamp(values.get(_SCHEDULE_EFFECTIVE_AT, row["updated_at"]))
        recorded = values.get(_RECIPIENT_EFFECTIVE_AT, {})
        recipient_effective_at = {
            recipient_id: _scheduling_timestamp(recorded.get(recipient_id, effective_at))
            for recipient_id in settings.recipient_ids
        }
        today = now.astimezone(self.timezone).date()
        delivery_time = time.fromisoformat(settings.delivery_time)
        dispatches: list[ScheduledReportDispatch] = []
        for day in (today - timedelta(days=1), today):
            scheduled_at = datetime.combine(day, delivery_time, tzinfo=self.timezone)
            if effective_at <= scheduled_at <= now:
                recipients = tuple(
                    recipient_id for recipient_id in settings.recipient_ids
                    if recipient_effective_at[recipient_id] <= scheduled_at
                )
                if recipients:
                    dispatches.append(ScheduledReportDispatch(
                        day, scheduled_at, effective_at, replace(settings, recipient_ids=recipients),
                    ))
        return tuple(dispatches)

    async def due_settings(self, now: datetime) -> FamilyReportSettings | None:
        today = now.astimezone(self.timezone).date()
        return next((dispatch.settings for dispatch in await self.due_dispatches(now) if dispatch.day == today), None)

    async def automatic_dispatch_current(
        self, dispatch: ScheduledReportDispatch, recipient_id: str, *, now: datetime,
    ) -> bool:
        return any(
            current.day == dispatch.day and current.scheduled_at == dispatch.scheduled_at
            and current.effective_at == dispatch.effective_at and recipient_id in current.settings.recipient_ids
            for current in await self.due_dispatches(now)
        )

    async def daily_preview(self, day: date, activity: ActivityService, *, include_today: bool = False,
                            now: datetime | None = None) -> dict[str, Any]:
        report_day, start, end = self.report_window(day, now or datetime.now(UTC), include_today=include_today)
        activity_totals, accepted = await asyncio.gather(
            self.daily_activity(report_day, activity, observed_until=end if include_today else None),
            self.accepted_between(start, end),
        )
        return {
            "report_date": report_day.isoformat(),
            **({"observed_at": _utc(end)} if include_today else {}),
            **activity_totals,
            "accepted": len(accepted),
        }

    async def daily_activity(
        self, day: date, activity: ActivityService, *, observed_until: datetime | None = None,
    ) -> dict[str, int | None]:
        cutoff = {"observed_until": observed_until} if observed_until is not None else {}
        roster, totals, messages = await asyncio.gather(
            self.database.fetchall("SELECT user_id FROM family_member_observations WHERE has_family_role=1"),
            activity.preview_day(day, **cutoff), self.counted_messages(day, **cutoff),
        )
        member_ids = {int(row["user_id"]) for row in roster}
        voice = {row.user_id: row.voice_seconds for row in totals if row.user_id in member_ids and row.voice_seconds > 0}
        return {
            "voice_seconds": sum(voice.values()) if member_ids else None,
            "messages": sum(messages.get(user_id, 0) for user_id in member_ids) if member_ids else None,
            "active_members": len(voice.keys() | (messages.keys() & member_ids)) if member_ids else None,
            "member_count": len(member_ids) if member_ids else None,
        }

    async def queue_manual_report(
        self, guild_id: int, now: datetime, *, connection: aiosqlite.Connection, expected_revision: str | None = None,
        include_today: bool = False,
    ) -> tuple[date, int, bool]:
        day = now.astimezone(self.timezone).date()
        existing = await self._manual_report_row(guild_id, day, connection=connection, include_today=include_today)
        if existing is not None:
            state = await self._manual_report_state(guild_id, day, existing, connection=connection, include_today=include_today)
            if expected_revision is None or expected_revision != state["revision"]:
                return day, state["total"], False
            if existing["status"] != "sent" or state["status"] != "sent":
                raise ValueError("Повторная отправка доступна после доставки предыдущей сводки.")
        elif expected_revision is not None:
            raise ValueError("Сначала отправьте сводку.")
        settings = await self.settings(connection=connection)
        if not settings.recipient_ids:
            raise ValueError("Укажите получателей и сохраните настройки сводки.")
        revision = MANUAL_REPORT_REVISION if expected_revision is None else f"resend-{uuid.uuid4().hex}"
        topic = FAMILY_REPORT_TOPIC if expected_revision is None else FAMILY_REPORT_RESEND_TOPIC
        if include_today:
            topic = FAMILY_REPORT_TODAY_TOPIC
        await OutboxService(self.database, clock=lambda: now).enqueue(
            topic, "family_report", day.isoformat(),
            {"day": day.isoformat(), "settings": asdict(settings), "revision": revision, "include_today": include_today},
            dedupe_key=_manual_report_key(guild_id, day, revision, include_today=include_today), connection=connection,
        )
        return day, len(settings.recipient_ids), True

    async def queue_manual_report_retry(
        self, guild_id: int, day: date, now: datetime, *, connection: aiosqlite.Connection,
        expected_revision: str, retry_generation: int, include_today: bool = False,
    ) -> tuple[date, int, bool]:
        if not valid_manual_report_revision(expected_revision) or type(retry_generation) is not int or retry_generation < 0:
            raise ValueError("Обновите состояние сводки и повторите попытку.")
        if day > now.astimezone(self.timezone).date():
            raise ValueError("Дата сводки ещё не наступила.")
        row = await self._manual_report_row(guild_id, day, connection=connection, include_today=include_today)
        if row is None:
            raise ValueError("Сначала отправьте сводку.")
        payload = json.loads(row["payload_json"])
        revision = payload.get("revision", MANUAL_REPORT_REVISION)
        settings = FamilyReportSettings.from_payload(payload["settings"])
        recipients = settings.recipient_ids
        if revision != expected_revision or payload.get("retry_generation", 0) != retry_generation:
            return day, len(recipients), False
        if row["status"] not in {"sent", "dead"}:
            return day, len(recipients), False
        receipts = await self._manual_report_receipts(
            guild_id, day, recipients, revision, include_today=include_today, connection=connection,
        )
        if sum(receipt["status"] == "sent" for receipt in receipts) == len(recipients):
            return day, len(recipients), False
        retry_requested_at = max([
            now,
            *(datetime.fromisoformat(receipt["recorded_at"]) for receipt in receipts
              if receipt["status"] == "unavailable"),
        ])
        payload["retry_generation"] = retry_generation + 1
        payload["retry_requested_at"] = _receipt_time(retry_requested_at)
        changed = await connection.execute(
            """UPDATE outbox SET payload_json=?, status='pending', attempts=0, next_attempt_at=?,
                      lock_token=NULL, locked_at=NULL, last_error=NULL, sent_at=NULL
               WHERE message_id=? AND status IN ('sent', 'dead')""",
            (json.dumps(payload), now.astimezone(UTC).isoformat().replace("+00:00", "Z"), row["message_id"]),
        )
        return day, len(recipients), changed.rowcount == 1

    async def _manual_report_row(self, guild_id: int, day: date, *, revision: str | None = None,
                                 connection: aiosqlite.Connection | None = None, include_today: bool = False) -> aiosqlite.Row | None:
        key = _manual_report_key(guild_id, day, revision or MANUAL_REPORT_REVISION, include_today=include_today)
        query = "SELECT message_id,payload_json,status,created_at FROM outbox WHERE dedupe_key=?"
        args = (key,)
        if revision is None:
            query += " OR dedupe_key GLOB ? ORDER BY rowid DESC LIMIT 1"
            args = (key, f"{key}:resend-*")
        if connection is None:
            return await self.database.fetchone(query, args)
        async with connection.execute(query, args) as cursor:
            return await cursor.fetchone()

    async def manual_report_requested_at(
        self, guild_id: int, day: date, *, revision: str, include_today: bool,
    ) -> datetime:
        row = await self._manual_report_row(guild_id, day, revision=revision, include_today=include_today)
        if row is None:
            raise ValueError("Invalid queued family report")
        return datetime.fromisoformat(row["created_at"])

    async def manual_report_delivery(self, guild_id: int, day: date, *, recipient_count: int,
                                     revision: str | None = None, include_today: bool = False) -> dict[str, Any]:
        row = await self._manual_report_row(guild_id, day, revision=revision, include_today=include_today)
        if row is None:
            return {"day": day.isoformat(), "status": "ready", "total": recipient_count, "sent": 0, "unavailable": 0}
        return await self._manual_report_state(guild_id, day, row, include_today=include_today)

    async def _manual_report_receipts(
        self, guild_id: int, day: date, recipients: tuple[str, ...], revision: str, *,
        include_today: bool, connection: aiosqlite.Connection | None,
    ) -> list[aiosqlite.Row]:
        keys = [report_notification_key(guild_id, day, recipient, revision, include_today=include_today)
                for recipient in recipients]
        query = ("SELECT status,recorded_at FROM family_notification_receipts "
                 "WHERE notification_key IN (SELECT value FROM json_each(?))")
        parameter = (json.dumps(keys),)
        if connection is None:
            return await self.database.fetchall(query, parameter)
        async with connection.execute(query, parameter) as cursor:
            return list(await cursor.fetchall())

    async def _manual_report_state(self, guild_id: int, day: date, row: aiosqlite.Row, *,
                                    connection: aiosqlite.Connection | None = None, include_today: bool) -> dict[str, Any]:
        payload = json.loads(row["payload_json"])
        settings = FamilyReportSettings.from_payload(payload["settings"])
        revision = payload.get("revision", MANUAL_REPORT_REVISION)
        receipts = await self._manual_report_receipts(
            guild_id, day, settings.recipient_ids, revision, include_today=include_today, connection=connection,
        )
        sent = sum(receipt["status"] == "sent" for receipt in receipts)
        unavailable = len(receipts) - sent
        total = len(settings.recipient_ids)
        retry_requested_at = payload.get("retry_requested_at")
        unfinished = sent + unavailable < total
        if retry_requested_at is not None:
            cutoff = datetime.fromisoformat(retry_requested_at)
            unfinished = sent + sum(
                receipt["status"] == "unavailable" and datetime.fromisoformat(receipt["recorded_at"]) > cutoff
                for receipt in receipts
            ) < total
        if sent == total:
            status = "sent"
        elif row["status"] in {"pending", "processing"} and unfinished:
            status = "queued"
        elif unavailable == total:
            status = "unavailable"
        elif sent:
            status = "partial"
        else:
            status = "failed"
        return {"day": day.isoformat(), "status": status, "total": total, "sent": sent, "unavailable": unavailable,
                "requested_at": str(row["created_at"]), "revision": revision,
                "retry_generation": payload.get("retry_generation", 0)}

    async def observe_roster(
        self, roster: Mapping[int, tuple[bool, bool]], *, display_names: Mapping[int, str] | None = None
    ) -> None:
        """Reconcile current roles without inventing assignments for existing members."""
        async with self.database.transaction() as connection:
            await connection.execute("UPDATE family_member_observations SET has_family_role=0, is_recruiter=0")
            await connection.executemany(
                """
                INSERT INTO family_member_observations(user_id,has_family_role,is_recruiter,display_name) VALUES(?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET has_family_role=excluded.has_family_role,
                    is_recruiter=excluded.is_recruiter, display_name=coalesce(excluded.display_name,display_name)
                """,
                [(user_id, int(family), int(recruiter), (display_names or {}).get(user_id))
                 for user_id, (family, recruiter) in roster.items()],
            )

    async def observe_roles(
        self, user_id: int, *, family: bool, recruiter: bool, family_added: bool,
        now: datetime, display_name: str | None = None,
    ) -> None:
        assigned_at = _utc(now) if family and family_added else None
        await self.database.execute(
            """
            INSERT INTO family_member_observations(user_id,has_family_role,is_recruiter,assigned_at,display_name)
            VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
                has_family_role=excluded.has_family_role, is_recruiter=excluded.is_recruiter,
                display_name=coalesce(excluded.display_name,display_name),
                assigned_at=CASE WHEN excluded.assigned_at IS NOT NULL AND has_family_role=0
                    THEN excluded.assigned_at ELSE assigned_at END
            """,
            (user_id, int(family), int(recruiter), assigned_at, display_name),
        )

    async def observe_voice(self, user_id: int, *, now: datetime) -> None:
        await self.database.execute(
            """
            INSERT INTO family_member_observations(user_id,last_voice_at) VALUES(?,?)
            ON CONFLICT(user_id) DO UPDATE SET
                last_voice_at=max(coalesce(last_voice_at,0),excluded.last_voice_at)
            """,
            (user_id, int(now.timestamp())),
        )

    async def record_presence(self, starts: Mapping[int, datetime], end: datetime) -> None:
        rows: list[tuple[str, int, int]] = []
        end_epoch = int(end.timestamp())
        for user_id, value in starts.items():
            start = value
            while int(start.timestamp()) < end_epoch:
                day = start.astimezone(self.timezone).date()
                next_day = self.day_start(day + timedelta(days=1))
                seconds = min(int(next_day.timestamp()), end_epoch) - int(start.timestamp())
                rows.append((day.isoformat(), user_id, seconds))
                start = next_day
        if rows:
            async with self.database.transaction() as connection:
                await connection.executemany(
                    """
                    INSERT INTO family_presence_daily VALUES(?,?,?)
                    ON CONFLICT(activity_date,user_id) DO UPDATE SET
                        online_seconds=online_seconds+excluded.online_seconds
                    """,
                    rows,
                )

    async def presence(self, day: date, *, observed_until: datetime | None = None) -> dict[int, int]:
        if observed_until is not None and observed_until < self.day_start(day + timedelta(days=1)):
            # Presence is stored only as a whole-day total.
            return {}
        rows = await self.database.fetchall(
            "SELECT user_id,online_seconds FROM family_presence_daily WHERE activity_date=?", (day.isoformat(),)
        )
        return {int(row["user_id"]): int(row["online_seconds"]) for row in rows}

    async def save_birthday(self, user_id: int, value: str, *, public_greeting: bool) -> Birthday:
        parsed = _birthday(value) if len(value.strip()) <= 5 else None
        if parsed is None:
            raise ValueError("Введите день и месяц в формате ДД.ММ, например 15.07.")
        day, month = parsed
        blob = self.cipher.encrypt_mapping({"birthday": f"{day:02d}.{month:02d}", "public_greeting": public_greeting})
        async with self.database.transaction() as connection:
            await connection.execute(
                """
                INSERT INTO family_birthday_profiles(user_id,encrypted_birthday) VALUES(?,?)
                ON CONFLICT(user_id) DO UPDATE SET encrypted_birthday=excluded.encrypted_birthday
                """,
                (user_id, blob),
            )
            await connection.execute(
                """
                INSERT INTO web_audit_events(event_id,actor_user_id,action,target_type,target_id,detail_json,created_at)
                VALUES(?,?,'birthday_profile_saved','family_profile',?,'{}',?)
                """,
                (str(uuid.uuid4()), str(user_id), str(user_id), _utc(datetime.now(UTC))),
            )
            await connection.execute("UPDATE live_topic_versions SET version=version+1 WHERE topic='roster'")
        return Birthday(user_id, day, month, public_greeting)

    async def birthdays(self, member_ids: set[int]) -> list[Birthday]:
        if not member_ids:
            return []
        birthdays: dict[int, Birthday] = {}
        async with self.database.read_transaction() as reader:
            profiles = await reader.execute_fetchall(
                "SELECT user_id, encrypted_birthday FROM family_birthday_profiles "
                "WHERE user_id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(member_ids)),),
            )
            for profile in profiles:
                try:
                    stored = self.cipher.decrypt_mapping(profile["encrypted_birthday"])
                except PersonalDataError:
                    continue
                parsed = _birthday_from_answers(stored)
                if parsed is not None:
                    user_id = int(profile["user_id"])
                    birthdays[user_id] = Birthday(user_id, *parsed, stored.get("public_greeting") is True)

            unresolved = member_ids.difference(birthdays)
            if unresolved:
                applications = await reader.execute_fetchall(
                    """
                    SELECT a.application_id, a.version, a.applicant_user_id,
                        CASE WHEN length(p.encrypted_preview) <= ? THEN p.encrypted_preview END AS preview
                    FROM applications a LEFT JOIN application_archive_previews p USING(application_id)
                    WHERE a.status='accepted' AND a.encrypted_personal_blob IS NOT NULL AND a.redacted_at IS NULL
                        AND a.applicant_user_id IN (SELECT value FROM json_each(?))
                    ORDER BY a.updated_at DESC
                    """,
                    (_APPLICATION_PREVIEW_MAX_BYTES, json.dumps(sorted(unresolved))),
                )
                for application in applications:
                    user_id = int(application["applicant_user_id"])
                    if user_id not in birthdays:
                        parsed = await self._application_birthday(reader, application)
                        if parsed is not None:
                            birthdays[user_id] = Birthday(user_id, *parsed)
        return list(birthdays.values())

    async def _application_birthday(
        self, reader: aiosqlite.Connection, application: aiosqlite.Row,
    ) -> tuple[int, int] | None:
        preview = application["preview"]
        cache_key = None
        if isinstance(preview, bytes):
            # SQLite invalidates the preview when the form changes or is redacted.
            cache_key = (application["application_id"], application["version"], sha256(preview).digest())
            if cache_key in self._application_birthdays:
                self._application_birthdays.move_to_end(cache_key)
                return _birthday_from_answers(self.cipher.decrypt_mapping(self._application_birthdays[cache_key]))

        async with reader.execute(
            "SELECT encrypted_personal_blob FROM applications WHERE application_id=?",
            (application["application_id"],),
        ) as cursor:
            row = await cursor.fetchone()
        try:
            stored = await asyncio.to_thread(self.cipher.decrypt_mapping, row["encrypted_personal_blob"])
        except PersonalDataError:
            stored = {}
        parsed = _birthday_from_answers(stored.get("answers", stored))
        if cache_key is not None:
            self._application_birthdays[cache_key] = self.cipher.encrypt_mapping({
                "birthday": f"{parsed[0]}.{parsed[1]}" if parsed is not None else "",
            })
            self._application_birthdays.move_to_end(cache_key)
            if len(self._application_birthdays) > _BIRTHDAY_CACHE_SIZE:
                self._application_birthdays.popitem(last=False)
        return parsed

    async def recruitment(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        start_iso, end_iso = _utc(start)[:19], _utc(end)[:19]
        rows = await self.database.fetchall(
            f"""
            WITH recruitment_events AS (
                SELECT actor_user_id, event_type, to_status, application_id, created_at
                FROM application_events WHERE actor_user_id IS NOT NULL
                    AND (event_type='claimed' OR (event_type='status_changed' AND
                        to_status IN ('rejected','check_refused')))
                UNION ALL
                SELECT actor_user_id, 'status_changed', 'accepted', application_id, created_at
                FROM ({_FIRST_ACCEPTANCES}) WHERE actor_user_id IS NOT NULL
                UNION ALL
                SELECT CAST(actor_user_id AS INTEGER), 'interview_call', 'invited', target_id, created_at
                FROM web_audit_events WHERE action='application_interview_call' AND target_type='application'
                    AND actor_user_id IS NOT NULL AND json_extract(detail_json,'$.result')='success'
                UNION ALL
                SELECT CAST(actor_user_id AS INTEGER), 'interview_decision', 'interview', application_id, occurred_at
                FROM event_timeline WHERE kind='interview_decision' AND source='interview'
                    AND actor_user_id IS NOT NULL AND json_extract(facts_json,'$.result')='completed'
            ), decisions AS (
                SELECT actor_user_id AS user_id,
                       count(DISTINCT CASE WHEN substr(created_at,1,19) >= ? AND event_type='claimed' THEN application_id END) AS claimed,
                       count(DISTINCT CASE WHEN substr(created_at,1,19) >= ? AND to_status='invited' THEN application_id END) AS invited,
                       count(DISTINCT CASE WHEN substr(created_at,1,19) >= ? AND to_status='interview' THEN application_id END) AS interviewed,
                       count(DISTINCT CASE WHEN substr(created_at,1,19) >= ? AND to_status='accepted' THEN application_id END) AS accepted,
                       count(DISTINCT CASE WHEN substr(created_at,1,19) >= ? AND to_status IN ('rejected','check_refused') THEN application_id END) AS rejected,
                       max(CASE WHEN to_status='accepted' THEN created_at END) AS last_accepted_at
                FROM recruitment_events WHERE substr(created_at,1,19) < ? GROUP BY actor_user_id
            ), recruiters AS (
                SELECT user_id FROM decisions
                UNION SELECT user_id FROM family_member_observations WHERE is_recruiter=1
            )
            SELECT r.user_id, coalesce(d.claimed,0) AS claimed, coalesce(d.invited,0) AS invited,
                   coalesce(d.interviewed,0) AS interviewed,
                   coalesce(d.accepted,0) AS accepted, coalesce(d.rejected,0) AS rejected,
                   d.last_accepted_at, coalesce(o.is_recruiter,0) AS current_recruiter,
                   coalesce(nullif(o.display_name,''),p.display_name,'') AS display_name
            FROM recruiters r LEFT JOIN decisions d USING(user_id)
            LEFT JOIN family_member_observations o USING(user_id)
            LEFT JOIN member_profiles p ON p.user_id=cast(r.user_id AS TEXT)
            ORDER BY accepted DESC, claimed DESC, r.user_id
            """,
            (start_iso, start_iso, start_iso, start_iso, start_iso, end_iso),
        )
        return [dict(row) for row in rows]

    async def accepted_between(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        rows = await self.database.fetchall(
            f"""
            SELECT a.applicant_user_id, e.actor_user_id, e.created_at, a.application_id,
                   coalesce(nullif(o.display_name,''),p.display_name,'') AS applicant_display_name
            FROM ({_FIRST_ACCEPTANCES}) e JOIN applications a USING(application_id)
            LEFT JOIN family_member_observations o ON o.user_id=a.applicant_user_id
            LEFT JOIN member_profiles p ON p.user_id=cast(a.applicant_user_id AS TEXT)
            WHERE substr(e.created_at,1,19) >= ? AND substr(e.created_at,1,19) < ?
            ORDER BY e.created_at, a.application_id
            """,
            (_utc(start)[:19], _utc(end)[:19]),
        )
        return [dict(row) for row in rows]

    async def counted_messages(self, day: date, *, observed_until: datetime | None = None) -> dict[int, int]:
        cutoff = observed_until.timestamp() if observed_until is not None else None
        rows = await self.database.fetchall(
            """
            SELECT user_id, count(*) AS messages FROM text_activity_events
            WHERE activity_date=? AND scoring_eligible=1
              AND (? IS NULL OR occurred_at < ?)
            GROUP BY user_id
            """,
            (day.isoformat(), cutoff, cutoff),
        )
        return {int(row["user_id"]): int(row["messages"]) for row in rows}

    async def member_activity_context(self, *, observed_until: datetime | None = None) -> dict[int, dict[str, Any]]:
        cutoff = observed_until.timestamp() if observed_until is not None else None
        rows = await self.database.fetchall(
            """
            WITH voice AS (
                SELECT user_id, max(min(ended_at, coalesce(CAST(:cutoff AS INTEGER), ended_at))) AS last_voice_segment
                FROM voice_activity_segments
                WHERE :cutoff IS NULL OR started_at < :cutoff
                GROUP BY user_id
            ),
                 users AS (SELECT user_id FROM family_member_observations UNION SELECT user_id FROM voice)
            SELECT u.user_id, o.assigned_at, coalesce(nullif(o.display_name,''),p.display_name,'') AS display_name,
                   nullif(max(coalesce(CASE WHEN :cutoff IS NULL OR o.last_voice_at < :cutoff
                                          THEN o.last_voice_at END,0),
                              coalesce(v.last_voice_segment,0)),0) AS last_voice_at
            FROM users u LEFT JOIN family_member_observations o USING(user_id) LEFT JOIN voice v USING(user_id)
            LEFT JOIN member_profiles p ON p.user_id=cast(u.user_id AS TEXT)
            """,
            {"cutoff": cutoff},
        )
        return {int(row["user_id"]): dict(row) for row in rows}

    async def notification_recorded(self, key: str, *, retry_requested_at: datetime | None = None) -> bool:
        receipt = await self.database.fetchone(
            "SELECT status,recorded_at FROM family_notification_receipts WHERE notification_key=?", (key,)
        )
        return receipt is not None and (
            retry_requested_at is None or receipt["status"] == "sent"
            or datetime.fromisoformat(receipt["recorded_at"]) > retry_requested_at
        )

    async def record_notification(
        self, key: str, *, sent: bool, now: datetime, retry_requested_at: datetime | None = None,
    ) -> None:
        status = "sent" if sent else "unavailable"
        if retry_requested_at is None:
            await self.database.execute(
                "INSERT OR IGNORE INTO family_notification_receipts VALUES(?,?,?)",
                (key, status, _utc(now)),
            )
            return
        recorded_at = _receipt_time(max(now, retry_requested_at + timedelta(microseconds=1)))
        await self.database.execute(
            """INSERT INTO family_notification_receipts VALUES(?,?,?)
               ON CONFLICT(notification_key) DO UPDATE
               SET status=excluded.status, recorded_at=excluded.recorded_at
               WHERE family_notification_receipts.status='unavailable'
                 AND (excluded.status='sent'
                      OR (CASE WHEN length(family_notification_receipts.recorded_at)=20
                               THEN substr(family_notification_receipts.recorded_at,1,19) || '.000000Z'
                               ELSE family_notification_receipts.recorded_at
                          END) < excluded.recorded_at)""",
            (key, status, recorded_at),
        )
