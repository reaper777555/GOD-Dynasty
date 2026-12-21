from __future__ import annotations

from .community_settings import TRADE_ORIGIN

import asyncio
import hmac
import json
import re
import unicodedata
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import TypedDict
from uuid import UUID

from aiohttp import ClientError, ClientSession, ClientTimeout


ISSUER_URL = (TRADE_ORIGIN + "/v1/internal/god/licenses" if TRADE_ORIGIN else "")
HISTORY_URL = (TRADE_ORIGIN + "/v1/internal/god/license-history" if TRADE_ORIGIN else "")
HISTORY_DEFAULT_LIMIT = 20
HISTORY_MAX_LIMIT = 50
HISTORY_MAX_OFFSET = 10_000
HISTORY_MAX_BYTES = 128 * 1024
DEVICE_ID = re.compile(r"[0-9a-f]{64}")
BEARER = re.compile(r"[A-Za-z0-9_-]{43}")
ACTIVATION_KEY = re.compile(r"TH-[A-F0-9]{48}")
DISCORD_ID = re.compile(r"[1-9][0-9]{16,19}")


class TradeHelperIssueError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class TradeHelperHistoryError(Exception):
    pass


class LicenseCustomerFields(TypedDict, total=False):
    member_id: str | None
    member_name: str | None
    device_id: str
    trial_available: bool


class LicenseHistoryItem(LicenseCustomerFields):
    license_id: str
    created_at: str
    expires_at: str
    status: str
    activated_at: str | None
    last_validated_at: str | None
    duration_days: int | None
    actor_id: str | None


class LicenseHistoryPage(TypedDict):
    items: list[LicenseHistoryItem]
    next_offset: int | None


def _read_bearer(token_path: Path) -> str:
    with token_path.open(encoding="ascii") as stream:
        raw_token = stream.read(128)
    token = raw_token.strip()
    if len(raw_token) == 128 or not BEARER.fullmatch(token):
        raise ValueError("Invalid bearer format")
    return token


def issue_request(value: dict) -> dict:
    device_id = value.get("device_id")
    duration = value.get("duration_days")
    request_id = value.get("request_id")
    if set(value) != {"device_id", "duration_days", "request_id"}:
        raise ValueError("Нужны код устройства, срок и идентификатор запроса.")
    if not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id):
        raise ValueError("Введите 64-значный код устройства из TradeHelper.")
    if type(duration) is not int or duration != 30:
        raise ValueError("Ручная выдача доступна на 30 дней. Тестовый день выдаётся по заявке с Discord.")
    try:
        valid_request = isinstance(request_id, str) and str(UUID(request_id, version=4)) == request_id
    except ValueError:
        valid_request = False
    if not valid_request:
        raise ValueError("Не удалось проверить идентификатор запроса.")
    return value


async def issue_tradehelper_license(
    client: ClientSession, token_path: Path, payload: dict, *, actor_id: str,
) -> dict[str, str]:
    unavailable = TradeHelperIssueError(503, "Сервис выдачи лицензий TradeHelper временно недоступен.")
    try:
        token = _read_bearer(token_path)
    except (OSError, ValueError):
        raise unavailable from None
    try:
        async with client.post(
            ISSUER_URL,
            json={**payload, "actor_id": actor_id},
            headers={"Authorization": f"Bearer {token}"},
            timeout=ClientTimeout(total=12, connect=4),
            allow_redirects=False,
        ) as response:
            if response.status == 400:
                raise TradeHelperIssueError(400, "Проверьте код устройства и срок лицензии.")
            if response.status == 409:
                raise TradeHelperIssueError(409, "Для устройства уже есть активная лицензия или запрос был обработан.")
            if response.status == 429:
                raise TradeHelperIssueError(429, "Подождите минуту и повторите запрос.")
            if response.status != 200 or response.content_type != "application/json":
                raise unavailable
            body = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                body.extend(chunk)
                if len(body) > 4096:
                    raise unavailable
    except (ClientError, asyncio.TimeoutError):
        raise unavailable from None
    try:
        result = json.loads(body)
        license_id = result["license_id"]
        activation_key = result["activation_key"]
        expires_at = result["expires_at"]
        expiry = datetime.fromisoformat(expires_at)
        if str(UUID(license_id)) != license_id or not ACTIVATION_KEY.fullmatch(activation_key) or expiry.tzinfo is None:
            raise ValueError("Unexpected license response")
    except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
        raise unavailable from None
    return {"license_id": license_id, "activation_key": activation_key, "expires_at": expires_at}


def history_page_request(query: Mapping[str, str]) -> tuple[int, int]:
    if set(query) - {"limit", "offset"} or len(query) != len(set(query)):
        raise ValueError("Некорректные параметры страницы истории лицензий.")
    raw_limit = query.get("limit", str(HISTORY_DEFAULT_LIMIT))
    raw_offset = query.get("offset", "0")
    if not re.fullmatch(r"[0-9]{1,2}", raw_limit) or not re.fullmatch(r"[0-9]{1,5}", raw_offset):
        raise ValueError("Некорректные параметры страницы истории лицензий.")
    limit, offset = int(raw_limit), int(raw_offset)
    if not 1 <= limit <= HISTORY_MAX_LIMIT or not 0 <= offset <= HISTORY_MAX_OFFSET:
        raise ValueError("Некорректные параметры страницы истории лицензий.")
    return limit, offset


def member_name(value: object) -> str | None:
    if value is None:
        return None
    if (not isinstance(value, str) or not value.strip() or len(value) > 128
            or any(unicodedata.category(char) in {"Cc", "Cs"} for char in value)):
        raise ValueError("Invalid Discord display name")
    return value.strip()


def license_directory_request(query: Mapping[str, str]) -> tuple[int, int, str, bool]:
    if set(query) - {"limit", "offset", "q", "include_deleted"} or len(query) != len(set(query)):
        raise ValueError("Некорректные параметры поиска лицензий.")
    limit, offset = history_page_request({key: value for key, value in query.items() if key in {"limit", "offset"}})
    search = query.get("q", "")
    archived = query.get("include_deleted", "0")
    if (not isinstance(search, str) or len(search) > 128 or archived not in {"0", "1"}
            or any(unicodedata.category(char) in {"Cc", "Cs"} for char in search)):
        raise ValueError("Некорректные параметры поиска лицензий.")
    return limit, offset, search.strip(), archived == "1"


def _aware_iso_date(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 64 and datetime.fromisoformat(value).utcoffset() is not None


def _validated_history_page(payload: object, limit: int, offset: int) -> LicenseHistoryPage:
    if not isinstance(payload, dict) or set(payload) != {"items", "next_offset"}:
        raise ValueError("Invalid license history page")
    items, next_offset = payload["items"], payload["next_offset"]
    if not isinstance(items, list) or len(items) > limit:
        raise ValueError("Invalid license history items")
    if next_offset is not None and (
        type(next_offset) is not int or len(items) != limit or next_offset != offset + len(items)
        or next_offset > HISTORY_MAX_OFFSET
    ):
        raise ValueError("Invalid license history continuation")
    for item in items:
        if (not isinstance(item, dict) or not LicenseHistoryItem.__required_keys__ <= item.keys()
                or item.keys() - (LicenseHistoryItem.__required_keys__ | LicenseHistoryItem.__optional_keys__)):
            raise ValueError("Unexpected license history fields")
        actor = item["actor_id"]
        license_id = item["license_id"]
        if (not isinstance(license_id, str) or len(license_id) != 36 or str(UUID(license_id)) != license_id
            or (actor is not None and (not isinstance(actor, str) or not DISCORD_ID.fullmatch(actor) or int(actor) >= 1 << 64))
            or item["status"] not in ("active", "expired", "frozen", "revoked", "deleted")
            or (item["duration_days"] is not None and (type(item["duration_days"]) is not int or item["duration_days"] < 1))):
            raise ValueError("Invalid license history values")
        member = item.get("member_id")
        if member is not None and (not isinstance(member, str) or not DISCORD_ID.fullmatch(member) or int(member) >= 1 << 64):
            raise ValueError("Invalid customer Discord identity")
        name = member_name(item.get("member_name"))
        if member is None and name is not None:
            raise ValueError("Customer name without Discord identity")
        if "device_id" in item and (not isinstance(item["device_id"], str) or not DEVICE_ID.fullmatch(item["device_id"])):
            raise ValueError("Invalid license device")
        if "trial_available" in item and (type(item["trial_available"]) is not bool or (item["trial_available"] and member is None)):
            raise ValueError("Invalid trial availability")
        if not all(_aware_iso_date(item[field]) for field in ("created_at", "expires_at")):
            raise ValueError("Invalid license history timestamps")
        if any(item[field] is not None and not _aware_iso_date(item[field])
               for field in ("activated_at", "last_validated_at")):
            raise ValueError("Invalid license history activity timestamps")
    return {"items": items, "next_offset": next_offset}


async def read_tradehelper_license_history(
    client: ClientSession, url: str | None, token_path: Path | None, issuer_token_path: Path,
    *, limit: int, offset: int, q: str = "", include_deleted: bool = False,
) -> LicenseHistoryPage:
    unavailable = TradeHelperHistoryError("История лицензий TradeHelper временно недоступна.")
    if url != HISTORY_URL or token_path is None:
        raise unavailable
    try:
        token = _read_bearer(token_path)
        try:
            issuer_token = _read_bearer(issuer_token_path)
        except (OSError, ValueError):
            issuer_token = ""
        if hmac.compare_digest(token, issuer_token):
            raise unavailable
        params = {"limit": limit, "offset": offset}
        if q:
            params["q"] = q
        if include_deleted:
            params["include_deleted"] = "1"
        async with client.get(
            url,
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=ClientTimeout(total=12, connect=4),
            allow_redirects=False,
        ) as response:
            if response.status != 200 or response.content_type != "application/json":
                raise unavailable
            body = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                body.extend(chunk)
                if len(body) > HISTORY_MAX_BYTES:
                    raise unavailable
        return _validated_history_page(json.loads(body), limit, offset)
    except (ClientError, asyncio.TimeoutError, OSError, ValueError):
        raise unavailable from None
