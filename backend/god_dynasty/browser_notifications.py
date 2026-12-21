"""Private Web Push device registration and durable notification delivery."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from types import MappingProxyType
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import aiosqlite
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .db import Database
from .security import PersonalDataCipher, PersonalDataError


LOG = logging.getLogger(__name__)
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
_PATH = re.compile(r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+/?")
_EVENT_KEY = re.compile(r"[A-Za-z0-9._:/-]{1,160}")
_SUPPORT_AUTHOR_RECEIPT = re.compile(r"support:([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}):1:staff_new:author-receipt")
_SUPPORT_AUTHOR_RECEIPT_BODIES = {
    "support_reply": "Ваше обращение получено. Статус можно проверить в кабинете.",
    "feedback_reply": "Ваше предложение получено. Статус можно проверить в кабинете.",
}
_DEVICE_ID = re.compile(r"[0-9a-f]{32}")
_DEVICE_TEST_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_UID = re.compile(r"[1-9][0-9]{0,18}")
_MAX_DEVICES = 12
_DEVICE_TEST_TTL_SECONDS = 30
_DEVICE_TEST_MAX_RECENT_USERS = 512
_EVENT_TTL_SECONDS = 3600
_EVENT_RETENTION_SECONDS = 3 * 24 * 3600
_CLAIM_SECONDS = 90
_SEND_TIMEOUT_SECONDS = 8
_RETRY_SECONDS = (15, 60, 180, 420)
_TRANSIENT_HTTP_STATUS = {408, 425, 429}


@dataclass(frozen=True, slots=True)
class NotificationCategory:
    label: str
    title: str
    body: str
    path: str


NOTIFICATION_CATEGORIES: Mapping[str, NotificationCategory] = MappingProxyType({
    "support_new": NotificationCategory("Новые обращения", "Техподдержка GOD", "Поступило новое обращение.", "/staff/support"),
    "support_reply": NotificationCategory("Ответы техподдержки", "Техподдержка GOD", "В обращении появился ответ.", "/dashboard/support"),
    "feedback_new": NotificationCategory("Новые идеи", "Идеи GOD", "Поступило новое предложение.", "/staff/support"),
    "feedback_reply": NotificationCategory("Ответы по идеям", "Идеи GOD", "В обсуждении появился ответ.", "/dashboard/support"),
    "feedback_decision": NotificationCategory("Решения по идеям", "Идеи GOD", "Проверьте статус предложения.", "/dashboard/support"),
    "application_status": NotificationCategory("Статус моей заявки", "Заявка в GOD", "Обновился статус вашей заявки. Откройте страницу вступления.", "/join"),
    "application_new": NotificationCategory("Новые заявки в семью", "Набор GOD", "Поступила новая заявка в семью.", "/staff/applications"),
})
STAFF_NOTIFICATION_CATEGORIES = frozenset({"support_new", "feedback_new", "application_new"})
APPLICATION_NOTIFICATION_CATEGORIES = frozenset({"application_status", "application_new"})
DEFAULT_NOTIFICATION_CATEGORIES = tuple(category for category in NOTIFICATION_CATEGORIES if category not in APPLICATION_NOTIFICATION_CATEGORIES)


class BrowserNotificationError(ValueError):
    """A stable error code safe for API responses."""


class BrowserNotificationConflict(BrowserNotificationError):
    """The device is already linked to a different account."""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_b64url(value: object, size: int) -> bytes:
    length = (size * 8 + 5) // 6
    if not isinstance(value, str) or len(value) != length or not _BASE64URL.fullmatch(value):
        raise BrowserNotificationError("invalid_push_key")
    raw = base64.urlsafe_b64decode(value + "=" * (-length % 4))
    if len(raw) != size or _b64url(raw) != value:
        raise BrowserNotificationError("invalid_push_key")
    return raw


def _parse_subject(value: str) -> str:
    if re.fullmatch(r"mailto:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}", value):
        return value
    if re.fullmatch(r"https://[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", value):
        return value
    raise BrowserNotificationError("invalid_push_subject")


@dataclass(frozen=True, slots=True)
class BrowserNotificationSettings:
    enabled: bool = False
    subject: str = ""
    private_key: str = field(default="", repr=False)
    public_key: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> BrowserNotificationSettings:
        env = os.environ if env is None else env
        flag = env.get("GOD_WEB_PUSH_ENABLED", "0").strip().lower()
        if flag in {"0", "false"}:
            return cls()
        if flag not in {"1", "true"}:
            raise BrowserNotificationError("invalid_push_enabled")
        key = env.get("GOD_WEB_PUSH_PRIVATE_KEY", "").strip()
        subject = _parse_subject(env.get("GOD_WEB_PUSH_SUBJECT", "").strip())
        try:
            scalar = int.from_bytes(_decode_b64url(key, 32), "big")
            private = ec.derive_private_key(scalar, ec.SECP256R1())
        except ValueError:
            raise BrowserNotificationError("invalid_push_vapid_key") from None
        public = _b64url(private.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
        ))
        return cls(enabled=True, subject=subject, private_key=key, public_key=public)


def _push_endpoint(value: object) -> tuple[str, str]:
    if not isinstance(value, str) or not 1 <= len(value) <= 4096:
        raise BrowserNotificationError("invalid_push_endpoint")
    if any(not 33 <= ord(ch) <= 126 for ch in value) or "\\" in value or "#" in value:
        raise BrowserNotificationError("invalid_push_endpoint")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        raise BrowserNotificationError("invalid_push_endpoint") from None
    if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
            or port not in {None, 443} or not _HOST.fullmatch(hostname) or ".." in hostname
            or not re.fullmatch(r"/[A-Za-z0-9_~./:=-]+", parsed.path)
            or any(segment in {".", ".."} for segment in parsed.path.split("/")) or "//" in parsed.path):
        raise BrowserNotificationError("invalid_push_endpoint")

    if hostname == "fcm.googleapis.com":
        allowed = parsed.path.startswith(("/fcm/send/", "/wp/"))
    elif hostname in {"updates.push.services.mozilla.com", "push.services.mozilla.com"}:
        allowed = parsed.path.startswith("/wpush/")
    elif hostname.endswith(".push.apple.com"):
        allowed = True
    elif hostname.endswith((".notify.windows.com", ".wns.windows.com")):
        allowed = parsed.path in {"/w", "/w/"} and bool(parsed.query)
    else:
        allowed = False
    if not allowed:
        raise BrowserNotificationError("unsupported_push_endpoint")
    # Keep provider token and query bytes intact. Canonicalizing the origin also
    # deduplicates default ports and case variants of the same endpoint.
    return urlunsplit(("https", hostname, parsed.path, parsed.query, "")), "https://" + hostname


def _subscription(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not isinstance(keys := value.get("keys"), Mapping):
        raise BrowserNotificationError("invalid_push_subscription")
    endpoint, _ = _push_endpoint(value.get("endpoint"))
    public = _decode_b64url(keys.get("p256dh"), 65)
    if public[0] != 4:
        raise BrowserNotificationError("invalid_push_key")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), public)
    except ValueError:
        raise BrowserNotificationError("invalid_push_key") from None
    auth = _decode_b64url(keys.get("auth"), 16)
    return {"endpoint": endpoint, "keys": {"p256dh": _b64url(public), "auth": _b64url(auth)}}


def _public_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class _PublicPushResolver(aiohttp.abc.AbstractResolver):
    """Validate the DNS results actually handed to aiohttp for the connection."""

    def __init__(self) -> None:
        self._resolver = aiohttp.resolver.DefaultResolver()

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET) -> list:
        records = await self._resolver.resolve(host, port, family)
        if not records or any(not _public_ip(record["host"]) for record in records):
            raise OSError("push resolver returned a non-public address")
        return records

    async def close(self) -> None:
        await self._resolver.close()


@dataclass(frozen=True, slots=True)
class PushResult:
    status: int
    retry_after: str | None = None


class PushTransport(Protocol):
    async def send(
        self, subscription: Mapping[str, Any], payload: Mapping[str, str], *, ttl: int, topic: str,
    ) -> PushResult: ...


class WebPushTransport:
    """RFC 8291 encryption and RFC 8292 VAPID with bounded verified HTTPS."""

    def __init__(self, settings: BrowserNotificationSettings, *, clock: Callable[[], float] = time.time) -> None:
        self._settings = settings
        self._clock = clock
        self._authorization: dict[str, tuple[int, str]] = {}

    def _vapid(self, audience: str) -> str:
        from py_vapid import Vapid

        now = int(self._clock())
        if (cached := self._authorization.get(audience)) and cached[0] > now + 3600:
            return cached[1]
        expires = now + 12 * 3600
        authorization = Vapid.from_raw(self._settings.private_key.encode("ascii")).sign(
            {"sub": self._settings.subject, "aud": audience, "exp": expires}
        )["Authorization"]
        if len(self._authorization) >= 32:
            self._authorization.clear()
        self._authorization[audience] = expires, authorization
        return authorization

    def _encode(self, subscription: Mapping[str, Any], payload: Mapping[str, str]) -> bytes:
        import http_ece

        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return http_ece.encrypt(
            data, private_key=ec.generate_private_key(ec.SECP256R1()),
            dh=_decode_b64url(subscription["keys"]["p256dh"], 65),
            auth_secret=_decode_b64url(subscription["keys"]["auth"], 16),
            version="aes128gcm",
        )

    async def send(
        self, subscription: Mapping[str, Any], payload: Mapping[str, str], *, ttl: int, topic: str,
    ) -> PushResult:
        endpoint, audience = _push_endpoint(subscription.get("endpoint"))
        body = self._encode(subscription, payload)
        headers = {
            "Authorization": self._vapid(audience), "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream", "TTL": str(ttl), "Topic": topic, "Urgency": "normal",
        }
        resolver = _PublicPushResolver()
        try:
            connector = aiohttp.TCPConnector(resolver=resolver)
            timeout = aiohttp.ClientTimeout(total=_SEND_TIMEOUT_SECONDS, connect=3)
            async with aiohttp.ClientSession(connector=connector, timeout=timeout, trust_env=False) as session:
                # Provider bodies can echo endpoint tokens and are not needed.
                async with session.post(endpoint, headers=headers, data=body, allow_redirects=False) as response:
                    return PushResult(response.status, response.headers.get("Retry-After"))
        except (aiohttp.ClientError, TimeoutError, OSError):
            return PushResult(0)
        finally:
            await resolver.close()


def _user_id(value: int | str) -> int:
    if type(value) is int:
        identifier = value
    elif isinstance(value, str) and _UID.fullmatch(value):
        identifier = int(value)
    else:
        raise BrowserNotificationError("invalid_push_user")
    if not 0 < identifier <= 2**63 - 1:
        raise BrowserNotificationError("invalid_push_user")
    return identifier


def _categories(values: object) -> list[str]:
    if not isinstance(values, (tuple, list)) or len(values) > len(NOTIFICATION_CATEGORIES):
        raise BrowserNotificationError("invalid_push_categories")
    if any(not isinstance(value, str) or value not in NOTIFICATION_CATEGORIES for value in values):
        raise BrowserNotificationError("invalid_push_categories")
    return [key for key in NOTIFICATION_CATEGORIES if key in values]


def _device_row(device_id: str, created_at: int, endpoint_hash: str = "") -> dict[str, str]:
    row = {"id": device_id, "created_at": datetime.fromtimestamp(created_at, UTC).isoformat()}
    if endpoint_hash:
        row["endpoint_tag"] = endpoint_hash[:16]
    return row


def _retry_after(value: str | None, now: int) -> int:
    if not value or len(value) > 80:
        return 0
    if value.isascii() and value.isdigit():
        return min(_EVENT_TTL_SECONDS, int(value))
    try:
        instant = parsedate_to_datetime(value)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=UTC)
        return max(0, min(_EVENT_TTL_SECONDS, int(instant.timestamp()) - now))
    except (ValueError, TypeError, OverflowError):
        return 0


class BrowserNotifications:
    def __init__(
        self, database: Database, settings: BrowserNotificationSettings, *,
        cipher: PersonalDataCipher, transport: PushTransport | None = None,
        audience_check: Callable[[str, str], Awaitable[bool]] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db = database
        self.settings = settings
        self.cipher = cipher
        self.clock = clock
        self.transport = transport if transport is not None else WebPushTransport(settings, clock=clock)
        self.audience_check = audience_check
        self._next_purge = 0
        self._device_test_not_before: dict[int, float] = {}

    async def state(self, user_id: int | str) -> dict[str, Any]:
        owner = _user_id(user_id)
        async with self.db.read_transaction() as connection:
            async with connection.execute(
                "SELECT enabled,categories FROM browser_notification_preferences WHERE user_id=?", (owner,),
            ) as cursor:
                prefs = await cursor.fetchone()
            devices = await connection.execute_fetchall(
                "SELECT id,created_at,endpoint_hash FROM browser_push_devices WHERE user_id=? ORDER BY created_at,id", (owner,),
            )
        return {
            "available": self.settings.enabled,
            "public_key": self.settings.public_key or None,
            "enabled": bool(prefs["enabled"]) if prefs else False,
            "categories": json.loads(prefs["categories"]) if prefs else list(DEFAULT_NOTIFICATION_CATEGORIES),
            "devices": [_device_row(row["id"], row["created_at"], row["endpoint_hash"]) for row in devices],
        }

    async def set_preferences(
        self, user_id: int | str, *, enabled: bool, categories: object, staff_access: bool | None = False,
        visible_categories: tuple[str, ...] | None = None, application_scope: bool = False,
    ) -> dict[str, Any]:
        owner = _user_id(user_id)
        if type(enabled) is not bool:
            raise BrowserNotificationError("invalid_push_enabled")
        if enabled and not self.settings.enabled:
            raise BrowserNotificationError("push_unavailable")
        selected = _categories(categories)
        async with self.db.transaction() as connection:
            await self._write_preferences(
                connection, owner, enabled, selected, staff_access, visible_categories, application_scope,
            )
        return await self.state(owner)

    async def _write_preferences(
        self, connection: aiosqlite.Connection, owner: int, enabled: bool, selected: list[str],
        staff_access: bool | None, visible_categories: tuple[str, ...] | None, application_scope: bool = False,
    ) -> None:
        if visible_categories is not None:
            async with connection.execute(
                "SELECT enabled,staff_access,categories FROM browser_notification_preferences WHERE user_id=?",
                (owner,),
            ) as cursor:
                prior = await cursor.fetchone()
            previous = json.loads(prior["categories"]) if prior else []
            hidden = [category for category in previous if category not in visible_categories]
            if application_scope and not enabled:
                selected = []
                enabled = bool(prior and prior["enabled"] and hidden)
            selected = _categories(hidden + selected)
            if staff_access is None and prior is not None:
                staff_access = bool(prior["staff_access"])
        category_json = json.dumps(selected, separators=(",", ":"))
        await connection.execute(
            """INSERT INTO browser_notification_preferences(user_id,enabled,staff_access,categories,updated_at)
               VALUES (?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
               enabled=excluded.enabled,staff_access=excluded.staff_access,categories=excluded.categories,
               updated_at=excluded.updated_at""",
            (owner, int(enabled), int(bool(staff_access)), category_json, int(self.clock())),
        )
        if not enabled:
            await connection.execute("DELETE FROM browser_push_devices WHERE user_id=?", (owner,))
        else:
            await connection.execute(
                """DELETE FROM browser_push_deliveries WHERE user_id=? AND event_key IN (
                   SELECT event_key FROM browser_notification_events WHERE user_id=? AND category NOT IN (
                       SELECT value FROM json_each(?)))""",
                (owner, owner, category_json),
            )

    async def subscribe(
        self, user_id: int | str, subscription_json: object, *, enable_categories: object | None = None,
        staff_access: bool | None = False, visible_categories: tuple[str, ...] | None = None,
    ) -> dict[str, str]:
        owner = _user_id(user_id)
        if not self.settings.enabled:
            raise BrowserNotificationError("push_unavailable")
        subscription = _subscription(subscription_json)
        endpoint_hash = hashlib.sha256(subscription["endpoint"].encode("ascii")).hexdigest()
        box = self.cipher.encrypt_mapping(subscription)
        selected = _categories(enable_categories) if enable_categories is not None else None
        async with self.db.transaction() as connection:
            if selected is not None:
                await self._write_preferences(connection, owner, True, selected, staff_access, visible_categories)
            else:
                async with connection.execute(
                    "SELECT enabled FROM browser_notification_preferences WHERE user_id=?", (owner,),
                ) as cursor:
                    prefs = await cursor.fetchone()
                if prefs is None or not prefs["enabled"]:
                    raise BrowserNotificationError("push_opt_in_required")
            async with connection.execute(
                "SELECT id,user_id,created_at FROM browser_push_devices WHERE endpoint_hash=?", (endpoint_hash,),
            ) as cursor:
                prior = await cursor.fetchone()
            if prior is not None:
                if prior["user_id"] != owner:
                    raise BrowserNotificationConflict("push_device_already_linked")
                await connection.execute(
                    "UPDATE browser_push_devices SET encrypted_subscription=? WHERE id=?", (box, prior["id"]),
                )
                return _device_row(prior["id"], prior["created_at"], endpoint_hash)

            async with connection.execute(
                "SELECT count(*) FROM browser_push_devices WHERE user_id=?", (owner,),
            ) as cursor:
                count, = await cursor.fetchone()
            if count >= _MAX_DEVICES:
                raise BrowserNotificationError("push_device_limit")
            device_id = os.urandom(16).hex()
            created_at = int(self.clock())
            await connection.execute(
                "INSERT INTO browser_push_devices(id,user_id,endpoint_hash,encrypted_subscription,created_at) VALUES (?,?,?,?,?)",
                (device_id, owner, endpoint_hash, box, created_at),
            )
        return _device_row(device_id, created_at, endpoint_hash)

    async def unsubscribe(self, user_id: int | str, device_id: str) -> bool:
        owner = _user_id(user_id)
        if not isinstance(device_id, str) or not _DEVICE_ID.fullmatch(device_id):
            return False
        return bool(await self.db.execute("DELETE FROM browser_push_devices WHERE user_id=? AND id=?", (owner, device_id)))

    async def test_device(self, user_id: int | str, subscription_json: object, test_id: object) -> None:
        """Send one diagnostic to the matching registered subscription without altering preferences."""
        owner = _user_id(user_id)
        if not self.settings.enabled:
            raise BrowserNotificationError("push_unavailable")
        if not isinstance(test_id, str) or not _DEVICE_TEST_ID.fullmatch(test_id):
            raise BrowserNotificationError("invalid_push_test_id")
        subscription = _subscription(subscription_json)
        endpoint_hash = hashlib.sha256(subscription["endpoint"].encode("ascii")).hexdigest()
        row = await self.db.fetchone(
            """SELECT d.encrypted_subscription FROM browser_push_devices d
               JOIN browser_notification_preferences p USING(user_id)
               WHERE d.endpoint_hash=? AND d.user_id=? AND p.enabled=1""",
            (endpoint_hash, owner),
        )
        if row is None:
            raise BrowserNotificationError("push_test_device_not_connected")
        try:
            registered = _subscription(self.cipher.decrypt_mapping(row["encrypted_subscription"]))
        except (PersonalDataError, BrowserNotificationError):
            raise BrowserNotificationError("push_test_device_not_connected") from None
        if registered != subscription:
            raise BrowserNotificationError("push_test_device_not_connected")

        now = self.clock()
        if now < self._device_test_not_before.get(owner, 0):
            raise BrowserNotificationError("push_test_rate_limit")
        if len(self._device_test_not_before) >= _DEVICE_TEST_MAX_RECENT_USERS:
            self._device_test_not_before = {
                user: deadline for user, deadline in self._device_test_not_before.items() if deadline > now
            }
            if len(self._device_test_not_before) >= _DEVICE_TEST_MAX_RECENT_USERS:
                raise BrowserNotificationError("push_test_rate_limit")
        self._device_test_not_before[owner] = now + _DEVICE_TEST_TTL_SECONDS
        tag = _b64url(hashlib.sha256(f"test:{owner}:{test_id}".encode()).digest()[:18])
        result = await self._send(registered, {
            "title": "Проверка уведомлений GOD", "body": "Этот браузер получил тестовое уведомление.",
            "url": "/dashboard/notifications", "tag": tag, "test_id": test_id,
        }, ttl=_DEVICE_TEST_TTL_SECONDS, topic=tag)
        if result.status in {404, 410}:
            raise BrowserNotificationError("push_test_device_expired")
        if not 200 <= result.status < 300:
            raise BrowserNotificationError("push_test_unavailable")

    async def subscribed_staff_candidates(
        self, category: str, *, connection: aiosqlite.Connection | None = None,
    ) -> tuple[str, ...]:
        if category not in NOTIFICATION_CATEGORIES:
            raise BrowserNotificationError("invalid_push_category")
        return await self._subscribed_candidates(category, require_staff_access=True, connection=connection)

    async def subscribed_application_recruiters(
        self, *, connection: aiosqlite.Connection | None = None,
    ) -> tuple[str, ...]:
        # Recruiters need application authority, independent of support permissions.
        # Revalidate it immediately before delivery, outside the write transaction.
        return await self._subscribed_candidates("application_new", require_staff_access=False, connection=connection)

    async def _subscribed_candidates(
        self, category: str, *, require_staff_access: bool, connection: aiosqlite.Connection | None,
    ) -> tuple[str, ...]:
        if not self.settings.enabled:
            return ()
        query = """SELECT p.user_id FROM browser_notification_preferences AS p
                   WHERE p.enabled=1 AND (?=0 OR p.staff_access=1) AND ? IN (SELECT value FROM json_each(p.categories))
                     AND EXISTS (SELECT 1 FROM browser_push_devices WHERE user_id=p.user_id)
                   ORDER BY p.user_id"""
        reader = self.db.fetchall if connection is None else connection.execute_fetchall
        rows = await reader(query, (int(require_staff_access), category))
        return tuple(str(row["user_id"]) for row in rows)

    async def enqueue(
        self, user_id: int | str, *, category: str, event_key: str, path: str | None = None,
        staff_only: bool = False, connection: aiosqlite.Connection | None = None,
    ) -> bool:
        owner = _user_id(user_id)
        if not self.settings.enabled:
            return False
        if category not in NOTIFICATION_CATEGORIES:
            raise BrowserNotificationError("invalid_push_category")
        if not isinstance(event_key, str) or not _EVENT_KEY.fullmatch(event_key):
            raise BrowserNotificationError("invalid_push_event")
        default_path = NOTIFICATION_CATEGORIES[category].path
        path = default_path if path is None else path
        if not isinstance(path, str) or len(path) > 240 or not _PATH.fullmatch(path):
            raise BrowserNotificationError("invalid_push_path")
        if category in APPLICATION_NOTIFICATION_CATEGORIES and path != default_path:
            raise BrowserNotificationError("invalid_push_path")
        now = int(self.clock())
        requires_staff = staff_only or category in STAFF_NOTIFICATION_CATEGORIES
        if connection is not None:
            return await self._enqueue(connection, owner, category, event_key, path, now, requires_staff)
        async with self.db.transaction() as connection:
            return await self._enqueue(connection, owner, category, event_key, path, now, requires_staff)

    async def _enqueue(
        self, connection: aiosqlite.Connection, owner: int, category: str, event_key: str, path: str, now: int,
        requires_staff: bool,
    ) -> bool:
        async with connection.execute(
            """SELECT 1 FROM browser_notification_preferences AS p
               WHERE p.user_id=? AND p.enabled=1 AND ? IN (SELECT value FROM json_each(p.categories))
               AND EXISTS (SELECT 1 FROM browser_push_devices WHERE user_id=p.user_id)""",
            (owner, category),
        ) as cursor:
            eligible = await cursor.fetchone()
        if eligible is None:
            return False
        marker = _b64url(os.urandom(18))
        async with connection.execute(
            """INSERT INTO browser_notification_events(user_id,event_key,category,path,staff_only,push_tag,created_at,expires_at)
               VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(user_id,event_key) DO NOTHING""",
            (owner, event_key, category, path, int(requires_staff), marker, now, now + _EVENT_TTL_SECONDS),
        ) as cursor:
            if not cursor.rowcount:
                return False
        await connection.execute(
            """INSERT INTO browser_push_deliveries(user_id,event_key,device_id,due_at)
               SELECT ?,?,id,? FROM browser_push_devices WHERE user_id=?""", (owner, event_key, now, owner),
        )
        return True

    async def _claim(self, limit: int) -> tuple[str, list[int]]:
        now = int(self.clock())
        ready_sql = """SELECT q.id FROM browser_push_deliveries AS q
                       JOIN browser_notification_events AS e ON (e.user_id,e.event_key)=(q.user_id,q.event_key)
                       WHERE q.due_at<=? AND (q.claim_until IS NULL OR q.claim_until<=?) AND e.expires_at>?
                       ORDER BY q.due_at,q.id LIMIT ?"""
        if now < self._next_purge and await self.db.fetchone(ready_sql, (now, now, now, 1)) is None:
            return "", []
        claim = os.urandom(16).hex()
        async with self.db.transaction() as connection:
            if now >= self._next_purge:
                await connection.execute(
                    "DELETE FROM browser_notification_events WHERE expires_at<?", (now - _EVENT_RETENTION_SECONDS,),
                )
                await connection.execute(
                    """DELETE FROM browser_push_deliveries WHERE EXISTS (
                       SELECT 1 FROM browser_notification_events AS e
                       WHERE e.user_id=browser_push_deliveries.user_id AND e.event_key=browser_push_deliveries.event_key
                         AND e.expires_at<=?)""", (now,),
                )
                self._next_purge = now + 300
            rows = await connection.execute_fetchall(ready_sql, (now, now, now, limit))
            ids = [row["id"] for row in rows]
            if ids:
                await connection.executemany(
                    "UPDATE browser_push_deliveries SET claim_token=?,claim_until=? WHERE id=?",
                    [(claim, now + _CLAIM_SECONDS, identity) for identity in ids],
                )
        return claim, ids

    async def _delivery_row(self, identity: int, claim: str, now: int) -> aiosqlite.Row | None:
        return await self.db.fetchone(
            """SELECT q.user_id,q.device_id,q.attempts,d.encrypted_subscription,e.category,e.event_key,
                      e.path,e.staff_only,e.push_tag,e.expires_at
               FROM browser_push_deliveries AS q
               JOIN browser_push_devices AS d ON d.id=q.device_id AND d.user_id=q.user_id
               JOIN browser_notification_events AS e ON (e.user_id,e.event_key)=(q.user_id,q.event_key)
               JOIN browser_notification_preferences AS p ON p.user_id=q.user_id
               WHERE q.id=? AND q.claim_token=? AND q.claim_until>? AND e.expires_at>? AND p.enabled=1
                 AND e.category IN (SELECT value FROM json_each(p.categories))""",
            (identity, claim, now, now),
        )

    async def _deliver(self, identity: int, claim: str) -> None:
        now = int(self.clock())
        row = await self._delivery_row(identity, claim, now)
        if row is None:
            return
        category = NOTIFICATION_CATEGORIES.get(row["category"])
        if category is None:
            await self.db.execute("DELETE FROM browser_push_deliveries WHERE id=? AND claim_token=?", (identity, claim))
            return
        allowed = True
        if row["staff_only"] or row["category"] in APPLICATION_NOTIFICATION_CATEGORIES:
            allowed = await self._audience_delivery_allowed(str(row["user_id"]), row["category"])
            now = int(self.clock())
            row = await self._delivery_row(identity, claim, now)
            if row is None:
                return
        if allowed is True:
            try:
                subscription = _subscription(self.cipher.decrypt_mapping(row["encrypted_subscription"]))
            except (PersonalDataError, BrowserNotificationError):
                await self._remove_expired_device(identity, claim, row)
                return
            body = category.body
            receipt_body = _SUPPORT_AUTHOR_RECEIPT_BODIES.get(row["category"])
            receipt = _SUPPORT_AUTHOR_RECEIPT.fullmatch(row["event_key"])
            if receipt_body and receipt and not row["staff_only"] and row["path"] == f"/dashboard/support/{receipt[1]}":
                body = receipt_body
            payload = {"title": category.title, "body": body, "url": row["path"], "tag": row["push_tag"]}
            result = await self._send(subscription, payload, ttl=row["expires_at"] - now, topic=row["push_tag"])
        else:
            result = PushResult(403 if allowed is False else 0)
        if result.status in {404, 410}:
            await self._remove_expired_device(identity, claim, row)
            return
        if result.status == 0 or result.status in _TRANSIENT_HTTP_STATUS or 500 <= result.status < 600:
            attempt = row["attempts"]
            if attempt < len(_RETRY_SECONDS):
                now = int(self.clock())
                due = now + max(_RETRY_SECONDS[attempt], _retry_after(result.retry_after, now))
                if due < row["expires_at"]:
                    await self.db.execute(
                        """UPDATE browser_push_deliveries SET attempts=attempts+1,due_at=?,claim_token=NULL,claim_until=NULL
                           WHERE id=? AND claim_token=?""", (due, identity, claim),
                    )
                    return
        await self.db.execute("DELETE FROM browser_push_deliveries WHERE id=? AND claim_token=?", (identity, claim))

    async def _audience_delivery_allowed(self, user_id: str, category: str) -> bool | None:
        if self.audience_check is None:
            return False
        try:
            async with asyncio.timeout(4):
                return await self.audience_check(user_id, category) is True
        except Exception as exc:
            LOG.warning("Browser push role check deferred (%s)", type(exc).__name__)
            return None

    async def _send(
        self, subscription: Mapping[str, Any], payload: Mapping[str, str], *, ttl: int, topic: str,
    ) -> PushResult:
        try:
            async with asyncio.timeout(_SEND_TIMEOUT_SECONDS + 1):
                return await self.transport.send(subscription, payload, ttl=ttl, topic=topic)
        except Exception as exc:
            # A transport exception may include the endpoint, request or VAPID
            # headers. Log only the kind of failure and let the existing retry handle it.
            LOG.warning("Browser push send failed (%s)", type(exc).__name__)
            return PushResult(0)

    async def _remove_expired_device(self, identity: int, claim: str, row: Mapping[str, Any]) -> None:
        async with self.db.transaction() as connection:
            # A successful re-registration while the request was in flight may
            # have replaced the encrypted subscription for this device.
            await connection.execute(
                """DELETE FROM browser_push_devices WHERE id=? AND encrypted_subscription=? AND EXISTS (
                   SELECT 1 FROM browser_push_deliveries WHERE id=? AND claim_token=?)""",
                (row["device_id"], row["encrypted_subscription"], identity, claim),
            )
            await connection.execute("DELETE FROM browser_push_deliveries WHERE id=? AND claim_token=?", (identity, claim))

    async def run_once(self, *, limit: int = 8) -> int:
        if not self.settings.enabled:
            return 0
        claim, identities = await self._claim(max(1, min(20, limit)))
        for offset in range(0, len(identities), 4):
            await asyncio.gather(*(self._deliver(identity, claim) for identity in identities[offset:offset + 4]))
        return len(identities)

    async def run(self) -> None:
        while self.settings.enabled:
            try:
                count = await self.run_once()
            except (sqlite3.Error, TimeoutError):
                LOG.warning("Browser push delivery deferred")
                count = 0
            await asyncio.sleep(0.5 if count else 5)
