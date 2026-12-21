"""Append-only reversal of one positive ledger entry, with shared read metadata."""
from __future__ import annotations

import json
from typing import Any

from .activity import _activity_reset_ctes
from .db import Database
from .economy import EconomyError, EconomyService, InsufficientBalance
from .miki_marathon_bridge import MikiMarathonBridge, _source_timestamp


_TABLES = {"score": "points_ledger", "wallet": "wallet_ledger"}
_CANCEL_REFERENCE = "idempotency:points_log_cancel"
_REASON_PREFIX = "staff_credit_cancel:"
_EPOCH_MS = "CAST(ROUND((julianday({value}) - 2440587.5) * 86400000) AS INTEGER)"


class CreditCancellationError(EconomyError):
    pass


class CreditNotFound(CreditCancellationError):
    pass


def _validate(ledger: str, entry_id: str, reason: str) -> str:
    if ledger not in _TABLES:
        raise ValueError("Выберите рейтинг или доступные баллы.")
    if not isinstance(entry_id, str) or not entry_id.strip() or len(entry_id) > 128:
        raise ValueError("Некорректная запись журнала.")
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 300:
        raise ValueError("Укажите причину отмены от 1 до 300 символов.")
    return reason.strip()


async def credit_cancellation_states(connection: Any, ledger: str, entry_ids: list[str]) -> dict[str, dict[str, Any]]:
    """One read-only batch per ledger; the mutation uses the same eligibility."""
    if ledger not in _TABLES:
        raise ValueError("Unknown ledger")
    if not entry_ids:
        return {}
    table = _TABLES[ledger]
    original_ms = _EPOCH_MS.format(value="o.created_at")
    await connection.create_function("cancellation_source_timestamp", 1, _source_timestamp, deterministic=True)
    sql = _activity_reset_ctes(ledger) + f""",
    selected AS (SELECT * FROM {table} WHERE entry_id IN (SELECT value FROM json_each(:ids))),
    balances AS (
        SELECT user_id, SUM(amount) AS balance FROM {table}
        WHERE user_id IN (SELECT user_id FROM selected) GROUP BY user_id
    ), miki_personal_reset AS (
        SELECT user_id, MAX(cancellation_source_timestamp(created_at)) AS reset_at FROM points_ledger
        WHERE reference_type='idempotency:miki_marathon' AND reason='miki_marathon_reset' AND amount<0
          AND user_id IN (SELECT user_id FROM selected) GROUP BY user_id
    ), miki_global_reset AS (
        SELECT COALESCE(MAX(cancellation_source_timestamp(created_at)),'') AS reset_at FROM miki_marathon_event_receipts
        WHERE CASE WHEN json_valid(result_json) THEN json_type(result_json,'$.reset_users')='integer' ELSE 0 END
    )
    SELECT o.*, COALESCE(b.balance,0) AS balance, {original_ms} AS original_ms,
           cancellation_source_timestamp(o.created_at) AS original_source_at,
           MAX(f.reset_ms,COALESCE(p.reset_ms,0)) AS reset_ms,
           MAX(mg.reset_at,COALESCE(mp.reset_at,'')) AS source_reset_at,
           c.entry_id AS cancellation_entry_id, c.created_at AS cancellation_created_at, c.reason AS cancellation_reason
    FROM selected o CROSS JOIN family_activity_reset f CROSS JOIN miki_global_reset mg
    LEFT JOIN user_activity_reset p ON p.user_id=o.user_id
    LEFT JOIN balances b ON b.user_id=o.user_id
    LEFT JOIN miki_personal_reset mp ON mp.user_id=o.user_id
    LEFT JOIN {table} c ON c.user_id=o.user_id AND c.reference_type=:cancel_reference
                         AND c.reference_id=o.entry_id AND c.amount<0
    """
    async with connection.execute(sql, {"ids": json.dumps(entry_ids), "cancel_reference": _CANCEL_REFERENCE}) as cursor:
        fetched = await cursor.fetchall()
    miki_balances = await MikiMarathonBridge._source_balances(connection) if ledger == "score" and any(
        row["reference_type"] == "idempotency:miki_marathon" and row["amount"] > 0 for row in fetched
    ) else {}
    states = {}
    for row in fetched:
        cancellation = None
        if row["cancellation_entry_id"] is not None:
            cancellation = {"entry_id": row["cancellation_entry_id"], "created_at": row["cancellation_created_at"],
                            "reason": str(row["cancellation_reason"]).removeprefix(_REASON_PREFIX)}
        blocked = None
        if row["amount"] <= 0:
            blocked = "Отменять можно только положительное начисление."
        elif cancellation:
            blocked = "Это начисление уже отменено."
        elif row["original_ms"] is None or (row["reference_type"] == "idempotency:miki_marathon" and row["original_source_at"] is None):
            blocked = "Невозможно подтвердить дату начисления для безопасной отмены."
        elif row["reset_ms"] > 0 and row["original_ms"] <= row["reset_ms"]:
            blocked = "Сброс баллов уже учёл это начисление. Повторное списание невозможно."
        elif (row["reference_type"] == "idempotency:miki_marathon" and row["source_reset_at"]
              and row["original_source_at"] <= row["source_reset_at"]):
            blocked = "Сброс марафона уже учёл это начисление. Повторное списание невозможно."
        elif (ledger == "score" and row["reference_type"] == "idempotency:miki_marathon"
              and miki_balances.get(int(row["user_id"]), 0) < row["amount"]):
            blocked = "Часть начисления марафона уже скорректирована; полная отмена недоступна."
        elif row["balance"] < row["amount"]:
            blocked = "Недостаточно баллов для полной отмены начисления."
        states[row["entry_id"]] = {"original": dict(row), "balance": row["balance"],
                                    "can_cancel": blocked is None, "cancel_blocked_reason": blocked,
                                    "cancellation": cancellation}
    return states


async def cancel_credit(
    database: Database, economy: EconomyService, *, ledger: str, entry_id: str, reason: str,
    connection: Any | None = None,
) -> dict[str, Any]:
    reason = _validate(ledger, entry_id, reason)
    if connection is None:
        async with database.transaction() as owned:
            return await cancel_credit(database, economy, ledger=ledger, entry_id=entry_id, reason=reason, connection=owned)
    state = (await credit_cancellation_states(connection, ledger, [entry_id])).get(entry_id)
    if state is None:
        raise CreditNotFound("Начисление не найдено.")
    if not state["can_cancel"]:
        raise CreditCancellationError(state["cancel_blocked_reason"])
    original = state["original"]
    adjust = economy.adjust_points if ledger == "score" else economy.adjust_wallet
    try:
        entry = await adjust(
            original["user_id"], -original["amount"], reason=_REASON_PREFIX + reason,
            reference_type="points_log_cancel", idempotency_key=entry_id,
            minimum_balance=0, connection=connection,
        )
    except InsufficientBalance as error:
        raise CreditCancellationError("Недостаточно баллов для полной отмены начисления.") from error
    return {"entry_id": entry.entry_id, "original_entry_id": entry_id, "ledger": ledger, "user_id": str(original["user_id"]),
            "amount": entry.amount, "created_at": entry.created_at, "reason": reason,
            "balance": state["balance"] + entry.amount}
