"""Owner setup and private storage for the Chat Automation bot credential."""

from __future__ import annotations

import asyncio
import logging
import re
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from .telegram_majestic_client import TelegramMajesticMessage, _read_private, _require_private, _write_private

if TYPE_CHECKING:
    from .telegram_majestic_business import TelegramMajesticBusinessClient


_TOKEN = re.compile(r"([1-9][0-9]{0,19}):[A-Za-z0-9_-]{20,128}")
_LOG = logging.getLogger(__name__)


class TelegramMajesticChatSetup:
    def __init__(
        self, directory: Path, on_message: Callable[[TelegramMajesticMessage], Awaitable[None]],
    ) -> None:
        self.directory = directory
        self.token_path = directory / "chat-automation.token"
        self.on_message = on_message
        self.client: TelegramMajesticBusinessClient | None = None
        self.lock = asyncio.Lock()
        self.setup_error: str | None = None

    def _token(self) -> str | None:
        _require_private(self.directory, self.directory.lstat(), stat.S_ISDIR)
        return _read_private(self.token_path, 192)

    async def _connect(self, token: str) -> TelegramMajesticBusinessClient:
        from .telegram_majestic_business import TelegramMajesticBusinessClient

        match = _TOKEN.fullmatch(token)
        if match is None:
            raise ValueError("Invalid Telegram bot token")
        client = TelegramMajesticBusinessClient(
            bot_token=token, state_path=self.directory / f"chat-automation-{match[1]}.json",
            on_message=self.on_message,
        )
        try:
            await client.start()
        except BaseException:
            await client.close()
            raise
        return client

    async def start(self) -> None:
        from .telegram_majestic_business import TelegramBusinessError

        async with self.lock:
            if self.client is not None:
                return
            try:
                token = await asyncio.to_thread(self._token)
                if token is not None:
                    self.client = await self._connect(token)
            except TelegramBusinessError as error:
                self.setup_error = error.reason
                _LOG.warning("Telegram Chat Automation startup unavailable (%s)", error.reason)
            except (OSError, ValueError):
                self.setup_error = "unavailable"
                _LOG.warning("Telegram Chat Automation private state unavailable")

    async def configure(self, token: object) -> None:
        if not isinstance(token, str) or _TOKEN.fullmatch(token.strip()) is None:
            raise ValueError("Invalid Telegram bot token")
        async with self.lock:
            previous = self.client
            if previous is not None and previous.status()["state"] != "invalid_token":
                raise RuntimeError("Telegram bot already configured")
            await asyncio.to_thread(self._token)
            verified = await self._connect(token.strip())
            try:
                await asyncio.to_thread(_write_private, self.token_path, token.strip())
            except BaseException:
                await verified.close()
                raise
            self.client = verified
            self.setup_error = None
            if previous is not None:
                await previous.close()

    def status(self) -> dict:
        if self.client is None:
            return {"state": "needs_bot", "setup_error": self.setup_error}
        return self.client.status()

    async def close(self) -> None:
        async with self.lock:
            if self.client is not None:
                await self.client.close()
