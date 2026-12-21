"""Short-lived encrypted state for one candidate's Discord draft."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import secrets
import time
from typing import Any

import aiosqlite

from .db import Database
from .member_return import require_return_generation
from .security import PersonalDataCipher


MAX_DRAFT_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_ENCRYPTED_DRAFT_ATTACHMENT_BYTES = 1024 * 1024 * 1024


class DraftStorageError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class StoredApplicationDraft:
    guild_id: int
    owner_id: int
    draft_id: str
    expires_at: int
    state: dict[str, Any] = field(repr=False)
    has_attachment: bool = False

    @property
    def database_key(self) -> tuple[int, int, str]:
        return self.guild_id, self.owner_id, self.draft_id

    @property
    def cipher_context(self) -> bytes:
        return f"god-application-draft:{self.guild_id}:{self.owner_id}:{self.draft_id}:".encode("ascii")


class ApplicationDraftStore:
    def __init__(
        self, database: Database, cipher: PersonalDataCipher, *, clock: Callable[[], float] = time.time,
    ) -> None:
        self.database = database
        self.cipher = cipher
        self.clock = clock

    async def open(
        self, guild_id: int, owner_id: int, *, ttl: int, return_case_id: int | None = None,
        return_joined_at: str | None = None, initial_fields: Mapping[str, Any] | None = None,
    ) -> StoredApplicationDraft:
        if guild_id <= 0 or owner_id <= 0 or ttl <= 0:
            raise DraftStorageError("invalid draft identity or lifetime")
        async with self.database.read_transaction() as connection:
            existing = await self._load_generation(connection, guild_id, owner_id, return_case_id, return_joined_at)
            if existing is not None:
                return existing
        now = int(self.clock())
        async with self.database.transaction() as connection:
            existing = await self._load_generation(connection, guild_id, owner_id, return_case_id, return_joined_at)
            if existing is not None:
                return existing
            state = {"return_case_id": return_case_id, "return_joined_at": return_joined_at,
                     "fields": dict(initial_fields or {})} if return_case_id is not None else {}
            draft = StoredApplicationDraft(guild_id, owner_id, secrets.token_hex(16), now + ttl, state)
            encrypted = self._encrypt_state(draft, state) if state else None
            await connection.execute(
                """INSERT INTO discord_application_drafts(guild_id,owner_id,draft_id,expires_at,encrypted_fields)
                   VALUES (?,?,?,?,?) ON CONFLICT(guild_id,owner_id) DO UPDATE SET
                   draft_id=excluded.draft_id, expires_at=excluded.expires_at,
                   encrypted_fields=excluded.encrypted_fields, encrypted_attachment=NULL""",
                (*draft.database_key, draft.expires_at, encrypted),
            )
            await connection.execute(
                "INSERT INTO application_draft_starts(guild_id,draft_id,opened_at) VALUES (?,?,?)",
                (guild_id, draft.draft_id, now),
            )
            return draft

    async def _load_generation(
        self, connection: aiosqlite.Connection, guild_id: int, owner_id: int,
        return_case_id: int | None, return_joined_at: str | None,
    ) -> StoredApplicationDraft | None:
        await require_return_generation(
            connection, guild_id, owner_id, expected_case_id=return_case_id, expected_joined_at=return_joined_at,
        )
        async with connection.execute(
            """SELECT draft_id, expires_at, encrypted_fields, encrypted_attachment IS NOT NULL AS has_attachment
               FROM discord_application_drafts WHERE guild_id=? AND owner_id=? AND expires_at>?""",
            (guild_id, owner_id, int(self.clock())),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        draft = self._decode(guild_id, owner_id, row)
        if (draft.state.get("return_case_id"), draft.state.get("return_joined_at")) != (return_case_id, return_joined_at):
            return None
        return draft

    async def resume(
        self, guild_id: int, owner_id: int, *, draft_id: str | None = None,
    ) -> StoredApplicationDraft | None:
        """Load an existing, unexpired draft without creating or extending it."""
        row = await self.database.fetchone(
            """SELECT draft_id, expires_at, encrypted_fields, encrypted_attachment IS NOT NULL AS has_attachment
               FROM discord_application_drafts
               WHERE guild_id=? AND owner_id=? AND expires_at>? AND (? IS NULL OR draft_id=?)""",
            (guild_id, owner_id, int(self.clock()), draft_id, draft_id),
        )
        return self._decode(guild_id, owner_id, row) if row is not None else None

    def _decode(self, guild_id: int, owner_id: int, row: Any) -> StoredApplicationDraft:
        draft = StoredApplicationDraft(
            guild_id, owner_id, row["draft_id"], row["expires_at"], {}, bool(row["has_attachment"]),
        )
        if row["encrypted_fields"] is not None:
            envelope = self.cipher.decrypt_mapping(row["encrypted_fields"])
            if envelope.get("context") != draft.cipher_context.decode("ascii") or not isinstance(envelope.get("state"), dict):
                raise DraftStorageError("draft data does not belong to this owner")
            draft.state.update(envelope["state"])
        return draft

    def _encrypt_state(self, draft: StoredApplicationDraft, state: Mapping[str, Any]) -> bytes:
        return self.cipher.encrypt_mapping({"context": draft.cipher_context.decode("ascii"), "state": dict(state)})

    async def save(
        self, draft: StoredApplicationDraft, state: Mapping[str, Any], *, attachment: bytes | None = None,
    ) -> None:
        fields = self._encrypt_state(draft, state)
        async with self.database.transaction() as connection:
            if attachment is None:
                changed = await connection.execute(
                    """UPDATE discord_application_drafts SET encrypted_fields=?
                       WHERE guild_id=? AND owner_id=? AND draft_id=? AND expires_at>?""",
                    (fields, *draft.database_key, int(self.clock())),
                )
            else:
                if not 0 < len(attachment) <= MAX_DRAFT_ATTACHMENT_BYTES:
                    raise DraftStorageError("invalid draft attachment size")
                encrypted = self.cipher.encrypt_bytes(draft.cipher_context + attachment)
                async with connection.execute(
                    """SELECT COALESCE(SUM(length(encrypted_attachment)),0) FROM discord_application_drafts
                       WHERE expires_at>? AND (guild_id!=? OR owner_id!=?)""",
                    (int(self.clock()), draft.guild_id, draft.owner_id),
                ) as cursor:
                    (used_bytes,) = await cursor.fetchone()
                if int(used_bytes) + len(encrypted) > MAX_ENCRYPTED_DRAFT_ATTACHMENT_BYTES:
                    raise DraftStorageError("draft attachment storage is full")
                changed = await connection.execute(
                    """UPDATE discord_application_drafts SET encrypted_fields=?, encrypted_attachment=?
                       WHERE guild_id=? AND owner_id=? AND draft_id=? AND expires_at>?""",
                    (fields, encrypted, *draft.database_key, int(self.clock())),
                )
            if changed.rowcount != 1:
                raise DraftStorageError("draft expired or no longer exists")

    async def read_attachment(self, draft: StoredApplicationDraft) -> bytes:
        row = await self.database.fetchone(
            """SELECT encrypted_attachment FROM discord_application_drafts
               WHERE guild_id=? AND owner_id=? AND draft_id=?""", draft.database_key,
        )
        if row is None or row["encrypted_attachment"] is None:
            raise DraftStorageError("draft attachment is absent")
        decoded = self.cipher.decrypt_bytes(row["encrypted_attachment"])
        if not decoded.startswith(draft.cipher_context):
            raise DraftStorageError("draft attachment belongs to a different owner")
        attachment = decoded[len(draft.cipher_context):]
        if not 0 < len(attachment) <= MAX_DRAFT_ATTACHMENT_BYTES:
            raise DraftStorageError("invalid stored draft attachment size")
        return attachment

    async def delete(self, draft: StoredApplicationDraft) -> None:
        await self.database.execute(
            "DELETE FROM discord_application_drafts WHERE guild_id=? AND owner_id=? AND draft_id=?",
            draft.database_key,
        )

    async def purge_expired(self) -> None:
        await self.database.execute(
            "DELETE FROM discord_application_drafts WHERE expires_at<=?", (int(self.clock()),),
        )
