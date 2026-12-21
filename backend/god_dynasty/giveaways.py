"""Schedule Discord opt-in giveaways and commit a single award per draw."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import re
import sqlite3
from secrets import choice
from uuid import uuid4

from aiosqlite import Connection, Row

from .db import Database
from .discord_access import record_access_change
from .economy import EconomyService
from .giveaway_role_losses import GiveawayRoleLossJournal, GiveawayRoleLossJournalError
from .outbox import (
    GIVEAWAY_DRAWN_TOPIC,
    GIVEAWAY_ITEM_AWARDED_TOPIC,
    GIVEAWAY_PUBLISH_TOPIC,
    OutboxService,
)


class GiveawayError(RuntimeError):
    """An expected giveaway operation failure."""


class GiveawayValidationError(GiveawayError):
    pass


class GiveawayNotFound(GiveawayError):
    pass


class GiveawayClosed(GiveawayError):
    pass


class GiveawayAccessDenied(GiveawayError):
    pass


class GiveawayConflict(GiveawayError):
    pass


class GiveawayPrizeUnavailable(GiveawayError):
    pass


class GiveawayRoleLossUnavailable(GiveawayError):
    pass


@dataclass(frozen=True, slots=True)
class GiveawayWinner:
    user_id: int
    position: int
    fulfilled_at: str | None
    fulfilled_by: int | None


@dataclass(frozen=True, slots=True)
class Giveaway:
    giveaway_id: str
    guild_id: int
    channel_id: int
    created_by: int
    prize_title: str
    prize_points: int | None
    shop_item_id: str | None
    shop_item_name: str | None
    draw_at: str
    created_at: str
    status: str
    discord_message_id: int | None
    result_message_id: int | None
    winner_user_id: int | None
    drawn_at: str | None
    participant_count: int
    eligible_count: int | None
    fulfillment_channel_id: int | None
    fulfillment_message_id: int | None
    fulfilled_at: str | None
    fulfilled_by: int | None
    prize_kind: str = "points"
    prize_description: str = ""
    winner_limit: int = 1
    winners: tuple[GiveawayWinner, ...] = ()
    joined: bool | None = None


_SELECT_FIELDS = """
    SELECT giveaway.*,
           (SELECT COUNT(*) FROM god_giveaway_entries entry
            WHERE entry.giveaway_id = giveaway.giveaway_id AND entry.withdrawn_at IS NULL) AS participant_count,
           (SELECT json_group_array(json_object('user_id', user_id, 'position', position,
                                               'fulfilled_at', fulfilled_at, 'fulfilled_by', fulfilled_by))
            FROM (SELECT * FROM god_giveaway_winners winner
                  WHERE winner.giveaway_id = giveaway.giveaway_id ORDER BY winner.position)) AS winners_json
"""
_SELECT = _SELECT_FIELDS + " FROM god_giveaways giveaway"
_SHOP_ITEM_ID = re.compile(r"[a-zA-Z0-9_.-]{1,64}\Z")
_ROLE_LOSS_STORAGE_ERRORS = (GiveawayRoleLossJournalError, OSError, sqlite3.Error)
_EVENTS = {
    GIVEAWAY_PUBLISH_TOPIC: "publish",
    GIVEAWAY_DRAWN_TOPIC: "drawn",
    GIVEAWAY_ITEM_AWARDED_TOPIC: "item-awarded",
}


def _timestamp(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise GiveawayValidationError("Укажите дату и время с часовым поясом.")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _validate_discord_ids(*values: int) -> None:
    if any(type(value) is not int or not 0 < value < 2**63 for value in values):
        raise GiveawayValidationError("Некорректный Discord ID.")


def _giveaway(row: Row) -> Giveaway:
    columns = set(row.keys())
    values = {field: row[field] for field in Giveaway.__dataclass_fields__.keys() & columns}
    values["winners"] = tuple(GiveawayWinner(**winner) for winner in json.loads(row["winners_json"]))
    if "joined" in values:
        values["joined"] = bool(values["joined"])
    return Giveaway(**values)


class GiveawayService:
    def __init__(
        self,
        database: Database,
        outbox: OutboxService,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        chooser: Callable[[Sequence[int]], int] = choice,
    ) -> None:
        self.database = database
        self.outbox = outbox
        self.economy = EconomyService(database)
        self.role_losses = GiveawayRoleLossJournal(database.path)
        self._clock = clock
        self._chooser = chooser

    @staticmethod
    async def _row(connection: Connection, giveaway_id: str, guild_id: int) -> Row:
        row = await (await connection.execute(
            _SELECT + " WHERE giveaway.giveaway_id = ? AND giveaway.guild_id = ?", (giveaway_id, guild_id),
        )).fetchone()
        if row is None:
            raise GiveawayNotFound("Розыгрыш не найден.")
        return row

    async def _enqueue(self, connection: Connection, giveaway_id: str, topic: str) -> None:
        await self.outbox.enqueue(
            topic, "giveaway", giveaway_id, {"giveaway_id": giveaway_id},
            dedupe_key=f"giveaway:{giveaway_id}:{_EVENTS[topic]}", connection=connection,
        )

    async def create(
        self,
        *,
        guild_id: int,
        channel_id: int,
        prize_title: str,
        draw_at: datetime,
        created_by: int,
        idempotency_key: str,
        prize_points: int | None = None,
        shop_item_id: str | None = None,
        prize_kind: str | None = None,
        prize_description: str = "",
        winner_limit: int = 1,
        connection: Connection | None = None,
    ) -> Giveaway:
        _validate_discord_ids(guild_id, channel_id, created_by)
        prize_title = prize_title.strip() if isinstance(prize_title, str) else ""
        if not 1 <= len(prize_title) <= 120:
            raise GiveawayValidationError("Укажите название приза длиной до 120 символов.")
        if not isinstance(prize_description, str) or len(prize_description.strip()) > 500:
            raise GiveawayValidationError("Описание приза должно содержать до 500 символов.")
        prize_description = prize_description.strip()
        if type(winner_limit) is not int or not 1 <= winner_limit <= 100:
            raise GiveawayValidationError("Укажите от 1 до 100 победителей.")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 128:
            raise GiveawayValidationError("Некорректный ключ создания розыгрыша.")
        if prize_kind is None:
            prize_kind = "shop" if shop_item_id is not None else "points"
        if (
            prize_kind not in ("points", "shop", "manual")
            or (prize_kind == "points") != (prize_points is not None)
            or (prize_kind == "shop") != (shop_item_id is not None)
        ):
            raise GiveawayValidationError("Выберите один тип приза: баллы, бонус из каталога или свой приз.")
        if prize_points is not None and (type(prize_points) is not int or not 1 <= prize_points <= 1_000_000):
            raise GiveawayValidationError("Укажите от 1 до 1 000 000 баллов.")
        if shop_item_id is not None and (not isinstance(shop_item_id, str) or not _SHOP_ITEM_ID.fullmatch(shop_item_id)):
            raise GiveawayValidationError("Некорректный код бонуса.")
        draw_time = _timestamp(draw_at)
        if connection is None:
            async with self.database.transaction() as owned:
                return await self.create(
                    guild_id=guild_id, channel_id=channel_id, prize_title=prize_title, draw_at=draw_at,
                    created_by=created_by, idempotency_key=idempotency_key, prize_points=prize_points,
                    shop_item_id=shop_item_id, prize_kind=prize_kind, prize_description=prize_description,
                    winner_limit=winner_limit, connection=owned,
                )
        previous = await (await connection.execute(
            _SELECT + " WHERE giveaway.guild_id = ? AND giveaway.created_by = ? AND giveaway.idempotency_key = ?",
            (guild_id, created_by, idempotency_key),
        )).fetchone()
        if previous is not None:
            actual = tuple(previous[field] for field in (
                "channel_id", "prize_title", "draw_at", "prize_points", "shop_item_id",
                "prize_kind", "prize_description", "winner_limit",
            ))
            if actual != (channel_id, prize_title, draw_time, prize_points, shop_item_id,
                          prize_kind, prize_description, winner_limit):
                raise GiveawayConflict("Этот запрос уже использован для другого розыгрыша.")
            return _giveaway(previous)

        now = _timestamp(self._clock())
        if draw_time <= now:
            raise GiveawayValidationError("Розыгрыш должен состояться в будущем.")
        giveaway_id = uuid4().hex
        shop_item_name, stock_reserved = None, 0
        if shop_item_id is not None:
            item = await self.economy.get_shop_item(shop_item_id, connection=connection)
            if item is None or not item.active or (item.stock is not None and item.stock < winner_limit):
                raise GiveawayPrizeUnavailable("В каталоге не хватает этого бонуса на указанное число победителей.")
            shop_item_name = item.name
            stock_reserved = winner_limit if item.stock is not None else 0
            if stock_reserved:
                await connection.execute(
                    "UPDATE shop_items SET stock = stock - ?, updated_at = ? WHERE item_id = ?",
                    (stock_reserved, now, shop_item_id),
                )
        await connection.execute(
            """
            INSERT INTO god_giveaways(giveaway_id, guild_id, channel_id, created_by, idempotency_key,
                prize_title, prize_description, prize_kind, prize_points, shop_item_id, shop_item_name,
                winner_limit, stock_reserved, draw_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (giveaway_id, guild_id, channel_id, created_by, idempotency_key, prize_title,
             prize_description, prize_kind, prize_points, shop_item_id, shop_item_name,
             winner_limit, stock_reserved, draw_time, now),
        )
        await self._enqueue(connection, giveaway_id, GIVEAWAY_PUBLISH_TOPIC)
        return _giveaway(await self._row(connection, giveaway_id, guild_id))

    async def get(self, giveaway_id: str, *, guild_id: int) -> Giveaway | None:
        row = await self.database.fetchone(
            _SELECT + " WHERE giveaway.giveaway_id = ? AND giveaway.guild_id = ?", (giveaway_id, guild_id),
        )
        return None if row is None else _giveaway(row)

    async def list(self, guild_id: int, *, limit: int = 100) -> list[Giveaway]:
        rows = await self.database.fetchall(
            _SELECT + """ WHERE giveaway.guild_id = ?
                ORDER BY (giveaway.status = 'open') DESC,
                    CASE WHEN giveaway.status = 'open' THEN giveaway.draw_at END,
                    giveaway.created_at DESC, giveaway.giveaway_id DESC
                LIMIT ?
            """, (guild_id, max(1, min(limit, 250))),
        )
        return [_giveaway(row) for row in rows]

    async def list_member(
        self, guild_id: int, user_id: int, *, visible_channel_ids: Collection[int] = (), limit: int = 50,
    ) -> list[Giveaway]:
        now = _timestamp(self._clock())
        rows = await self.database.fetchall(
            _SELECT_FIELDS + """,
            EXISTS (SELECT 1 FROM god_giveaway_entries entry
                    WHERE entry.giveaway_id = giveaway.giveaway_id AND entry.user_id = ?
                      AND entry.withdrawn_at IS NULL) AS joined
            FROM god_giveaways giveaway
            WHERE giveaway.guild_id = ? AND giveaway.discord_message_id IS NOT NULL
              AND ((giveaway.status = 'open' AND giveaway.draw_at > ?
                    AND giveaway.channel_id IN (SELECT value FROM json_each(?)))
                   OR ((giveaway.status != 'open' OR giveaway.draw_at <= ?)
                       AND EXISTS (SELECT 1 FROM god_giveaway_entries entry
                                   WHERE entry.giveaway_id = giveaway.giveaway_id AND entry.user_id = ?)))
            ORDER BY (giveaway.status = 'open') DESC,
                CASE WHEN giveaway.status = 'open' THEN giveaway.draw_at END,
                giveaway.created_at DESC, giveaway.giveaway_id DESC
            LIMIT ?
            """, (user_id, guild_id, now, json.dumps(list(visible_channel_ids)),
                   now, user_id, max(1, min(limit, 250))),
        )
        return [_giveaway(row) for row in rows]

    async def open_channel_ids(self, guild_id: int) -> set[int]:
        rows = await self.database.fetchall(
            """
            SELECT DISTINCT channel_id FROM god_giveaways
            WHERE guild_id = ? AND status = 'open' AND draw_at > ? AND discord_message_id IS NOT NULL
            """, (guild_id, _timestamp(self._clock())),
        )
        return {row["channel_id"] for row in rows}

    async def due(self, guild_id: int, *, limit: int = 25) -> list[Giveaway]:
        rows = await self.database.fetchall(
            _SELECT + """ WHERE giveaway.guild_id = ? AND giveaway.status = 'open' AND giveaway.draw_at <= ?
                ORDER BY giveaway.draw_at, giveaway.giveaway_id LIMIT ?
            """, (guild_id, _timestamp(self._clock()), max(1, min(limit, 100))),
        )
        return [_giveaway(row) for row in rows]

    async def entrant_user_ids(self, giveaway_id: str, *, guild_id: int) -> list[int]:
        rows = await self.database.fetchall(
            """
            SELECT entry.user_id FROM god_giveaway_entries entry JOIN god_giveaways giveaway USING (giveaway_id)
            WHERE entry.giveaway_id = ? AND giveaway.guild_id = ? AND entry.withdrawn_at IS NULL
            ORDER BY entry.user_id
            """, (giveaway_id, guild_id),
        )
        return [row["user_id"] for row in rows]

    async def open_entrant_user_ids(self, guild_id: int) -> list[int]:
        rows = await self.database.fetchall(
            """
            SELECT DISTINCT entry.user_id FROM god_giveaway_entries entry JOIN god_giveaways giveaway USING (giveaway_id)
            WHERE giveaway.guild_id = ? AND giveaway.status = 'open' AND entry.withdrawn_at IS NULL
            ORDER BY entry.user_id
            """, (guild_id,),
        )
        return [row["user_id"] for row in rows]

    async def role_loss_watermark(self) -> int:
        try:
            return await self.role_losses.watermark()
        except _ROLE_LOSS_STORAGE_ERRORS as error:
            raise GiveawayRoleLossUnavailable("Не удалось проверить изменения роли FQ.") from error

    async def queue_role_loss(self, guild_id: int, user_id: int, lost_at: datetime, event_id: str) -> None:
        _validate_discord_ids(guild_id, user_id)
        lost_time = _timestamp(lost_at)
        try:
            await self.role_losses.record(guild_id, user_id, lost_time, event_id)
        except _ROLE_LOSS_STORAGE_ERRORS as error:
            raise GiveawayRoleLossUnavailable("Не удалось сохранить изменение роли FQ.") from error

    async def replay_role_losses(self, guild_id: int, *, limit: int = 64) -> int:
        _validate_discord_ids(guild_id)
        try:
            events = await self.role_losses.pending(guild_id, max(1, min(limit, 256)))
        except _ROLE_LOSS_STORAGE_ERRORS as error:
            raise GiveawayRoleLossUnavailable("Не удалось получить изменения роли FQ.") from error
        if not events:
            return 0
        async with self.database.transaction() as connection:
            await self._apply_role_loss_events(connection, guild_id, events)
        try:
            await self.role_losses.acknowledge([event_id for _, event_id, _, _ in events])
        except _ROLE_LOSS_STORAGE_ERRORS as error:
            raise GiveawayRoleLossUnavailable("Не удалось подтвердить обработку изменений роли FQ.") from error
        return len(events)

    async def _apply_role_loss_events(
        self, connection: Connection, guild_id: int, events: Sequence[tuple[int, str, int, str] | Row],
    ) -> None:
        for _, event_id, user_id, lost_at in events:
            receipt = await connection.execute(
                """INSERT INTO god_giveaway_role_loss_receipts(event_id, guild_id, user_id, lost_at)
                   VALUES (?, ?, ?, ?) ON CONFLICT(event_id) DO NOTHING""",
                (event_id, guild_id, user_id, lost_at),
            )
            if receipt.rowcount != 1:
                prior = await (await connection.execute(
                    "SELECT guild_id, user_id, lost_at FROM god_giveaway_role_loss_receipts WHERE event_id = ?", (event_id,),
                )).fetchone()
                if prior is None or tuple(prior) != (guild_id, user_id, lost_at):
                    raise GiveawayRoleLossUnavailable("Сведения об изменении роли FQ расходятся.")
                continue
            try:
                lost_time = datetime.fromisoformat(lost_at)
            except ValueError as error:
                raise GiveawayRoleLossUnavailable("Время изменения роли FQ недоступно.") from error
            await self.withdraw_for_role_loss(guild_id, user_id, lost_at=lost_time, connection=connection)
            await record_access_change(self.database, guild_id, user_id, connection=connection)

    async def _apply_pending_role_losses(
        self, connection: Connection, guild_id: int, expected_watermark: int | None, *,
        user_id: int | None = None, giveaway_id: str | None = None,
    ) -> None:
        if user_id is not None:
            scope, target = "loss.user_id = ?", user_id
        else:
            scope, target = """EXISTS (SELECT 1 FROM god_giveaway_entries AS entry
                WHERE entry.giveaway_id = ? AND entry.user_id = loss.user_id AND entry.withdrawn_at IS NULL)""", giveaway_id
        try:
            await self.role_losses.attach(connection)
            events = await connection.execute_fetchall(
                f"""SELECT loss.sequence, loss.event_id, loss.user_id, loss.lost_at
                    FROM giveaway_role_losses.events AS loss
                    WHERE loss.guild_id = ? AND {scope} ORDER BY loss.sequence""",
                (guild_id, target),
            )
        except _ROLE_LOSS_STORAGE_ERRORS as error:
            raise GiveawayRoleLossUnavailable("Не удалось проверить изменения роли FQ.") from error
        if events and (expected_watermark is None or any(event[0] > expected_watermark for event in events)):
            raise GiveawayConflict("Роль FQ изменилась. Повторите попытку после проверки Discord.")
        if events and user_id is not None:
            now = _timestamp(self._clock())
            if any(event["lost_at"] > now for event in events):
                raise GiveawayConflict("Изменение роли FQ ещё сверяется. Повторите запись позже.")
        await self._apply_role_loss_events(connection, guild_id, events)

    async def join(
        self, giveaway_id: str, *, guild_id: int, channel_id: int, message_id: int, user_id: int, eligible: bool,
        expected_access_version: tuple[int, int] | None = None, expected_loss_watermark: int | None = None,
        member_joined_at: datetime | None = None,
    ) -> bool:
        _validate_discord_ids(guild_id, channel_id, message_id, user_id)
        return await self._join(
            giveaway_id, guild_id, channel_id, message_id, user_id, eligible,
            expected_access_version, expected_loss_watermark, member_joined_at,
        )

    async def join_web(
        self, giveaway_id: str, *, guild_id: int, channel_id: int, user_id: int, eligible: bool,
        expected_access_version: tuple[int, int] | None = None, expected_loss_watermark: int | None = None,
        member_joined_at: datetime | None = None,
        connection: Connection | None = None,
    ) -> bool:
        _validate_discord_ids(guild_id, channel_id, user_id)
        return await self._join(
            giveaway_id, guild_id, channel_id, None, user_id, eligible,
            expected_access_version, expected_loss_watermark, member_joined_at, connection,
        )

    async def _join(
        self, giveaway_id: str, guild_id: int, channel_id: int, message_id: int | None,
        user_id: int, eligible: bool, expected_access_version: tuple[int, int] | None,
        expected_loss_watermark: int | None, member_joined_at: datetime | None,
        connection: Connection | None = None,
    ) -> bool:
        if eligible is not True:
            raise GiveawayAccessDenied("Участвовать могут только участники семьи GOD.")
        if connection is None:
            async with self.database.transaction() as owned:
                return await self._join(
                    giveaway_id, guild_id, channel_id, message_id, user_id, eligible,
                    expected_access_version, expected_loss_watermark, member_joined_at, owned,
                )
        row = await self._row(connection, giveaway_id, guild_id)
        if (row["channel_id"] != channel_id or row["discord_message_id"] is None
                or (message_id is not None and row["discord_message_id"] != message_id)):
            raise GiveawayAccessDenied("Откройте действующую карточку розыгрыша.")
        if expected_access_version is not None:
            revisions = await (await connection.execute(
                "SELECT user_id, revision FROM discord_access_revisions WHERE guild_id = ? AND user_id IN ('0', ?)",
                (guild_id, str(user_id)),
            )).fetchall()
            seen = {revision["user_id"]: revision["revision"] for revision in revisions}
            if (seen.get("0", 0), seen.get(str(user_id), 0)) != expected_access_version:
                raise GiveawayConflict("Роли Discord изменились. Повторите запись на розыгрыш.")
        await self._apply_pending_role_losses(connection, guild_id, expected_loss_watermark, user_id=user_id)
        now = _timestamp(self._clock())
        if row["status"] != "open" or now >= row["draw_at"]:
            raise GiveawayClosed("Запись на этот розыгрыш уже завершена.")
        if member_joined_at is not None:
            if _timestamp(member_joined_at) > now:
                raise GiveawayConflict("Время вступления в Discord ещё сверяется. Повторите запись позже.")
            await self.withdraw_for_role_loss(
                guild_id, user_id, lost_at=member_joined_at, strictly_before=True,
                giveaway_id=giveaway_id, connection=connection,
            )
        inserted = await connection.execute(
            """
            INSERT INTO god_giveaway_entries(giveaway_id, user_id, joined_at, last_joined_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(giveaway_id, user_id) DO UPDATE SET withdrawn_at = NULL, last_joined_at = excluded.last_joined_at
            WHERE god_giveaway_entries.withdrawn_at IS NOT NULL
              AND god_giveaway_entries.withdrawn_at <= excluded.last_joined_at
            """, (giveaway_id, user_id, now, now),
        )
        if inserted.rowcount != 1:
            entry = await (await connection.execute(
                "SELECT withdrawn_at FROM god_giveaway_entries WHERE giveaway_id = ? AND user_id = ?",
                (giveaway_id, user_id),
            )).fetchone()
            if entry is not None and entry["withdrawn_at"] is not None:
                raise GiveawayConflict("Изменение роли FQ ещё сверяется. Повторите запись позже.")
            return False
        await connection.execute(
            "INSERT INTO god_giveaway_entry_events(giveaway_id, user_id, state, recorded_at) VALUES (?, ?, 'joined', ?)",
            (giveaway_id, user_id, now),
        )
        return True

    async def withdraw_for_role_loss(
        self, guild_id: int, user_id: int, *, lost_at: datetime | None = None, giveaway_id: str | None = None,
        strictly_before: bool = False, connection: Connection | None = None,
    ) -> int:
        """Withdraw open entries at a loss timestamp or before a proved Discord rejoin."""
        _validate_discord_ids(guild_id, user_id)
        lost_at = lost_at if lost_at is not None else self._clock()
        if connection is None:
            async with self.database.transaction() as owned:
                return await self.withdraw_for_role_loss(
                    guild_id, user_id, lost_at=lost_at, giveaway_id=giveaway_id,
                    strictly_before=strictly_before, connection=owned,
                )
        timestamp = _timestamp(lost_at)
        rows = await (await connection.execute(
            """
            UPDATE god_giveaway_entries AS entry SET withdrawn_at = ?
            WHERE entry.user_id = ? AND entry.withdrawn_at IS NULL AND entry.last_joined_at <= ?
              AND NOT (? AND entry.last_joined_at = ?)
              AND (? IS NULL OR entry.giveaway_id = ?)
              AND EXISTS (SELECT 1 FROM god_giveaways giveaway WHERE giveaway.giveaway_id = entry.giveaway_id
                          AND giveaway.guild_id = ? AND giveaway.status = 'open')
            RETURNING giveaway_id
            """, (timestamp, user_id, timestamp, strictly_before, timestamp, giveaway_id, giveaway_id, guild_id),
        )).fetchall()
        await connection.executemany(
            "INSERT INTO god_giveaway_entry_events(giveaway_id, user_id, state, recorded_at) VALUES (?, ?, 'fq_lost', ?)",
            [(row["giveaway_id"], user_id, timestamp) for row in rows],
        )
        return len(rows)

    async def draw(
        self, giveaway_id: str, *, guild_id: int, eligible_user_ids: Collection[int],
        expected_access_revision: int | None = None, expected_loss_watermark: int | None = None,
        checked_entrant_ids: Collection[int] | None = None,
        member_join_times: Mapping[int, datetime] | None = None,
    ) -> Giveaway:
        """Close after the deadline. Only a complete Discord proof can withdraw an entry."""
        eligible = frozenset(eligible_user_ids)
        checked = frozenset(checked_entrant_ids) if checked_entrant_ids is not None else None
        if member_join_times is not None and (checked is None or member_join_times.keys() != eligible):
            raise GiveawayConflict("Не удалось сверить время вступления участников в Discord.")
        join_times = member_join_times or {}
        async with self.database.transaction() as connection:
            row = await self._row(connection, giveaway_id, guild_id)
            if row["status"] != "open":
                return _giveaway(row)
            drawn_at = self._clock()
            now = _timestamp(drawn_at)
            if now < row["draw_at"]:
                raise GiveawayConflict("Время розыгрыша ещё не наступило.")
            if checked is not None and (
                not eligible <= checked or (checked and (expected_access_revision is None or expected_loss_watermark is None))
            ):
                raise GiveawayConflict("Проверка участников в Discord не завершена. Бот повторит её перед розыгрышем.")
            if expected_access_revision is not None:
                current_revision = await (await connection.execute(
                    "SELECT COALESCE(SUM(revision),0) FROM discord_access_revisions WHERE guild_id=?", (guild_id,),
                )).fetchone()
                if current_revision[0] != expected_access_revision:
                    raise GiveawayConflict("Роли Discord изменились. Бот повторит проверку перед розыгрышем.")
            await self._apply_pending_role_losses(connection, guild_id, expected_loss_watermark, giveaway_id=giveaway_id)
            entries = await (await connection.execute(
                """SELECT user_id, last_joined_at FROM god_giveaway_entries
                   WHERE giveaway_id = ? AND withdrawn_at IS NULL ORDER BY user_id""", (giveaway_id,),
            )).fetchall()
            if checked is not None and not checked.issuperset(entry["user_id"] for entry in entries):
                raise GiveawayConflict("Список участников изменился. Бот повторит проверку перед розыгрышем.")
            entrants: list[int] = []
            for entry in entries:
                user_id = entry["user_id"]
                if user_id not in eligible:
                    if checked is not None:
                        await self.withdraw_for_role_loss(
                            guild_id, user_id, lost_at=drawn_at, giveaway_id=giveaway_id, connection=connection,
                        )
                    continue
                joined_at = join_times.get(user_id)
                if joined_at is not None and entry["last_joined_at"] < _timestamp(joined_at):
                    await self.withdraw_for_role_loss(
                        guild_id, user_id, lost_at=joined_at, strictly_before=True,
                        giveaway_id=giveaway_id, connection=connection,
                    )
                    continue
                entrants.append(user_id)
            eligible_count = len(entrants)
            winners: list[int] = []
            for _ in range(min(row["winner_limit"], eligible_count)):
                winner = self._chooser(entrants)
                if winner not in entrants:
                    raise RuntimeError("giveaway chooser returned a user who did not enter")
                winners.append(winner)
                entrants.remove(winner)

            await connection.executemany(
                "INSERT INTO god_giveaway_winners(giveaway_id, position, user_id) VALUES (?, ?, ?)",
                [(giveaway_id, position, user_id) for position, user_id in enumerate(winners, 1)],
            )
            await connection.execute(
                """
                UPDATE god_giveaways SET status = ?, winner_user_id = ?, eligible_count = ?, drawn_at = ?
                WHERE giveaway_id = ?
                """, ("drawn" if winners else "empty", next(iter(winners), None), eligible_count, now, giveaway_id),
            )
            unused_units = row["stock_reserved"] - len(winners)
            if unused_units > 0:
                await connection.execute(
                    "UPDATE shop_items SET stock = stock + ?, updated_at = ? WHERE item_id = ? AND stock IS NOT NULL",
                    (unused_units, now, row["shop_item_id"]),
                )
            if row["prize_points"] is not None:
                for winner in winners:
                    await self.economy.adjust_wallet(
                        winner, row["prize_points"], reason="giveaway_prize", reference_type="giveaway",
                        idempotency_key=f"giveaway:{giveaway_id}:wallet", connection=connection,
                    )
            await self._enqueue(connection, giveaway_id, GIVEAWAY_DRAWN_TOPIC)
            if winners and row["prize_kind"] in ("shop", "manual"):
                await self._enqueue(connection, giveaway_id, GIVEAWAY_ITEM_AWARDED_TOPIC)
            return _giveaway(await self._row(connection, giveaway_id, guild_id))

    async def record_publication(self, giveaway_id: str, *, guild_id: int, channel_id: int, message_id: int) -> Giveaway:
        return await self._record_notice(giveaway_id, guild_id, channel_id, message_id, "discord_message_id")

    async def record_result_notice(self, giveaway_id: str, *, guild_id: int, channel_id: int, message_id: int) -> Giveaway:
        return await self._record_notice(giveaway_id, guild_id, channel_id, message_id, "result_message_id")

    async def record_fulfillment_notice(self, giveaway_id: str, *, guild_id: int, channel_id: int, message_id: int) -> Giveaway:
        return await self._record_notice(giveaway_id, guild_id, channel_id, message_id, "fulfillment_message_id")

    async def _record_notice(
        self, giveaway_id: str, guild_id: int, channel_id: int, message_id: int, field: str,
    ) -> Giveaway:
        _validate_discord_ids(guild_id, channel_id, message_id)
        async with self.database.transaction() as connection:
            row = await self._row(connection, giveaway_id, guild_id)
            fulfillment = field == "fulfillment_message_id"
            if fulfillment:
                if row["status"] != "drawn" or row["prize_kind"] not in ("shop", "manual"):
                    raise GiveawayConflict("У розыгрыша нет приза к выдаче.")
            elif channel_id != row["channel_id"]:
                raise GiveawayAccessDenied("Канал розыгрыша изменился.")
            if field == "result_message_id" and row["status"] == "open":
                raise GiveawayConflict("У розыгрыша пока нет результата.")
            if row[field] is not None:
                same_message = row[field] == message_id
                same_channel = not fulfillment or row["fulfillment_channel_id"] == channel_id
                if not (same_message and same_channel):
                    raise GiveawayConflict("Сообщение розыгрыша уже сохранено.")
                return _giveaway(row)
            if fulfillment:
                await connection.execute(
                    "UPDATE god_giveaways SET fulfillment_message_id = ?, fulfillment_channel_id = ? WHERE giveaway_id = ?",
                    (message_id, channel_id, giveaway_id),
                )
            else:
                # The column is selected by the two public receipt methods above.
                await connection.execute(f"UPDATE god_giveaways SET {field} = ? WHERE giveaway_id = ?", (message_id, giveaway_id))
            return _giveaway(await self._row(connection, giveaway_id, guild_id))

    async def mark_fulfilled(
        self, giveaway_id: str, *, guild_id: int, actor_user_id: int,
        winner_user_id: int | None = None, connection: Connection | None = None, require_pending: bool = False,
    ) -> Giveaway:
        _validate_discord_ids(guild_id, actor_user_id)
        if winner_user_id is not None:
            _validate_discord_ids(winner_user_id)
        if connection is None:
            async with self.database.transaction() as owned:
                return await self.mark_fulfilled(
                    giveaway_id, guild_id=guild_id, actor_user_id=actor_user_id,
                    winner_user_id=winner_user_id, connection=owned, require_pending=require_pending,
                )
        giveaway = _giveaway(await self._row(connection, giveaway_id, guild_id))
        if giveaway.status != "drawn" or giveaway.prize_kind not in ("shop", "manual"):
            raise GiveawayConflict("У розыгрыша нет приза к выдаче.")
        if winner_user_id is None and len(giveaway.winners) == 1:
            winner_user_id = giveaway.winners[0].user_id
        winner = next((winner for winner in giveaway.winners if winner.user_id == winner_user_id), None)
        if winner is None:
            raise GiveawayValidationError("Выберите победителя, которому выдали приз.")
        if winner.fulfilled_at is not None:
            if require_pending:
                raise GiveawayConflict("Выдача приза уже подтверждена.")
            return giveaway
        now = _timestamp(self._clock())
        await connection.execute(
            """UPDATE god_giveaway_winners SET fulfilled_at = ?, fulfilled_by = ?
               WHERE giveaway_id = ? AND user_id = ?""",
            (now, actor_user_id, giveaway_id, winner.user_id),
        )
        if all(other.fulfilled_at is not None or other.user_id == winner.user_id for other in giveaway.winners):
            await connection.execute(
                "UPDATE god_giveaways SET fulfilled_at = ?, fulfilled_by = ? WHERE giveaway_id = ? AND fulfilled_at IS NULL",
                (now, actor_user_id, giveaway_id),
            )
        return _giveaway(await self._row(connection, giveaway_id, guild_id))
