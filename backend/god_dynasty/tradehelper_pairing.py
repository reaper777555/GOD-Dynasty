from __future__ import annotations

from .community_settings import TRADE_ORIGIN

import re
from pathlib import Path
from uuid import UUID

from aiohttp import ClientSession

from .tradehelper_issuer import DISCORD_ID, HISTORY_MAX_OFFSET, _aware_iso_date, member_name as validate_member_name
from .tradehelper_transport import TradeHelperTransportError, call_tradehelper_site


PAIRING_URL = (TRADE_ORIGIN + "/v1/internal/god/pairings" if TRADE_ORIGIN else "")
PAIRING_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
USER_CODE = re.compile(r"[0-9]{6}")
STATES = {"waiting_for_member", "pending_review", "approved"}
ERRORS = {
    400: "Проверьте параметры подключения TradeHelper.",
    403: "Ссылка подключения недействительна. Откройте её снова из TradeHelper.",
    404: "Запрос на подключение не найден.",
    409: "Запрос уже обработан или у устройства есть действующая лицензия.",
    410: "Срок ссылки истёк. Откройте новую ссылку из TradeHelper.",
    429: "Подождите минуту и повторите действие.",
    503: "Подключение TradeHelper временно недоступно.",
}


class PairingProblem(Exception):
    def __init__(self, status: int = 503) -> None:
        self.status = status if status in ERRORS else 503
        super().__init__(ERRORS[self.status])


def pairing_id(value: object) -> str:
    if not isinstance(value, str) or len(value) != 36 or str(UUID(value, version=4)) != value:
        raise ValueError("Invalid TradeHelper pairing identity")
    return value


def pairing_member_id(value: object) -> str:
    if not isinstance(value, str) or not DISCORD_ID.fullmatch(value) or int(value) >= 1 << 64:
        raise ValueError("Invalid member identity")
    return value


def _pairing_state(value: object, expected_id: str | None = None) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Invalid pairing state")
    identifier = pairing_id(value["request_id"])
    code = value["user_code"]
    status = value["status"]
    expires = value["expires_at"]
    if (expected_id is not None and expected_id != identifier) or not isinstance(code, str) or not USER_CODE.fullmatch(code):
        raise ValueError("Invalid pairing response identity")
    if status not in STATES or not _aware_iso_date(expires):
        raise ValueError("Invalid pairing response state")
    return {"request_id": identifier, "user_code": code, "status": status, "expires_at": expires}


def _pending_page(value: object, limit: int, offset: int) -> dict:
    if not isinstance(value, dict) or not isinstance(value.get("items"), list) or len(value["items"]) > limit:
        raise ValueError("Invalid pairing page")
    next_offset = value["next_offset"]
    if next_offset is not None and (type(next_offset) is not int or next_offset != offset + limit
                                    or len(value["items"]) != limit or next_offset > HISTORY_MAX_OFFSET):
        raise ValueError("Invalid pairing page continuation")
    items = []
    for row in value["items"]:
        if not isinstance(row, dict):
            raise ValueError("Invalid pairing row")
        identifier = pairing_id(row["request_id"])
        code = row["user_code"]
        created, expires = row["created_at"], row["expires_at"]
        if not isinstance(code, str) or not USER_CODE.fullmatch(code):
            raise ValueError("Invalid pairing code")
        if not _aware_iso_date(created) or not _aware_iso_date(expires):
            raise ValueError("Invalid pairing dates")
        item = {"request_id": identifier, "user_code": code, "created_at": created,
                "expires_at": expires, "member_id": pairing_member_id(row["member_id"])}
        if "attachable_license_id" in row:
            candidate = row["attachable_license_id"]
            item["attachable_license_id"] = None if candidate is None else pairing_id(candidate)
        if "approval_blocked" in row:
            blocked = row["approval_blocked"]
            if type(blocked) is not bool or (blocked and item.get("attachable_license_id") is not None):
                raise ValueError("Invalid pairing approval state")
            item["approval_blocked"] = blocked
        if "member_name" in row:
            item["member_name"] = validate_member_name(row["member_name"])
        if "trial_available" in row:
            if type(row["trial_available"]) is not bool:
                raise ValueError("Invalid trial availability")
            item["trial_available"] = row["trial_available"]
        items.append(item)
    return {"items": items, "next_offset": next_offset}


async def _call_pairing(
    client: ClientSession,
    token_path: Path | None,
    other_token_paths: tuple[Path | None, ...],
    path: str,
    *,
    payload: dict | None = None,
    params: dict | None = None,
) -> object:
    try:
        return await call_tradehelper_site(
            client, token_path, other_token_paths, PAIRING_URL + path, payload=payload, params=params,
        )
    except TradeHelperTransportError as exc:
        raise PairingProblem(exc.status) from None


async def tradehelper_member_pairing(
    client: ClientSession, token_path: Path | None, other_tokens: tuple[Path | None, ...],
    request_id: str, member_id: str, *, bind_token: str | None = None, member_name: str | None = None,
) -> dict:
    action = "inspect" if bind_token is None else "confirm"
    payload = {"member_id": pairing_member_id(member_id)}
    if bind_token is not None:
        payload["bind_token"] = bind_token
        if member_name is not None:
            payload["member_name"] = validate_member_name(member_name)
    result = await _call_pairing(client, token_path, other_tokens, f"/{pairing_id(request_id)}/{action}", payload=payload)
    try:
        return _pairing_state(result, request_id)
    except (KeyError, TypeError, ValueError):
        raise PairingProblem() from None


async def tradehelper_pending_pairings(
    client: ClientSession, token_path: Path | None, other_tokens: tuple[Path | None, ...],
    *, limit: int, offset: int,
) -> dict:
    result = await _call_pairing(client, token_path, other_tokens, "", params={"limit": limit, "offset": offset})
    try:
        return _pending_page(result, limit, offset)
    except (KeyError, TypeError, ValueError):
        raise PairingProblem() from None


async def approve_tradehelper_pairing(
    client: ClientSession, token_path: Path | None, other_tokens: tuple[Path | None, ...],
    request_id: str, actor_id: str, duration_days: int,
) -> dict:
    if type(duration_days) is not int or duration_days not in (1, 30):
        raise PairingProblem(400)
    result = await _call_pairing(
        client, token_path, other_tokens, f"/{pairing_id(request_id)}/approve",
        payload={"actor_id": pairing_member_id(actor_id), "duration_days": duration_days},
    )
    return _approved_state(result, request_id)


async def attach_tradehelper_pairing(
    client: ClientSession, token_path: Path | None, other_tokens: tuple[Path | None, ...],
    request_id: str, actor_id: str, license_id: str,
) -> dict:
    result = await _call_pairing(
        client, token_path, other_tokens, f"/{pairing_id(request_id)}/attach",
        payload={"actor_id": pairing_member_id(actor_id), "license_id": pairing_id(license_id)},
    )
    return _approved_state(result, request_id)


def _approved_state(result: object, request_id: str) -> dict:
    try:
        state = _pairing_state(result, request_id)
        if state["status"] != "approved":
            raise ValueError("Invalid approval state")
        return state
    except (KeyError, TypeError, ValueError):
        raise PairingProblem() from None
