from __future__ import annotations

import asyncio
import hmac
import json
import sqlite3
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from math import ceil
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Mapping

import aiosqlite

from .browser_notifications import BrowserNotifications
from .db import Database
from .member_identity import MemberIdentityConflict, MemberIdentityStore, normalize_static_id, split_identity_nickname
from .member_identity_transfer import register_identity_transfer_claim, require_transferred_identity
from .member_transfer_review import manual_review
from .member_return import ReturnCaseConflict, bind_return_application, check_return_application, complete_return_application
from .member_return_staff import require_return_staff_action
from .outbox import OutboxService
from .security import PersonalDataCipher, PersonalDataError


APPLICATION_ARCHIVE_DEFAULT_PAGE_SIZE = 30
APPLICATION_ARCHIVE_MAX_PAGE_SIZE = 100
APPLICATION_ATTACHMENT_PURGE_RETRY_SECONDS = 60
APPLICATION_RETRY_SETTING_KEY = "applications.retry_policy"
APPLICATION_RETRY_DEFAULT_HOURS = 168
MAX_APPLICATION_RETRY_HOURS = 8760
DISCORD_DEPARTURE_REASON_CODE = "candidate_left_guild"
DISCORD_DEPARTURE_REASON = "Покинул сервер"
RETURN_GAME_DEPARTURE_REASON_CODE = "candidate_left_majestic_again"
RETURN_GAME_DEPARTURE_REASON = "Повторный выход из семьи в Majestic"
_ARCHIVE_ROWS_PER_REQUEST = 320
_ARCHIVE_DECRYPT_BYTES_PER_REQUEST = 24 * 1024 * 1024
_ARCHIVE_DECRYPT_ROWS_PER_BATCH = 24
_ARCHIVE_DECRYPT_BYTES_PER_BATCH = 16 * 1024 * 1024
_LEGACY_QUEUE_ROWS_PER_BATCH = 8
_ARCHIVE_PREVIEW_BACKFILL_ROWS = 32
_ARCHIVE_PREVIEW_BACKFILL_BYTES = 64 * 1024 * 1024
_StaffArchiveFields = tuple[str | None, str | None]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("application timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value.replace("Z", "+00:00"))


class ApplicationStatus(StrEnum):
    NEW = "new"
    IN_REVIEW = "in_review"
    NEEDS_INFO = "needs_info"
    INTERVIEW = "interview"
    ACCEPTED_PENDING_ROLE = "accepted_pending_role"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CHECK_REFUSED = "check_refused"
    WITHDRAWN = "withdrawn"


ACTIVE_STATUSES = frozenset(
    {
        ApplicationStatus.NEW,
        ApplicationStatus.IN_REVIEW,
        ApplicationStatus.NEEDS_INFO,
        ApplicationStatus.INTERVIEW,
        ApplicationStatus.ACCEPTED_PENDING_ROLE,
    }
)
FINAL_STATUSES = frozenset(
    {
        ApplicationStatus.ACCEPTED,
        ApplicationStatus.REJECTED,
        ApplicationStatus.CHECK_REFUSED,
        ApplicationStatus.WITHDRAWN,
    }
)
ALLOWED_TRANSITIONS: dict[ApplicationStatus, frozenset[ApplicationStatus]] = {
    ApplicationStatus.NEW: frozenset(
        {
            ApplicationStatus.IN_REVIEW,
            ApplicationStatus.ACCEPTED_PENDING_ROLE,
            ApplicationStatus.REJECTED,
            ApplicationStatus.CHECK_REFUSED,
            ApplicationStatus.WITHDRAWN,
        }
    ),
    ApplicationStatus.IN_REVIEW: frozenset(
        {
            ApplicationStatus.NEEDS_INFO,
            ApplicationStatus.INTERVIEW,
            ApplicationStatus.ACCEPTED_PENDING_ROLE,
            ApplicationStatus.REJECTED,
            ApplicationStatus.CHECK_REFUSED,
            ApplicationStatus.WITHDRAWN,
        }
    ),
    ApplicationStatus.NEEDS_INFO: frozenset(
        {
            ApplicationStatus.IN_REVIEW,
            ApplicationStatus.INTERVIEW,
            ApplicationStatus.REJECTED,
            ApplicationStatus.CHECK_REFUSED,
            ApplicationStatus.WITHDRAWN,
        }
    ),
    ApplicationStatus.INTERVIEW: frozenset(
        {
            ApplicationStatus.IN_REVIEW,
            ApplicationStatus.ACCEPTED_PENDING_ROLE,
            ApplicationStatus.REJECTED,
            ApplicationStatus.CHECK_REFUSED,
            ApplicationStatus.WITHDRAWN,
        }
    ),
    ApplicationStatus.ACCEPTED_PENDING_ROLE: frozenset(
        {ApplicationStatus.ACCEPTED, ApplicationStatus.IN_REVIEW}
    ),
    ApplicationStatus.ACCEPTED: frozenset(),
    ApplicationStatus.REJECTED: frozenset(),
    ApplicationStatus.CHECK_REFUSED: frozenset(),
    ApplicationStatus.WITHDRAWN: frozenset(),
}


class ApplicationError(RuntimeError):
    pass


class ActiveApplicationError(ApplicationError):
    pass


class ApplicationRetryError(ApplicationError):
    def __init__(self, retry_at: datetime) -> None:
        super().__init__(f"a new application may be submitted after {retry_at.isoformat()}")
        self.retry_at = retry_at


@dataclass(frozen=True, slots=True)
class ApplicationRetryPolicy:
    enabled: bool = True
    duration_hours: int = APPLICATION_RETRY_DEFAULT_HOURS

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("Укажите, действует ли срок повторной подачи.")
        if type(self.duration_hours) is not int or not 1 <= self.duration_hours <= MAX_APPLICATION_RETRY_HOURS:
            raise ValueError(f"Укажите срок повторной подачи от 1 до {MAX_APPLICATION_RETRY_HOURS} часов.")


class ApplicationAttachmentClaimError(ApplicationError):
    pass


class ApplicationAttachmentUnavailableError(ApplicationError):
    pass


class ApplicationNotFoundError(ApplicationError):
    pass


class ApplicationConflictError(ApplicationError):
    pass


class ApplicationDecisionPermissionError(ApplicationError):
    pass


SELF_REVIEW_DENIED = "Вашу заявку должен рассмотреть другой сотрудник."


class ApplicationRoleReviewRequired(MemberIdentityConflict):
    pass


class InvalidApplicationTransition(ApplicationError):
    pass


@dataclass(frozen=True, slots=True)
class ApplicationWebSubmission:
    upload_id: str
    key_digest: str
    request_digest: str


@dataclass(frozen=True, slots=True)
class ApplicationRecord:
    application_id: str
    applicant_user_id: int
    status: ApplicationStatus
    reviewer_user_id: int | None
    submitted_at: datetime
    updated_at: datetime
    rejected_at: datetime | None
    closed_at: datetime | None
    redacted_at: datetime | None
    version: int
    personal_data: dict[str, Any] | None
    closure_reason: str | None = None


_APPLICATION_METADATA_COLUMNS = """
    a.application_id, a.applicant_user_id, a.status, a.resolution, a.closure_reason,
    a.reviewer_user_id, a.submitted_at, a.updated_at, a.rejected_at, a.closed_at, a.redacted_at, a.version,
    NULL AS encrypted_personal_blob
"""


@dataclass(frozen=True, slots=True)
class ApplicationAuditEvent:
    event_id: str
    application_id: str
    event_type: str
    from_status: ApplicationStatus | None
    to_status: ApplicationStatus | None
    actor_user_id: int | None
    created_at: datetime
    detail: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class ApplicationHistoryItem:
    application_id: str
    status: ApplicationStatus
    submitted_at: datetime


@dataclass(frozen=True, slots=True)
class ApplicationArchiveItem:
    application_id: str
    applicant_user_id: str
    status: ApplicationStatus
    submitted_at: str
    updated_at: str
    version: int
    character_name: str | None
    static_id: str | None


def normalize_archive_query(text: str) -> str:
    return unicodedata.normalize("NFC", text.strip().casefold())


class ApplicationService:
    """Encrypted application workflow with optimistic transitions and durable audit."""

    def __init__(
        self,
        database: Database,
        cipher: PersonalDataCipher,
        outbox: OutboxService,
        *,
        retry_after_rejection: timedelta = timedelta(hours=APPLICATION_RETRY_DEFAULT_HOURS),
        attachment_purger: Callable[[str], Awaitable[None]] | None = None,
        identity_guild_id: int | None = None,
        browser_notifications: BrowserNotifications | None = None,
        clock=_utc_now,
    ) -> None:
        if retry_after_rejection < timedelta(0):
            raise ValueError("application retry delay cannot be negative")
        self.database = database
        self.cipher = cipher
        self.outbox = outbox
        self.retry_after_rejection = retry_after_rejection
        self._attachment_purger = attachment_purger
        self.identity_guild_id = identity_guild_id
        self.browser_notifications = browser_notifications
        self.identities = MemberIdentityStore(database, cipher, application_guild_id=identity_guild_id)
        self._clock = clock
        self._archive_slots = asyncio.Semaphore(2)

    async def _stored_retry_policy(self, connection: aiosqlite.Connection) -> ApplicationRetryPolicy | None:
        async with connection.execute(
            "SELECT value_json FROM service_settings WHERE setting_key=?", (APPLICATION_RETRY_SETTING_KEY,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        try:
            stored = json.loads(row["value_json"])
            return ApplicationRetryPolicy(enabled=stored["enabled"], duration_hours=stored["duration_hours"])
        except (ValueError, TypeError, KeyError) as exc:
            raise ApplicationError("Настройки повторной подачи заявок недоступны.") from exc

    async def retry_policy(self, *, connection: aiosqlite.Connection | None = None) -> ApplicationRetryPolicy:
        if connection is None:
            async with self.database.read_transaction() as reader:
                return await self.retry_policy(connection=reader)
        stored = await self._stored_retry_policy(connection)
        if stored is not None:
            return stored
        hours = ceil(self.retry_after_rejection / timedelta(hours=1))
        return ApplicationRetryPolicy(
            enabled=hours > 0, duration_hours=max(1, min(MAX_APPLICATION_RETRY_HOURS, hours)),
        )

    async def save_retry_policy(
        self, policy: ApplicationRetryPolicy, *, actor_user_id: int, connection: aiosqlite.Connection | None = None,
    ) -> ApplicationRetryPolicy:
        if actor_user_id <= 0:
            raise ValueError("a positive staff user ID is required")
        if connection is None:
            async with self.database.transaction() as writer:
                return await self.save_retry_policy(policy, actor_user_id=actor_user_id, connection=writer)
        await connection.execute(
            """
            INSERT INTO service_settings(setting_key, value_json, updated_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET value_json=excluded.value_json,
                updated_by=excluded.updated_by, updated_at=excluded.updated_at
            """,
            (APPLICATION_RETRY_SETTING_KEY,
             json.dumps({"enabled": policy.enabled, "duration_hours": policy.duration_hours}, separators=(",", ":")),
             actor_user_id, _iso(self._clock())),
        )
        return policy

    async def _retry_at(
        self, connection: aiosqlite.Connection, applicant_user_id: int, *, now: datetime,
    ) -> datetime | None:
        rejected = await (
            await connection.execute(
                """
                SELECT rejected_at, application_id, rowid FROM applications
                WHERE applicant_user_id=? AND status='rejected' AND rejected_at IS NOT NULL
                    AND resolution IS NOT 'check_refused'
                ORDER BY julianday(rejected_at) DESC, rtrim(rejected_at, 'Z') DESC, rowid DESC LIMIT 1
                """,
                (applicant_user_id,),
            )
        ).fetchone()
        if rejected is None:
            return None
        if await self._has_unused_retry_grant(connection, applicant_user_id, rejected["application_id"]):
            return None
        policy = await self._stored_retry_policy(connection)
        if policy is not None and not policy.enabled:
            return None
        delay = self.retry_after_rejection if policy is None else timedelta(hours=policy.duration_hours)
        if delay == timedelta(0):
            return None
        rejected_at = _parse(str(rejected["rejected_at"]))
        assert rejected_at is not None
        retry_at = rejected_at + delay
        return retry_at if now < retry_at else None

    @staticmethod
    async def _latest_submission_id(connection: aiosqlite.Connection, applicant_user_id: int) -> str | None:
        row = await (await connection.execute(
            "SELECT application_id FROM applications WHERE applicant_user_id=? ORDER BY rowid DESC LIMIT 1",
            (applicant_user_id,),
        )).fetchone()
        return row[0] if row is not None else None

    async def _has_unused_retry_grant(
        self, connection: aiosqlite.Connection, applicant_user_id: int, application_id: str,
    ) -> bool:
        grant = await (await connection.execute(
            "SELECT 1 FROM application_events WHERE application_id=? AND event_type='retry_authorized' LIMIT 1",
            (application_id,),
        )).fetchone()
        return grant is not None and await self._latest_submission_id(connection, applicant_user_id) == application_id

    async def can_authorize_retry(self, application: ApplicationRecord) -> bool:
        if application.status != ApplicationStatus.REJECTED:
            return False
        async with self.database.read_transaction() as connection:
            candidate = application.applicant_user_id
            return (
                await self._latest_submission_id(connection, candidate) == application.application_id
                and await self._retry_at(connection, candidate, now=self._clock()) is not None
            )

    async def authorize_retry(
        self, application_id: str, *, actor_user_id: int, expected_version: int, reason: str,
        protected_user_ids: frozenset[int] = frozenset(),
        allow_restricted_return_decision: bool = False,
    ) -> ApplicationRecord:
        """Permit one submission without removing history or changing a Discord binding."""
        if type(actor_user_id) is not int or actor_user_id <= 0 or type(expected_version) is not int or expected_version < 1:
            raise ValueError("Invalid actor or application version.")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
            raise ValueError("A retry reason is required.")
        async with self.database.transaction() as connection:
            row = await self._get_row(connection, application_id)
            if row is None:
                raise ApplicationNotFoundError(application_id)
            candidate = int(row["applicant_user_id"])
            if candidate == actor_user_id or candidate in protected_user_ids:
                raise ApplicationDecisionPermissionError("Нельзя разрешить повторную подачу для этого аккаунта.")
            await require_return_staff_action(
                self.database, application_id, reviewer=True,
                leadership=allow_restricted_return_decision, service=self, connection=connection,
            )
            if self._logical_status(row) != ApplicationStatus.REJECTED:
                raise ApplicationConflictError("Повторную подачу можно разрешить только после отказа.")
            if await self._latest_submission_id(connection, candidate) != application_id:
                raise ApplicationConflictError("У кандидата уже есть более новая заявка.")
            version = int(row["version"])
            granted = await self._has_unused_retry_grant(connection, candidate, application_id)
            if granted and expected_version in (version, version - 1):
                return self._record_from_row(row, include_personal=False)
            if expected_version != version:
                raise ApplicationConflictError("Заявка изменилась. Обновите карточку.")
            now = self._clock()
            if await self._retry_at(connection, candidate, now=now) is None:
                raise ApplicationConflictError("Срок ожидания уже истёк или выключен.")
            updated = await connection.execute(
                "UPDATE applications SET version=version+1,updated_at=? WHERE application_id=? AND version=?",
                (_iso(now), application_id, version),
            )
            if updated.rowcount != 1:
                raise ApplicationConflictError("Заявка изменилась. Обновите карточку.")
            await self._append_event(
                connection, application_id=application_id, event_type="retry_authorized",
                from_status=ApplicationStatus.REJECTED, to_status=ApplicationStatus.REJECTED,
                actor_user_id=actor_user_id, detail={"private_note": reason.strip()}, created_at=now,
                reason_code="one_retry_authorized",
            )
            updated_row = await self._get_row(connection, application_id)
            assert updated_row is not None
            return self._record_from_row(updated_row, include_personal=False)

    async def return_identity_fields(self, guild_id: int, applicant_user_id: int) -> dict[str, str]:
        """Use only a verified binding held by this Discord account for the return form."""
        async with self.database.read_transaction() as connection:
            identity = await self.identities.get(guild_id, applicant_user_id, connection=connection)
            if identity is None or not identity.verified:
                return {}
            rows = await (await connection.execute(
                """SELECT application_id FROM applications WHERE applicant_user_id=? AND status='accepted'
                   ORDER BY submitted_at DESC, rowid DESC LIMIT 10""",
                (applicant_user_id,),
            )).fetchall()
            names = await self._read_archive_fields(connection, [str(row["application_id"]) for row in rows])
        fields = {"static_id": identity.static_id}
        for row in rows:
            name, static = names.get(str(row["application_id"]), (None, None))
            if name and normalize_static_id(static) == identity.static_id:
                game_name, _ = split_identity_nickname(name)
                if len(game_name.split()) > 1:
                    return {**fields, "character_name": game_name}
        display_name = identity.display_name.strip()[:78]
        if display_name:
            fields["character_first_name"] = display_name
        return fields

    async def submit(
        self,
        applicant_user_id: int,
        personal_data: Mapping[str, Any],
        *,
        upload_id: str | None = None,
        upload_user_id: str | None = None,
        discord_draft_id: str | None = None,
        discord_draft_guild_id: int | None = None,
        return_case_id: int | None = None,
        return_joined_at: str | None = None,
        web_submission: ApplicationWebSubmission | None = None,
    ) -> ApplicationRecord:
        if applicant_user_id <= 0:
            raise ValueError("applicant user id must be positive")
        if not personal_data:
            raise ValueError("application personal data cannot be empty")
        if bool(upload_id) != bool(upload_user_id):
            raise ValueError("upload id and owner must be supplied together")
        if (discord_draft_id is None) != (discord_draft_guild_id is None):
            raise ValueError("Discord draft id and guild must be supplied together")
        if discord_draft_id is not None and upload_id:
            raise ValueError("Discord draft and web upload are mutually exclusive")
        if return_case_id is not None and (
            discord_draft_id is None or self.identity_guild_id is None or return_joined_at is None
        ):
            raise ReturnCaseConflict("return requires a current Discord draft")
        if web_submission is not None and (upload_id or discord_draft_id is not None):
            raise ValueError("web submission specifies its own attachment")
        if discord_draft_guild_id is not None:
            if discord_draft_guild_id <= 0 or not discord_draft_id:
                raise ValueError("Discord draft identity is invalid")
            if self.identity_guild_id not in (None, discord_draft_guild_id):
                raise ValueError("Discord draft belongs to a different guild")
        application_id = str(uuid.uuid4())
        encrypted = self.cipher.encrypt_mapping(personal_data) if web_submission is None else None
        encrypted_preview = self._encrypt_archive_preview(self._extract_archive_fields(personal_data))
        try:
            async with self.database.transaction() as connection:
                if discord_draft_id is not None and discord_draft_guild_id is not None:
                    previous = await self.get_discord_submission(
                        discord_draft_guild_id, applicant_user_id, discord_draft_id,
                        include_personal=True, connection=connection,
                    )
                    if previous is not None:
                        return previous
                if web_submission is not None:
                    previous = await self._web_submission_record(connection, applicant_user_id, web_submission)
                    if previous is not None:
                        return previous
                    upload_id, upload_user_id = web_submission.upload_id, str(applicant_user_id)
                    upload = await (
                        await connection.execute(
                            """
                            SELECT storage_name, sha256 FROM private_uploads
                            WHERE upload_id = ? AND user_id = ? AND deleted_at IS NULL AND ready_at IS NOT NULL
                            """,
                            (upload_id, upload_user_id),
                        )
                    ).fetchone()
                    if upload is None:
                        raise ApplicationAttachmentUnavailableError("application screenshot is unavailable")
                    personal_data = {
                        **personal_data,
                        "screenshot": {
                            "upload_id": upload_id,
                            "storage_name": str(upload["storage_name"]),
                            "sha256": str(upload["sha256"]),
                        },
                        "attachment_storage_key": str(upload["storage_name"]),
                    }
                    encrypted = self.cipher.encrypt_mapping(personal_data)
                active = await (
                    await connection.execute(
                        """
                        SELECT application_id FROM applications
                        WHERE applicant_user_id = ?
                          AND status IN ('new','in_review','needs_info','interview','accepted_pending_role')
                        LIMIT 1
                        """,
                        (applicant_user_id,),
                    )
                ).fetchone()
                if active is not None:
                    raise ActiveApplicationError("applicant already has an active application")
                now = self._clock()
                now_iso = _iso(now)
                retry_at = await self._retry_at(connection, applicant_user_id, now=now)
                if retry_at is not None:
                    raise ApplicationRetryError(retry_at)
                if discord_draft_id is not None:
                    consumed = await connection.execute(
                        """DELETE FROM discord_application_drafts
                           WHERE guild_id=? AND owner_id=? AND draft_id=? AND expires_at>?""",
                        (discord_draft_guild_id, applicant_user_id, discord_draft_id, int(now.timestamp())),
                    )
                    if consumed.rowcount != 1:
                        raise ActiveApplicationError("Discord draft expired or was already submitted")
                if upload_id is not None and upload_user_id is not None:
                    claimed = await connection.execute(
                        """
                        UPDATE private_uploads SET claimed_application_id = ?
                        WHERE upload_id = ? AND user_id = ? AND deleted_at IS NULL
                          AND claimed_application_id IS NULL AND ready_at IS NOT NULL
                        """,
                        (application_id, upload_id, upload_user_id),
                    )
                    if claimed.rowcount != 1:
                        raise ApplicationAttachmentClaimError(
                            "application screenshot is unavailable or already claimed"
                        )
                async with connection.execute(
                    """
                    INSERT INTO applications(
                        application_id, applicant_user_id, status, encrypted_personal_blob,
                        submitted_at, updated_at
                    ) VALUES (?, ?, 'new', ?, ?, ?)
                    RETURNING *
                    """,
                    (application_id, applicant_user_id, encrypted, now_iso, now_iso),
                ) as cursor:
                    applied = await cursor.fetchone()
                assert applied is not None
                if self.identity_guild_id is not None:
                    await bind_return_application(
                        connection, self.identity_guild_id, applicant_user_id, application_id, now,
                        expected_case_id=return_case_id, expected_joined_at=return_joined_at,
                    )
                await connection.execute(
                    "INSERT INTO application_archive_previews(application_id, encrypted_preview) VALUES (?, ?)",
                    (application_id, encrypted_preview),
                )
                if self.identity_guild_id is not None:
                    transfer_claim = discord_draft_id is not None and return_joined_at is not None and await register_identity_transfer_claim(
                        connection, self.identities, guild_id=self.identity_guild_id, user_id=applicant_user_id,
                        application_id=application_id, personal=personal_data, discord_joined_at=return_joined_at, now=now,
                    )
                    if not transfer_claim:
                        await self.identities.record_submission(
                            connection, guild_id=self.identity_guild_id, user_id=applicant_user_id, personal=personal_data,
                        )
                await self._append_event(
                    connection,
                    application_id=application_id,
                    event_type="submitted",
                    from_status=None,
                    to_status=ApplicationStatus.NEW,
                    actor_user_id=applicant_user_id,
                    detail=None,
                    created_at=now,
                )
                event_key = f"application:{application_id}:submitted"
                await self.outbox.enqueue(
                    "application.submitted",
                    "application",
                    application_id,
                    {
                        "application_id": application_id,
                        "applicant_user_id": applicant_user_id,
                        "status": ApplicationStatus.NEW.value,
                    },
                    dedupe_key=event_key,
                    connection=connection,
                )
                push = self.browser_notifications
                if push is not None and push.settings.enabled:
                    await push.enqueue(
                        applicant_user_id, category="application_status", event_key=event_key,
                        path="/join", connection=connection,
                    )
                    for recipient in await push.subscribed_application_recruiters(connection=connection):
                        if int(recipient) != applicant_user_id:
                            await push.enqueue(
                                recipient, category="application_new", event_key=event_key,
                                path="/staff/applications", staff_only=True, connection=connection,
                            )
                if web_submission is not None:
                    await connection.execute(
                        """
                        INSERT INTO application_web_submissions(applicant_user_id, key_digest, request_digest, application_id)
                        VALUES (?, ?, ?, ?)
                        """,
                        (applicant_user_id, web_submission.key_digest, web_submission.request_digest, application_id),
                    )
                if discord_draft_id is not None:
                    await connection.execute(
                        """
                        INSERT INTO application_discord_submissions(guild_id, applicant_user_id, draft_id, application_id)
                        VALUES (?, ?, ?, ?)
                        """,
                        (discord_draft_guild_id, applicant_user_id, discord_draft_id, application_id),
                    )
        except sqlite3.IntegrityError as exc:
            if "applications.applicant_user_id" in str(exc) or "idx_applications_one_active" in str(exc):
                raise ActiveApplicationError("applicant already has an active application") from exc
            raise
        return self._record_from_row(applied, include_personal=True)

    async def get_discord_submission(
        self, guild_id: int, applicant_user_id: int, draft_id: str, *,
        include_personal: bool = False, connection: aiosqlite.Connection | None = None,
    ) -> ApplicationRecord | None:
        fields = "a.*" if include_personal else _APPLICATION_METADATA_COLUMNS
        query = f"""
            SELECT {fields} FROM application_discord_submissions r JOIN applications a USING(application_id)
            WHERE r.guild_id=? AND r.applicant_user_id=? AND r.draft_id=? AND a.applicant_user_id=r.applicant_user_id
        """
        key = (guild_id, applicant_user_id, draft_id)
        if connection is None:
            row = await self.database.fetchone(query, key)
        else:
            async with connection.execute(query, key) as cursor:
                row = await cursor.fetchone()
        return None if row is None else self._record_from_row(row, include_personal=include_personal)

    async def record_discord_ticket(
        self, application_id: str, applicant_user_id: int, guild_id: int, channel_id: int,
    ) -> None:
        await self.database.execute(
            """
            INSERT INTO application_ticket_receipts(application_id,guild_id,discord_channel_id)
            SELECT application_id,?,? FROM applications
            WHERE application_id=? AND applicant_user_id=? AND closed_at IS NULL AND redacted_at IS NULL
            ON CONFLICT(application_id) DO UPDATE SET
                discord_channel_id=excluded.discord_channel_id
            WHERE application_ticket_receipts.guild_id=excluded.guild_id
              AND application_ticket_receipts.discord_channel_id<>excluded.discord_channel_id
            """,
            (guild_id, channel_id, application_id, applicant_user_id),
        )

    async def get_discord_ticket_channel(
        self, application_id: str, applicant_user_id: int, guild_id: int,
    ) -> int | None:
        row = await self.database.fetchone(
            """
            SELECT r.discord_channel_id FROM application_ticket_receipts r JOIN applications a USING(application_id)
            WHERE r.application_id=? AND a.applicant_user_id=? AND r.guild_id=?
              AND a.closed_at IS NULL AND a.redacted_at IS NULL
            """,
            (application_id, applicant_user_id, guild_id),
        )
        return int(row["discord_channel_id"]) if row is not None else None

    async def _web_submission_record(
        self, connection: aiosqlite.Connection, applicant_user_id: int, submission: ApplicationWebSubmission,
    ) -> ApplicationRecord | None:
        row = await (
            await connection.execute(
                """
                SELECT a.*, r.request_digest
                FROM application_web_submissions r JOIN applications a USING(application_id)
                WHERE r.applicant_user_id = ? AND r.key_digest = ? AND a.applicant_user_id = r.applicant_user_id
                """,
                (applicant_user_id, submission.key_digest),
            )
        ).fetchone()
        if row is None:
            return None
        if not hmac.compare_digest(row["request_digest"], submission.request_digest):
            raise ApplicationConflictError("С этим ключом уже отправлена другая версия заявки.")
        return self._record_from_row(row, include_personal=True)

    async def claim(
        self, application_id: str, reviewer_user_id: int, *, expected_version: int | None = None,
        allow_return_review: bool = False, allow_restricted_return_decision: bool = False,
    ) -> ApplicationRecord:
        if reviewer_user_id <= 0:
            raise ValueError("reviewer user id must be positive")
        now = self._clock()
        now_iso = _iso(now)
        async with self.database.transaction() as connection:
            row = await self._get_row(connection, application_id)
            if row is None:
                raise ApplicationNotFoundError(application_id)
            if int(row["applicant_user_id"]) == reviewer_user_id:
                raise ApplicationDecisionPermissionError(SELF_REVIEW_DENIED)
            await require_return_staff_action(
                self.database, application_id, reviewer=allow_return_review,
                leadership=allow_restricted_return_decision, service=self, connection=connection,
            )
            status = ApplicationStatus(str(row["status"]))
            if status == ApplicationStatus.IN_REVIEW and int(row["reviewer_user_id"] or 0) == reviewer_user_id:
                return self._record_from_row(row, include_personal=False)
            if expected_version is not None and expected_version != row["version"]:
                raise ApplicationConflictError("application version changed")
            if status != ApplicationStatus.NEW or row["reviewer_user_id"] is not None:
                raise ApplicationConflictError("application has already been claimed or moved")
            cursor = await connection.execute(
                """
                UPDATE applications
                SET status = 'in_review', reviewer_user_id = ?, updated_at = ?, version = version + 1
                WHERE application_id = ? AND status = 'new' AND reviewer_user_id IS NULL AND version = ?
                """,
                (reviewer_user_id, now_iso, application_id, int(row["version"])),
            )
            if cursor.rowcount != 1:
                raise ApplicationConflictError("application was claimed concurrently")
            await self._append_event(
                connection,
                application_id=application_id,
                event_type="claimed",
                from_status=ApplicationStatus.NEW,
                to_status=ApplicationStatus.IN_REVIEW,
                actor_user_id=reviewer_user_id,
                detail=None,
                created_at=now,
            )
            await self.outbox.enqueue(
                "application.status_changed",
                "application",
                application_id,
                {
                    "application_id": application_id,
                    "status": ApplicationStatus.IN_REVIEW.value,
                    "reviewer_user_id": reviewer_user_id,
                },
                dedupe_key=f"application:{application_id}:v{int(row['version']) + 1}",
                connection=connection,
            )
        record = await self.get(application_id)
        assert record is not None
        return record

    async def transition(
        self,
        application_id: str,
        target_status: ApplicationStatus | str,
        *,
        actor_user_id: int,
        expected_version: int | None = None,
        public_reason: str | None = None,
        private_note: str | None = None,
        role_grant_receipt: str | None = None,
        allow_pending_role_return: bool = True,
        allow_return_review: bool = False,
        allow_restricted_return_decision: bool = False,
    ) -> ApplicationRecord:
        target = ApplicationStatus(target_status)
        if actor_user_id <= 0:
            raise ValueError("actor user id must be positive")
        if target == ApplicationStatus.REJECTED and not (public_reason or "").strip():
            raise ValueError("rejection requires a public reason")
        now = self._clock()
        now_iso = _iso(now)
        async with self.database.transaction() as connection:
            row = await self._get_row(connection, application_id)
            if row is None:
                raise ApplicationNotFoundError(application_id)
            stored_current = ApplicationStatus(str(row["status"]))
            current = self._logical_status(row)
            version = int(row["version"])
            if expected_version is not None and expected_version != version:
                raise ApplicationConflictError("application version changed")
            # A late Discord audit can escalate a return after role readback.
            if target != ApplicationStatus.WITHDRAWN:
                if int(row["applicant_user_id"]) == actor_user_id:
                    raise ApplicationDecisionPermissionError(SELF_REVIEW_DENIED)
                await require_return_staff_action(
                    self.database, application_id, reviewer=allow_return_review,
                    leadership=allow_restricted_return_decision, service=self, connection=connection,
                )
            if target not in ALLOWED_TRANSITIONS[current]:
                raise InvalidApplicationTransition(f"cannot transition {current.value} to {target.value}")
            if (current == ApplicationStatus.ACCEPTED_PENDING_ROLE and target == ApplicationStatus.IN_REVIEW
                    and not allow_pending_role_return):
                raise ApplicationDecisionPermissionError("Вернуть заявку с ожидающей ролью могут рекрутеры и руководство.")
            if target == ApplicationStatus.ACCEPTED and not (role_grant_receipt or "").strip():
                raise ValueError("final acceptance requires a successful Discord role-grant receipt")
            if self.identity_guild_id is not None:
                if target == ApplicationStatus.ACCEPTED_PENDING_ROLE:
                    await self._reserve_application_static(connection, row, version + 1, actor_user_id)
                elif current == ApplicationStatus.ACCEPTED_PENDING_ROLE:
                    if target == ApplicationStatus.ACCEPTED:
                        await self._consume_application_static(connection, row, actor_user_id)
                    elif not await self._release_application_static(connection, application_id, version):
                        raise MemberIdentityConflict("Discord ещё подтверждает выдачу роли. Дождитесь сверки перед возвратом заявки.")
            reviewer_user_id = row["reviewer_user_id"]
            if target not in {ApplicationStatus.WITHDRAWN} and reviewer_user_id is None:
                if target not in {
                    ApplicationStatus.ACCEPTED_PENDING_ROLE,
                    ApplicationStatus.REJECTED,
                    ApplicationStatus.CHECK_REFUSED,
                }:
                    raise ApplicationConflictError(
                        "application must be claimed before this staff transition"
                    )
                reviewer_user_id = actor_user_id
            rejected_at = now_iso if target == ApplicationStatus.REJECTED else row["rejected_at"]
            closed_at = now_iso if target in FINAL_STATUSES else None
            # The original applications table has an immutable CHECK constraint
            # that predates the MIKI-compatible ``check_refused`` terminal
            # outcome.  Persist that outcome in the dedicated resolution column
            # while using the existing terminal storage state.  Public records,
            # audit events and outbox messages retain the distinct status.
            stored_target = (
                ApplicationStatus.WITHDRAWN
                if target == ApplicationStatus.CHECK_REFUSED
                else target
            )
            resolution = (
                ApplicationStatus.CHECK_REFUSED.value
                if target == ApplicationStatus.CHECK_REFUSED
                else None
            )
            cursor = await connection.execute(
                """
                UPDATE applications
                SET status = ?, resolution = ?, reviewer_user_id = ?, rejected_at = ?,
                    closed_at = ?, updated_at = ?, version = version + 1
                WHERE application_id = ? AND version = ? AND status = ?
                """,
                (
                    stored_target.value,
                    resolution,
                    reviewer_user_id,
                    rejected_at,
                    closed_at,
                    now_iso,
                    application_id,
                    version,
                    stored_current.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ApplicationConflictError("application changed concurrently")
            if target == ApplicationStatus.ACCEPTED and self.identity_guild_id is not None:
                await complete_return_application(
                    connection, self.identity_guild_id, int(row["applicant_user_id"]), application_id, now,
                )
            detail = None
            if public_reason or private_note or role_grant_receipt:
                detail = {
                    "public_reason": public_reason,
                    "private_note": private_note,
                    "role_grant_receipt": role_grant_receipt,
                }
            await self._append_event(
                connection,
                application_id=application_id,
                event_type="status_changed",
                from_status=current,
                to_status=target,
                actor_user_id=actor_user_id,
                detail=detail,
                created_at=now,
            )
            await self._queue_status_change(
                connection, application_id=application_id, applicant_user_id=int(row["applicant_user_id"]),
                actor_user_id=actor_user_id, current=current, target=target, version=version + 1,
                public_reason=public_reason,
            )
        record = await self.get(application_id)
        assert record is not None
        return record

    async def _application_binding(
        self, connection: aiosqlite.Connection, row: aiosqlite.Row, actor: int | None = None,
    ) -> tuple[str, int, Mapping[str, Any]]:
        assert self.identity_guild_id is not None
        application_id = str(row["application_id"])
        await require_transferred_identity(connection, application_id)
        async with connection.execute(
            "SELECT encrypted_preview FROM application_archive_previews WHERE application_id=?", (application_id,),
        ) as cursor:
            preview = await cursor.fetchone()
        blob = preview["encrypted_preview"] if preview else row["encrypted_personal_blob"]
        personal = self.cipher.decrypt_mapping(blob) if blob else {}
        static_id, revision = await self.identities.application_binding(
            connection, guild_id=self.identity_guild_id, user_id=int(row["applicant_user_id"]),
            application_id=application_id, personal=personal,
        )
        pending = row["version"] + (row["status"] != ApplicationStatus.ACCEPTED_PENDING_ROLE)
        await manual_review(connection, self, application_id, pending, static_id, revision, actor=actor)
        return static_id, revision, personal

    async def _reserve_application_static(
        self, connection: aiosqlite.Connection, row: aiosqlite.Row, pending_version: int, actor: int | None = None,
    ) -> None:
        application_id = str(row["application_id"])
        user_id = int(row["applicant_user_id"])
        guild_id = self.identity_guild_id
        assert guild_id is not None
        static_id, revision, _ = await self._application_binding(connection, row, actor)
        if await self.identities.has_static_reservation(connection, guild_id, user_id, static_id):
            raise MemberIdentityConflict("Этот Static ID уже зарезервирован в другой ожидающей заявке.")
        if await self.identities.has_legacy_pending_claim(connection, guild_id, application_id, static_id):
            raise MemberIdentityConflict("На этот Static ID есть другая ожидающая заявка. Нужна проверка администрации.")
        await connection.execute(
            """INSERT INTO application_static_reservations
                (application_id, application_version, guild_id, user_id, static_id, binding_revision)
                VALUES (?, ?, ?, ?, ?, ?)""",
            (application_id, pending_version, guild_id, user_id, static_id, revision),
        )

    async def _reservation(self, connection: aiosqlite.Connection, row: aiosqlite.Row) -> aiosqlite.Row | None:
        async with connection.execute(
            """SELECT * FROM application_static_reservations
                WHERE application_id=? AND application_version=? AND guild_id=? AND user_id=?""",
            (row["application_id"], row["version"], self.identity_guild_id, row["applicant_user_id"]),
        ) as cursor:
            return await cursor.fetchone()

    async def _consume_application_static(self, connection: aiosqlite.Connection, row: aiosqlite.Row, actor: int) -> None:
        assert self.identity_guild_id is not None
        reservation = await self._reservation(connection, row)
        static_id, revision, personal = await self._application_binding(connection, row, actor)
        if reservation is None or (reservation["static_id"], reservation["binding_revision"]) != (static_id, revision):
            raise MemberIdentityConflict("Резерв Static ID не совпадает с актуальной заявкой. Нужна сверка.")
        await connection.execute(
            "DELETE FROM application_static_reservations WHERE application_id=?", (row["application_id"],),
        )
        await self.identities.accept_application(
            connection, guild_id=self.identity_guild_id, user_id=int(row["applicant_user_id"]),
            personal=personal, role_confirmed=True,
        )

    @staticmethod
    async def _release_application_static(
        connection: aiosqlite.Connection, application_id: str, version: int, *, membership_ended: bool = False,
    ) -> bool:
        async with connection.execute(
            "SELECT application_version, role_dispatched_at FROM application_static_reservations WHERE application_id=?",
            (application_id,),
        ) as cursor:
            reservation = await cursor.fetchone()
        if reservation is None:
            return True
        if reservation["application_version"] != version or (
            reservation["role_dispatched_at"] is not None and not membership_ended
        ):
            return False
        await connection.execute(
            "DELETE FROM application_static_reservations WHERE application_id=?", (application_id,),
        )
        return True

    async def begin_discord_role_dispatch(
        self, application_id: str, *, applicant_user_id: int, expected_version: int,
        joined_at: datetime | None, role_was_present: bool, allow_review_completion: bool = False,
    ) -> bool:
        """Bind the role request to the pending application and this Discord membership."""
        if self.identity_guild_id is None:
            return role_was_present
        if joined_at is None or joined_at.utcoffset() is None:
            raise MemberIdentityConflict("Не удалось подтвердить дату входа кандидата в Discord.")
        review_required = False
        original_role_was_present = role_was_present
        async with self.database.transaction() as connection:
            row = await self._get_row(connection, application_id)
            if (
                row is None or row["version"] != expected_version or row["applicant_user_id"] != applicant_user_id
                or self._logical_status(row) != ApplicationStatus.ACCEPTED_PENDING_ROLE
            ):
                raise ApplicationConflictError("application approval changed before Discord dispatch")
            await check_return_application(connection, self.identity_guild_id, applicant_user_id, application_id, joined_at)
            submitted_at = _parse(row["submitted_at"])
            if submitted_at is None or submitted_at.utcoffset() is None or joined_at > submitted_at:
                raise MemberIdentityConflict("Кандидат сменил сессию участия в Discord. Нужна проверка заявки.")
            reservation = await self._reservation(connection, row)
            if reservation is None:
                await self._reserve_application_static(connection, row, expected_version)
                reservation = await self._reservation(connection, row)
            static_id, revision, _ = await self._application_binding(connection, row)
            if reservation is None or (reservation["static_id"], reservation["binding_revision"]) != (static_id, revision):
                raise MemberIdentityConflict("Резерв Static ID не совпадает с актуальной заявкой. Нужна сверка.")
            if reservation["discord_joined_at"] is not None:
                if _parse(reservation["discord_joined_at"]) != joined_at:
                    raise MemberIdentityConflict("Кандидат повторно вошёл в Discord после начала выдачи роли. Нужна сверка.")
                original_role_was_present = bool(reservation["role_was_present"])
                if not role_was_present and (
                    original_role_was_present or reservation["role_confirmed_at"] is not None
                    or reservation["role_dispatched_at"] is not None
                ):
                    review_required = True
                    if reservation["role_review_required_at"] is None:
                        await connection.execute(
                            "UPDATE application_static_reservations SET role_review_required_at=? WHERE application_id=?",
                            (_iso(self._clock()), application_id),
                        )
                elif reservation["role_review_required_at"] is not None and not allow_review_completion:
                    review_required = True
            else:
                await connection.execute(
                    "UPDATE application_static_reservations SET discord_joined_at=?, role_was_present=? WHERE application_id=?",
                    (_iso(joined_at), int(role_was_present), application_id),
                )
        if review_required:
            raise ApplicationRoleReviewRequired(
                "Выдача роли требует ручной сверки в Discord. После проверки нажмите «Принять» в карточке заявки.",
            )
        return original_role_was_present

    async def _matching_discord_role_reservation(
        self, connection: aiosqlite.Connection, application_id: str, *, applicant_user_id: int,
        expected_version: int, joined_at: datetime | None,
    ) -> aiosqlite.Row:
        if joined_at is None or joined_at.utcoffset() is None:
            raise MemberIdentityConflict("Не удалось подтвердить дату входа кандидата в Discord.")
        row = await self._get_row(connection, application_id)
        if (row is None or row["version"] != expected_version or row["applicant_user_id"] != applicant_user_id
                or self._logical_status(row) != ApplicationStatus.ACCEPTED_PENDING_ROLE):
            raise ApplicationConflictError("application approval changed before recording Discord role evidence")
        if self.identity_guild_id is not None:
            await check_return_application(connection, self.identity_guild_id, applicant_user_id, application_id, joined_at)
        reservation = await self._reservation(connection, row)
        if reservation is None or _parse(reservation["discord_joined_at"]) != joined_at:
            raise ApplicationConflictError("application approval is bound to a different Discord membership")
        await manual_review(connection, self, application_id, expected_version,
                            reservation["static_id"], reservation["binding_revision"])
        return reservation

    async def mark_discord_role_dispatch(
        self, application_id: str, *, applicant_user_id: int, expected_version: int, joined_at: datetime | None,
    ) -> str | None:
        """Reserve a single possible role request for the exact pending approval."""
        if self.identity_guild_id is None:
            return None
        async with self.database.transaction() as connection:
            reservation = await self._matching_discord_role_reservation(
                connection, application_id, applicant_user_id=applicant_user_id,
                expected_version=expected_version, joined_at=joined_at,
            )
            if (reservation["role_was_present"] or reservation["role_dispatched_at"] is not None
                    or reservation["role_confirmed_at"] is not None):
                raise ApplicationConflictError("a Discord role request or confirmation is already recorded")
            marker = _iso(self._clock())
            await connection.execute(
                "UPDATE application_static_reservations SET role_dispatched_at=? WHERE application_id=?",
                (marker, application_id),
            )
            return marker

    async def release_unstarted_discord_role_dispatch(
        self, application_id: str, *, applicant_user_id: int, expected_version: int,
        joined_at: datetime, marker: str,
    ) -> bool:
        """Release this worker's reservation when it knows no Discord role request was made."""
        if self.identity_guild_id is None:
            return False
        changed = await self.database.execute(
            """UPDATE application_static_reservations SET role_dispatched_at=NULL
               WHERE application_id=? AND application_version=? AND guild_id=? AND user_id=?
                 AND discord_joined_at=? AND role_dispatched_at=? AND role_was_present=0
                 AND role_confirmed_at IS NULL AND role_review_required_at IS NULL
                 AND EXISTS (
                     SELECT 1 FROM applications a
                     WHERE a.application_id=application_static_reservations.application_id
                       AND a.version=application_static_reservations.application_version
                       AND a.applicant_user_id=application_static_reservations.user_id
                       AND a.status='accepted_pending_role'
                 )""",
            (application_id, expected_version, self.identity_guild_id, applicant_user_id, _iso(joined_at), marker),
        )
        return changed == 1

    async def confirm_discord_role_readback(
        self, application_id: str, *, applicant_user_id: int, expected_version: int, joined_at: datetime | None,
    ) -> None:
        """Remember the first verified presence of FQ for this pending approval and membership."""
        if self.identity_guild_id is None:
            return
        async with self.database.transaction() as connection:
            reservation = await self._matching_discord_role_reservation(
                connection, application_id, applicant_user_id=applicant_user_id,
                expected_version=expected_version, joined_at=joined_at,
            )
            if reservation["role_confirmed_at"] is None:
                await connection.execute(
                    "UPDATE application_static_reservations SET role_confirmed_at=? WHERE application_id=?",
                    (_iso(self._clock()), application_id),
                )

    async def pending_discord_candidates(self, applicant_user_id: int | None = None) -> list[tuple[str, int]]:
        sql = """
            SELECT application_id, applicant_user_id FROM applications
            WHERE status IN ('new','in_review','needs_info','interview','accepted_pending_role')
        """
        parameters = ()
        if applicant_user_id is not None:
            sql += " AND applicant_user_id = ?"
            parameters = (applicant_user_id,)
        rows = await self.database.fetchall(sql, parameters)
        return [(str(row["application_id"]), int(row["applicant_user_id"])) for row in rows]

    async def dispatched_application_ids(self) -> set[str]:
        rows = await self.database.fetchall(
            "SELECT application_id FROM application_static_reservations WHERE discord_joined_at IS NOT NULL"
        )
        return {str(row["application_id"]) for row in rows}

    async def close_discord_departure(
        self, application_id: str, *, applicant_user_id: int, actor_user_id: int,
        submitted_before: datetime | None = None, membership_ended_without_role: bool = False,
        require_previous_dispatch: bool = False, confirmed_game_departure: bool = False,
    ) -> bool:
        """Close the application belonging to the membership that was confirmed ended."""
        if applicant_user_id <= 0 or actor_user_id <= 0:
            raise ValueError("Discord member and bot IDs are required")
        if submitted_before is not None and submitted_before.utcoffset() is None:
            raise ValueError("Discord rejoin time must be timezone-aware")
        now = self._clock()
        async with self.database.transaction() as connection:
            row = await self._get_row(connection, application_id)
            if row is None or int(row["applicant_user_id"]) != applicant_user_id:
                return False
            current = self._logical_status(row)
            if current not in ACTIVE_STATUSES:
                return False
            reason_code = DISCORD_DEPARTURE_REASON_CODE
            public_reason = DISCORD_DEPARTURE_REASON
            if confirmed_game_departure:
                # The exact case must have been closed by a later confirmed game exit.
                confirmed = await (await connection.execute(
                    """SELECT 1 FROM member_return_applications l
                       JOIN member_return_cases old ON old.case_id=l.case_id
                       JOIN member_return_exit_evidence later
                         ON later.guild_id=old.guild_id AND later.user_id=old.user_id AND later.case_id>old.case_id
                        AND later.exit_at=old.closed_at AND later.exit_at>old.returned_at
                        AND later.kind IN ('majestic_departure','majestic_expulsion')
                       WHERE l.application_id=? AND old.user_id=?""", (application_id, applicant_user_id),
                )).fetchone()
                if confirmed is None:
                    return False
                reason_code = RETURN_GAME_DEPARTURE_REASON_CODE
                public_reason = RETURN_GAME_DEPARTURE_REASON
                membership_ended_without_role = True
            if submitted_before is not None:
                submitted_at = _parse(str(row["submitted_at"]))
                if submitted_at is None or submitted_at.utcoffset() is None or submitted_at >= submitted_before:
                    return False
            if require_previous_dispatch:
                reservation = await self._reservation(connection, row)
                joined_at = _parse(reservation["discord_joined_at"]) if reservation is not None else None
                if joined_at is None or submitted_before is None or joined_at >= submitted_before:
                    return False
            version = int(row["version"])
            if current == ApplicationStatus.ACCEPTED_PENDING_ROLE and not await self._release_application_static(
                connection, application_id, version, membership_ended=membership_ended_without_role,
            ):
                return False
            await connection.execute(
                """UPDATE applications
                   SET status='withdrawn', closure_reason=?, closed_at=?, updated_at=?, version=version+1
                   WHERE application_id=?""",
                (None if confirmed_game_departure else reason_code, _iso(now), _iso(now), application_id),
            )
            await self._append_event(
                connection, application_id=application_id, event_type="status_changed",
                from_status=current, to_status=ApplicationStatus.WITHDRAWN, actor_user_id=actor_user_id,
                detail={"public_reason": public_reason, "reason_code": reason_code},
                created_at=now, reason_code=reason_code,
            )
            await self._queue_status_change(
                connection, application_id=application_id, applicant_user_id=applicant_user_id,
                actor_user_id=actor_user_id, current=current, target=ApplicationStatus.WITHDRAWN,
                version=version + 1, public_reason=public_reason, reason_code=reason_code,
            )
        return True

    async def _queue_status_change(
        self, connection: aiosqlite.Connection, *, application_id: str, applicant_user_id: int,
        actor_user_id: int, current: ApplicationStatus, target: ApplicationStatus, version: int,
        public_reason: str | None, reason_code: str | None = None,
    ) -> None:
        payload = {
            "application_id": application_id,
            "applicant_user_id": applicant_user_id,
            "actor_user_id": actor_user_id,
            "from_status": current.value,
            "status": target.value,
            "public_reason": public_reason,
        }
        if reason_code is not None:
            payload["reason_code"] = reason_code
        if reason_code == DISCORD_DEPARTURE_REASON_CODE:
            # Only newly closed departure tickets are eligible for automatic deletion.
            payload["delete_discord_ticket"] = True
        event_key = f"application:{application_id}:v{version}"
        await self.outbox.enqueue(
            "application.status_changed", "application", application_id, payload,
            dedupe_key=event_key, connection=connection,
        )
        push = self.browser_notifications
        if push is not None and push.settings.enabled and target in {
            ApplicationStatus.NEEDS_INFO, ApplicationStatus.INTERVIEW, ApplicationStatus.ACCEPTED,
            ApplicationStatus.REJECTED, ApplicationStatus.CHECK_REFUSED,
        }:
            await push.enqueue(
                applicant_user_id, category="application_status", event_key=event_key,
                path="/join", connection=connection,
            )

    async def get(self, application_id: str, *, include_personal: bool = False) -> ApplicationRecord | None:
        fields = "a.*" if include_personal else _APPLICATION_METADATA_COLUMNS
        row = await self.database.fetchone(
            f"SELECT {fields} FROM applications AS a WHERE a.application_id = ?", (application_id,)
        )
        return None if row is None else self._record_from_row(row, include_personal=include_personal)

    async def staff_queue(self, status: str | None, *, limit: int) -> AsyncIterator[ApplicationRecord]:
        where = "WHERE status = ?" if status else ""
        parameters = (status, limit) if status else (limit,)
        async with self.database.transaction(immediate=False) as connection:
            queued = await (await connection.execute(
                f"SELECT application_id FROM applications {where} ORDER BY submitted_at DESC LIMIT ?",
                parameters,
            )).fetchall()
            for start in range(0, len(queued), _LEGACY_QUEUE_ROWS_PER_BATCH):
                ids = [row["application_id"] for row in queued[start:start + _LEGACY_QUEUE_ROWS_PER_BATCH]]
                placeholders = ", ".join("?" for _ in ids)
                rows = await (await connection.execute(
                    f"SELECT * FROM applications WHERE application_id IN ({placeholders})", ids,
                )).fetchall()
                by_id = {row["application_id"]: row for row in rows}
                records = await asyncio.to_thread(self._decode_staff_queue, [by_id[key] for key in ids])
                for record in records:
                    yield record

    def _decode_staff_queue(self, rows: list[aiosqlite.Row]) -> list[ApplicationRecord]:
        return [self._record_from_row(row, include_personal=True) for row in rows]

    async def next_submission_at(self, applicant_user_id: int) -> datetime | None:
        async with self.database.read_transaction() as connection:
            return await self._retry_at(connection, applicant_user_id, now=self._clock())

    async def staff_archive(
        self,
        *,
        status: ApplicationStatus | None,
        query: str,
        after: tuple[str, str] | None,
        limit: int,
        action_required: bool = False,
    ) -> tuple[list[ApplicationArchiveItem], tuple[str, str] | None]:
        conditions, parameters = [], []
        if status is ApplicationStatus.CHECK_REFUSED:
            conditions.append("a.resolution = 'check_refused'")
        elif status is not None:
            conditions.append("a.status = ? AND a.resolution IS NULL")
            parameters.append(status.value)
        if action_required:
            conditions.append("a.status IN ('new','in_review','needs_info','interview','accepted_pending_role') AND a.resolution IS NULL")
        if after is not None:
            conditions.append("(a.submitted_at, a.application_id) < (?, ?)")
            parameters.extend(after)
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        scan_limit = _ARCHIVE_ROWS_PER_REQUEST if query else limit

        items: list[ApplicationArchiveItem] = []
        examined = 0
        remaining_bytes = _ARCHIVE_DECRYPT_BYTES_PER_REQUEST
        async with self._archive_slots, self.database.transaction(immediate=False) as connection:
            # Read sizes before ciphertext. A legacy form can contain an entire screenshot.
            rows = await (await connection.execute(
                f"""
                SELECT a.application_id, a.applicant_user_id, a.status, a.resolution, a.submitted_at, a.updated_at,
                       a.version, CASE WHEN a.redacted_at IS NULL AND a.encrypted_personal_blob IS NOT NULL
                           THEN coalesce(length(p.encrypted_preview), length(a.encrypted_personal_blob))
                           ELSE 0 END AS blob_size
                FROM applications a LEFT JOIN application_archive_previews p USING(application_id) {where}
                ORDER BY a.submitted_at DESC, a.application_id DESC
                LIMIT ?
                """,
                (*parameters, scan_limit + 1),
            )).fetchall()
            while examined < min(len(rows), scan_limit) and len(items) < limit:
                maximum_batch_rows = min(scan_limit - examined, _ARCHIVE_DECRYPT_ROWS_PER_BATCH)
                if not query:
                    maximum_batch_rows = min(maximum_batch_rows, limit - len(items))
                batch = []
                ids = []
                batch_bytes = 0
                for row in rows[examined:examined + maximum_batch_rows]:
                    size = int(row["blob_size"])
                    can_decrypt = 0 < size <= _ARCHIVE_DECRYPT_BYTES_PER_REQUEST
                    if can_decrypt and (
                        size + batch_bytes > remaining_bytes
                        or (batch and size + batch_bytes > _ARCHIVE_DECRYPT_BYTES_PER_BATCH)
                    ):
                        break
                    batch.append(row)
                    if can_decrypt:
                        ids.append(str(row["application_id"]))
                        batch_bytes += size
                if not batch:
                    break
                summary_fields = await self._read_archive_fields(connection, ids)
                remaining_bytes -= batch_bytes
                for row in batch:
                    examined += 1
                    application_id = str(row["application_id"])
                    applicant_id = str(row["applicant_user_id"])
                    name, static_id = summary_fields.get(application_id, (None, None))
                    if query and not any(
                        query in normalize_archive_query(value)
                        for value in (application_id, applicant_id, name, static_id)
                        if value
                    ):
                        continue
                    items.append(ApplicationArchiveItem(
                        application_id, applicant_id, self._logical_status(row),
                        str(row["submitted_at"]), str(row["updated_at"]), int(row["version"]),
                        name, static_id,
                    ))
                    if len(items) == limit:
                        break

        if examined < len(rows):
            last = rows[examined - 1]
            return items, (str(last["submitted_at"]), str(last["application_id"]))
        return items, None

    async def _read_archive_fields(
        self, connection: aiosqlite.Connection, application_ids: list[str],
    ) -> dict[str, _StaffArchiveFields]:
        if not application_ids:
            return {}
        placeholders = ", ".join("?" for _ in application_ids)
        encrypted_rows = await (await connection.execute(f"""
            SELECT a.application_id, coalesce(p.encrypted_preview, a.encrypted_personal_blob) AS encrypted_fields
            FROM applications a LEFT JOIN application_archive_previews p USING(application_id)
            WHERE a.application_id IN ({placeholders}) AND a.redacted_at IS NULL AND a.encrypted_personal_blob IS NOT NULL
        """, application_ids)).fetchall()
        return await asyncio.to_thread(self._decrypt_archive_fields, encrypted_rows)

    def _decrypt_archive_fields(
        self, rows: list[aiosqlite.Row],
    ) -> dict[str, _StaffArchiveFields]:
        fields = {}
        for row in rows:
            try:
                personal = self.cipher.decrypt_mapping(row["encrypted_fields"])
            except PersonalDataError:
                # IDs and status remain available for redacted or unreadable legacy forms.
                continue
            fields[str(row["application_id"])] = self._extract_archive_fields(personal)
        return fields

    @staticmethod
    def _extract_archive_fields(personal: Mapping[str, Any]) -> _StaffArchiveFields:
        answers = personal.get("answers")
        if not isinstance(answers, dict):
            answers = personal
        name = answers.get("character_name") or answers.get("game_nickname")
        static_id = answers.get("static_id")
        if type(static_id) is int and 0 <= static_id < 10**32:
            static_id = str(static_id)
        return (
            name.strip()[:80] or None if isinstance(name, str) else None,
            static_id.strip()[:32] or None if isinstance(static_id, str) else None,
        )

    def _encrypt_archive_preview(self, fields: _StaffArchiveFields) -> bytes:
        name, static_id = fields
        return self.cipher.encrypt_mapping({"character_name": name, "static_id": static_id})

    async def backfill_staff_archive_previews(self) -> int:
        """Materialize one bounded batch of previews while preserving the original forms."""
        pending = []
        scanned = 0
        remaining_bytes = _ARCHIVE_PREVIEW_BACKFILL_BYTES
        async with self.database.transaction(immediate=False) as connection:
            rows = await (await connection.execute("""
                SELECT a.application_id, a.version, length(a.encrypted_personal_blob) AS blob_size
                FROM applications a LEFT JOIN application_archive_previews p USING(application_id)
                WHERE p.application_id IS NULL AND a.redacted_at IS NULL
                    AND length(a.encrypted_personal_blob) BETWEEN 1 AND ?
                ORDER BY a.submitted_at DESC, a.application_id DESC LIMIT ?
            """, (_ARCHIVE_DECRYPT_BYTES_PER_REQUEST, _ARCHIVE_PREVIEW_BACKFILL_ROWS))).fetchall()
            while scanned < len(rows):
                batch = []
                batch_bytes = 0
                for row in rows[scanned:scanned + _ARCHIVE_DECRYPT_ROWS_PER_BATCH]:
                    size = int(row["blob_size"])
                    if size + batch_bytes > remaining_bytes or (batch and size + batch_bytes > _ARCHIVE_DECRYPT_BYTES_PER_BATCH):
                        break
                    batch.append(row)
                    batch_bytes += size
                if not batch:
                    break
                fields = await self._read_archive_fields(connection, [row["application_id"] for row in batch])
                for row in batch:
                    application_id = row["application_id"]
                    if application_id in fields:
                        pending.append((self._encrypt_archive_preview(fields[application_id]), application_id, row["version"]))
                scanned += len(batch)
                remaining_bytes -= batch_bytes
        if not pending:
            return 0
        async with self.database.transaction() as connection:
            cursor = await connection.executemany("""
                INSERT OR IGNORE INTO application_archive_previews(application_id, encrypted_preview)
                SELECT application_id, ? FROM applications
                WHERE application_id = ? AND version = ? AND redacted_at IS NULL AND encrypted_personal_blob IS NOT NULL
            """, pending)
            return int(cursor.rowcount)

    async def prior_submissions(self, application_id: str) -> list[ApplicationHistoryItem]:
        rows = await self.database.fetchall(
            """
            SELECT previous.application_id, previous.status, previous.resolution, previous.submitted_at
            FROM applications AS current JOIN applications AS previous USING (applicant_user_id)
            WHERE current.application_id = ? AND previous.rowid < current.rowid
            ORDER BY previous.rowid DESC
            """,
            (application_id,),
        )
        return [ApplicationHistoryItem(str(row["application_id"]), self._logical_status(row),
                                       datetime.fromisoformat(str(row["submitted_at"]))) for row in rows]

    async def audit_log(
        self, application_id: str, *, include_sensitive: bool = False
    ) -> list[ApplicationAuditEvent]:
        rows = await self.database.fetchall(
            """
            SELECT e.*, s.encrypted_detail_blob
            FROM application_events e
            LEFT JOIN application_event_sensitive s ON s.event_id = e.event_id
            WHERE e.application_id = ?
            ORDER BY e.rowid
            """,
            (application_id,),
        )
        return [
            ApplicationAuditEvent(
                event_id=str(row["event_id"]),
                application_id=str(row["application_id"]),
                event_type=str(row["event_type"]),
                from_status=ApplicationStatus(str(row["from_status"])) if row["from_status"] else None,
                to_status=ApplicationStatus(str(row["to_status"])) if row["to_status"] else None,
                actor_user_id=int(row["actor_user_id"]) if row["actor_user_id"] is not None else None,
                created_at=_parse(str(row["created_at"])) or self._clock(),
                detail=(
                    self.cipher.decrypt_mapping(row["encrypted_detail_blob"])
                    if include_sensitive and row["encrypted_detail_blob"] is not None
                    else None
                ),
            )
            for row in rows
        ]

    async def public_rejection_reason(self, application_id: str, *, event_id: str) -> str | None:
        row = await self.database.fetchone(
            """
            SELECT s.encrypted_detail_blob
            FROM application_events AS e
            JOIN application_event_sensitive AS s USING (event_id)
            JOIN applications AS a ON a.application_id = e.application_id
            WHERE e.event_id = ? AND e.application_id = ? AND a.redacted_at IS NULL
              AND e.event_type = 'status_changed' AND e.to_status = 'rejected'
            """,
            (event_id, application_id),
        )
        if row is None:
            return None
        reason = self.cipher.decrypt_mapping(row["encrypted_detail_blob"]).get("public_reason")
        if not isinstance(reason, str):
            return None
        return reason.strip() or None

    async def purge_personal_data(self, application_id: str, *, actor_user_id: int) -> bool:
        """Explicitly redact a final application while retaining its non-sensitive audit facts."""
        if actor_user_id <= 0:
            raise ValueError("purge actor user id must be positive")
        initial = await self.database.fetchone(
            "SELECT * FROM applications WHERE application_id = ?", (application_id,)
        )
        if initial is None:
            raise ApplicationNotFoundError(application_id)
        initial_status = self._logical_status(initial)
        if initial_status not in FINAL_STATUSES:
            raise ApplicationConflictError("only final applications may be purged")
        if initial["redacted_at"] is not None:
            return False
        attachment_key = None
        if initial["encrypted_personal_blob"] is not None:
            personal = await asyncio.to_thread(self.cipher.decrypt_mapping, initial["encrypted_personal_blob"])
            candidate_key = personal.get("attachment_storage_key") or personal.get("attachment_key")
            if isinstance(candidate_key, str) and candidate_key:
                attachment_key = candidate_key
        async with self.database.transaction() as connection:
            row = await self._get_row(connection, application_id)
            if row is None:
                raise ApplicationNotFoundError(application_id)
            if row["redacted_at"] is not None:
                return False
            if self._logical_status(row) not in FINAL_STATUSES or (
                row["version"], row["applicant_user_id"], row["encrypted_personal_blob"]
            ) != (initial["version"], initial["applicant_user_id"], initial["encrypted_personal_blob"]):
                raise ApplicationConflictError("application changed before redaction")
            pending = await self._get_attachment_purge(connection, application_id)
            if pending is None:
                if attachment_key is None or not await self._stage_attachment_purge(connection, row, actor_user_id, attachment_key):
                    await self._finish_personal_redaction(connection, row, actor_user_id, attachment_purged=False)
                    return True
        return await self._complete_attachment_purge(application_id)

    @staticmethod
    async def _get_attachment_purge(connection: aiosqlite.Connection, application_id: str) -> aiosqlite.Row | None:
        async with connection.execute(
            """SELECT application_id, applicant_user_id, application_version, actor_user_id,
                      upload_id, encrypted_storage_key FROM application_attachment_purges WHERE application_id = ?""",
            (application_id,),
        ) as cursor:
            return await cursor.fetchone()

    @staticmethod
    async def _attachment_upload(connection: aiosqlite.Connection, storage_key: str) -> aiosqlite.Row | None:
        async with connection.execute(
            "SELECT upload_id, user_id, claimed_application_id, deleted_at FROM private_uploads WHERE storage_name = ?",
            (storage_key,),
        ) as cursor:
            return await cursor.fetchone()

    async def _stage_attachment_purge(
        self, connection: aiosqlite.Connection, row: aiosqlite.Row, actor_user_id: int, storage_key: str,
    ) -> bool:
        application_id, applicant_user_id = row["application_id"], row["applicant_user_id"]
        upload = await self._attachment_upload(connection, storage_key)
        if upload is None or upload["claimed_application_id"] != application_id or upload["user_id"] != str(applicant_user_id):
            # Old application metadata is not sufficient proof of ownership of a shared file.
            return False
        if self._attachment_purger is None:
            raise ApplicationConflictError("attachment deletion must be configured before personal data can be purged")
        now = self._clock()
        # Backups and downloads must stop selecting this file before it can disappear.
        await connection.execute(
            "UPDATE private_uploads SET deleted_at = COALESCE(deleted_at, ?) WHERE upload_id = ?",
            (_iso(now), upload["upload_id"]),
        )
        requested_at = int(now.timestamp())
        await connection.execute(
            """
            INSERT INTO application_attachment_purges(application_id, applicant_user_id, application_version,
                actor_user_id, upload_id, encrypted_storage_key, requested_at, next_attempt_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (application_id, applicant_user_id, row["version"], actor_user_id, upload["upload_id"],
             self.cipher.encrypt_mapping({"storage_key": storage_key}), requested_at, requested_at),
        )
        return True

    async def _check_attachment_purge(
        self, connection: aiosqlite.Connection, pending: aiosqlite.Row, storage_key: str,
    ) -> aiosqlite.Row:
        application = await self._get_row(connection, pending["application_id"])
        if application is None or application["redacted_at"] is not None or (
            application["applicant_user_id"], application["version"]
        ) != (pending["applicant_user_id"], pending["application_version"]) or self._logical_status(application) not in FINAL_STATUSES:
            raise ApplicationConflictError("application changed after the attachment purge was authorized")
        upload = await self._attachment_upload(connection, storage_key)
        if upload is None or (
            upload["upload_id"] != pending["upload_id"] or upload["claimed_application_id"] != pending["application_id"]
            or upload["user_id"] != str(pending["applicant_user_id"]) or upload["deleted_at"] is None
        ):
            raise ApplicationConflictError("attachment changed after its purge was authorized")
        return application

    async def _complete_attachment_purge(self, application_id: str) -> bool:
        if self._attachment_purger is None:
            return False
        async with self.database.read_transaction() as connection:
            pending = await self._get_attachment_purge(connection, application_id)
            if pending is None:
                return False
            storage_key = self.cipher.decrypt_mapping(pending["encrypted_storage_key"]).get("storage_key")
            if not isinstance(storage_key, str) or not storage_key:
                raise ApplicationConflictError("attachment purge has no storage key")
            await self._check_attachment_purge(connection, pending, storage_key)
        await self._attachment_purger(storage_key)
        async with self.database.transaction() as connection:
            current = await self._get_attachment_purge(connection, application_id)
            if current is None:
                return False
            if tuple(current) != tuple(pending):
                raise ApplicationConflictError("attachment purge authorization changed")
            row = await self._check_attachment_purge(connection, current, storage_key)
            # This exact receipt releases the migration guard only inside the finalization transaction.
            await connection.execute("DELETE FROM application_attachment_purges WHERE application_id = ?", (application_id,))
            await self._finish_personal_redaction(connection, row, current["actor_user_id"], attachment_purged=True)
        return True

    async def resume_attachment_purges(self) -> int:
        """Retry only previously authorized purges without changing their actor or scope."""
        if self._attachment_purger is None:
            return 0
        now = int(self._clock().timestamp())
        pending = await self.database.fetchall(
            """SELECT application_id FROM application_attachment_purges WHERE next_attempt_at <= ?
                ORDER BY next_attempt_at, requested_at, application_id LIMIT 20""", (now,),
        )
        deferred = 0
        for row in pending:
            try:
                await self._complete_attachment_purge(row["application_id"])
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                deferred += 1
                await self.database.execute(
                    "UPDATE application_attachment_purges SET next_attempt_at = ? WHERE application_id = ?",
                    (now + APPLICATION_ATTACHMENT_PURGE_RETRY_SECONDS, row["application_id"]),
                )
        return deferred

    async def _finish_personal_redaction(
        self, connection: aiosqlite.Connection, row: aiosqlite.Row, actor_user_id: int, *, attachment_purged: bool,
    ) -> None:
        now = self._clock()
        now_iso = _iso(now)
        application_id, status = row["application_id"], self._logical_status(row)
        await connection.execute(
            """
            UPDATE applications SET encrypted_personal_blob = NULL, redacted_at = ?, updated_at = ?, version = version + 1
            WHERE application_id = ? AND version = ? AND redacted_at IS NULL
            """,
            (now_iso, now_iso, application_id, row["version"]),
        )
        await connection.execute(
            """
            DELETE FROM application_event_sensitive
            WHERE event_id IN (SELECT event_id FROM application_events WHERE application_id = ?)
            """,
            (application_id,),
        )
        await self._append_event(
            connection, application_id=application_id, event_type="personal_data_redacted", from_status=status,
            to_status=status, actor_user_id=actor_user_id, detail=None, created_at=now,
        )
        await self.outbox.enqueue(
            "application.redacted", "application", application_id,
            {"application_id": application_id, "attachment_purged": attachment_purged},
            dedupe_key=f"application:{application_id}:redacted", connection=connection,
        )

    async def _append_event(
        self,
        connection: aiosqlite.Connection,
        *,
        application_id: str,
        event_type: str,
        from_status: ApplicationStatus | None,
        to_status: ApplicationStatus | None,
        actor_user_id: int | None,
        detail: Mapping[str, Any] | None,
        created_at: datetime,
        reason_code: str | None = None,
    ) -> str:
        event_id = str(uuid.uuid4())
        await connection.execute(
            """
            INSERT INTO application_events(
                event_id, application_id, event_type, from_status, to_status, actor_user_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                application_id,
                event_type,
                from_status.value if from_status else None,
                to_status.value if to_status else None,
                actor_user_id,
                _iso(created_at),
            ),
        )
        if detail is not None:
            await connection.execute(
                "INSERT INTO application_event_sensitive(event_id, encrypted_detail_blob) VALUES (?, ?)",
                (event_id, self.cipher.encrypt_mapping(detail)),
            )
        log_detail = {"source": "application_workflow"}
        if from_status is not None:
            log_detail["from_status"] = from_status.value
        if to_status is not None:
            log_detail["status"] = to_status.value
        if reason_code is not None:
            log_detail["reason"] = reason_code
        await connection.execute(
            """
            INSERT INTO web_audit_events(
                event_id, actor_user_id, action, target_type, target_id, detail_json, created_at
            ) VALUES (?, ?, ?, 'application', ?, ?, ?)
            """,
            (
                event_id,
                str(actor_user_id) if actor_user_id is not None else None,
                f"application_{event_type}",
                application_id,
                json.dumps(log_detail, ensure_ascii=False),
                created_at.astimezone(UTC).isoformat(timespec="seconds"),
            ),
        )
        return event_id

    @staticmethod
    async def _get_row(connection: aiosqlite.Connection, application_id: str):
        return await (
            await connection.execute("SELECT * FROM applications WHERE application_id = ?", (application_id,))
        ).fetchone()

    def _record_from_row(self, row, *, include_personal: bool) -> ApplicationRecord:
        encrypted = row["encrypted_personal_blob"]
        return ApplicationRecord(
            application_id=str(row["application_id"]),
            applicant_user_id=int(row["applicant_user_id"]),
            status=self._logical_status(row),
            reviewer_user_id=int(row["reviewer_user_id"]) if row["reviewer_user_id"] is not None else None,
            submitted_at=_parse(str(row["submitted_at"])) or self._clock(),
            updated_at=_parse(str(row["updated_at"])) or self._clock(),
            rejected_at=_parse(str(row["rejected_at"])) if row["rejected_at"] else None,
            closed_at=_parse(str(row["closed_at"])) if row["closed_at"] else None,
            redacted_at=_parse(str(row["redacted_at"])) if row["redacted_at"] else None,
            version=int(row["version"]),
            personal_data=(
                self.cipher.decrypt_mapping(encrypted) if include_personal and encrypted is not None else None
            ),
            closure_reason=(
                DISCORD_DEPARTURE_REASON if row["closure_reason"] == DISCORD_DEPARTURE_REASON_CODE else None
            ),
        )

    @staticmethod
    def _logical_status(row: Mapping[str, Any]) -> ApplicationStatus:
        keys = row.keys() if hasattr(row, "keys") else ()
        resolution = str(row["resolution"] or "") if "resolution" in keys else ""
        if resolution == ApplicationStatus.CHECK_REFUSED.value:
            return ApplicationStatus.CHECK_REFUSED
        return ApplicationStatus(str(row["status"]))
