"""Annul one accepted application after the caller verifies that FQ is absent."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import aiosqlite

from .applications import (
    ApplicationConflictError, ApplicationNotFoundError, ApplicationRecord, ApplicationService, ApplicationStatus, _iso, _parse,
)
from .discord_access import record_access_change
from .member_identity import _application_identity
from .security import PersonalDataError


@dataclass(frozen=True, slots=True)
class AnnulmentTarget:
    application_id: str
    applicant_user_id: int
    static_id: str
    binding_revision: int
    identity_revision: int
    version: int
    accepted_at: datetime


class ApplicationAlreadyAnnulled(ApplicationConflictError):
    def __init__(self, application: ApplicationRecord) -> None:
        super().__init__("Заявка уже аннулирована.")
        self.application = application


class ApplicationAnnulment:
    def __init__(self, service: ApplicationService) -> None:
        self._service = service
        self._guild_id = service.identity_guild_id

    async def _application(self, connection: aiosqlite.Connection, application_id: str) -> aiosqlite.Row:
        row = await self._service._get_row(connection, application_id)
        if row is None:
            raise ApplicationNotFoundError(application_id)
        return row

    async def _previous_annulment(
        self, connection: aiosqlite.Connection, row: aiosqlite.Row,
    ) -> dict[str, Any] | None:
        if row["status"] != ApplicationStatus.WITHDRAWN or row["resolution"] is not None:
            return None
        event = await (await connection.execute(
            """SELECT e.event_type,e.from_status,e.to_status,s.encrypted_detail_blob
               FROM application_events e LEFT JOIN application_event_sensitive s USING(event_id)
               WHERE e.application_id=? ORDER BY e.rowid DESC LIMIT 1""",
            (row["application_id"],),
        )).fetchone()
        if (event is None or event["event_type"] != "annulled" or event["from_status"] != ApplicationStatus.ACCEPTED
                or event["to_status"] != ApplicationStatus.WITHDRAWN or event["encrypted_detail_blob"] is None):
            return None
        try:
            detail = self._service.cipher.decrypt_mapping(event["encrypted_detail_blob"])
        except PersonalDataError as error:
            raise ApplicationConflictError("Журнал аннулирования недоступен.") from error
        if detail.get("application_version") != row["version"] - 1 or detail.get("guild_id") != self._guild_id:
            return None
        return detail

    async def _target(
        self, connection: aiosqlite.Connection, row: aiosqlite.Row, expected_version: int,
    ) -> AnnulmentTarget:
        if row["version"] != expected_version:
            raise ApplicationConflictError("Заявка изменилась. Обновите карточку.")
        if (self._guild_id is None or row["status"] != ApplicationStatus.ACCEPTED or row["resolution"] is not None
                or row["closed_at"] is None or row["redacted_at"] is not None or not row["encrypted_personal_blob"]):
            raise ApplicationConflictError("Можно аннулировать только принятую заявку с подтверждёнными данными.")

        try:
            accepted_at = _parse(row["closed_at"])
            _, static_id = _application_identity(self._service.cipher.decrypt_mapping(row["encrypted_personal_blob"]))
        except ValueError as error:
            raise ApplicationConflictError("Данные принятой заявки недоступны.") from error
        if accepted_at is None or accepted_at.utcoffset() is None:
            raise ApplicationConflictError("Время принятия заявки не подтверждено.")
        application_id, user_id = row["application_id"], row["applicant_user_id"]
        identity = await (await connection.execute(
            """SELECT proof,static_id,binding_revision,revision,nickname_application_id
               FROM member_identities WHERE guild_id=? AND user_id=?""", (self._guild_id, user_id),
        )).fetchone()
        if (not static_id or identity is None or identity["proof"] != "accepted" or identity["static_id"] != static_id
                or identity["nickname_application_id"] not in (None, application_id)):
            raise ApplicationConflictError("Текущая привязка Discord не подтверждена этой заявкой.")

        keys = {"app": application_id, "guild": self._guild_id, "user": user_id, "static": static_id}
        conflict = await (await connection.execute(
            """SELECT :app IS NOT (
                    SELECT application_id FROM applications WHERE applicant_user_id=:user
                    ORDER BY submitted_at DESC,rowid DESC LIMIT 1
                ) OR EXISTS (
                    SELECT 1 FROM applications WHERE applicant_user_id=:user AND application_id<>:app
                    AND status IN ('new','in_review','needs_info','interview','accepted_pending_role','accepted')
                ) OR EXISTS (
                    SELECT 1 FROM application_static_reservations WHERE application_id=:app
                    OR (guild_id=:guild AND (user_id=:user OR static_id=:static))
                ) OR EXISTS (
                    SELECT 1 FROM majestic_roster_secondary_characters WHERE guild_id=:guild
                    AND (discord_user_id=:user OR static_id=:static)
                ) OR EXISTS (
                    SELECT 1 FROM majestic_roster_links WHERE guild_id=:guild AND status IN ('pending','linked')
                    AND (discord_user_id=:user OR static_id=:static)
                ) OR EXISTS (
                    SELECT 1 FROM member_return_applications WHERE application_id=:app
                ) OR EXISTS (
                    SELECT 1 FROM member_identity_transfer_claims WHERE guild_id=:guild
                    AND (application_id=:app OR static_id=:static OR old_user_id=:user OR new_user_id=:user)
                ) OR EXISTS (
                    SELECT 1 FROM member_identity_legacy_conflicts WHERE guild_id=:guild AND user_id=:user
                ) OR EXISTS (
                    SELECT 1 FROM member_identities WHERE nickname_application_id=:app
                    AND (guild_id<>:guild OR user_id<>:user)
                )""", keys,
        )).fetchone()
        if conflict[0]:
            raise ApplicationConflictError("Есть связанные заявки или привязки. Нужна отдельная проверка.")
        return AnnulmentTarget(
            application_id, user_id, static_id, identity["binding_revision"], identity["revision"], expected_version, accepted_at,
        )

    async def prepare(self, application_id: str, expected_version: int) -> AnnulmentTarget:
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("Укажите версию заявки.")
        async with self._service.database.read_transaction() as connection:
            row = await self._application(connection, application_id)
            if expected_version in (row["version"], row["version"] - 1) and await self._previous_annulment(connection, row):
                raise ApplicationAlreadyAnnulled(self._service._record_from_row(row, include_personal=False))
            return await self._target(connection, row, expected_version)

    async def finish(self, target: AnnulmentTarget, *, actor_user_id: int | None, reason: str) -> ApplicationRecord:
        """Commit the exact annulment after fresh Discord readback has proved FQ absent."""
        if actor_user_id is not None and (type(actor_user_id) is not int or actor_user_id <= 0):
            raise ValueError("Некорректный Discord ID сотрудника.")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
            raise ValueError("Укажите причину аннулирования длиной до 1000 символов.")

        receipt = {
            "guild_id": self._guild_id, "applicant_user_id": target.applicant_user_id, "static_id": target.static_id,
            "binding_revision": target.binding_revision, "identity_revision": target.identity_revision,
            "application_version": target.version, "accepted_at": _iso(target.accepted_at),
        }
        async with self._service.database.transaction() as connection:
            row = await self._application(connection, target.application_id)
            previous = await self._previous_annulment(connection, row)
            if previous is not None and all(previous.get(key) == value for key, value in receipt.items()):
                return self._service._record_from_row(row, include_personal=False)
            if await self._target(connection, row, target.version) != target:
                raise ApplicationConflictError("Привязка или заявитель изменились после проверки.")

            # The scoped Majestic name observation is only a cache for this binding and cascades on delete.
            detached = await connection.execute(
                """DELETE FROM member_identities WHERE guild_id=? AND user_id=? AND static_id=?
                   AND binding_revision=? AND revision=? AND proof='accepted'""",
                (self._guild_id, target.applicant_user_id, target.static_id, target.binding_revision, target.identity_revision),
            )
            if detached.rowcount != 1:
                raise ApplicationConflictError("Привязка изменилась после проверки.")

            now = self._service._clock()
            updated = await connection.execute(
                """UPDATE applications SET status='withdrawn',closed_at=?,updated_at=?,version=version+1
                   WHERE application_id=? AND applicant_user_id=? AND version=? AND status='accepted'""",
                (_iso(now), _iso(now), target.application_id, target.applicant_user_id, target.version),
            )
            if updated.rowcount != 1:
                raise ApplicationConflictError("Заявка изменилась после проверки.")
            await self._service._append_event(
                connection, application_id=target.application_id, event_type="annulled",
                from_status=ApplicationStatus.ACCEPTED, to_status=ApplicationStatus.WITHDRAWN,
                actor_user_id=actor_user_id, detail={**receipt, "private_note": reason.strip()},
                created_at=now, reason_code="staff_annulment",
            )
            await record_access_change(self._service.database, self._guild_id, target.applicant_user_id, connection=connection)
            row = await self._application(connection, target.application_id)
            return self._service._record_from_row(row, include_personal=False)
