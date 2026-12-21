from __future__ import annotations

from .community_settings import TRADE_ORIGIN

import re
from pathlib import Path

from aiohttp import ClientSession

from .tradehelper_issuer import _aware_iso_date
from .tradehelper_pairing import pairing_id, pairing_member_id
from .tradehelper_transport import TradeHelperTransportError, call_tradehelper_site


MANAGEMENT_URL = (TRADE_ORIGIN + "/v1/internal/god/licenses" if TRADE_ORIGIN else "")
REVISION = re.compile(r"[0-9a-f]{64}")
REASONS = {"customer_request", "support_correction", "compensation"}
STATES = {"active", "expired", "frozen", "revoked", "deleted"}
LIFECYCLE_STATES = {"freeze": "frozen", "unfreeze": "active", "revoke": "revoked", "delete": "deleted", "restore": None}
ACTIONS = {"renew", *LIFECYCLE_STATES}
ERRORS = {
    400: "Некорректные параметры операции с лицензией.",
    404: "Лицензия TradeHelper не найдена.",
    409: "Состояние лицензии изменилось или действие недоступно. Обновите данные.",
    429: "Подождите минуту и повторите действие.",
    503: "Управление лицензиями TradeHelper временно недоступно.",
}


class ManagementProblem(Exception):
    def __init__(self, status: int = 503) -> None:
        self.status = status if status in ERRORS else 503
        super().__init__(ERRORS[self.status])


def management_fields(payload: dict) -> dict:
    action = payload.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        raise ValueError("Invalid management action")
    fields = {"action", "request_id", "expected_revision", "reason_code"}
    if action == "renew":
        fields.add("duration_days")
    if set(payload) != fields:
        raise ValueError("Unexpected field")
    reason = payload["reason_code"]
    revision = payload["expected_revision"]
    if (not isinstance(reason, str) or reason not in REASONS
            or not isinstance(revision, str) or not REVISION.fullmatch(revision)):
        raise ValueError("Invalid management fields")
    if action == "renew" and (type(payload["duration_days"]) is not int or payload["duration_days"] != 30):
        raise ValueError("Invalid renewal duration")
    pairing_id(payload["request_id"])
    return payload


def _management_view(result: dict) -> dict:
    expires, activated, frozen = result["expires_at"], result["activated_at"], result["frozen_at"]
    status, can_renew, revision = result["status"], result["can_renew"], result["revision"]
    if (not _aware_iso_date(expires) or any(date is not None and not _aware_iso_date(date) for date in (activated, frozen))
            or status not in STATES or type(can_renew) is not bool
            or not isinstance(revision, str) or not REVISION.fullmatch(revision)):
        raise ValueError("Invalid management state")
    actions = result.get("allowed_actions", ["renew"] if can_renew else [])
    if (not isinstance(actions, list) or len(actions) > len(ACTIONS)
            or any(not isinstance(action, str) or action not in ACTIONS for action in actions)
            or len(actions) != len(set(actions)) or ("renew" in actions) != can_renew):
        raise ValueError("Invalid management actions")
    state_actions = {
        "active": {"renew", "freeze", "revoke", "delete"},
        "expired": {"renew", "revoke", "delete"},
        "frozen": {"unfreeze", "revoke", "delete"},
        "revoked": {"restore", "delete"},
        "deleted": {"restore"},
    }
    if set(actions) - state_actions[status]:
        raise ValueError("Management action does not match license state")
    view = {"license_id": result["license_id"], "status": status, "expires_at": expires,
            "frozen_at": frozen, "activated_at": activated, "can_renew": can_renew, "revision": revision,
            "allowed_actions": actions}
    if "deleted_at" in result:
        deleted = result["deleted_at"]
        if deleted is not None and not _aware_iso_date(deleted):
            raise ValueError("Invalid deletion timestamp")
        if (status == "deleted") != (deleted is not None):
            raise ValueError("Inconsistent deleted state")
        view["deleted_at"] = deleted
    elif status == "deleted":
        raise ValueError("Missing deletion timestamp")
    return view


def _action_receipt(result: dict, operation: dict) -> dict:
    fields = ("previous_expires_at", "expires_at", "created_at")
    action = operation["action"]
    if result["request_id"] != operation["request_id"] or result["action"] != action or any(
        not _aware_iso_date(result[field]) for field in fields
    ):
        raise ValueError("Invalid operation receipt")
    if action != "renew":
        valid_states = {"active", "expired"} if action == "restore" else {LIFECYCLE_STATES[action]}
        if result["status"] not in valid_states:
            raise ValueError("Invalid operation status")
        fields += ("status",)
    if "deleted_at" in result:
        if result["deleted_at"] is not None and not _aware_iso_date(result["deleted_at"]):
            raise ValueError("Invalid deletion timestamp")
        if action == "delete" and result["deleted_at"] is None:
            raise ValueError("Missing deletion timestamp")
        if action != "delete" and result["deleted_at"] is not None:
            raise ValueError("Unexpected deletion timestamp")
        fields += ("deleted_at",)
    return {key: result[key] for key in ("request_id", "license_id", "action", *fields)}


async def manage_tradehelper_license(
    client: ClientSession, token_file: Path | None, other_tokens: tuple[Path | None, ...], license_id: str,
    *,
    operation: dict | None = None, staff_id: str | None = None,
) -> dict:
    try:
        identifier = pairing_id(license_id)
        payload = None if operation is None else {**management_fields(operation), "actor_id": pairing_member_id(staff_id)}
        result = await call_tradehelper_site(
            client, token_file, other_tokens, f"{MANAGEMENT_URL}/{identifier}/management", payload=payload,
        )
        if not isinstance(result, dict) or result.get("license_id") != identifier:
            raise ValueError("Unexpected license response")
        return _management_view(result) if operation is None else _action_receipt(result, operation)
    except TradeHelperTransportError as exc:
        raise ManagementProblem(exc.status) from None
    except (KeyError, TypeError, ValueError):
        raise ManagementProblem() from None
