"""Settle only the old GOD membership and keep a receipt for financial exceptions."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import aiosqlite

from .db import Database
from .economy import EconomyService
from .giveaways import GiveawayService
from .outbox import OutboxService

if TYPE_CHECKING:
    from .majestic_departure_review import DepartureReview


async def _has_new_admission(connection: aiosqlite.Connection, review: DepartureReview) -> bool:
    cursor = await connection.execute(
        """SELECT EXISTS (
               SELECT 1 FROM applications a JOIN application_events e USING (application_id)
               WHERE a.applicant_user_id=:user AND e.to_status IN ('accepted_pending_role','accepted')
                   AND unixepoch(e.created_at)>=:decision
           ) OR EXISTS (
               SELECT 1 FROM family_member_observations o WHERE o.user_id=:user AND unixepoch(o.assigned_at)>=:decision
           ) OR EXISTS (
               SELECT 1 FROM member_return_memberships m WHERE m.guild_id=:guild AND m.user_id=:user
                   AND unixepoch(m.joined_at)>:joining
           ) OR EXISTS (
               SELECT 1 FROM member_return_cases c WHERE c.guild_id=:guild AND c.user_id=:user
                   AND unixepoch(c.current_joined_at)>:joining
           ) OR EXISTS (
               SELECT 1 FROM member_identity_transfer_claims t WHERE t.guild_id=:guild AND t.old_user_id=:user
                   AND t.confirmed_at>=:decision
           )""",
        {"user": review.user_id, "guild": review.guild_id, "decision": review.updated_at,
         "joining": review.discord_joined_at if review.discord_joined_at is not None else review.updated_at},
    )
    return bool((await cursor.fetchone())[0])


async def _balance_at_confirmation(
    connection: aiosqlite.Connection, table: str, user_id: int, cutoff: str,
) -> tuple[int, bool]:
    # Treat a posting in the same SQLite millisecond as newer. Its order relative
    # to the Discord read is unknown. A newer debit may have spent old points.
    cursor = await connection.execute(
        f"""SELECT COALESCE(SUM(CASE WHEN julianday(created_at)<julianday(?) THEN amount END),0) AS balance,
                   COALESCE(MAX(julianday(created_at) IS NULL
                       OR (amount<0 AND julianday(created_at)>=julianday(?))),0) AS ambiguous
            FROM {table} WHERE user_id=?""",
        (cutoff, cutoff, user_id),
    )
    balance, ambiguous = await cursor.fetchone()
    return int(balance), bool(ambiguous or balance < 0)


async def settle_departed_membership(
    database: Database, connection: aiosqlite.Connection, review: DepartureReview, checked_at: datetime,
) -> None:
    cursor = await connection.execute(
        """SELECT 1 FROM god_departure_accounting WHERE review_id=?
           UNION ALL SELECT 1 FROM god_departure_balance_resets WHERE review_id=? LIMIT 1""",
        (review.review_id, review.review_id),
    )
    if await cursor.fetchone() is not None:
        return

    has_new_admission = await _has_new_admission(connection, review)
    evidence_at = datetime.fromtimestamp(review.updated_at, UTC) if has_new_admission else checked_at
    cutoff = evidence_at.astimezone(UTC).isoformat()
    score, score_ambiguous = await _balance_at_confirmation(connection, "points_ledger", review.user_id, cutoff)
    wallet, wallet_ambiguous = await _balance_at_confirmation(connection, "wallet_ledger", review.user_id, cutoff)
    reason = (
        "new_membership" if has_new_admission
        else "unattributed_postings" if score_ambiguous or wallet_ambiguous
        else "confirmed"
    )
    await connection.execute(
        """INSERT INTO god_departure_accounting(review_id,revision,checked_at,recorded_at,cutoff,reason,score,wallet)
           VALUES (?,?,?,?,?,?,?,?)""",
        (review.review_id, review.revision, checked_at.isoformat(), datetime.now(UTC).isoformat(), cutoff, reason, score, wallet),
    )
    await connection.execute(
        """INSERT INTO god_departure_order_issues(review_id,order_id,amount)
           SELECT ?, order_id, total_cost FROM shop_orders
           WHERE user_id=? AND status='pending' AND julianday(created_at)<julianday(?)""",
        (review.review_id, review.user_id, cutoff),
    )
    if reason != "confirmed":
        return

    # The adjustment takes effect at the verified cutoff. Its actual processing
    # time is retained above so the activity epoch and the accounting trace agree.
    economy = EconomyService(database, clock=lambda: checked_at)
    for balance, adjust in ((score, economy.adjust_points), (wallet, economy.adjust_wallet)):
        if balance:
            await adjust(
                review.user_id, -balance, reason="family_departure_reset",
                idempotency_key=f"departure:{review.guild_id}:{review.review_id}",
                reference_type="family_departure_reset", minimum_balance=0, connection=connection,
            )
    await GiveawayService(database, OutboxService(database)).withdraw_for_role_loss(
        review.guild_id, review.user_id, connection=connection, lost_at=checked_at,
    )
    await connection.execute(
        """INSERT INTO god_departure_balance_resets(
               review_id,guild_id,user_id,score_before,wallet_before,confirmed_at
           ) VALUES (?,?,?,?,?,?)""",
        (review.review_id, review.guild_id, review.user_id, score, wallet, int(checked_at.timestamp())),
    )


async def departure_accounting_details(database: Database, review_id: int) -> dict | None:
    async with database.read_transaction() as connection:
        cursor = await connection.execute(
            """SELECT reason, score, wallet, unixepoch(checked_at) AS checked_at
               FROM god_departure_accounting WHERE review_id=?
               UNION ALL
               SELECT CASE WHEN (r.score_before>0 OR r.wallet_before>0) AND EXISTS (
                       SELECT 1 FROM applications a JOIN application_events e USING(application_id)
                       WHERE a.applicant_user_id=r.user_id AND e.to_status IN ('accepted_pending_role','accepted')
                           AND unixepoch(e.created_at) BETWEEN job.started_at AND r.confirmed_at
                   ) THEN 'historical_review' ELSE 'confirmed' END,
                   r.score_before,r.wallet_before,r.confirmed_at
               FROM god_departure_balance_resets r LEFT JOIN god_departure_balance_jobs job USING(review_id)
               WHERE r.review_id=?
               LIMIT 1""",
            (review_id, review_id),
        )
        receipt = await cursor.fetchone()
        if receipt is None:
            return None
        orders = await connection.execute_fetchall(
            """SELECT i.order_id, i.amount, o.status, unixepoch(coalesce(o.refunded_at,o.fulfilled_at)) AS confirmed_at
               FROM god_departure_order_issues i JOIN shop_orders o USING(order_id)
               WHERE i.review_id=? ORDER BY o.created_at, i.order_id""",
            (review_id,),
        )
        return {**dict(receipt), "orders": [dict(order) for order in orders]}
