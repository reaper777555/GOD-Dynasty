"""Private personal Telegram session for incoming Majestic notifications."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import stat
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


_REQUEST_TIMEOUT = 12
_QR_MAX_SECONDS = 60
_PASSWORD_SECONDS = 120
_PASSWORD_ATTEMPTS = 3
_RECONNECT_SECONDS = 15
_MAX_MESSAGE_LENGTH = 4096
_PRIVATE_LOGGER = logging.getLogger("god_dynasty.telegram_majestic_client.transport")
_PRIVATE_LOGGER.setLevel(logging.CRITICAL + 1)
_PRIVATE_LOGGER.addHandler(logging.NullHandler())
_PRIVATE_LOGGER.propagate = False
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TelegramMajesticMessage:
    chat_id: int
    message_id: int
    received_at: datetime
    text: str = field(repr=False)


class _UnsafeStorage(ValueError):
    pass


class _UnverifiedSource(ValueError):
    pass


class _AccountMismatch(ValueError):
    pass


def _require_private(path: Path, file_stat: os.stat_result, expected_type: Callable[[int], bool]) -> None:
    if not expected_type(file_stat.st_mode) or path.is_symlink():
        raise _UnsafeStorage("unexpected Telegram state file type")
    if os.name == "posix" and (file_stat.st_uid != os.getuid() or file_stat.st_mode & 0o077):
        raise _UnsafeStorage("Telegram state requires exclusive access by the service user")


def _read_private(path: Path, limit: int) -> str | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        if path.is_symlink():
            raise _UnsafeStorage("unexpected Telegram state symlink") from None
        return None
    with os.fdopen(descriptor, "rb") as source:
        _require_private(path, os.fstat(source.fileno()), stat.S_ISREG)
        payload = source.read(limit + 1)
    if not payload or len(payload) > limit:
        raise _UnsafeStorage("invalid Telegram state file size")
    return payload.decode("ascii").strip()


def _write_private(path: Path, value: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(value)
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            output.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _qr_png(url: str) -> bytes:
    import qrcode
    from qrcode.image.pil import PilImage

    image = qrcode.make(url, image_factory=PilImage, box_size=7)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class TelegramMajesticClient:
    def __init__(
        self,
        *,
        api_id: int,
        api_hash: str,
        session_path: Path,
        on_message: Callable[[TelegramMajesticMessage], Awaitable[None]],
        bot_id: int | None = None,
        bot_username: str = "MajesticRolePlayBot",
        account_id: int | None = None,
    ) -> None:
        self._api_id = api_id
        self._api_hash = api_hash
        self._session_path = session_path
        self._peer_path = session_path.with_suffix(session_path.suffix + ".peer")
        self._bot_username = bot_username.lstrip("@").lower()
        self._bot_id = bot_id
        self._account_id = account_id
        self._on_message = on_message
        self._lifecycle_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._client: Any = None
        self._source_id: int | None = None
        self._state = "disconnected"
        self._deadline: int | None = None
        self._image: bytes | None = None
        self._pairing = False
        self._password_done: asyncio.Future[bool] | None = None
        self._password_attempts = 0
        self._needs_new_session = False

    def status(self) -> dict[str, str | int | bool]:
        data: dict[str, str | int | bool] = {"state": self._state}
        if self._deadline is not None:
            data["expires_at"] = self._deadline
        if self._state == "password" and self._password_attempts:
            data["password_error"] = True
        return data

    def qr_png(self) -> bytes | None:
        if self._state == "qr" and self._deadline is not None and self._deadline > time.time():
            return self._image
        return None

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._session_path.exists() or self._session_path.is_symlink():
                self._start_task(pair=False)

    async def begin(self) -> None:
        async with self._lifecycle_lock:
            self._start_task(pair=True)

    async def cancel(self) -> None:
        async with self._lifecycle_lock:
            if self._pairing:
                await self._stop_task()

    async def close(self) -> None:
        async with self._lifecycle_lock:
            await self._stop_task()

    def _start_task(self, *, pair: bool) -> None:
        if self._task is None or self._task.done():
            self._pairing = pair
            self._set_state("connecting")
            self._task = asyncio.create_task(self._run(pair), name="god-telegram-majestic")

    async def _stop_task(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._pairing = False
        self._set_state("disconnected")

    def _set_state(self, state: str, *, deadline: int | None = None, image: bytes | None = None) -> None:
        self._state = state
        self._deadline = deadline
        self._image = image
        if state != "password":
            self._password_attempts = 0

    async def submit_password(self, password: str) -> bool:
        from telethon.errors import PasswordHashInvalidError

        if not isinstance(password, str) or not password or len(password) > 512:
            return False
        async with self._lifecycle_lock:
            done = self._password_done
            if self._state != "password" or self._client is None or done is None or done.done():
                return False
            remaining = (self._deadline or 0) - time.time()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(self._client.sign_in(password=password), min(remaining, _REQUEST_TIMEOUT))
            except PasswordHashInvalidError:
                self._password_attempts += 1
                if self._password_attempts >= _PASSWORD_ATTEMPTS:
                    self._set_state("expired")
                    if not done.done():
                        done.set_result(False)
                return False
            except Exception:
                self._set_state("unavailable")
                if not done.done():
                    done.set_result(False)
                return False
            if done.done():
                return False
            self._set_state("connecting")
            done.set_result(True)
            return True

    def _new_client(self, session: str | None) -> Any:
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        return TelegramClient(
            StringSession(session), self._api_id, self._api_hash,
            device_model="GOD Dynasty", app_version="Telegram Majestic alerts",
            base_logger=_PRIVATE_LOGGER, request_retries=0, connection_retries=2,
            sequential_updates=True, catch_up=False, flood_sleep_threshold=0,
        )

    async def _pair(self, client: Any) -> bool:
        from telethon.errors import SessionPasswordNeededError

        qr = await asyncio.wait_for(client.qr_login(), _REQUEST_TIMEOUT)
        deadline = min(int(qr.expires.timestamp()), int(time.time()) + _QR_MAX_SECONDS)
        if deadline <= time.time():
            self._set_state("expired")
            return False
        self._set_state("qr", deadline=deadline, image=_qr_png(qr.url))
        try:
            # QRLogin registers its update handler before yielding; the QR cannot be read any earlier.
            timeout = max(0.0, deadline - time.time())
            async with asyncio.timeout(timeout + _REQUEST_TIMEOUT):
                await qr.wait(timeout=timeout)
        except SessionPasswordNeededError:
            self._password_done = asyncio.get_running_loop().create_future()
            self._set_state("password", deadline=int(time.time()) + _PASSWORD_SECONDS)
            try:
                return await asyncio.wait_for(self._password_done, _PASSWORD_SECONDS)
            except TimeoutError:
                self._set_state("expired")
                return False
            finally:
                self._password_done = None
        except TimeoutError:
            self._set_state("expired")
            return False
        self._set_state("connecting")
        return True

    async def _verify_account(self, client: Any) -> None:
        account = await asyncio.wait_for(client.get_me(), _REQUEST_TIMEOUT)
        if account is None or account.bot or (self._account_id is not None and account.id != self._account_id):
            raise _AccountMismatch

    async def _trusted_source(self, client: Any) -> int:
        pinned = _read_private(self._peer_path, 32)
        if pinned is not None:
            if not pinned.isascii() or not pinned.isdecimal() or int(pinned) <= 0:
                raise _UnverifiedSource
            expected = int(pinned)
            if self._bot_id is not None and expected != self._bot_id:
                raise _UnverifiedSource
            return expected
        try:
            bot = await asyncio.wait_for(client.get_entity("@" + self._bot_username), _REQUEST_TIMEOUT)
        except ValueError:
            raise _UnverifiedSource from None
        if (not getattr(bot, "bot", False) or not getattr(bot, "verified", False)
                or type(bot.id) is not int or bot.id <= 0 or (bot.username or "").lower() != self._bot_username
                or (self._bot_id is not None and bot.id != self._bot_id)):
            raise _UnverifiedSource
        _write_private(self._peer_path, f"{bot.id}\n")
        return bot.id

    async def _run(self, pair: bool) -> None:
        parent = self._session_path.parent
        try:
            from telethon import events

            parent.mkdir(mode=0o700, exist_ok=True)
            _require_private(parent, parent.lstat(), stat.S_ISDIR)
        except (ImportError, OSError, ValueError):
            self._pairing = False
            self._set_state("unavailable")
            return

        while True:
            client: Any = None
            durable = False
            ephemeral = False
            try:
                session = _read_private(self._session_path, 1024)
                durable = bool(session)
                if not durable and not pair:
                    self._set_state("disconnected")
                    return
                existing = None if pair and self._needs_new_session else session
                client = self._client = self._new_client(existing)
                await asyncio.wait_for(client.connect(), _REQUEST_TIMEOUT)
                if not await asyncio.wait_for(client.is_user_authorized(), _REQUEST_TIMEOUT):
                    if not pair:
                        self._needs_new_session = True
                        self._set_state("disconnected")
                        return
                    ephemeral = True
                    if not await self._pair(client):
                        return
                await self._verify_account(client)
                source = await self._trusted_source(client)
                fresh_session = client.session.save()
                if not fresh_session:
                    raise _UnsafeStorage("Telegram authorization is missing")
                if fresh_session != session:
                    _write_private(self._session_path, fresh_session)
                ephemeral = False
                durable = True
                self._needs_new_session = False
                pair = self._pairing = False
                self._source_id = source
                client.add_event_handler(self._handle_message, events.NewMessage(incoming=True))
                self._set_state("connected")
                await client.disconnected
            except _UnverifiedSource:
                self._set_state("source_unverified")
                return
            except _AccountMismatch:
                self._set_state("account_mismatch")
                return
            except (UnicodeError, _UnsafeStorage, ValueError):
                self._set_state("unavailable")
                return
            except Exception:
                if not durable or pair:
                    self._set_state("unavailable")
                    return
            finally:
                self._source_id = None
                self._client = None
                self._pairing = False
                if client is not None:
                    if ephemeral and client.is_connected():
                        with suppress(Exception):
                            await asyncio.wait_for(client.log_out(), 3)
                    with suppress(Exception):
                        await asyncio.wait_for(client.disconnect(), 3)
            self._set_state("reconnecting")
            await asyncio.sleep(_RECONNECT_SECONDS)

    async def _handle_message(self, event: Any) -> None:
        source = self._source_id
        if source is None or event.chat_id != source or event.sender_id != source or not event.is_private or event.out:
            return
        message = event.message
        if message.fwd_from is not None:
            return
        text = message.message
        if not isinstance(text, str) or not text or len(text) > _MAX_MESSAGE_LENGTH or message.date.tzinfo is None:
            return
        data = TelegramMajesticMessage(source, message.id, message.date.astimezone(UTC), text)
        for attempt in range(3):
            try:
                await self._on_message(data)
                return
            except Exception:
                if attempt == 2:
                    _LOGGER.warning("Majestic Telegram notification processing failed")
                else:
                    await asyncio.sleep(attempt + 1)
