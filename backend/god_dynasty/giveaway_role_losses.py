from __future__ import annotations

import asyncio
import os
import stat
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
import sqlite3

import aiosqlite


_SCHEMA = "giveaway_role_losses"
_BUSY_TIMEOUT = 0.5
_MAX_PENDING = 1000
_CREATE = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    lost_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_guild_sequence ON events(guild_id, sequence);
COMMIT;
"""


class GiveawayRoleLossJournalError(RuntimeError):
    """The independent role-loss journal could not provide durable evidence."""


def _event_key(event_id: str) -> str:
    if not isinstance(event_id, str) or not 1 <= len(event_id) <= 160 or any(
        not "!" <= char <= "~" for char in event_id
    ):
        raise GiveawayRoleLossJournalError("Invalid role-loss event key")
    return event_id


def _discord_id(value: int) -> int:
    if type(value) is not int or not 0 < value < 2**63:
        raise GiveawayRoleLossJournalError("Invalid role-loss Discord identifier")
    return value


def _timestamp(value: str) -> str:
    try:
        moment = datetime.fromisoformat(value)
        if moment.utcoffset() is None:
            raise ValueError("missing time zone")
        return moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError) as exc:
        raise GiveawayRoleLossJournalError("Invalid role-loss timestamp") from exc


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class GiveawayRoleLossJournal:
    """Persist role loss even while the giveaway database has a locked writer."""

    def __init__(self, database_path: str | Path) -> None:
        parent = Path(database_path).expanduser().absolute().parent
        self.path = parent / "giveaway-withdrawals" / "role-losses.sqlite3"
        self._initializing = asyncio.Lock()
        self._initialized = False

    def _verify_path(self, *, create: bool) -> None:
        directory = self.path.parent
        parent = directory.parent
        if parent.resolve(strict=True) != parent:
            raise GiveawayRoleLossJournalError("Role-loss journal parent must be a canonical path")
        parent_info = parent.stat()
        if os.name == "posix" and (parent_info.st_uid not in {0, os.geteuid()} or parent_info.st_mode & 0o022):
            raise GiveawayRoleLossJournalError("Role-loss journal parent is not protected")
        if create:
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                pass
            else:
                _sync_directory(parent)
        directory_info = directory.lstat()
        if (not stat.S_ISDIR(directory_info.st_mode) or directory.resolve(strict=True) != directory
                or directory_info.st_dev != parent_info.st_dev):
            raise GiveawayRoleLossJournalError("Invalid role-loss journal directory")
        if os.name == "posix" and (directory_info.st_uid != os.geteuid()
                                  or stat.S_IMODE(directory_info.st_mode) != 0o700):
            raise GiveawayRoleLossJournalError("Role-loss journal directory permissions must be 0700")
        if create:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(self.path, flags, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
                _sync_directory(directory)
        file_info = self.path.lstat()
        if (not stat.S_ISREG(file_info.st_mode) or file_info.st_dev != directory_info.st_dev
                or file_info.st_nlink != 1):
            raise GiveawayRoleLossJournalError("Role-loss journal must be a private regular file")
        if os.name == "posix" and (file_info.st_uid != os.geteuid() or stat.S_IMODE(file_info.st_mode) != 0o600):
            raise GiveawayRoleLossJournalError("Role-loss journal file permissions must be 0600")

    async def _verified_path(self, *, create: bool = False) -> None:
        try:
            await asyncio.to_thread(self._verify_path, create=create)
        except (OSError, RuntimeError) as exc:
            if isinstance(exc, GiveawayRoleLossJournalError):
                raise
            raise GiveawayRoleLossJournalError("Role-loss journal path is unavailable") from exc

    @asynccontextmanager
    async def _connect(self, *, write: bool = False) -> AsyncIterator[aiosqlite.Connection]:
        await self._verified_path()
        mode = "rw" if write else "ro"
        try:
            async with aiosqlite.connect(
                f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=_BUSY_TIMEOUT, isolation_level=None,
            ) as connection:
                async with connection.execute("PRAGMA journal_mode") as cursor:
                    mode_row = await cursor.fetchone()
                if mode_row != ("delete",):
                    raise GiveawayRoleLossJournalError("Role-loss journal requires SQLite DELETE mode")
                if write:
                    await connection.execute("PRAGMA synchronous=FULL")
                yield connection
        except (sqlite3.Error, OSError) as exc:
            raise GiveawayRoleLossJournalError("Role-loss journal operation could not complete") from exc

    async def _ensure(self) -> None:
        if self._initialized:
            return
        async with self._initializing:
            if not self._initialized:
                await self._verified_path(create=True)
                async with self._connect(write=True) as connection:
                    await connection.executescript(_CREATE)
                self._initialized = True

    async def record(self, guild_id: int, user_id: int, lost_at: str, event_id: str) -> None:
        facts = (_discord_id(guild_id), _discord_id(user_id), _timestamp(lost_at))
        key = _event_key(event_id)
        await self._ensure()
        async with self._connect(write=True) as connection:
            await connection.execute("BEGIN IMMEDIATE")
            async with connection.execute("SELECT guild_id,user_id,lost_at FROM events WHERE event_id=?", (key,)) as cursor:
                existing = await cursor.fetchone()
            if existing is None:
                await connection.execute(
                    "INSERT INTO events(event_id,guild_id,user_id,lost_at) VALUES(?,?,?,?)", (key, *facts),
                )
            elif existing != facts:
                raise GiveawayRoleLossJournalError("Role-loss event key has different evidence")
            await connection.commit()

    async def watermark(self) -> int:
        await self._ensure()
        async with self._connect() as connection:
            async with connection.execute("SELECT seq FROM sqlite_sequence WHERE name='events'") as cursor:
                row = await cursor.fetchone()
        return int(row[0]) if row is not None else 0

    async def pending(self, guild_id: int, limit: int) -> list[tuple[int, str, int, str]]:
        guild_id = _discord_id(guild_id)
        if type(limit) is not int or not 1 <= limit <= _MAX_PENDING:
            raise GiveawayRoleLossJournalError("Invalid role-loss journal batch size")
        await self._ensure()
        async with self._connect() as connection:
            async with connection.execute(
                "SELECT sequence,event_id,user_id,lost_at FROM events WHERE guild_id=? ORDER BY sequence LIMIT ?",
                (guild_id, limit),
            ) as cursor:
                return list(await cursor.fetchall())

    async def attach(self, connection: aiosqlite.Connection) -> None:
        await self._ensure()
        await self._verified_path()
        try:
            async with connection.execute("PRAGMA database_list") as cursor:
                databases = await cursor.fetchall()
            for _sequence, name, path in databases:
                if name == _SCHEMA:
                    if (Path(path) != self.path
                            or getattr(connection, "_god_role_loss_readonly_path", None) != self.path):
                        raise GiveawayRoleLossJournalError("Unverified role-loss journal is already attached")
                    return
            await connection.execute(
                "ATTACH DATABASE ? AS giveaway_role_losses", (f"{self.path.as_uri()}?mode=ro",),
            )
            async with connection.execute("PRAGMA giveaway_role_losses.journal_mode") as cursor:
                mode = await cursor.fetchone()
            if mode is None or mode[0] != "delete":
                raise GiveawayRoleLossJournalError("Role-loss journal requires SQLite DELETE mode")
            connection._god_role_loss_readonly_path = self.path
        except (sqlite3.Error, OSError) as exc:
            raise GiveawayRoleLossJournalError("Could not attach the role-loss journal read-only") from exc

    async def acknowledge(self, event_ids: Collection[str]) -> None:
        if isinstance(event_ids, (str, bytes)):
            raise GiveawayRoleLossJournalError("Role-loss acknowledgement requires event keys")
        keys = tuple(dict.fromkeys(_event_key(event_id) for event_id in event_ids))
        if not keys:
            return
        await self._ensure()
        async with self._connect(write=True) as connection:
            await connection.execute("BEGIN IMMEDIATE")
            await connection.executemany("DELETE FROM events WHERE event_id=?", ((key,) for key in keys))
            await connection.commit()
