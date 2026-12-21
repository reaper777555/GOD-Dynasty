from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

from .activity import SCORE_ACTIVITY_RESET_CTES
from .db import Database
from .economy import EconomyService, IdempotencyConflict
from .ranking_credits import _instant


_EVENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SOURCE_REFERENCE = "idempotency:miki_marathon"
_MAX_DELTA = 100_000
_EPOCH = "1970-01-01T00:00:00.000000+00:00"


def _source_timestamp(value: object) -> str | None:
    stamp = _instant(value)
    return stamp.isoformat(timespec="microseconds") if stamp is not None else None


def _reset_timestamp(milliseconds: int) -> str:
    return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=milliseconds)).isoformat(timespec="microseconds")


class MikiMarathonBridge:
    """Apply idempotent, source-scoped Miki marathon changes to GOD points."""

    def __init__(self, database: Database, economy: EconomyService) -> None:
        self._database = database
        self._economy = economy

    @staticmethod
    async def _source_balances(connection) -> dict[int, int]:
        # Source resets must include journal cancellations exactly once. A reset
        # starts a new epoch; old source records remain immutable history.
        await connection.create_function("miki_source_timestamp", 1, _source_timestamp, deterministic=True)
        await connection.create_function("miki_reset_timestamp", 1, _reset_timestamp, deterministic=True)
        rows = await (await connection.execute(SCORE_ACTIVITY_RESET_CTES + """
            , miki_global_reset AS (
                SELECT COALESCE(MAX(miki_source_timestamp(created_at)),?) epoch
                FROM miki_marathon_event_receipts
                WHERE CASE WHEN json_valid(result_json) THEN json_type(result_json,'$.reset_users')='integer' ELSE 0 END
            ), miki_user_reset AS (
                SELECT user_id,MAX(miki_source_timestamp(created_at)) epoch FROM points_ledger
                WHERE reference_type=? AND reason='miki_marathon_reset' AND amount<0 GROUP BY user_id
            )
            SELECT e.user_id,SUM(e.amount+CASE WHEN e.amount>0 AND c.amount BETWEEN -e.amount AND 0
                                             THEN c.amount ELSE 0 END) balance
            FROM points_ledger e CROSS JOIN family_activity_reset f CROSS JOIN miki_global_reset g
            LEFT JOIN user_activity_reset u ON u.user_id=e.user_id
            LEFT JOIN miki_user_reset m ON m.user_id=e.user_id
            LEFT JOIN points_ledger c ON c.user_id=e.user_id AND c.reference_type='idempotency:points_log_cancel'
                                     AND c.reference_id=e.entry_id
            WHERE e.reference_type=? AND e.reason<>'miki_marathon_reset'
              AND miki_source_timestamp(e.created_at)>MAX(g.epoch,COALESCE(m.epoch,?))
              AND miki_source_timestamp(e.created_at)>miki_reset_timestamp(MAX(f.reset_ms,COALESCE(u.reset_ms,0)))
            GROUP BY e.user_id
        """, (_EPOCH, _SOURCE_REFERENCE, _SOURCE_REFERENCE, _EPOCH))).fetchall()
        return {int(row['user_id']): int(row['balance']) for row in rows}

    async def apply_event(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        event = _validate_event(payload)
        encoded = json.dumps(event, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode("ascii")).hexdigest()

        async with self._database.transaction() as connection:
            prior = await (await connection.execute(
                "SELECT payload_digest, result_json FROM miki_marathon_event_receipts WHERE event_id=?",
                (event["event_id"],),
            )).fetchone()
            if prior is not None:
                if prior["payload_digest"] != digest:
                    raise IdempotencyConflict("event_id was already used with another payload")
                return json.loads(prior["result_json"])

            if event["kind"] == "reset":
                balances = {user: balance for user, balance in (await self._source_balances(connection)).items() if balance>0}
                for user_id, balance in sorted(balances.items()):
                    await self._economy.adjust_points(
                        user_id,
                        -balance,
                        reason="miki_marathon_reset",
                        idempotency_key=f"{event['event_id']}:{user_id}",
                        reference_type="miki_marathon",
                        reference_id=event["event_id"],
                        connection=connection,
                    )
                result = {"event_id": event["event_id"], "reset_users": len(balances)}
            else:
                user_id = event["user_id"]
                delta = event["delta"]
                current = (await self._source_balances(connection)).get(user_id, 0)
                if current + delta < 0:
                    raise ValueError("delta would make the Miki source balance negative")
                try:
                    entry = await self._economy.adjust_points(
                        user_id,
                        delta,
                        reason=f"miki_marathon:{event['reason']}",
                        idempotency_key=event["event_id"],
                        reference_type="miki_marathon",
                        reference_id=event["event_id"],
                        connection=connection,
                    )
                except IdempotencyConflict as exc:
                    raise ValueError("event_id conflicts with an existing points entry") from exc
                result = {
                    "event_id": event["event_id"],
                    "user_id": user_id,
                    "entry_id": entry.entry_id,
                    "amount": entry.amount,
                }

            await connection.execute(
                """INSERT INTO miki_marathon_event_receipts
                   (event_id, payload_digest, result_json, created_at)
                   VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))""",
                (event["event_id"], digest, json.dumps(result, sort_keys=True, separators=(",", ":"))),
            )
            return result


def _validate_event(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("event must be a JSON object")
    kind = payload.get("kind")
    required = {"event_id", "kind", "reason"} if kind == "reset" else {
        "event_id", "kind", "user_id", "delta", "reason",
    }
    if set(payload) != required:
        raise ValueError("event fields are invalid")
    event_id = payload.get("event_id")
    if not isinstance(event_id, str) or not _EVENT_ID.fullmatch(event_id):
        raise ValueError("event_id is invalid")
    if kind not in {"award", "adjust", "reset"}:
        raise ValueError("kind is invalid")
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 160:
        raise ValueError("reason is invalid")
    event: dict[str, Any] = {"event_id": event_id, "kind": kind, "reason": reason.strip()}
    if kind == "reset":
        return event
    user_id = payload.get("user_id")
    delta = payload.get("delta")
    if isinstance(user_id, bool) or not isinstance(user_id, int) or not 0 < user_id < 2**63:
        raise ValueError("user_id is invalid")
    if isinstance(delta, bool) or not isinstance(delta, int) or delta == 0 or abs(delta) > _MAX_DELTA:
        raise ValueError("delta is invalid")
    if kind == "award" and delta <= 0:
        raise ValueError("award delta must be positive")
    event.update(user_id=user_id, delta=delta)
    return event
