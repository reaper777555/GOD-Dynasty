"""Immutable, guild-scoped archive of the former family leave channel."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from typing import TYPE_CHECKING

from .security import PersonalDataCipher, PersonalDataError

if TYPE_CHECKING:
    from .config import Settings
    from .db import Database


LEAVE_ARCHIVE_SCHEMA = """
    CREATE TABLE family_leave_archive (
        ordinal INTEGER PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        message_key BLOB NOT NULL,
        encrypted_message BLOB NOT NULL,
        encrypted_history BLOB,
        UNIQUE (guild_id, message_key)
    );
    CREATE INDEX family_leave_archive_order ON family_leave_archive(guild_id, ordinal);
    CREATE TABLE family_leave_archive_files (
        guild_id INTEGER NOT NULL,
        message_key BLOB NOT NULL,
        position INTEGER NOT NULL,
        encrypted_file BLOB NOT NULL,
        PRIMARY KEY (guild_id, message_key, position),
        FOREIGN KEY (guild_id, message_key) REFERENCES family_leave_archive(guild_id, message_key)
    ) WITHOUT ROWID;
"""

_ID = re.compile(r"[1-9][0-9]{0,19}")
_STAFF_FIELDS = ("id", "user_id", "name", "ts", "text", "files", "event")
_HISTORY_FIELDS = ("start", "end", "kind", "availability")


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _validate(record: dict) -> None:
    if (not isinstance(record, dict) or record.keys() != {*_STAFF_FIELDS, "meta"}
            or not _valid_id(record["id"]) or not _valid_id(record["user_id"])
            or type(record["ts"]) is not int or not isinstance(record["name"], str)
            or not isinstance(record["text"], str) or not isinstance(record["meta"], dict)
            or not isinstance(record["files"], list)):
        raise ValueError("Некорректное сообщение в архиве отпусков.")
    event = record["event"]
    if event is not None and (
        not isinstance(event, dict) or event.keys() != {*_HISTORY_FIELDS, "uncertain"}
        or type(event["start"]) is not int or type(event["uncertain"]) is not bool
        or (event["end"] is not None and (type(event["end"]) is not int or event["end"] <= event["start"]))
        or event["kind"] not in ("leave", "afk") or event["availability"] not in ("away", "limited", "capt")
    ):
        raise ValueError("Некорректный период в архиве отпусков.")
    seen = set()
    for file in record["files"]:
        if (not isinstance(file, dict) or file.keys() != {"id", "name", "mime", "data"}
                or not _valid_id(file["id"]) or file["id"] in seen or not isinstance(file["name"], str)
                or not isinstance(file["mime"], str) or not isinstance(file["data"], bytes)):
            raise ValueError("Некорректное вложение в архиве отпусков.")
        seen.add(file["id"])


class LeaveArchive:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.guild_id = settings.guild_id
        self.cipher = PersonalDataCipher(settings.pii_encryption_key)

    def _key(self, message_id: str, file_id: str = "") -> bytes:
        return hashlib.sha256(f"leave-archive:{self.guild_id}:{message_id}:{file_id}".encode("ascii")).digest()

    def _seal(self, item: dict, key: bytes, scope: str) -> bytes:
        return self.cipher.encrypt_mapping({"guild": self.guild_id, "key": key.hex(), "scope": scope, "item": item})

    def _open(self, token: bytes, key: bytes, scope: str) -> dict:
        payload = self.cipher.decrypt_mapping(token)
        if (payload.get("guild") != self.guild_id or payload.get("scope") != scope
                or payload.get("key") != key.hex() or not isinstance(payload.get("item"), dict)):
            raise PersonalDataError("Несовпадение записи архива отпусков.")
        return payload["item"]

    def _prepare(self, record: dict, key: bytes) -> tuple[bytes, bytes | None]:
        files = [{field: file[field] for field in ("id", "name", "mime")} for file in record["files"]]
        message = {**record, "files": files}
        token = self._seal(message, key, "message")
        if self._open(token, key, "message") != message:
            raise ValueError("Метаданные архива должны сохраняться без потерь в JSON.")
        # A family read must never need the original text, staff metadata or file bytes.
        event = record["event"]
        history = None
        if event and not event["uncertain"] and event["end"] is not None:
            item = {field: event[field] for field in _HISTORY_FIELDS}
            history = self._seal({"name": record["name"], **item}, key, "history")
        return token, history

    def _open_file(self, token: bytes, message_id: str, file_id: str) -> bytes:
        raw = self.cipher.decrypt_bytes(token)
        prefix = self._key(message_id, file_id)
        if not raw.startswith(prefix):
            raise PersonalDataError("Несовпадение вложения архива отпусков.")
        return raw[len(prefix):]

    async def _export_record(self, conn, row) -> dict:
        record = self._open(row["encrypted_message"], row["message_key"], "message")
        if record["files"]:
            cursor = await conn.execute(
                """SELECT position,encrypted_file FROM family_leave_archive_files
                   WHERE guild_id=? AND message_key=? ORDER BY position""", (self.guild_id, row["message_key"]),
            )
            position = 0
            async for file in cursor:
                if file["position"] != position or position >= len(record["files"]):
                    raise PersonalDataError("Неверный порядок вложений архива.")
                item = record["files"][position]
                item["data"] = await asyncio.to_thread(self._open_file, file["encrypted_file"], record["id"], item["id"])
                position += 1
            if position != len(record["files"]):
                raise PersonalDataError("Отсутствует вложение архива.")
        return record

    async def ingest(self, records: list[dict]) -> int:
        """Import atomically. Replays are safe, different content for an existing ID is a conflict."""
        inserted = 0
        async with self.database.transaction() as conn:
            for record in records:
                _validate(record)
                key = self._key(record["id"])
                existing = await (await conn.execute(
                    """SELECT message_key,encrypted_message FROM family_leave_archive
                       WHERE guild_id=? AND message_key=?""", (self.guild_id, key),
                )).fetchone()
                if existing is not None:
                    if await self._export_record(conn, existing) != record:
                        raise ValueError("В архиве уже есть другое сообщение с этим идентификатором.")
                    continue
                message, history = self._prepare(record, key)
                await conn.execute(
                    """INSERT INTO family_leave_archive(guild_id,message_key,encrypted_message,encrypted_history)
                       VALUES(?,?,?,?)""", (self.guild_id, key, message, history),
                )
                for position, file in enumerate(record["files"]):
                    bound = self._key(record["id"], file["id"]) + file["data"]
                    encrypted = await asyncio.to_thread(self.cipher.encrypt_bytes, bound)
                    await conn.execute(
                        """INSERT INTO family_leave_archive_files(guild_id,message_key,position,encrypted_file)
                           VALUES(?,?,?,?)""", (self.guild_id, key, position, encrypted),
                    )
                inserted += 1
        return inserted

    async def export_all(self) -> list[dict]:
        """Offline readback for the importer only, preserving insertion and attachment order."""
        async with self.database.read_transaction() as conn:
            async with conn.execute(
                """SELECT message_key,encrypted_message FROM family_leave_archive
                   WHERE guild_id=? ORDER BY ordinal""", (self.guild_id,),
            ) as cursor:
                return [await self._export_record(conn, row) async for row in cursor]

    async def staff_items(self) -> list[dict]:
        rows = await self.database.fetchall(
            """SELECT message_key,encrypted_message FROM family_leave_archive
               WHERE guild_id=? ORDER BY ordinal DESC""", (self.guild_id,),
        )

        def project():
            items = []
            for row in rows:
                message = self._open(row["encrypted_message"], row["message_key"], "message")
                items.append({field: message[field] for field in _STAFF_FIELDS})
            return sorted(items, key=lambda item: item["ts"], reverse=True)

        return await asyncio.to_thread(project)

    async def history(self) -> list[dict]:
        rows = await self.database.fetchall(
            """SELECT message_key,encrypted_history FROM family_leave_archive
               WHERE guild_id=? AND encrypted_history IS NOT NULL""", (self.guild_id,),
        )
        now = int(time.time())

        def project():
            items = []
            for row in rows:
                item = self._open(row["encrypted_history"], row["message_key"], "history")
                if item["end"] <= now:
                    items.append({field: item[field] for field in ("name", *_HISTORY_FIELDS)})
            return sorted(items, key=lambda item: item["start"])

        return await asyncio.to_thread(project)

    async def attachment(self, message_id: str, file_id: str) -> tuple[str, bytes] | None:
        if not _valid_id(message_id) or not _valid_id(file_id):
            return None
        key = self._key(message_id)
        row = await self.database.fetchone(
            "SELECT encrypted_message FROM family_leave_archive WHERE guild_id=? AND message_key=?",
            (self.guild_id, key),
        )
        if row is None:
            return None
        record = self._open(row["encrypted_message"], key, "message")
        for position, item in enumerate(record["files"]):
            if item["id"] == file_id:
                token = await self.database.fetchval(
                    """SELECT encrypted_file FROM family_leave_archive_files
                       WHERE guild_id=? AND message_key=? AND position=?""", (self.guild_id, key, position),
                )
                if token is None:
                    raise PersonalDataError("Отсутствует вложение архива.")
                return item["mime"], await asyncio.to_thread(self._open_file, token, message_id, file_id)
        return None
