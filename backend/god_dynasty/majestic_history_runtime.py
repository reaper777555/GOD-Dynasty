"""Read only pinned data settings needed by the privileged history drain."""

from __future__ import annotations

from .community_settings import STATE_ROOT

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .security import PersonalDataCipher


_APP_ENV = Path(__file__).resolve().parents[2] / ".env"
_DATABASE = STATE_ROOT / "god_dynasty.sqlite3"
_SNAPSHOT = STATE_ROOT / "majestic-family" / "current.json"
_STATUS = _SNAPSHOT.with_name("recovery.json")
_KEYS = frozenset({"GOD_DB_PATH", "GOD_PII_ENCRYPTION_KEY", "GOD_MAJESTIC_SNAPSHOT_PATH", "GOD_MAJESTIC_RECOVERY_STATUS_PATH"})
_ENV_SIZE = 65_536


def _read_allowed_settings(source: str) -> dict[str, str]:
    settings: dict[str, str] = {}
    for line in source.splitlines():
        name, separator, value = line.partition("=")
        name = name.strip()
        if separator != "=" or name not in _KEYS:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name in settings or not re.fullmatch(r"[A-Za-z0-9_/+.=-]*", value):
            raise ValueError("ambiguous history runtime settings")
        settings[name] = value
    return settings


@dataclass(frozen=True, slots=True)
class HistoryRuntime:
    database_path: Path
    majestic_family_snapshot_path: Path
    majestic_recovery_status_path: Path | None
    pii_encryption_key: str = field(repr=False)

    @classmethod
    def from_values(cls, values: Mapping[str, str]) -> HistoryRuntime:
        database = values.get("GOD_DB_PATH")
        snapshot = values.get("GOD_MAJESTIC_SNAPSHOT_PATH")
        status = values.get("GOD_MAJESTIC_RECOVERY_STATUS_PATH", "")
        if database != str(_DATABASE) or snapshot != str(_SNAPSHOT) or status not in {"", str(_STATUS)}:
            raise ValueError("history runtime paths do not match the GOD production scope")
        key = values.get("GOD_PII_ENCRYPTION_KEY", "")
        PersonalDataCipher(key)
        return cls(_DATABASE, _SNAPSHOT, _STATUS if status else None, key)

    @classmethod
    def from_app_file(cls, app_uid: int) -> HistoryRuntime:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(_APP_ENV, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != app_uid or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1 or not 0 < info.st_size <= _ENV_SIZE):
                raise PermissionError("unsafe history runtime settings file")
            raw = stream.read(_ENV_SIZE + 1)
        if len(raw) > _ENV_SIZE:
            raise ValueError("history runtime settings exceed size limit")
        return cls.from_values(_read_allowed_settings(raw.decode("utf-8")))

    def worker_environment(self) -> dict[str, str]:
        return {
            "GOD_STATE_ROOT": str(STATE_ROOT),
            "GOD_HISTORY_APP_USER": os.environ.get("GOD_HISTORY_APP_USER", ""),
            "GOD_MAJESTIC_CHARACTER_ID": os.environ.get("GOD_MAJESTIC_CHARACTER_ID", ""),
            "GOD_MAJESTIC_FAMILY_NAME": os.environ.get("GOD_MAJESTIC_FAMILY_NAME", ""),
            "GOD_DB_PATH": str(self.database_path),
            "GOD_MAJESTIC_SNAPSHOT_PATH": str(self.majestic_family_snapshot_path),
            "GOD_MAJESTIC_RECOVERY_STATUS_PATH": str(self.majestic_recovery_status_path or ""),
            "GOD_PII_ENCRYPTION_KEY": self.pii_encryption_key,
        }

def service_account(key: str):
    """The privileged importer must only use explicit, unprivileged service accounts."""
    import pwd

    name = os.environ.get(key, "")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", name):
        raise ValueError(f"{key} must name an unprivileged service account")
    user = pwd.getpwnam(name)
    if user.pw_uid == 0 or user.pw_gid == 0:
        raise ValueError("The history reader must not run as root")
    return user
