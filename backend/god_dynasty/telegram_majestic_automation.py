"""Runs the owner-connected Majestic Telegram listener for GOD gatherings."""

from __future__ import annotations

from .community_settings import STATE_ROOT

import asyncio
import json
import logging
import os
import re
import stat
import tempfile
from pathlib import Path
from time import time

from .gatherings import Gatherings, RosterSnapshot
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .telegram_majestic_client import TelegramMajesticClient, TelegramMajesticMessage
from .telegram_majestic_notice import parse_majestic_notice


STATE_DIRECTORY = STATE_ROOT / "telegram"
OFFICIAL_BOT = "MajesticRolePlayBot"
_LOG = logging.getLogger(__name__)


def _credentials(api_id: object, api_hash: object) -> tuple[int, str]:
    if isinstance(api_id, bool) or not re.fullmatch(r"[1-9][0-9]{0,9}", str(api_id)):
        raise ValueError("API ID должен быть положительным числом.")
    if int(api_id) > 2_147_483_647:
        raise ValueError("API ID должен быть положительным числом.")
    if not isinstance(api_hash, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
        raise ValueError("API hash должен содержать 32 шестнадцатеричных символа.")
    return int(api_id), api_hash.lower()


class TelegramMajesticAutomation:
    def __init__(
        self,
        *,
        directory: Path,
        gatherings: Gatherings,
        announcement_channel: int,
        voice_channel: int,
        snapshot: Path | None,
        source_timezone: str = "Europe/Moscow",
    ) -> None:
        self.directory = directory
        self.gatherings = gatherings
        self.announcement_channel = str(announcement_channel)
        self.voice_channel = str(voice_channel)
        self.snapshot = snapshot
        self.source_timezone = source_timezone
        self.client: TelegramMajesticClient | None = None
        self.lock = asyncio.Lock()
        self.last_result: str | None = None
        self.last_result_at: int | None = None

    @property
    def _session_path(self) -> Path:
        return self.directory / "telegram.session"

    @property
    def _credentials_path(self) -> Path:
        return self.directory / "api.json"

    def _private_directory(self) -> None:
        metadata = self.directory.lstat()
        if (not stat.S_ISDIR(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o700
                or metadata.st_uid != os.geteuid()):
            raise OSError("Telegram storage permissions are invalid")

    def _read_credentials(self) -> tuple[int, str] | None:
        self._private_directory()
        try:
            descriptor = os.open(self._credentials_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600
                    or metadata.st_uid != os.geteuid() or metadata.st_size > 512):
                raise OSError("Telegram credentials permissions are invalid")
            values = json.loads(stream.read(513))
        if not isinstance(values, dict):
            raise ValueError("Invalid Telegram credentials")
        return _credentials(values.get("api_id"), values.get("api_hash"))

    def _save_credentials(self, api_id: int, api_hash: str) -> None:
        self._private_directory()
        descriptor, temporary = tempfile.mkstemp(prefix=".api.", dir=self.directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"api_id": api_id, "api_hash": api_hash}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._credentials_path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    async def _connect_client(self, api_id: int, api_hash: str) -> None:
        self.client = TelegramMajesticClient(
            api_id=api_id, api_hash=api_hash, bot_id=None, bot_username=OFFICIAL_BOT,
            session_path=self._session_path, on_message=self.receive,
        )
        await self.client.start()

    async def start(self) -> None:
        async with self.lock:
            if self.client is not None:
                return
            try:
                values = await asyncio.to_thread(self._read_credentials)
                if values:
                    await self._connect_client(*values)
            except (OSError, ValueError, RuntimeError) as error:
                _LOG.warning("Telegram setup unavailable (%s)", type(error).__name__)

    async def close(self) -> None:
        async with self.lock:
            if self.client is not None:
                await self.client.close()

    async def configure(self, api_id: object, api_hash: object) -> None:
        values = _credentials(api_id, api_hash)
        async with self.lock:
            if self._session_path.exists() or self.status()["state"] in {"qr", "password", "connected", "connecting"}:
                raise RuntimeError("Сначала завершите текущий вход.")
            if self.client is not None:
                await self.client.close()
                self.client = None
            await asyncio.to_thread(self._save_credentials, *values)
            await self._connect_client(*values)

    def status(self) -> dict:
        if self.client is None:
            return {"state": "needs_credentials"}
        status = self.client.status()
        return {
            "state": status["state"], "expires_at": status.get("expires_at"),
            "last_result": self.last_result, "last_result_at": self.last_result_at,
        }

    async def receive(self, message: TelegramMajesticMessage) -> None:
        notice = parse_majestic_notice(message.text, source_timezone=self.source_timezone)
        if notice is None:
            return
        try:
            source = RosterSnapshot("awaiting_capture", None, {})
            if self.snapshot is not None:
                source = RosterSnapshot.from_members_capture(await asyncio.to_thread(
                    read_current_members, self.snapshot.with_name(MEMBERS_FILE_NAME),
                ))
            receipt = await self.gatherings.ingest_telegram_capture(
                notice, message_key=f"{message.chat_id}:{message.message_id}",
                channel_id=self.announcement_channel, voice_channel_id=self.voice_channel,
                source=source, received_at=message.received_at,
            )
        except Exception as error:
            _LOG.warning("Telegram gathering could not be processed (%s)", type(error).__name__)
            self.last_result = "error"
            self.last_result_at = int(time())
            raise
        else:
            self.last_result = receipt["status"]
        self.last_result_at = int(time())
