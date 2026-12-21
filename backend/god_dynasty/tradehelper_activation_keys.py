from __future__ import annotations

from .community_settings import TRADE_ORIGIN

import re
from pathlib import Path

from aiohttp import ClientSession

from .tradehelper_issuer import ACTIVATION_KEY, _aware_iso_date
from .tradehelper_management import REASONS, REVISION
from .tradehelper_pairing import pairing_id
from .tradehelper_transport import TradeHelperTransportError, call_tradehelper_site


ACTIVATION_KEYS_URL = (TRADE_ORIGIN + "/v1/internal/god/licenses" if TRADE_ORIGIN else "")
ACTOR_ID = re.compile(r"[1-9][0-9]{0,19}")
EXPIRY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
ERRORS = {
    400: "Проверьте номер лицензии и параметры получения ключа.",
    404: "Лицензия TradeHelper не найдена.",
    409: "Состояние лицензии изменилось или ключ недоступен. Обновите данные лицензии.",
    429: "Подождите минуту и повторите получение ключа.",
    503: "Получение ключа TradeHelper временно недоступно.",
}


class ActivationKeyProblem(Exception):
    def __init__(self, status: int = 503) -> None:
        self.status = status if status in ERRORS else 503
        super().__init__(ERRORS[self.status])


def activation_key_fields(payload: dict) -> dict:
    if set(payload) != {"request_id", "expected_revision", "reason_code"}:
        raise ValueError("Unexpected activation key field")
    revision, reason = payload["expected_revision"], payload["reason_code"]
    if (not isinstance(revision, str) or not REVISION.fullmatch(revision)
            or not isinstance(reason, str) or reason not in REASONS):
        raise ValueError("Invalid activation key fields")
    pairing_id(payload["request_id"])
    return payload


async def issue_tradehelper_activation_key(
    client: ClientSession, token_file: Path | None, other_tokens: tuple[Path | None, ...], license_id: str,
    *, operation: dict, staff_id: str,
) -> dict[str, str]:
    try:
        identifier = pairing_id(license_id)
        fields = activation_key_fields(operation)
        if not isinstance(staff_id, str) or not ACTOR_ID.fullmatch(staff_id) or int(staff_id) >= 1 << 64:
            raise ValueError("Invalid staff identity")
        result = await call_tradehelper_site(
            client, token_file, other_tokens, f"{ACTIVATION_KEYS_URL}/{identifier}/activation-key",
            payload={**fields, "actor_id": staff_id}, response_limit=4096, strict_json=True,
        )
        if (not isinstance(result, dict)
                or set(result) != {"license_id", "activation_key", "expires_at", "request_id"}
                or result["license_id"] != identifier or result["request_id"] != fields["request_id"]
                or not isinstance(result["activation_key"], str) or not ACTIVATION_KEY.fullmatch(result["activation_key"])
                or not isinstance(result["expires_at"], str) or not EXPIRY.fullmatch(result["expires_at"])
                or not _aware_iso_date(result["expires_at"])):
            raise ValueError("Invalid activation key receipt")
        return {key: result[key] for key in ("license_id", "activation_key", "expires_at", "request_id")}
    except TradeHelperTransportError as exc:
        raise ActivationKeyProblem(exc.status) from None
    except (KeyError, TypeError, ValueError):
        raise ActivationKeyProblem() from None
