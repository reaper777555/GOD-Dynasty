"""Canonical GOD identity and durable synchronization of the Discord nickname."""

from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping

import aiosqlite

from .db import Database
from .security import PersonalDataCipher, PersonalDataError


_STATIC = re.compile(r"[0-9]{1,10}")
_NICK_SUFFIX = re.compile(r"\s*(?:[|·/—–-]\s*|\s+(?=[#№(\[])|(?=[#№]))(?:[#№]?\s*([0-9]{1,10})|\[#?([0-9]{1,10})\]|\(#?([0-9]{1,10})\))$")
_PLAIN_SUFFIX = re.compile(r"\s+([0-9]{1,10})$")
_NUMERIC_END = re.compile(r"(?:^|[\s|·/—–\-#№(\[¦‖┃〡•:])\s*[#№]?\s*\d+\s*[\])]?$")
_PERMITTED_PROOFS = ("accepted", "roster", "admin")
_LEGACY_LIMIT = 300


class MemberIdentityConflict(ValueError):
    """The requested binding conflicts with another account or a newer decision."""


def normalize_static_id(value: object) -> str | None:
    if not isinstance(value, str) and type(value) is not int:
        return None
    value = str(value).strip().removeprefix("#")
    if not _STATIC.fullmatch(value) or not int(value):
        return None
    return str(int(value))


def split_identity_nickname(value: str) -> tuple[str, str | None]:
    match = _NICK_SUFFIX.search(value.strip())
    if match is None:
        return value.strip(), None
    return value.strip()[:match.start()].strip(), normalize_static_id(next(group for group in match.groups() if group))


def split_legacy_nickname(value: str) -> tuple[str, str | None, bool]:
    name, explicit = split_identity_nickname(value)
    if explicit is not None:
        return name, explicit, True
    numeric = _PLAIN_SUFFIX.search(name)
    if numeric is None:
        return name, None, False
    return name[:numeric.start()].strip(), normalize_static_id(numeric[1]), False


def _game_name_words(value: str) -> tuple[str, ...]:
    return tuple(unicodedata.normalize("NFKC", value).casefold().split())


def _name(value: object) -> str:
    if not isinstance(value, str):
        return ""
    clean = "".join(char for char in unicodedata.normalize("NFC", value)
                    if not unicodedata.category(char).startswith("C"))
    return " ".join(clean.split())[:80]


def _has_static_suffix(value: str) -> bool:
    canonical = unicodedata.normalize("NFKC", value)
    return split_identity_nickname(canonical)[0] != canonical


def normalize_character_name_parts(first_name: object, surname: object) -> tuple[str, str] | None:
    """Keep explicit name parts intact, including compound given names."""
    first, last = _name(first_name), _name(surname)
    full_name = f"{first} {last}"
    if not first or not last or len(full_name) > 80 or _has_static_suffix(first) or _has_static_suffix(full_name):
        return None
    return first, last


def _native_alias(nickname: str | None, static_id: str) -> str | None:
    name = _name(nickname)
    suffix = _NICK_SUFFIX.search(name) or _PLAIN_SUFFIX.search(name)
    if suffix is not None:
        supplied = next(value for value in suffix.groups() if value is not None)
        if normalize_static_id(supplied) != static_id:
            return None
        name = name[:suffix.start()].strip()
    # Fail closed on invalid and double suffixes that the supported format cannot normalize.
    if not name or _NUMERIC_END.search(unicodedata.normalize("NFKC", name)):
        return None
    return name


def _application_identity(personal: Mapping[str, Any]) -> tuple[str, str | None]:
    answers = personal.get("answers")
    if not isinstance(answers, dict):
        answers = personal
    name = _name(answers.get("character_name") or answers.get("game_nickname"))
    name, _ = split_identity_nickname(name)
    return name, normalize_static_id(answers.get("static_id"))


def _application_display_name(personal: Mapping[str, Any], character_name: str) -> str:
    answers = personal.get("answers")
    if not isinstance(answers, dict):
        answers = personal
    parts = normalize_character_name_parts(answers.get("character_first_name"), answers.get("character_surname"))
    if parts is not None and " ".join(parts) == character_name:
        return parts[0]
    return character_name


@dataclass(frozen=True, slots=True)
class MemberIdentity:
    guild_id: int
    user_id: int
    static_id: str
    display_name: str
    proof: str
    revision: int
    binding_revision: int
    binding_changed_at: int
    applied_revision: int
    failure_count: int = 0
    nickname_sync_result: str | None = None

    @property
    def verified(self) -> bool:
        return self.proof in _PERMITTED_PROOFS

    @property
    def nickname(self) -> str:
        suffix = f" · #{self.static_id}"
        name = (self.display_name or "Участник GOD").encode("utf-16-le")
        truncated = name[:2 * (32 - len(suffix))].decode("utf-16-le", errors="ignore").rstrip()
        return f"{truncated}{suffix}"

    @property
    def sync_status(self) -> str:
        if self.nickname_sync_result == "blocked":
            return "blocked"
        if self.nickname_sync_result == "applied" and self.applied_revision == self.revision:
            return "synced"
        return "pending"


class MemberIdentityStore:
    def __init__(self, database: Database, cipher: PersonalDataCipher, *, application_guild_id: int | None = None) -> None:
        self.database = database
        self.cipher = cipher
        self.application_guild_id = application_guild_id

    @staticmethod
    def _record(row: aiosqlite.Row | None) -> MemberIdentity | None:
        if row is None:
            return None
        fields = MemberIdentity.__dataclass_fields__
        return MemberIdentity(**{key: row[key] for key in fields})

    async def get(self, guild_id: int, user_id: int, *, connection: aiosqlite.Connection | None = None) -> MemberIdentity | None:
        sql = "SELECT * FROM member_identities WHERE guild_id=? AND user_id=?"
        if connection is not None:
            async with connection.execute(sql, (guild_id, user_id)) as cursor:
                return self._record(await cursor.fetchone())
        return self._record(await self.database.fetchone(sql, (guild_id, user_id)))

    async def resolve_static(self, guild_id: int, static_id: object, *, connection: aiosqlite.Connection | None = None) -> MemberIdentity | None:
        normalized = normalize_static_id(static_id)
        if normalized is None:
            return None
        sql = "SELECT * FROM member_identities WHERE guild_id=? AND static_id=? AND proof<>'submitted'"
        if connection is not None:
            async with connection.execute(sql, (guild_id, normalized)) as cursor:
                return self._record(await cursor.fetchone())
        return self._record(await self.database.fetchone(sql, (guild_id, normalized)))

    async def application_identity_context(
        self, guild_id: int, user_id: int, *, connection: aiosqlite.Connection | None = None,
    ) -> str | None:
        """Scope pre-admission identity access to the applicant's active form."""
        if connection is None:
            async with self.database.read_transaction() as snapshot:
                return await self.application_identity_context(guild_id, user_id, connection=snapshot)

        from .applications import ACTIVE_STATUSES

        statuses = tuple(sorted(ACTIVE_STATUSES))
        placeholders = ",".join("?" for _ in statuses)
        async with connection.execute(
            f"""
            SELECT a.application_id, i.proof, i.static_id, p.encrypted_preview
            FROM applications a LEFT JOIN member_identities i ON i.user_id=a.applicant_user_id AND i.guild_id=?
            LEFT JOIN application_archive_previews p USING(application_id)
            WHERE a.applicant_user_id=? AND a.closed_at IS NULL AND a.redacted_at IS NULL
                AND a.status IN ({placeholders})
            """, (guild_id, user_id, *statuses),
        ) as cursor:
            form = await cursor.fetchone()
        if form is None:
            return None
        if form["proof"] is None:
            if guild_id != self.application_guild_id:
                return None
            try:
                blob = form["encrypted_preview"]
                if blob and _application_identity(self.cipher.decrypt_mapping(blob))[1] is not None:
                    return form["application_id"]
            except PersonalDataError:
                pass
            return None
        if form["proof"] == "submitted":
            return form["application_id"]
        if form["proof"] != "admin":
            return None
        async with connection.execute(
            "SELECT encrypted_detail FROM member_identity_changes WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        ) as cursor:
            async for row in cursor:
                try:
                    approval = self.cipher.decrypt_mapping(row["encrypted_detail"])
                except PersonalDataError:
                    continue
                if approval.get("application_id") == form["application_id"] and approval.get("new_static_id") == form["static_id"]:
                    return form["application_id"]
        return None

    async def guild_bindings(self, guild_id: int, user_ids: list[int]) -> list[MemberIdentity]:
        if not user_ids:
            return []
        rows = await self.database.fetchall(
            "SELECT * FROM member_identities WHERE guild_id=? "
            "AND user_id IN (SELECT value FROM json_each(?))", (guild_id, json.dumps(user_ids)),
        )
        return [record for row in rows if (record := self._record(row)) is not None]

    async def _save(self, connection: aiosqlite.Connection, guild_id: int, user_id: int, static_id: str,
                    display_name: str, proof: str) -> None:
        await self._require_primary_static(connection, guild_id, user_id, static_id)
        await connection.execute(
            """
            INSERT INTO member_identities(guild_id,user_id,static_id,display_name,proof,revision,changed_at)
            VALUES(?,?,?,?,?,1,?)
            ON CONFLICT(guild_id,user_id) DO UPDATE SET static_id=excluded.static_id,
                display_name=excluded.display_name,proof=excluded.proof,revision=member_identities.revision+1,
                next_attempt=0,failure_count=0,nickname_sync_result=NULL,changed_at=excluded.changed_at
            """, (guild_id, user_id, static_id, display_name, proof, int(time.time())),
        )

    @staticmethod
    async def has_secondary_character_reservation(
        connection: aiosqlite.Connection, guild_id: int, static_id: str,
    ) -> bool:
        """Keep an alternate Static ID reserved until staff resolve or reattach it."""
        async with connection.execute(
            "SELECT 1 FROM majestic_roster_secondary_characters WHERE guild_id=? AND static_id=?",
            (guild_id, normalize_static_id(static_id)),
        ) as cursor:
            return await cursor.fetchone() is not None

    @staticmethod
    async def has_first_roster_link_reservation(
        connection: aiosqlite.Connection, guild_id: int, user_id: int, static_id: str,
    ) -> bool:
        async with connection.execute(
            """
            SELECT 1 FROM majestic_roster_links WHERE guild_id=? AND status='pending'
                AND needs_first_binding=1 AND (discord_user_id=? OR static_id=?)
            """, (guild_id, user_id, static_id),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def _require_primary_static(self, connection: aiosqlite.Connection, guild_id: int, user_id: int, static_id: str) -> None:
        if await self.has_secondary_character_reservation(connection, guild_id, static_id):
            raise MemberIdentityConflict(
                "Этот Static ID закреплён как дополнительный персонаж. Нужна проверка администрации.",
            )
        if await self.has_first_roster_link_reservation(connection, guild_id, user_id, static_id):
            raise MemberIdentityConflict("Для игрока или аккаунта уже проверяется ручная привязка Discord.")

    @staticmethod
    async def _legacy_conflict(connection: aiosqlite.Connection, guild_id: int, user_id: int) -> bool:
        async with connection.execute(
            "SELECT 1 FROM member_identity_legacy_conflicts WHERE guild_id=? AND user_id=?", (guild_id, user_id),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def record_submission(self, connection: aiosqlite.Connection, *, guild_id: int, user_id: int,
                                personal: Mapping[str, Any]) -> None:
        name, static_id = _application_identity(personal)
        if not name or static_id is None:
            raise MemberIdentityConflict("Укажите игровое имя и корректный Static ID.")
        await self._require_primary_static(connection, guild_id, user_id, static_id)
        existing = await self.get(guild_id, user_id, connection=connection)
        if existing is not None:
            if existing.static_id != static_id:
                raise MemberIdentityConflict("За аккаунтом уже закреплён Static ID. Для исправления откройте обращение в поддержке.")
            return
        if await self._legacy_conflict(connection, guild_id, user_id):
            raise MemberIdentityConflict("Данные Static ID расходятся. Откройте обращение в поддержке для проверки.")
        other = await self.resolve_static(guild_id, static_id, connection=connection)
        if other is not None:
            raise MemberIdentityConflict("Этот Static ID уже закреплён за другим участником. Откройте обращение в поддержке.")
        # The encrypted application itself is the record until admission. No login or nickname binding.

    async def accept_application(self, connection: aiosqlite.Connection, *, guild_id: int, user_id: int,
                                 personal: Mapping[str, Any], role_confirmed: bool) -> None:
        name, static_id = _application_identity(personal)
        if static_id is not None:
            await self._require_primary_static(connection, guild_id, user_id, static_id)
        existing = await self.get(guild_id, user_id, connection=connection)
        if existing is not None and existing.verified:
            return
        if static_id is None:
            return
        if await self._legacy_conflict(connection, guild_id, user_id):
            raise MemberIdentityConflict("Данные Static ID расходятся. Нужна проверка администрации.")
        if existing is not None and existing.static_id != static_id:
            raise MemberIdentityConflict("Static ID в заявке отличается от закреплённого. Нужна проверка администрации.")
        other = await self.resolve_static(guild_id, static_id, connection=connection)
        if other is not None and other.user_id != user_id:
            raise MemberIdentityConflict("Этот Static ID уже закреплён за другим участником. Нужна проверка администрации.")
        if role_confirmed:
            display_name = existing.display_name if existing else _application_display_name(personal, name)
            await self._save(connection, guild_id, user_id, static_id, display_name, "accepted")

    async def application_binding(
        self, connection: aiosqlite.Connection, *, guild_id: int, user_id: int,
        application_id: str, personal: Mapping[str, Any],
    ) -> tuple[str, int]:
        current = await self.get(guild_id, user_id, connection=connection)
        _, static_id = _application_identity(personal)
        if current and current.verified:
            await self._require_primary_static(connection, guild_id, user_id, static_id or current.static_id)
            if static_id is not None and static_id != current.static_id and (
                current.proof != "admin"
                or await self.application_identity_context(guild_id, user_id, connection=connection) != application_id
            ):
                raise MemberIdentityConflict("Static ID в заявке отличается от подтверждённого. Нужна проверка администрации.")
            return current.static_id, current.binding_revision
        if static_id is None:
            raise MemberIdentityConflict("В заявке нет подтверждаемого Static ID. Нужна проверка администрации.")
        await self.accept_application(
            connection, guild_id=guild_id, user_id=user_id, personal=personal, role_confirmed=False,
        )
        return static_id, current.binding_revision if current else 0

    @staticmethod
    async def has_static_reservation(
        connection: aiosqlite.Connection, guild_id: int, user_id: int, static_id: str,
    ) -> bool:
        async with connection.execute(
            "SELECT 1 FROM application_static_reservations WHERE guild_id=? AND (user_id=? OR static_id=?)",
            (guild_id, user_id, static_id),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def has_active_submitted_static_claim(
        self, connection: aiosqlite.Connection, guild_id: int, user_id: int, static_id: str,
    ) -> bool:
        from .applications import ACTIVE_STATUSES

        statuses = tuple(sorted(ACTIVE_STATUSES))
        placeholders = ",".join("?" for _ in statuses)
        async with connection.execute(
            "SELECT 1 FROM member_identities i JOIN applications a ON a.applicant_user_id=i.user_id "
            "WHERE i.guild_id=? AND i.static_id=? AND i.user_id<>? AND i.proof='submitted' "
            f"AND a.closed_at IS NULL AND a.redacted_at IS NULL AND a.status IN ({placeholders}) LIMIT 1",
            (guild_id, static_id, user_id, *statuses),
        ) as cursor:
            if await cursor.fetchone() is not None:
                return True
        if guild_id != self.application_guild_id:
            return False
        async with connection.execute(
            f"""SELECT p.encrypted_preview
                FROM applications a JOIN application_archive_previews p USING(application_id)
                LEFT JOIN member_identities i ON i.guild_id=? AND i.user_id=a.applicant_user_id
                WHERE a.applicant_user_id<>? AND a.closed_at IS NULL AND a.redacted_at IS NULL
                  AND a.status IN ({placeholders}) AND i.user_id IS NULL""",
            (guild_id, user_id, *statuses),
        ) as cursor:
            async for row in cursor:
                try:
                    if _application_identity(self.cipher.decrypt_mapping(row[0]))[1] == static_id:
                        return True
                except PersonalDataError:
                    continue
        return False

    async def has_legacy_pending_claim(
        self, connection: aiosqlite.Connection, guild_id: int, application_id: str, static_id: str,
    ) -> bool:
        # Older pending approvals have no reservation. Check their current binding
        # or, when none exists, the same archive used for the legacy approval.
        async with connection.execute(
            """
            SELECT i.static_id, coalesce(p.encrypted_preview, a.encrypted_personal_blob) AS identity_blob
            FROM applications a
            LEFT JOIN member_identities i ON i.guild_id=? AND i.user_id=a.applicant_user_id
            LEFT JOIN application_archive_previews p USING(application_id)
            WHERE a.status='accepted_pending_role' AND a.application_id<>?
              AND (i.static_id=? OR i.user_id IS NULL)
              AND NOT EXISTS (SELECT 1 FROM application_static_reservations r WHERE r.application_id=a.application_id)
            """,
            (guild_id, application_id, static_id),
        ) as cursor:
            async for row in cursor:
                if row["static_id"] == static_id:
                    return True
                try:
                    blob = row["identity_blob"]
                    if blob and _application_identity(self.cipher.decrypt_mapping(blob))[1] == static_id:
                        return True
                except PersonalDataError:
                    continue
        return False

    async def rename(self, guild_id: int, user_id: int, name: str) -> MemberIdentity:
        display_name = _name(name)
        if not display_name or _has_static_suffix(display_name):
            raise MemberIdentityConflict("Введите имя без Static ID. Бот подставит его автоматически.")
        async with self.database.transaction() as connection:
            current = await self.get(guild_id, user_id, connection=connection)
            if current is None:
                raise MemberIdentityConflict("Сначала заполните заявку или обратитесь в поддержку для привязки Static ID.")
            if current.display_name == display_name:
                return current
            await self._save(connection, guild_id, user_id, current.static_id, display_name, current.proof)
            result = await self.get(guild_id, user_id, connection=connection)
            assert result is not None
            return result

    async def approve_change(self, connection: aiosqlite.Connection, *, guild_id: int, user_id: int,
                             proposed_static_id: str, expected_static_id: str | None, actor_user_id: int,
                             ticket_id: str, reason: str, application_id: str | None = None,
                             verified_display_name: str | None = None) -> MemberIdentity:
        static_id = normalize_static_id(proposed_static_id)
        if static_id is None or not ticket_id or not reason.strip() or actor_user_id <= 0:
            raise MemberIdentityConflict("Укажите корректный Static ID и причину изменения.")
        async with connection.execute(
            "SELECT 1 FROM member_identity_changes WHERE guild_id=? AND ticket_id=?", (guild_id, ticket_id),
        ) as cursor:
            if await cursor.fetchone() is not None:
                raise MemberIdentityConflict("Смена Static ID по этому обращению уже подтверждена.")
        current = await self.get(guild_id, user_id, connection=connection)
        old_static_id = current.static_id if current else None
        if old_static_id != expected_static_id:
            raise MemberIdentityConflict("Static ID изменился после подачи обращения. Нужна повторная сверка.")
        if application_id is not None:
            active_application = await self.application_identity_context(guild_id, user_id, connection=connection)
            if active_application != application_id:
                raise MemberIdentityConflict("Заявка для этого обращения больше не активна. Нужна повторная сверка.")
        await self._require_primary_static(connection, guild_id, user_id, static_id)
        other = await self.resolve_static(guild_id, static_id, connection=connection)
        if other is not None and other.user_id != user_id:
            raise MemberIdentityConflict("Этот Static ID уже закреплён за другим участником.")
        if await self.has_static_reservation(connection, guild_id, user_id, static_id):
            raise MemberIdentityConflict("Этот Static ID зарезервирован на время выдачи роли. Сначала разрешите ожидающую заявку.")
        display_name = (_name(verified_display_name) if verified_display_name is not None
                        else current.display_name if current else "")
        if not display_name and application_id is not None:
            async with connection.execute(
                "SELECT encrypted_preview FROM application_archive_previews WHERE application_id=?",
                (application_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is not None:
                try:
                    display_name = _application_identity(self.cipher.decrypt_mapping(row[0]))[0]
                except PersonalDataError:
                    pass
        await self._save(connection, guild_id, user_id, static_id, display_name, "admin")
        detail = {"old_static_id": old_static_id, "new_static_id": static_id, "reason": reason.strip()[:2000]}
        if application_id is not None:
            detail["application_id"] = application_id
        async with connection.execute(
            "DELETE FROM member_identity_legacy_conflicts WHERE guild_id=? AND user_id=? RETURNING detected_at",
            (guild_id, user_id),
        ) as cursor:
            resolved = await cursor.fetchone()
        if resolved is not None:
            detail["resolved_legacy_conflict_detected_at"] = resolved["detected_at"]
        await connection.execute(
            "INSERT INTO member_identity_changes VALUES(?,?,?,?,?,?)",
            (guild_id, ticket_id, user_id, actor_user_id, self.cipher.encrypt_mapping(detail), int(time.time())),
        )
        result = await self.get(guild_id, user_id, connection=connection)
        assert result is not None
        if current is not None and current.verified and current.static_id == result.static_id:
            # Renewing the same primary invalidates old work, but keeps its already confirmed twinks.
            await connection.execute(
                """UPDATE majestic_roster_links SET binding_revision=?
                   WHERE guild_id=? AND discord_user_id=? AND character_kind='secondary'
                     AND primary_static_id=? AND binding_revision=? AND status='linked'
                     AND id IN (SELECT link_id FROM majestic_roster_secondary_characters
                                WHERE guild_id=? AND discord_user_id=? AND primary_binding_revision=?)""",
                (result.binding_revision, guild_id, user_id, static_id, current.binding_revision,
                 guild_id, user_id, current.binding_revision),
            )
            await connection.execute(
                """UPDATE majestic_roster_secondary_characters SET primary_binding_revision=?
                   WHERE guild_id=? AND discord_user_id=? AND primary_binding_revision=?
                     AND link_id IN (SELECT id FROM majestic_roster_links
                                     WHERE guild_id=? AND discord_user_id=? AND primary_static_id=?
                                       AND character_kind='secondary' AND binding_revision=? AND status='linked')""",
                (result.binding_revision, guild_id, user_id, current.binding_revision,
                 guild_id, user_id, static_id, result.binding_revision),
            )
        return result

    def _decode_legacy_forms(self, rows: list[aiosqlite.Row]) -> dict[int, tuple[str, str]]:
        accounts = {}
        for row in rows:
            try:
                name, static_id = _application_identity(self.cipher.decrypt_mapping(row["identity_blob"]))
            except PersonalDataError:
                continue
            if static_id is not None:
                accounts[row["applicant_user_id"]] = (name, static_id)
        return accounts

    async def reconcile_roster(self, guild_id: int, family_names: Mapping[int, str],
                               guild_claims: Mapping[int, str], roster_names: Mapping[str, str] | None) -> int:
        """Bind current family members using accepted applications or corroborated game characters."""
        if not family_names:
            return 0
        rows = await self.database.fetchall(
            """
            WITH ranked AS (
                SELECT a.application_id, a.applicant_user_id,
                  row_number() OVER(PARTITION BY a.applicant_user_id ORDER BY a.closed_at DESC,a.submitted_at DESC,a.application_id DESC) AS rank
                FROM applications a
                WHERE a.status='accepted' AND a.applicant_user_id IN (SELECT value FROM json_each(?))
                  AND NOT EXISTS (SELECT 1 FROM member_identities i WHERE i.guild_id=?
                    AND i.user_id=a.applicant_user_id AND i.proof<>'submitted')
                  AND NOT EXISTS (SELECT 1 FROM member_identity_legacy_conflicts c WHERE c.guild_id=?
                    AND c.user_id=a.applicant_user_id)
            )
            , prepared AS (
                SELECT a.application_id,a.applicant_user_id,
                  sum(coalesce(length(p.encrypted_preview),length(a.encrypted_personal_blob)))
                    OVER(ORDER BY a.applicant_user_id) AS cumulative_bytes
                FROM ranked r JOIN applications a USING(application_id)
                LEFT JOIN application_archive_previews p USING(application_id)
                WHERE r.rank=1 AND a.redacted_at IS NULL
                  AND length(coalesce(p.encrypted_preview,a.encrypted_personal_blob))<=5242880
            )
            SELECT r.applicant_user_id,coalesce(p.encrypted_preview,a.encrypted_personal_blob) AS identity_blob
            FROM prepared r JOIN applications a USING(application_id)
            LEFT JOIN application_archive_previews p USING(application_id)
            WHERE r.cumulative_bytes<=16777216 ORDER BY r.applicant_user_id LIMIT ?
            """, (json.dumps(list(family_names)), guild_id, guild_id, _LEGACY_LIMIT),
        )
        confirmed = await asyncio.to_thread(self._decode_legacy_forms, rows)
        nickname_counts = Counter(guild_claims.values())
        candidate_counts = Counter(static_id for _, static_id in confirmed.values())
        roster_aliases = {static_id: _game_name_words(name) for static_id, name in (roster_names or {}).items()}
        roster_name_counts = Counter(roster_aliases.values())
        roster_head_counts = Counter(words[0] for words in roster_aliases.values() if words)
        changed = 0
        async with self.database.transaction() as connection:
            for user_id, nickname in family_names.items():
                current = await self.get(guild_id, user_id, connection=connection)
                if current and current.verified:
                    continue
                if await self._legacy_conflict(connection, guild_id, user_id):
                    continue
                current_name, claim, explicit = split_legacy_nickname(_name(nickname))
                if guild_claims.get(user_id) != claim:
                    current_name, claim = _name(nickname), None
                discord_alias = _game_name_words(current_name)
                game_alias = roster_aliases.get(claim, ())
                same_head = bool(discord_alias and game_alias and discord_alias[0] == game_alias[0])
                if user_id in confirmed:
                    form_name, static_id = confirmed[user_id]
                    if candidate_counts[static_id] != 1 or (current and current.static_id != static_id):
                        continue
                    if claim and claim != static_id and (explicit or same_head):
                        # The current game character can disagree with a historical decision.
                        # Leave the member's nickname and both claims for administrator review.
                        if roster_names is None:
                            continue
                        if game_alias and (same_head or static_id not in roster_names):
                            await connection.execute(
                                "INSERT OR IGNORE INTO member_identity_legacy_conflicts VALUES(?,?,?)",
                                (guild_id, user_id, int(time.time())),
                            )
                            continue
                    if not explicit and claim != static_id and not same_head:
                        current_name = _name(nickname)
                    name, proof = (current.display_name if current else current_name) or form_name, "accepted"
                elif (current is None and same_head
                      and await self.application_identity_context(guild_id, user_id, connection=connection) is None
                      and (roster_head_counts[game_alias[0]] == 1
                           or (discord_alias == game_alias and roster_name_counts[game_alias] == 1))
                      and nickname_counts[claim] == 1
                      and candidate_counts[claim] == 0 and current_name):
                    name, static_id, proof = current_name, claim, "roster"
                else:
                    continue
                if (await self.has_secondary_character_reservation(connection, guild_id, static_id)
                        or await self.has_first_roster_link_reservation(connection, guild_id, user_id, static_id)):
                    continue
                binding = await self.resolve_static(guild_id, static_id, connection=connection)
                if binding is None and not await self.has_static_reservation(connection, guild_id, user_id, static_id):
                    await self._save(connection, guild_id, user_id, static_id, name, proof)
                    changed += 1
        return changed

    async def pending(self, guild_id: int, *, limit: int = 12) -> list[MemberIdentity]:
        rows = await self.database.fetchall(
            """
            SELECT a.* FROM member_identities a
            WHERE a.guild_id=? AND (a.applied_revision<a.revision OR a.nickname_sync_result IS NOT 'applied')
              AND a.next_attempt<=?
            ORDER BY a.next_attempt,a.user_id LIMIT ?
            """, (guild_id, int(time.time()), limit),
        )
        return [record for row in rows if (record := self._record(row)) is not None]

    async def observe_majestic_names(
        self, guild_id: int, family_user_ids: list[int], roster_names: Mapping[str, str], *, observed_at: int,
    ) -> int:
        """Queue verified changes to a character's given name from a complete roster capture."""
        if not family_user_ids or not roster_names:
            return 0
        changed = 0
        async with self.database.transaction() as connection:
            async with connection.execute(
                """
                SELECT i.*, n.given_name AS previous_name, n.observed_at AS previous_observed_at,
                    n.binding_revision AS previous_binding_revision
                FROM member_identities i
                LEFT JOIN majestic_member_name_observations n USING (guild_id, user_id)
                WHERE i.guild_id=? AND i.user_id IN (SELECT value FROM json_each(?))
                  AND i.proof IN ('accepted','roster','admin')
                  AND NOT EXISTS (SELECT 1 FROM member_identity_legacy_conflicts c
                    WHERE c.guild_id=i.guild_id AND c.user_id=i.user_id)
                """, (guild_id, json.dumps(family_user_ids)),
            ) as cursor:
                rows = await cursor.fetchall()
            for row in rows:
                game_name = _name(roster_names.get(row["static_id"]))
                if not game_name or observed_at // 1000 <= row["binding_changed_at"]:
                    continue
                same_binding = row["previous_binding_revision"] == row["binding_revision"]
                if same_binding and observed_at <= row["previous_observed_at"]:
                    continue
                given_name = game_name.split(" ", 1)[0]
                await connection.execute(
                    """
                    INSERT INTO majestic_member_name_observations
                        (guild_id,user_id,binding_revision,observed_at,given_name)
                    VALUES(?,?,?,?,?)
                    ON CONFLICT(guild_id,user_id) DO UPDATE SET binding_revision=excluded.binding_revision,
                        observed_at=excluded.observed_at,given_name=excluded.given_name
                    """, (guild_id, row["user_id"], row["binding_revision"], observed_at, given_name),
                )
                game_name_changed = same_binding and _game_name_words(row["previous_name"]) != _game_name_words(given_name)
                saved_words = _game_name_words(row["display_name"])
                game_words = _game_name_words(game_name)
                # The roster has one combined field. A name with more words
                # can contain a compound given name whose boundary is unknown.
                saved_full_character_name = (
                    len(game_words) == 2 and saved_words == game_words and row["nickname_application_id"] is None
                )
                initial_accepted_name = (
                    row["proof"] == "accepted" and row["revision"] == row["binding_revision"]
                    and row["changed_at"] == row["binding_changed_at"] and row["nickname_application_id"] is None
                )
                if initial_accepted_name:
                    # A submitted name can predate the first observed roster name.
                    initial_accepted_name = not saved_words or saved_words != game_words[:len(saved_words)]
                if ((game_name_changed or initial_accepted_name or saved_full_character_name)
                        and given_name != row["display_name"]
                        and observed_at // 1000 > row["changed_at"]):
                    await self._save(connection, guild_id, row["user_id"], row["static_id"], given_name, row["proof"])
                    changed += 1
        return changed

    async def current_nickname(self, identity: MemberIdentity, *, application_id: str | None = None) -> bool:
        """Discard a queued operation superseded by a new binding or a conflicting claim."""
        async with self.database.read_transaction() as connection:
            async with connection.execute(
                """
                SELECT 1 FROM member_identities a WHERE a.guild_id=? AND a.user_id=? AND a.revision=?
                  AND (a.proof<>'submitted' OR NOT EXISTS (SELECT 1 FROM member_identities b
                      WHERE b.guild_id=a.guild_id AND b.static_id=a.static_id AND b.user_id<>a.user_id))
                """, (identity.guild_id, identity.user_id, identity.revision),
            ) as cursor:
                if await cursor.fetchone() is None:
                    return False
            if application_id is None:
                return True
            return await self.application_identity_context(identity.guild_id, identity.user_id, connection=connection) == application_id

    async def mark_applied(self, identity: MemberIdentity) -> None:
        await self.database.execute(
            "UPDATE member_identities SET applied_revision=revision,failure_count=0,next_attempt=0,nickname_sync_result='applied' "
            "WHERE guild_id=? AND user_id=? AND revision=?", (identity.guild_id, identity.user_id, identity.revision),
        )

    async def retry(self, identity: MemberIdentity, *, blocked: bool = False) -> None:
        delay = min(30 * (2 ** min(identity.failure_count, 7)), 3600)
        await self.database.execute(
            "UPDATE member_identities SET failure_count=failure_count+1,next_attempt=?, "
            "nickname_sync_result=CASE WHEN ? THEN 'blocked' ELSE nickname_sync_result END "
            "WHERE guild_id=? AND user_id=? AND revision=?",
            (int(time.time()) + delay, blocked, identity.guild_id, identity.user_id, identity.revision),
        )

    async def repair_nickname(self, identity: MemberIdentity, *, resumed: bool = False) -> None:
        await self.database.execute(
            "UPDATE member_identities SET revision=revision+1,next_attempt=0,failure_count=0,nickname_sync_result=NULL "
            "WHERE guild_id=? AND user_id=? AND revision=? AND (applied_revision=revision "
            "OR (? AND nickname_sync_result='blocked'))",
            (identity.guild_id, identity.user_id, identity.revision, resumed),
        )

    async def accept_discord_alias(self, identity: MemberIdentity, nickname: str | None) -> bool:
        alias = _native_alias(nickname, identity.static_id)
        if alias is None or alias == identity.display_name or not identity.verified:
            return False
        return await self.database.execute(
            "UPDATE member_identities SET display_name=?,revision=revision+1,next_attempt=0,failure_count=0,"
            "nickname_sync_result=NULL,changed_at=? "
            "WHERE guild_id=? AND user_id=? AND revision=? AND applied_revision=? AND applied_revision=revision "
            "AND binding_revision=?",
            (alias, int(time.time()), identity.guild_id, identity.user_id, identity.revision, identity.applied_revision,
             identity.binding_revision),
        ) == 1

    async def seed_display_name(self, identity: MemberIdentity, discord_display_name: str) -> bool:
        name, _ = split_identity_nickname(_name(discord_display_name))
        if not name:
            return False
        return await self.database.execute(
            "UPDATE member_identities SET display_name=?,revision=revision+1,nickname_sync_result=NULL "
            "WHERE guild_id=? AND user_id=? AND revision=? AND display_name=''",
            (name, identity.guild_id, identity.user_id, identity.revision),
        ) == 1
