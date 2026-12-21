"""Short-lived, private receipts for moderation outcomes awaiting SQLite."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4


_NAME = "moderation-receipts"
_IDENTIFIER = re.compile(r"[0-9a-f]{32}")
_TEMPORARY = re.compile(r"\.[0-9a-f]{32}\.tmp")
_FIELDS = frozenset({"version", "guild_id", "case_id", "action_id", "action", "actor_id", "result", "duration",
                     "started_at", "finished_at"})
_MAX_RECEIPT_BYTES = 1024
_MAX_CLEANUP_CANDIDATES = 128
_ACTIONS = {"warn", "dismiss", "delete", "timeout", "kick", "ban"}
_RESULTS = {"sent", "failed", "uncertain"}


class InvalidModerationReceipt(PermissionError):
    """A receipt path or file definitively failed its trust checks."""


@dataclass(frozen=True, slots=True)
class StoredActionReceipt:
    guild_id: int
    case_id: str
    action_id: str
    action: str
    actor_id: int
    result: str
    duration: int | None
    started_at: datetime
    finished_at: datetime

    def encode(self) -> bytes:
        return json.dumps({
            "version": 1, "guild_id": self.guild_id, "case_id": self.case_id, "action_id": self.action_id,
            "action": self.action, "actor_id": self.actor_id, "result": self.result, "duration": self.duration,
            "started_at": self.started_at.isoformat(), "finished_at": self.finished_at.isoformat(),
        }, separators=(",", ":")).encode("ascii")

    @classmethod
    def decode(cls, data: bytes, action_id: str) -> StoredActionReceipt:
        value = json.loads(data)
        if (not isinstance(value, dict) or value.keys() != _FIELDS or type(value["version"]) is not int
                or value["version"] != 1 or value["action_id"] != action_id or not _IDENTIFIER.fullmatch(action_id)
                or not isinstance(value["case_id"], str) or not _IDENTIFIER.fullmatch(value["case_id"])
                or any(type(value[key]) is not int or not 0 < value[key] < 2**63 for key in ("guild_id", "actor_id"))
                or not isinstance(value["action"], str) or value["action"] not in _ACTIONS
                or not isinstance(value["result"], str) or value["result"] not in _RESULTS
                or value["duration"] is not None and type(value["duration"]) is not int):
            raise ValueError("invalid moderation receipt")
        action, duration = value["action"], value["duration"]
        if action == "timeout" and (duration is None or not 60 <= duration <= 86_400):
            raise ValueError("invalid moderation receipt duration")
        if not isinstance(value["started_at"], str) or not isinstance(value["finished_at"], str):
            raise ValueError("invalid moderation receipt timestamp")
        started = datetime.fromisoformat(value["started_at"])
        finished = datetime.fromisoformat(value["finished_at"])
        if started.utcoffset() != timedelta(0) or finished.utcoffset() != timedelta(0) or finished < started:
            raise ValueError("invalid moderation receipt timestamp")
        return cls(value["guild_id"], value["case_id"], action_id, action, value["actor_id"], value["result"], duration,
                   started, finished)

    def matches(self, *, guild_id: int, case_id: str, actor_id: int, action: str, duration: int | None,
                started_at: str) -> bool:
        return (self.guild_id == guild_id and self.case_id == case_id and self.actor_id == actor_id
                and self.action == action and self.duration == duration and self.started_at.isoformat() == started_at)


class ModerationReceiptSpool:
    def __init__(self, database: Path) -> None:
        self.parent = database.absolute().parent

    @contextmanager
    def _directory(self, *, create: bool = False) -> Iterator[int]:
        if self.parent.resolve(strict=True) != self.parent:
            raise InvalidModerationReceipt("invalid moderation receipt parent")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(self.parent, flags)
        try:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(_NAME, 0o700, dir_fd=parent)
            directory = os.open(_NAME, flags, dir_fd=parent)
            try:
                info = os.fstat(directory)
                if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
                        or info.st_dev != os.fstat(parent).st_dev):
                    raise InvalidModerationReceipt("invalid moderation receipt directory")
                if create:
                    os.fsync(parent)
                yield directory
            finally:
                os.close(directory)
        finally:
            os.close(parent)

    @staticmethod
    def _read(directory: int, action_id: str) -> StoredActionReceipt:
        if not _IDENTIFIER.fullmatch(action_id):
            raise ValueError("invalid moderation action ID")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(f"{action_id}.json", flags, dir_fd=directory), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= _MAX_RECEIPT_BYTES):
                raise InvalidModerationReceipt("invalid moderation receipt file")
            data = stream.read(_MAX_RECEIPT_BYTES + 1)
        if len(data) > _MAX_RECEIPT_BYTES:
            raise ValueError("invalid moderation receipt size")
        return StoredActionReceipt.decode(data, action_id)

    def get(self, action_id: str) -> StoredActionReceipt | None:
        try:
            with self._directory() as directory:
                return self._read(directory, action_id)
        except FileNotFoundError:
            return None

    def put(self, receipt: StoredActionReceipt) -> None:
        data = receipt.encode()
        if len(data) > _MAX_RECEIPT_BYTES or StoredActionReceipt.decode(data, receipt.action_id) != receipt:
            raise ValueError("invalid moderation receipt")
        with self._directory(create=True) as directory:
            try:
                existing = self._read(directory, receipt.action_id)
            except FileNotFoundError:
                pass
            else:
                if existing != receipt:
                    raise ValueError("conflicting moderation receipt")
                os.fsync(directory)
                return
            temporary = f".{uuid4().hex}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(temporary, flags, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, f"{receipt.action_id}.json", src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=directory)

    def remove(self, receipt: StoredActionReceipt) -> None:
        try:
            with self._directory() as directory:
                if self._read(directory, receipt.action_id) == receipt:
                    os.unlink(f"{receipt.action_id}.json", dir_fd=directory)
                    os.fsync(directory)
        except FileNotFoundError:
            return

    def cleanup_candidates(self) -> tuple[str, ...]:
        """At startup, collect acknowledgements and remove abandoned temporary files."""
        candidates = []
        try:
            with self._directory() as directory, os.scandir(directory) as entries:
                removed_temporary = False
                for entry in entries:
                    if entry.name.endswith(".json") and _IDENTIFIER.fullmatch(entry.name[:-5]):
                        candidates.append(entry.name[:-5])
                        if len(candidates) >= _MAX_CLEANUP_CANDIDATES:
                            break
                    elif _TEMPORARY.fullmatch(entry.name):
                        with suppress(FileNotFoundError):
                            info = entry.stat(follow_symlinks=False)
                            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                                    and stat.S_IMODE(info.st_mode) == 0o600):
                                os.unlink(entry.name, dir_fd=directory)
                                removed_temporary = True
                if removed_temporary:
                    os.fsync(directory)
        except FileNotFoundError:
            pass
        return tuple(candidates)
