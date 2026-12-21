"""Read-only history of positive score and spendable-wallet ledger entries.

The two ledgers remain separate: daily accrual can mirror the same activity in
both, so this view deliberately provides no combined points total.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .db import Database
from .points_cancellations import credit_cancellation_states


_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_LEDGERS = {"score": "points_ledger", "wallet": "wallet_ledger"}


def _calendar_date(raw: str) -> date:
    if not _ISO_DATE.fullmatch(raw):
        raise ValueError("Укажите дату в формате ГГГГ-ММ-ДД.")
    try:
        return date.fromisoformat(raw)
    except ValueError as error:
        raise ValueError("Указана несуществующая дата.") from error


def _date_bound(raw: str, timezone: str, *, end: bool) -> str | None:
    if not raw:
        return None
    try:
        day = _calendar_date(raw)
        if end:
            day += timedelta(days=1)
        return datetime.combine(day, time(), ZoneInfo(timezone)).astimezone(UTC).isoformat(timespec="microseconds")
    except (OverflowError, ValueError) as error:
        raise ValueError("Дата выходит за поддерживаемый диапазон.") from error


def _timestamp(value: str) -> str | None:
    # SQLite date functions round to milliseconds, losing valid entries just
    # before a date boundary. Normalize offsets while preserving microseconds.
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat(timespec="microseconds")
    except (ValueError, TypeError, OverflowError):
        return None


def _cursor(raw: str, fingerprint: str) -> tuple[str | None, str, str] | None:
    if not raw:
        return None
    try:
        if len(raw) > 4096 or not re.fullmatch(r"[A-Za-z0-9_-]+", raw):
            raise ValueError
        data = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True))
        if not isinstance(data, dict) or set(data) != {"v", "f", "t", "l", "i"}:
            raise ValueError
        timestamp = data["t"]
        if (type(data["v"]) is not int or data["v"] != 1 or data["f"] != fingerprint or data["l"] not in _LEDGERS
                or not isinstance(data["i"], str) or not data["i"]
                or (timestamp is not None and (not isinstance(timestamp, str) or _timestamp(timestamp) != timestamp))):
            raise ValueError
        return timestamp, data["l"], data["i"]
    except (ValueError, TypeError, KeyError, UnicodeError) as error:
        raise ValueError("Некорректная страница журнала. Начните просмотр заново.") from error


def _next_cursor(row: Any, fingerprint: str) -> str:
    data = {"v": 1, "f": fingerprint, "t": row["sort_at"], "l": row["ledger"], "i": row["entry_id"]}
    return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")


def _reason(reason: str, reference_type: str, reference_id: str) -> tuple[str, str, str | None]:
    if reason == "daily_activity" and reference_type in {"activity_daily", "activity_live", "idempotency:activity_live"}:
        raw_day = reference_id if reference_type == "activity_daily" else (
            reference_id[:10] if len(reference_id) > 10 and reference_id[10] == ":" else ""
        )
        try:
            activity_day = _calendar_date(raw_day).isoformat()
        except ValueError:
            activity_day = None
        label = "Автоматическое начисление активности"
        if activity_day:
            label += f" за {activity_day}"
        return label, "automatic", activity_day
    if reference_type in {"staff_adjustment", "idempotency:staff_adjustment"}:
        human_reason = reason.removeprefix("staff_adjustment:")
        adjustment, separator, detail = human_reason.partition(":")
        if reason.startswith("staff_adjustment:") and separator and adjustment in {"grant", "deduct", "fine"}:
            human_reason = detail
        return f"Ручное начисление: {human_reason}", "manual", None
    known = {
        "raffle_prize": "Приз еженедельного розыгрыша",
        "giveaway_prize": "Приз розыгрыша",
        "god_marathon": "Награда GOD Марафона",
    }
    if reason in known:
        return known[reason], "automatic", None
    if reason.startswith("shop_refund:"):
        return f"Возврат баллов за бонус: {reason.partition(':')[2]}", "other", None
    if reason.startswith("miki_marathon:"):
        return f"Марафон Miki: {reason.partition(':')[2]}", "other", None
    return reason, "other", None


async def points_log_page(
    database: Database, *, guild_id: int, timezone: str, params: Mapping[str, str],
) -> dict[str, Any]:
    """SELECT-only snapshot with literal Unicode search and stable keyset pages."""
    ledger = params.get("ledger", "all")
    query = params.get("q", "").strip().casefold()
    limit_text = params.get("limit", "50")
    date_from, date_to = params.get("date_from", ""), params.get("date_to", "")
    if ledger not in {"all", *_LEDGERS}:
        raise ValueError("Выберите рейтинг, доступные баллы или оба счёта.")
    if len(query) > 200:
        raise ValueError("Поисковый запрос слишком длинный.")
    if not re.fullmatch(r"[0-9]{1,3}", limit_text) or not 1 <= int(limit_text) <= 100:
        raise ValueError("Размер страницы должен быть от 1 до 100.")
    limit = int(limit_text)
    lower, upper = _date_bound(date_from, timezone, end=False), _date_bound(date_to, timezone, end=True)
    if date_from and date_to and date_from > date_to:
        raise ValueError("Начальная дата должна быть не позже конечной.")
    fingerprint = hashlib.sha256(json.dumps(
        [guild_id, timezone, ledger, query, date_from, date_to], ensure_ascii=True,
    ).encode()).hexdigest()
    cursor = _cursor(params.get("cursor", ""), fingerprint)
    selected = _LEDGERS if ledger == "all" else {ledger: _LEDGERS[ledger]}
    union = " UNION ALL ".join(
        f"SELECT entry_id, '{name}' AS ledger, user_id, amount, created_at, reason, reference_type, reference_id "
        f"FROM {table} WHERE amount > 0" for name, table in selected.items()
    )
    filters: list[str] = []
    arguments: list[Any] = [guild_id]
    if lower:
        filters.append("sort_at >= ?")
        arguments.append(lower)
    if upper:
        filters.append("sort_at < ?")
        arguments.append(upper)
    if query:
        # instr treats %, _, quotes and backslashes as literal characters.
        filters.append("(" + " OR ".join(
            f"instr(points_log_casefold(coalesce({column}, '')), ?) > 0"
            for column in ("player_name", "discord_name", "observed_name", "CAST(user_id AS TEXT)", "static_id")
        ) + ")")
        arguments.extend([query] * 5)
    if cursor:
        timestamp, cursor_ledger, entry_id = cursor
        tie = "(ledger < ? OR (ledger = ? AND entry_id < ?))"
        if timestamp is None:
            filters.append(f"(sort_at IS NULL AND {tie})")
        else:
            filters.append(f"(sort_at IS NULL OR sort_at < ? OR (sort_at = ? AND {tie}))")
            arguments.extend((timestamp, timestamp))
        arguments.extend((cursor_ledger, cursor_ledger, entry_id))
    where = " WHERE " + " AND ".join(filters) if filters else ""
    sql = f"""WITH entries AS ({union}), enriched AS (
        SELECT e.*, nullif(i.display_name, '') AS player_name, i.static_id,
               coalesce(nullif(p.display_name, ''), nullif(o.display_name, '')) AS discord_name,
               o.display_name AS observed_name, points_log_timestamp(e.created_at) AS sort_at
        FROM entries e
        LEFT JOIN member_identities i ON i.guild_id=? AND i.user_id=e.user_id AND i.proof<>'submitted'
        LEFT JOIN member_profiles p ON p.user_id=CAST(e.user_id AS TEXT)
        LEFT JOIN family_member_observations o ON o.user_id=e.user_id
    ) SELECT * FROM enriched{where}
      ORDER BY sort_at DESC, ledger DESC, entry_id DESC LIMIT ?"""
    async with database.transaction(immediate=False) as connection:
        await connection.create_function("points_log_casefold", 1, lambda value: str(value).casefold(), deterministic=True)
        await connection.create_function("points_log_timestamp", 1, _timestamp, deterministic=True)
        async with connection.execute(sql, (*arguments, limit + 1)) as result:
            fetched = await result.fetchall()
        cancellation_states = {}
        for selected_ledger in selected:
            cancellation_states[selected_ledger] = await credit_cancellation_states(
                connection, selected_ledger, [row["entry_id"] for row in fetched[:limit] if row["ledger"] == selected_ledger],
            )
    rows = []
    for row in fetched[:limit]:
        label, source, activity_day = _reason(row["reason"], row["reference_type"], row["reference_id"])
        state = cancellation_states[row["ledger"]][row["entry_id"]]
        rows.append({"entry_id": row["entry_id"], "ledger": row["ledger"], "user_id": str(row["user_id"]),
                     "player_name": row["player_name"], "discord_name": row["discord_name"], "static_id": row["static_id"],
                     "amount": row["amount"], "created_at": row["sort_at"] or row["created_at"], "reason": row["reason"],
                     "reason_label": label, "source": source, "activity_date": activity_day,
                     "can_cancel": state["can_cancel"], "cancel_blocked_reason": state["cancel_blocked_reason"],
                     "cancellation": state["cancellation"]})
    has_more = len(fetched) > limit
    return {"timezone": timezone, "rows": rows, "pagination": {
        "limit": limit, "has_more": has_more,
        "next_cursor": _next_cursor(fetched[limit - 1], fingerprint) if has_more else None,
    }}
