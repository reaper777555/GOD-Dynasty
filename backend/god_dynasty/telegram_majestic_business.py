"""Read Majestic notices through Telegram's selected-chat automation mode."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISDIR
from time import time
from typing import Any

import aiohttp

from .telegram_majestic_client import TelegramMajesticMessage, _read_private, _require_private, _write_private


_METHODS = frozenset({"getMe", "getWebhookInfo", "getUpdates", "getBusinessConnection"})
_TOKEN = re.compile(r"[1-9][0-9]{4,15}:[A-Za-z0-9_-]{20,128}")
_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
_CONNECTION = re.compile(r"[\x21-\x7e]{1,256}")
_CHALLENGE_SECONDS = 300
_NOTICE_SECONDS = 180
_FORWARD_ORIGIN_SECONDS = 60 * 60
_OFFSET_LIFETIME = 6 * 24 * 60 * 60
_MAX_RESPONSE = 512 * 1024
_LOG = logging.getLogger(__name__)
_Request = Callable[[str, dict[str, Any]], Awaitable[Any]]


class TelegramBusinessError(RuntimeError):
    """Only a fixed, safe error code crosses the transport boundary."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _positive(value: object) -> bool:
    return type(value) is int and 0 < value < 1 << 52


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True, slots=True)
class _State:
    bot_id: int
    owner_id: int | None = None
    bound_at: int | None = None
    source_id: int | None = None
    connection_id: str | None = None
    offset: int | None = None
    offset_at: int | None = None

    @classmethod
    def load(cls, path: Path, bot_id: int) -> _State:
        _require_private(path.parent, path.parent.lstat(), S_ISDIR)
        payload = _read_private(path, 2048)
        if payload is None:
            return cls(bot_id)
        data = json.loads(payload)
        if not isinstance(data, dict) or not _positive(data.get("bot_id")):
            raise ValueError("Invalid Telegram connection state")
        if data["bot_id"] != bot_id:
            return cls(bot_id)
        fields = {key: data.get(key) for key in ("owner_id", "bound_at", "source_id", "offset", "offset_at")}
        connection_id = data.get("connection_id")
        if (any(value is not None and not _positive(value) for value in fields.values())
                or (fields["owner_id"] is None) != (fields["bound_at"] is None)
                or (fields["offset"] is None) != (fields["offset_at"] is None)
                or (fields["owner_id"] is None and (fields["source_id"] is not None or connection_id is not None))
                or (connection_id is not None and not _valid_connection_id(connection_id))):
            raise ValueError("Invalid Telegram connection state")
        return cls(bot_id, connection_id=connection_id, **fields)

    def save(self, path: Path) -> None:
        _write_private(path, json.dumps({
            "bot_id": self.bot_id, "owner_id": self.owner_id, "bound_at": self.bound_at,
            "source_id": self.source_id, "connection_id": self.connection_id,
            "offset": self.offset, "offset_at": self.offset_at,
        }, separators=(",", ":")))


def _valid_connection_id(value: object) -> bool:
    return isinstance(value, str) and _CONNECTION.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class _Challenge:
    nonce: str
    issued_at: int

    @property
    def expires(self) -> int:
        return self.issued_at + _CHALLENGE_SECONDS


class TelegramMajesticBusinessClient:
    def __init__(
        self,
        *,
        bot_token: str,
        state_path: Path,
        on_message: Callable[[TelegramMajesticMessage], Awaitable[None]],
        bot_username: str = "MajesticRolePlayBot",
        request: _Request | None = None,
        clock: Callable[[], float] = time,
    ) -> None:
        if not isinstance(bot_token, str) or not _TOKEN.fullmatch(bot_token):
            raise TelegramBusinessError("invalid_token")
        self._token = bot_token
        self._bot_id = int(bot_token.split(":", 1)[0])
        self._state_path = state_path
        self._on_message = on_message
        self._source_username = bot_username.lstrip("@").casefold()
        self._request_override = request
        self._clock = clock
        self._state = _State(self._bot_id)
        self._challenge: _Challenge | None = None
        self._owner_bot_username: str | None = None
        self._connection_verified = False
        self._permission_problem = False
        self._network_problem: str | None = None
        self._session: aiohttp.ClientSession | None = None
        self._polling: asyncio.Task[None] | None = None
        self._lifecycle = asyncio.Lock()
        self._pairing = asyncio.Lock()

    async def start(self) -> None:
        async with self._lifecycle:
            if self._polling is not None and not self._polling.done():
                return
            self._owner_bot_username = None
            self._connection_verified = False
            self._permission_problem = False
            try:
                self._state = await asyncio.to_thread(_State.load, self._state_path, self._bot_id)
            except (OSError, ValueError, RecursionError):
                self._network_problem = "unavailable"
                raise TelegramBusinessError("unavailable") from None
            if self._request_override is None and self._session is None:
                self._session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=35, connect=8), trust_env=False,
                )
            try:
                identity = _object(await self._request("getMe", {}))
                username = identity.get("username")
                if (identity.get("id") != self._bot_id or identity.get("is_bot") is not True
                        or not isinstance(username, str) or not _USERNAME.fullmatch(username)):
                    raise TelegramBusinessError("invalid_token")
                if identity.get("can_connect_to_business") is not True:
                    raise TelegramBusinessError("business_mode_required")
                webhook = _object(await self._request("getWebhookInfo", {}))
                if webhook.get("url") != "":
                    raise TelegramBusinessError("webhook_active")
            except (TelegramBusinessError, asyncio.CancelledError) as error:
                if isinstance(error, TelegramBusinessError):
                    self._network_problem = error.reason
                if self._session is not None:
                    await self._session.close()
                    self._session = None
                raise
            self._owner_bot_username = username
            self._network_problem = None
            self._polling = asyncio.create_task(self._poll(), name="god-majestic-telegram-chat-automation")

    async def close(self) -> None:
        async with self._lifecycle:
            if self._polling is not None:
                self._polling.cancel()
                with suppress(asyncio.CancelledError):
                    await self._polling
                self._polling = None
            if self._session is not None:
                await self._session.close()
                self._session = None
            self._challenge = None
            self._owner_bot_username = None
            self._connection_verified = False

    async def begin(self) -> None:
        async with self._pairing:
            if self._owner_bot_username is None or self._polling is None or self._polling.done():
                raise TelegramBusinessError("unavailable")
            if self._state.owner_id is not None:
                raise TelegramBusinessError("owner_bound")
            self._challenge = _Challenge(secrets.token_urlsafe(24), int(self._clock()))

    async def cancel(self) -> None:
        async with self._pairing:
            self._challenge = None

    def status(self) -> dict[str, Any]:
        result: dict[str, Any] = {"state": "disconnected", "source_confirmed": self._state.source_id is not None}
        if self._owner_bot_username is not None:
            result["bot_username"] = self._owner_bot_username
        if self._network_problem is not None:
            result["state"] = self._network_problem
        elif self._permission_problem:
            result["state"] = "permissions_required"
        elif self._state.owner_id is not None:
            result["state"] = "connected" if self._connection_verified else "awaiting_business"
        elif self._challenge is not None:
            challenge = self._challenge
            if challenge.expires > self._clock() and self._owner_bot_username is not None:
                result.update(state="link", expires_at=challenge.expires,
                              link_url=f"https://t.me/{self._owner_bot_username}?start={challenge.nonce}")
            else:
                result["state"] = "expired"
        return result

    async def _request(self, method: str, parameters: dict[str, Any]) -> Any:
        if method not in _METHODS:
            raise TelegramBusinessError("unavailable")
        if self._request_override is not None:
            return await self._request_override(method, parameters)
        if self._session is None:
            raise TelegramBusinessError("unavailable")
        try:
            async with self._session.post(
                f"https://api.telegram.org/bot{self._token}/{method}", json=parameters, allow_redirects=False,
            ) as response:
                if response.status == 401:
                    raise TelegramBusinessError("invalid_token")
                if response.status == 409:
                    raise TelegramBusinessError("poll_conflict")
                if response.status == 400 and method == "getBusinessConnection":
                    return None
                if response.status != 200:
                    raise TelegramBusinessError("unavailable")
                payload = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    payload.extend(chunk)
                    if len(payload) > _MAX_RESPONSE:
                        raise TelegramBusinessError("unavailable")
            envelope = _object(json.loads(payload))
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
            # HTTP exceptions may include the URL path containing the bot token.
            raise TelegramBusinessError("unavailable") from None
        if envelope.get("ok") is not True:
            raise TelegramBusinessError("unavailable")
        return envelope.get("result")

    async def _save(self, state: _State) -> None:
        writing = asyncio.create_task(asyncio.to_thread(state.save, self._state_path))
        try:
            await asyncio.shield(writing)
        except asyncio.CancelledError:
            await writing
            self._state = state
            raise
        self._state = state

    async def _poll(self) -> None:
        if self._state.connection_id is not None:
            try:
                await self._verify_connection(self._state.connection_id)
            except (OSError, TelegramBusinessError):
                self._network_problem = "reconnecting"
        while True:
            try:
                now = int(self._clock())
                state = self._state
                if state.offset_at is not None and now - state.offset_at >= _OFFSET_LIFETIME:
                    await self._save(replace(state, offset=None, offset_at=None))
                result = await self._request("getUpdates", {
                    "offset": self._state.offset or 0, "timeout": 20, "limit": 20,
                    "allowed_updates": ["business_connection", "business_message", "message"],
                })
                if not isinstance(result, list):
                    raise TelegramBusinessError("unavailable")
                self._network_problem = None
                await self._consume(result)
            except TelegramBusinessError as error:
                if error.reason == "invalid_token":
                    self._network_problem = "invalid_token"
                    return
                self._network_problem = "poll_conflict" if error.reason == "poll_conflict" else "reconnecting"
                await asyncio.sleep(15)
            except Exception as error:
                _LOG.warning("Telegram Chat Automation processing paused (%s)", type(error).__name__)
                self._network_problem = "reconnecting"
                await asyncio.sleep(5)

    async def _consume(self, result: list) -> None:
        updates = sorted(
            (item for item in result if isinstance(item, dict) and _positive(item.get("update_id"))),
            key=lambda item: item["update_id"],
        )
        offset = self._state.offset
        try:
            for update in updates:
                if offset is not None and update["update_id"] < offset:
                    continue
                await self._handle_update(update)
                offset = update["update_id"] + 1
        finally:
            if offset != self._state.offset:
                await self._save(replace(self._state, offset=offset, offset_at=int(self._clock())))

    async def _handle_update(self, update: dict) -> None:
        if "business_connection" in update:
            await self._connection_update(_object(update["business_connection"]))
        elif "business_message" in update:
            await self._business_message(_object(update["business_message"]))
        elif "message" in update:
            message = _object(update["message"])
            if self._state.owner_id is None:
                await self._bind_owner(message)
            else:
                await self._forwarded_message(message)

    async def _bind_owner(self, message: dict) -> None:
        sender = _object(message.get("from"))
        chat = _object(message.get("chat"))
        sender_id, received_at = sender.get("id"), message.get("date")
        if (sender.get("is_bot") is not False or not _positive(sender_id) or chat.get("type") != "private"
                or chat.get("id") != sender_id or "forward_origin" in message or not _positive(received_at)):
            return
        async with self._pairing:
            challenge = self._challenge
            now = int(self._clock())
            value = message.get("text")
            if (self._state.owner_id is not None or challenge is None or now >= challenge.expires
                    or not challenge.issued_at - 5 <= received_at <= now + 5
                    or not isinstance(value, str) or not value.isascii()
                    or not secrets.compare_digest(value, "/start " + challenge.nonce)):
                return
            await self._save(replace(self._state, owner_id=sender_id, bound_at=now))
            self._challenge = None

    async def _connection_update(self, data: dict) -> None:
        connection_id = data.get("id")
        owner_id = self._state.owner_id
        if (owner_id is None or _object(data.get("user")).get("id") != owner_id
                or not _valid_connection_id(connection_id)):
            return
        if data.get("is_enabled") is not True:
            if self._state.connection_id == connection_id:
                await self._save(replace(self._state, connection_id=None))
                self._connection_verified = False
                self._permission_problem = False
            return
        await self._verify_connection(connection_id)

    async def _verify_connection(self, connection_id: str) -> bool:
        data = _object(await self._request("getBusinessConnection", {"business_connection_id": connection_id}))
        if (self._state.owner_id is None or data.get("id") != connection_id
                or _object(data.get("user")).get("id") != self._state.owner_id or data.get("is_enabled") is not True):
            if self._state.connection_id == connection_id:
                self._connection_verified = False
            return False
        rights = data.get("rights")
        self._permission_problem = bool(
            data.get("can_reply") or (rights is not None and not isinstance(rights, dict))
            or any(key.startswith("can_") and value for key, value in _object(rights).items())
        )
        self._connection_verified = not self._permission_problem
        if self._connection_verified and self._state.connection_id != connection_id:
            await self._save(replace(self._state, connection_id=connection_id))
        return self._connection_verified

    def _is_official_source(self, sender: dict[str, Any]) -> bool:
        source_id = sender.get("id")
        if not _positive(source_id) or sender.get("is_bot") is not True:
            return False
        if self._state.source_id is not None:
            return self._state.source_id == source_id
        username = sender.get("username")
        return isinstance(username, str) and username.casefold() == self._source_username

    async def _forwarded_message(self, message: dict[str, Any]) -> None:
        state = self._state
        sender, chat = _object(message.get("from")), _object(message.get("chat"))
        message_id, received_at = message.get("message_id"), message.get("date")
        now = int(self._clock())
        if (state.bound_at is None or sender.get("id") != state.owner_id or sender.get("is_bot") is not False
                or chat.get("type") != "private" or chat.get("id") != state.owner_id
                or not _positive(message_id) or not _positive(received_at)
                or not max(state.bound_at, now - _NOTICE_SECONDS) <= received_at <= now + 10
                or any(key in message for key in (
                    "sender_chat", "sender_business_bot", "business_connection_id", "is_automatic_forward", "via_bot",
                    "reply_to_message", "external_reply", "quote", "reply_to_story",
                ))):
            return
        origin = _object(message.get("forward_origin"))
        published_at, text = origin.get("date"), message.get("text")
        if (origin.get("type") != "user" or not _positive(published_at)
                or not now - _FORWARD_ORIGIN_SECONDS <= published_at <= received_at
                or not self._is_official_source(_object(origin.get("sender_user")))
                or not isinstance(text, str) or not 0 < len(text) <= 1800):
            return
        # The receipt namespace is the owner's DM; edited forwards and text copies are not accepted.
        await self._on_message(TelegramMajesticMessage(
            chat_id=chat["id"], message_id=message_id, received_at=datetime.fromtimestamp(published_at, UTC), text=text,
        ))

    async def _business_message(self, message: dict) -> None:
        sender, chat = _object(message.get("from")), _object(message.get("chat"))
        connection_id, message_id = message.get("business_connection_id"), message.get("message_id")
        source_id, received_at = sender.get("id"), message.get("date")
        now = int(self._clock())
        state = self._state
        if (state.bound_at is None or not _valid_connection_id(connection_id) or not _positive(message_id)
                or not _positive(received_at) or not max(state.bound_at, now - _NOTICE_SECONDS) <= received_at <= now + 10
                or not self._is_official_source(sender)
                or chat.get("type") != "private" or chat.get("id") != source_id or message.get("sender_chat") is not None
                or any(key in message for key in ("forward_origin", "sender_business_bot"))):
            return
        if not await self._verify_connection(connection_id):
            return
        if self._state.source_id is None:
            await self._save(replace(self._state, source_id=source_id))
        value = message.get("text")
        if isinstance(value, str) and 0 < len(value) <= 1800:
            await self._on_message(TelegramMajesticMessage(
                chat_id=source_id, message_id=message_id, received_at=datetime.fromtimestamp(received_at, UTC), text=value,
            ))
