"""Keep the proof required to restore a candidate's own Discord nickname."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

from .applications import ACTIVE_STATUSES
from .db import Database, retry_sqlite_lock
from .security import PersonalDataCipher, PersonalDataError


_ACTIVE_STATUSES = tuple(sorted(ACTIVE_STATUSES))
_ACTIVE_STATUS_PARAMETERS = ",".join("?" for _ in _ACTIVE_STATUSES)
_READY = f"""
    FROM application_nickname_receipts r JOIN applications a ON a.application_id=r.application_id
    WHERE r.guild_id=? AND a.applicant_user_id=r.user_id AND a.closed_at IS NOT NULL
      AND a.status IN ('accepted','rejected','withdrawn')
      AND NOT EXISTS (SELECT 1 FROM applications active
          WHERE active.applicant_user_id=r.user_id AND active.status IN ({_ACTIVE_STATUS_PARAMETERS}))
"""
_ACCEPTED_SINCE = """EXISTS (SELECT 1 FROM applications admitted
    WHERE admitted.applicant_user_id=r.user_id AND admitted.status='accepted'
    AND julianday(admitted.closed_at)>=julianday(a.submitted_at))"""


@dataclass(frozen=True, slots=True)
class ApplicationNicknameReceipt:
    guild_id: int
    user_id: int
    receipt_id: str
    discord_joined_at: str
    encrypted_nicknames: bytes
    attempts: int
    admitted_since: bool


class ApplicationNicknameStore:
    def __init__(self, database: Database, cipher: PersonalDataCipher) -> None:
        self.database = database
        self.cipher = cipher

    def nicknames(self, encrypted_nicknames: bytes) -> tuple[str | None, str]:
        details = self.cipher.decrypt_mapping(encrypted_nicknames)
        before, applied = details.get("before"), details.get("applied")
        if (set(details) != {"before", "applied"} or (before is not None and not isinstance(before, str))
                or not isinstance(applied, str) or not applied):
            raise PersonalDataError("invalid saved candidate nickname")
        return before, applied

    async def record(self, guild_id: int, user_id: int, application_id: str, *, joined_at: str,
                     before: str | None, applied: str) -> None:
        """Persist an observed successful bot edit and keep the original nickname across revisions."""
        await retry_sqlite_lock(self._record, guild_id, user_id, application_id, joined_at, before, applied,
                                retry_delays=(0.05, 0.15, 0.4))

    async def _record(self, guild_id: int, user_id: int, application_id: str, joined_at: str,
                      before: str | None, applied: str) -> None:
        async with self.database.transaction() as connection:
            async with connection.execute("""
                SELECT r.discord_joined_at,r.encrypted_nicknames,{accepted} AS admitted_since
                FROM application_nickname_receipts r JOIN applications a ON a.application_id=r.application_id
                WHERE r.guild_id=? AND r.user_id=?
            """.format(accepted=_ACCEPTED_SINCE), (guild_id, user_id)) as cursor:
                previous = await cursor.fetchone()
            if previous is not None and previous["discord_joined_at"] == joined_at and not previous["admitted_since"]:
                original, last_applied = self.nicknames(previous["encrypted_nicknames"])
                if before == last_applied:
                    before = original
            encrypted = self.cipher.encrypt_mapping({"before": before, "applied": applied})
            await connection.execute("""
                INSERT INTO application_nickname_receipts
                    (guild_id,user_id,application_id,receipt_id,discord_joined_at,encrypted_nicknames)
                VALUES (?,?,?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET
                    application_id=excluded.application_id, receipt_id=excluded.receipt_id,
                    discord_joined_at=excluded.discord_joined_at, encrypted_nicknames=excluded.encrypted_nicknames,
                    next_attempt=0, attempts=0
            """, (guild_id, user_id, application_id, uuid.uuid4().hex, joined_at, encrypted))

    async def due(self, guild_id: int) -> list[ApplicationNicknameReceipt]:
        rows = await self.database.fetchall(f"""
            SELECT r.guild_id,r.user_id,r.receipt_id,r.discord_joined_at,r.encrypted_nicknames,r.attempts,
                   (a.status='accepted' OR {_ACCEPTED_SINCE}) AS admitted_since
            {_READY} AND r.next_attempt<=? ORDER BY r.next_attempt,r.user_id LIMIT 20
        """, (guild_id, *_ACTIVE_STATUSES, int(time.time())))
        return [ApplicationNicknameReceipt(**dict(row)) for row in rows]

    async def can_restore(self, receipt: ApplicationNicknameReceipt) -> bool:
        return bool(await self.database.fetchval(f"""
            SELECT 1 {_READY} AND r.user_id=? AND r.receipt_id=?
            AND a.status IN ('rejected','withdrawn') AND NOT {_ACCEPTED_SINCE}
        """, (receipt.guild_id, *_ACTIVE_STATUSES, receipt.user_id, receipt.receipt_id)))

    async def forget(self, receipt: ApplicationNicknameReceipt) -> None:
        await self.database.execute("""
            DELETE FROM application_nickname_receipts WHERE guild_id=? AND user_id=? AND receipt_id=?
        """, (receipt.guild_id, receipt.user_id, receipt.receipt_id))

    async def defer(self, receipt: ApplicationNicknameReceipt) -> None:
        delay = min(30 * 2 ** min(receipt.attempts, 7), 3600)
        await self.database.execute("""
            UPDATE application_nickname_receipts SET attempts=attempts+1,next_attempt=?
            WHERE guild_id=? AND user_id=? AND receipt_id=?
        """, (int(time.time()) + delay, receipt.guild_id, receipt.user_id, receipt.receipt_id))
