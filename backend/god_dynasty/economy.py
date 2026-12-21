from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Mapping, Protocol, Sequence
from uuid import uuid4


class Database(Protocol):
    async def fetchone(self, sql: str, parameters: Sequence[Any] = ()) -> Any: ...

    async def fetchall(self, sql: str, parameters: Sequence[Any] = ()) -> list[Any]: ...

    def transaction(self, *, immediate: bool = True) -> Any: ...


class OutboxWriter(Protocol):
    async def enqueue(
        self,
        topic: str,
        aggregate_type: str,
        aggregate_id: str,
        payload: Mapping[str, Any],
        *,
        dedupe_key: str,
        connection: Any | None = None,
    ) -> str: ...


class EconomyError(RuntimeError):
    """Base class for a safe, expected economy failure."""


class InvalidAmount(EconomyError):
    pass


class IdempotencyConflict(EconomyError):
    pass


class ShopItemNotFound(EconomyError):
    pass


class ShopItemUnavailable(EconomyError):
    pass


class ShopQuoteRequired(EconomyError):
    pass


class ShopPriceChanged(EconomyError):
    def __init__(self, unit_price: int) -> None:
        super().__init__("Цена изменилась. Подтвердите новую стоимость.")
        self.unit_price = unit_price


class InsufficientBalance(EconomyError):
    pass


class InsufficientStock(EconomyError):
    pass


class EconomyMemberNotEligible(EconomyError):
    pass


class OrderNotFound(EconomyError):
    pass


class OrderStateError(EconomyError):
    pass


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    entry_id: str
    user_id: int
    amount: int
    reason: str
    reference_type: str
    reference_id: str
    created_at: str


@dataclass(frozen=True, slots=True)
class ShopItem:
    item_id: str
    sku: str
    name: str
    description: str
    price: int
    stock: int | None
    active: bool
    created_at: str
    updated_at: str

    @property
    def id(self) -> str:
        return self.item_id


@dataclass(frozen=True, slots=True)
class ShopOrder:
    order_id: str
    user_id: int
    item_id: str
    item_name: str
    quantity: int
    unit_price: int
    total_cost: int
    status: str
    idempotency_key: str
    created_at: str
    fulfilled_at: str | None
    refunded_at: str | None
    delivery_requested_at: str | None = None

    @property
    def id(self) -> str:
        return self.order_id

    @property
    def total_price(self) -> int:
        return self.total_cost


@dataclass(frozen=True, slots=True)
class ShopPurchaseDecline:
    idempotency_key: str
    user_id: int
    item_id: str
    quantity: int
    expected_unit_price: int | None
    code: str
    current_unit_price: int | None
    created_at: str

    def to_error(self) -> EconomyError:
        if self.code == "price_changed":
            assert self.current_unit_price is not None
            return ShopPriceChanged(self.current_unit_price)
        error, message = {
            "quote_required": (ShopQuoteRequired, "Обновите витрину и подтвердите цену бонуса."),
            "item_not_found": (ShopItemNotFound, "shop item does not exist"),
            "item_unavailable": (ShopItemUnavailable, "shop item is inactive"),
            "insufficient_balance": (InsufficientBalance, "wallet balance is too low"),
            "insufficient_stock": (InsufficientStock, "shop item is out of stock"),
        }[self.code]
        return error(message)


def _purchase_decline(row: Any) -> ShopPurchaseDecline:
    return ShopPurchaseDecline(**{field: row[field] for field in ShopPurchaseDecline.__dataclass_fields__})


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | str) -> str:
    if isinstance(value, str):
        return value
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _value(row: Any, key: str, index: int) -> Any:
    if isinstance(row, Mapping):
        return row[key]
    try:
        return row[key]
    except (IndexError, KeyError, TypeError):
        return row[index]


def _ledger_entry(row: Any) -> LedgerEntry:
    return LedgerEntry(
        entry_id=str(_value(row, "entry_id", 0)),
        user_id=int(_value(row, "user_id", 1)),
        amount=int(_value(row, "amount", 2)),
        reason=str(_value(row, "reason", 3)),
        reference_type=str(_value(row, "reference_type", 4)),
        reference_id=str(_value(row, "reference_id", 5)),
        created_at=str(_value(row, "created_at", 6)),
    )


def _shop_item(row: Any) -> ShopItem:
    return ShopItem(
        item_id=str(_value(row, "item_id", 0)),
        sku=str(_value(row, "sku", 1)),
        name=str(_value(row, "name", 2)),
        description=str(_value(row, "description", 3)),
        price=int(_value(row, "price", 4)),
        stock=_value(row, "stock", 5),
        active=bool(_value(row, "active", 6)),
        created_at=str(_value(row, "created_at", 7)),
        updated_at=str(_value(row, "updated_at", 8)),
    )


def _shop_order(row: Any) -> ShopOrder:
    quantity = int(_value(row, "quantity", 3))
    total_cost = int(_value(row, "total_cost", 4))
    return ShopOrder(
        order_id=str(_value(row, "order_id", 0)),
        user_id=int(_value(row, "user_id", 1)),
        item_id=str(_value(row, "item_id", 2)),
        item_name=str(_value(row, "item_name", 10)),
        quantity=quantity,
        unit_price=int(_value(row, "unit_price", 11)),
        total_cost=total_cost,
        status=str(_value(row, "status", 5)),
        idempotency_key=str(_value(row, "idempotency_key", 6)),
        created_at=str(_value(row, "created_at", 7)),
        fulfilled_at=_value(row, "fulfilled_at", 8),
        refunded_at=_value(row, "refunded_at", 9),
        delivery_requested_at=(
            str(_value(row, "created_at", 7))
            if _value(row, "delivery_requested_at", 13) == ""
            else _value(row, "delivery_requested_at", 13)
        ),
    )


_ORDER_SELECT = """
SELECT o.order_id, o.user_id, o.item_id, o.quantity, o.total_cost, o.status, o.idempotency_key,
    o.created_at, o.fulfilled_at, o.refunded_at, i.name AS item_name,
    CAST(o.total_cost / o.quantity AS INTEGER) AS unit_price, o.stock_reserved, o.delivery_requested_at
FROM shop_orders AS o
JOIN shop_items AS i ON i.item_id = o.item_id
"""

DEFAULT_SHOP_ITEMS: tuple[dict[str, Any], ...] = (
    {
        "item_id": "virts-100k",
        "sku": "VIRTS_100K",
        "name": "100 000 виртов",
        "description": "Ручная выдача игровой валюты после подтверждения заказа.",
        "price": 600,
        "stock": None,
        "active": True,
    },
    {
        "item_id": "premium-30d",
        "sku": "PREMIUM_30D",
        "name": "Premium на 30 дней",
        "description": "Ручная выдача Premium после подтверждения заказа.",
        "price": 1_200,
        "stock": None,
        "active": True,
    },
    {
        "item_id": "rotating",
        "sku": "ROTATING_REWARD",
        "name": "Сменная награда",
        "description": "Включается staff после настройки награды и наличия.",
        "price": 2_000,
        "stock": None,
        "active": False,
    },
)


class EconomyService:
    """Append-only balances plus transaction-safe shop fulfillment state."""

    def __init__(
        self,
        database: Database,
        outbox: OutboxWriter | None = None,
        *,
        clock: Any = _utc_now,
    ) -> None:
        self._db = database
        self._outbox = outbox
        self._clock = clock

    async def ensure_default_catalog(self) -> list[ShopItem]:
        """Seed launch items once without overwriting later staff edits."""
        now = _iso(self._clock())
        async with self._db.transaction() as connection:
            for item in DEFAULT_SHOP_ITEMS:
                await connection.execute(
                    """
                    INSERT OR IGNORE INTO shop_items(
                        item_id, sku, name, description, price, stock, active, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["item_id"],
                        item["sku"],
                        item["name"],
                        item["description"],
                        item["price"],
                        item["stock"],
                        int(item["active"]),
                        now,
                        now,
                    ),
                )
            rows = await (
                await connection.execute(
                    "SELECT * FROM shop_items WHERE item_id IN ('virts-100k','premium-30d','rotating') ORDER BY price"
                )
            ).fetchall()
        return [_shop_item(row) for row in rows]

    async def credit_points(
        self,
        user_id: int,
        amount: int,
        *,
        reason: str,
        idempotency_key: str,
        reference_type: str | None = None,
        reference_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        del metadata
        if amount <= 0:
            raise InvalidAmount("credit amount must be positive")
        return await self.adjust_points(
            user_id,
            amount,
            reason=reason,
            idempotency_key=idempotency_key,
            reference_type=reference_type,
            reference_id=reference_id,
        )

    async def adjust_points(
        self,
        user_id: int,
        amount: int,
        *,
        reason: str,
        idempotency_key: str,
        reference_type: str | None = None,
        reference_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        minimum_balance: int | None = None,
        connection: Any | None = None,
    ) -> LedgerEntry:
        del metadata
        return await self._append_ledger(
            "points_ledger",
            user_id,
            amount,
            reason=reason,
            idempotency_key=idempotency_key,
            reference_type=reference_type,
            reference_id=reference_id,
            minimum_balance=minimum_balance,
            connection=connection,
        )

    async def credit_wallet(
        self,
        user_id: int,
        amount: int,
        *,
        reason: str,
        idempotency_key: str,
        reference_type: str | None = None,
        reference_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        del metadata
        if amount <= 0:
            raise InvalidAmount("credit amount must be positive")
        return await self.adjust_wallet(
            user_id,
            amount,
            reason=reason,
            idempotency_key=idempotency_key,
            reference_type=reference_type,
            reference_id=reference_id,
        )

    async def adjust_wallet(
        self,
        user_id: int,
        amount: int,
        *,
        reason: str,
        idempotency_key: str,
        reference_type: str | None = None,
        reference_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        minimum_balance: int | None = None,
        connection: Any | None = None,
    ) -> LedgerEntry:
        del metadata
        return await self._append_ledger(
            "wallet_ledger",
            user_id,
            amount,
            reason=reason,
            idempotency_key=idempotency_key,
            reference_type=reference_type,
            reference_id=reference_id,
            minimum_balance=minimum_balance,
            connection=connection,
        )

    async def points_balance(self, user_id: int | str, *, connection: Any | None = None) -> int:
        if connection is not None:
            return await self._balance_conn(connection, "points_ledger", int(user_id))
        return await self._balance("points_ledger", int(user_id))

    async def wallet_balance(self, user_id: int | str, *, connection: Any | None = None) -> int:
        if connection is not None:
            return await self._balance_conn(connection, "wallet_ledger", int(user_id))
        return await self._balance("wallet_ledger", int(user_id))

    async def positive_balances(
        self, ledger: str, user_ids: tuple[int, ...], *, connection: Any
    ) -> list[tuple[int, int]]:
        table = {"score": "points_ledger", "wallet": "wallet_ledger"}[ledger]
        rows = await (await connection.execute(
            f"""
            SELECT user_id, SUM(amount) AS balance FROM {table}
            WHERE user_id IN (SELECT value FROM json_each(?))
            GROUP BY user_id HAVING SUM(amount) > 0 ORDER BY user_id
            """,
            (json.dumps(user_ids),),
        )).fetchall()
        return [(int(row["user_id"]), int(row["balance"])) for row in rows]

    async def put_shop_item(
        self,
        *,
        item_id: str,
        name: str,
        price: int,
        description: str = "",
        stock: int | None = None,
        active: bool = True,
        sku: str | None = None,
        connection: Any | None = None,
    ) -> ShopItem:
        sku = sku or item_id
        if not item_id.strip() or not sku.strip() or not name.strip():
            raise ValueError("item_id, sku and name are required")
        if price <= 0:
            raise InvalidAmount("shop price must be positive")
        if stock is not None and stock < 0:
            raise InvalidAmount("shop stock cannot be negative")
        if connection is None:
            async with self._db.transaction() as owned_connection:
                return await self.put_shop_item(
                    item_id=item_id,
                    name=name,
                    price=price,
                    description=description,
                    stock=stock,
                    active=active,
                    sku=sku,
                    connection=owned_connection,
                )
        now = _iso(self._clock())
        await connection.execute(
            """
            INSERT INTO shop_items(
                item_id, sku, name, description, price, stock, active, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_id) DO UPDATE SET
                sku = excluded.sku,
                name = excluded.name,
                description = excluded.description,
                price = excluded.price,
                stock = excluded.stock,
                active = excluded.active,
                updated_at = excluded.updated_at
            """,
            (item_id, sku, name, description, price, stock, int(active), now, now),
        )
        item = await self.get_shop_item(item_id, connection=connection)
        assert item is not None
        return item

    async def get_shop_item(self, item_id: str, *, connection: Any | None = None) -> ShopItem | None:
        statement = "SELECT * FROM shop_items WHERE item_id = ?"
        if connection is None:
            row = await self._db.fetchone(statement, (item_id,))
        else:
            row = await self._fetchone_conn(connection, statement, (item_id,))
        return None if row is None else _shop_item(row)

    async def list_shop(self, *, include_inactive: bool = False) -> list[ShopItem]:
        where = "" if include_inactive else "WHERE active = 1"
        rows = await self._db.fetchall(
            f"SELECT * FROM shop_items {where} ORDER BY price, item_id"
        )
        return [_shop_item(row) for row in rows]

    async def buy(
        self,
        user_id: int | str,
        item_id: str,
        *,
        eligible: bool,
        idempotency_key: str,
        quantity: int = 1,
        expected_unit_price: int | None = None,
        require_quote: bool = False,
        defer_delivery: bool = False,
        connection: Any | None = None,
    ) -> ShopOrder:
        """Commit a purchase, or preserve its terminal decline under the same operation key.

        Callers supplying a connection must catch a business decline before leaving
        their transaction so the recorded decision commits. Other failures roll back.
        """
        user_id = int(user_id)
        if not eligible:
            raise EconomyMemberNotEligible("family role is required to use the reward shop")
        if type(quantity) is not int or quantity <= 0:
            raise InvalidAmount("quantity must be positive")
        if expected_unit_price is not None and (type(expected_unit_price) is not int or expected_unit_price <= 0):
            raise InvalidAmount("expected shop price must be positive")
        self._require_identity(user_id, idempotency_key)
        if connection is None:
            async with self._db.transaction() as owned:
                result = await self._buy(owned, user_id, item_id, idempotency_key, quantity,
                                         expected_unit_price, require_quote, defer_delivery)
        else:
            result = await self._buy(
                connection, user_id, item_id, idempotency_key, quantity, expected_unit_price, require_quote, defer_delivery,
            )
        if isinstance(result, ShopPurchaseDecline):
            raise result.to_error()
        return result

    async def _buy(
        self, connection: Any, user_id: int, item_id: str, idempotency_key: str, quantity: int,
        expected_unit_price: int | None, require_quote: bool, defer_delivery: bool,
    ) -> ShopOrder | ShopPurchaseDecline:
        prior = await self._order_by_key_conn(connection, idempotency_key)
        if prior is not None:
            order = _shop_order(prior)
            if (
                (order.user_id, order.item_id, order.quantity) != (user_id, item_id, quantity)
                or (expected_unit_price is not None and order.total_cost != expected_unit_price * quantity)
            ):
                raise IdempotencyConflict("purchase key was already used for another request")
            return order

        declined = await self._fetchone_conn(
            connection, "SELECT * FROM god_shop_purchase_declines WHERE idempotency_key = ?", (idempotency_key,),
        )
        if declined is not None:
            previous = _purchase_decline(declined)
            if (previous.user_id, previous.item_id, previous.quantity, previous.expected_unit_price) != (
                user_id, item_id, quantity, expected_unit_price,
            ):
                raise IdempotencyConflict("purchase key was already used for another request")
            return previous

        now = _iso(self._clock())

        async def decline(code: str, current_unit_price: int | None = None) -> ShopPurchaseDecline:
            result = ShopPurchaseDecline(
                idempotency_key, user_id, item_id, quantity, expected_unit_price, code, current_unit_price, now,
            )
            if require_quote or expected_unit_price is not None:
                await connection.execute(
                    """INSERT INTO god_shop_purchase_declines(
                        idempotency_key, user_id, item_id, quantity, expected_unit_price, code, current_unit_price, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (idempotency_key, user_id, item_id, quantity, expected_unit_price, code, current_unit_price, now),
                )
            return result

        if require_quote and expected_unit_price is None:
            return await decline("quote_required")
        item = await self.get_shop_item(item_id, connection=connection)
        if item is None:
            return await decline("item_not_found")
        if not item.active:
            return await decline("item_unavailable")
        if expected_unit_price is not None and expected_unit_price != item.price:
            return await decline("price_changed", item.price)
        total = item.price * quantity
        if await self._balance_conn(connection, "wallet_ledger", user_id) < total:
            return await decline("insufficient_balance")

        cursor = await connection.execute(
            """
            UPDATE shop_items
            SET stock = CASE WHEN stock IS NULL THEN NULL ELSE stock - ? END,
                updated_at = ?
            WHERE item_id = ? AND active = 1 AND (stock IS NULL OR stock >= ?)
            """,
            (quantity, now, item_id, quantity),
        )
        if cursor.rowcount != 1:
            return await decline("insufficient_stock")

        order_id = str(uuid4())
        await connection.execute(
            """
            INSERT INTO shop_orders(
                order_id, user_id, item_id, quantity, total_cost,
                status, idempotency_key, created_at, stock_reserved, delivery_requested_at
            ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
            """,
            (order_id, user_id, item_id, quantity, total, idempotency_key, now,
             int(item.stock is not None), None if defer_delivery else now),
        )
        await self._insert_ledger_conn(
            connection,
            "wallet_ledger",
            user_id,
            -total,
            reason="shop_purchase",
            reference_type="shop_order_debit",
            reference_id=order_id,
        )
        row = await self._order_by_id_conn(connection, order_id)
        assert row is not None
        order = _shop_order(row)
        if not defer_delivery:
            await self._enqueue_order_created(order, connection=connection)
        return order

    async def _enqueue_order_created(self, order: ShopOrder, *, connection: Any) -> None:
        if self._outbox is not None:
            await self._outbox.enqueue(
                "shop.order.created", "shop_order", order.order_id,
                {"order_id": order.order_id, "user_id": order.user_id,
                 "item_id": order.item_id, "quantity": order.quantity, "total_cost": order.total_cost},
                dedupe_key=f"shop-order:{order.order_id}:created", connection=connection,
            )

    async def request_delivery(
        self, user_id: int | str, order_id: str, *, connection: Any | None = None,
    ) -> tuple[ShopOrder, bool]:
        """Move the owner's purchased item to the delivery queue exactly once."""
        if connection is None:
            async with self._db.transaction() as owned:
                return await self.request_delivery(user_id, order_id, connection=owned)
        row = await self._fetchone_conn(
            connection, _ORDER_SELECT + " WHERE o.order_id = ? AND o.user_id = ?", (order_id, int(user_id)),
        )
        if row is None:
            raise OrderNotFound("shop order does not exist")
        order = _shop_order(row)
        if order.status not in {"pending", "fulfilled"}:
            raise OrderStateError("shop order cannot be requested for delivery")
        if order.delivery_requested_at is not None:
            return order, False
        if order.status != "pending":
            raise OrderStateError("shop order cannot be requested for delivery")
        await connection.execute(
            "UPDATE shop_orders SET delivery_requested_at = ? WHERE order_id = ? AND delivery_requested_at IS NULL",
            (_iso(self._clock()), order_id),
        )
        row = await self._order_by_id_conn(connection, order_id)
        assert row is not None
        order = _shop_order(row)
        await self._enqueue_order_created(order, connection=connection)
        return order, True

    async def fulfill(self, order_id: str, *, connection: Any | None = None) -> ShopOrder:
        if connection is None:
            async with self._db.transaction() as owned_connection:
                return await self.fulfill(order_id, connection=owned_connection)
        row = await self._order_by_id_conn(connection, order_id)
        if row is None:
            raise OrderNotFound("shop order does not exist")
        order = _shop_order(row)
        if order.status == "refunded":
            raise OrderStateError("refunded order cannot be fulfilled")
        if order.status == "pending":
            if order.delivery_requested_at is None:
                raise OrderStateError("shop delivery was not requested")
            await connection.execute(
                "UPDATE shop_orders SET status = 'fulfilled', fulfilled_at = ? WHERE order_id = ?",
                (_iso(self._clock()), order_id),
            )
            if self._outbox is not None:
                await self._outbox.enqueue(
                    "shop.order",
                    "shop_order",
                    order_id,
                    {"order_id": order_id, "user_id": order.user_id},
                    dedupe_key=f"shop-order:{order_id}:fulfilled",
                    connection=connection,
                )
            row = await self._order_by_id_conn(connection, order_id)
        assert row is not None
        return _shop_order(row)

    async def refund(
        self, order_id: str, *, reason: str, require_pending: bool = False, connection: Any | None = None
    ) -> ShopOrder:
        if not reason.strip():
            raise ValueError("refund reason is required")
        if connection is None:
            async with self._db.transaction() as owned_connection:
                return await self.refund(
                    order_id, reason=reason, require_pending=require_pending, connection=owned_connection
                )
        row = await self._order_by_id_conn(connection, order_id)
        if row is None:
            raise OrderNotFound("shop order does not exist")
        order = _shop_order(row)
        if order.status == "refunded":
            return order
        if require_pending and order.status != "pending":
            raise OrderStateError("Отменить можно только заказ, который ещё не выдан.")

        now = _iso(self._clock())
        cursor = await connection.execute(
            """
            UPDATE shop_orders
            SET status = 'refunded', refunded_at = ?
            WHERE order_id = ? AND status IN ('pending', 'fulfilled')
            """,
            (now, order_id),
        )
        if cursor.rowcount != 1:
            raise OrderStateError("shop order cannot be refunded")
        await self._insert_ledger_conn(
            connection,
            "wallet_ledger",
            order.user_id,
            order.total_cost,
            reason=f"shop_refund:{reason.strip()}",
            reference_type="shop_order_refund",
            reference_id=order_id,
        )
        # Orders created before stock provenance was recorded have no verified reservation.
        if order.status == "pending" and _value(row, "stock_reserved", 12) == 1:
            await connection.execute(
                """
                UPDATE shop_items SET stock = stock + ?, updated_at = ?
                WHERE item_id = ? AND stock IS NOT NULL
                """,
                (order.quantity, now, order.item_id),
            )
        if self._outbox is not None and order.delivery_requested_at is not None:
            await self._outbox.enqueue(
                "shop.order",
                "shop_order",
                order_id,
                {"order_id": order_id, "user_id": order.user_id, "reason": reason.strip()},
                dedupe_key=f"shop-order:{order_id}:refunded",
                connection=connection,
            )
        row = await self._order_by_id_conn(connection, order_id)
        assert row is not None
        return _shop_order(row)

    async def get_order(self, order_id: str, *, user_id: int | str | None = None) -> ShopOrder | None:
        owner_filter = " AND o.user_id = ?" if user_id is not None else ""
        parameters = (order_id, int(user_id)) if user_id is not None else (order_id,)
        row = await self._db.fetchone(_ORDER_SELECT + " WHERE o.order_id = ?" + owner_filter, parameters)
        return None if row is None else _shop_order(row)

    async def purchase_receipt(
        self, user_id: int | str, idempotency_key: str, *, connection: Any | None = None,
    ) -> ShopOrder | ShopPurchaseDecline | None:
        """Read only the owner's existing outcome, including orders from older releases."""
        user_id = int(user_id)
        self._require_identity(user_id, idempotency_key)
        if connection is None:
            async with self._db.transaction(immediate=False) as owned:
                return await self.purchase_receipt(user_id, idempotency_key, connection=owned)
        arguments = (user_id, idempotency_key)
        order = await self._fetchone_conn(
            connection, _ORDER_SELECT + " WHERE o.user_id = ? AND o.idempotency_key = ?", arguments,
        )
        if order is not None:
            return _shop_order(order)
        decline = await self._fetchone_conn(
            connection, "SELECT * FROM god_shop_purchase_declines WHERE user_id = ? AND idempotency_key = ?", arguments,
        )
        return None if decline is None else _purchase_decline(decline)

    async def list_orders(self, *, limit: int, user_id: int | str | None = None) -> list[ShopOrder]:
        where = " WHERE o.user_id = ?" if user_id is not None else " WHERE o.delivery_requested_at IS NOT NULL"
        parameters = (int(user_id), limit) if user_id is not None else (limit,)
        rows = await self._db.fetchall(
            _ORDER_SELECT + where + " ORDER BY o.created_at DESC, o.order_id DESC LIMIT ?",
            parameters,
        )
        return [_shop_order(row) for row in rows]

    async def staff_order_page(
        self, *, status: str, query: str, limit: int, offset: int,
    ) -> tuple[list[ShopOrder], int, bool]:
        filters: list[str] = ["o.delivery_requested_at IS NOT NULL"]
        parameters: list[int | str] = []
        if status != "all":
            filters.append("o.status = ?")
            parameters.append(status)
        if query:
            filters.append(
                "(instr(order_casefold(i.name), ?) > 0 OR instr(CAST(o.user_id AS TEXT), ?) > 0 "
                "OR instr(lower(o.order_id), ?) > 0)"
            )
            parameters.extend([query.casefold()] * 3)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        order = " ORDER BY o.created_at ASC, o.order_id ASC" if status == "pending" else (
            " ORDER BY o.created_at DESC, o.order_id DESC"
        )
        async with self._db.transaction(immediate=False) as connection:
            if query:
                await connection.create_function("order_casefold", 1, str.casefold, deterministic=True)
            async with connection.execute(
                _ORDER_SELECT + where + order + " LIMIT ? OFFSET ?", (*parameters, limit + 1, offset),
            ) as cursor:
                rows = await cursor.fetchall()
            count = await self._fetchone_conn(connection,
                "SELECT count(*) FROM shop_orders WHERE status='pending' AND delivery_requested_at IS NOT NULL", ())
        return [_shop_order(row) for row in rows[:limit]], int(count[0]), len(rows) > limit

    async def _append_ledger(
        self,
        table: str,
        user_id: int,
        amount: int,
        *,
        reason: str,
        idempotency_key: str,
        reference_type: str | None,
        reference_id: str | None,
        minimum_balance: int | None = None,
        connection: Any | None = None,
    ) -> LedgerEntry:
        user_id = int(user_id)
        self._require_identity(user_id, idempotency_key)
        if amount == 0:
            raise InvalidAmount("ledger amount cannot be zero")
        if not reason.strip():
            raise ValueError("ledger reason is required")
        dedupe_type = f"idempotency:{reference_type or 'generic'}"
        dedupe_id = idempotency_key
        if reference_id is not None and not reference_id.strip():
            raise ValueError("reference_id cannot be blank")
        if connection is None:
            async with self._db.transaction() as owned_connection:
                return await self._append_ledger(
                    table,
                    user_id,
                    amount,
                    reason=reason,
                    idempotency_key=idempotency_key,
                    reference_type=reference_type,
                    reference_id=reference_id,
                    minimum_balance=minimum_balance,
                    connection=owned_connection,
                )
        prior = await self._fetchone_conn(
            connection,
            f"""
            SELECT * FROM {table}
            WHERE user_id = ? AND reference_type = ? AND reference_id = ?
            """,
            (user_id, dedupe_type, dedupe_id),
        )
        if prior is not None:
            entry = _ledger_entry(prior)
            if entry.amount != amount or entry.reason != reason:
                raise IdempotencyConflict("ledger key was already used for another entry")
            return entry
        if minimum_balance is not None:
            balance = await self._balance_conn(connection, table, user_id)
            if balance + amount < minimum_balance:
                raise InsufficientBalance("balance cannot become negative")
        await self._insert_ledger_conn(
            connection,
            table,
            user_id,
            amount,
            reason=reason,
            reference_type=dedupe_type,
            reference_id=dedupe_id,
        )
        row = await self._fetchone_conn(
            connection,
            f"""
            SELECT * FROM {table}
            WHERE user_id = ? AND reference_type = ? AND reference_id = ?
            """,
            (user_id, dedupe_type, dedupe_id),
        )
        assert row is not None
        return _ledger_entry(row)

    async def _balance(self, table: str, user_id: int) -> int:
        row = await self._db.fetchone(
            f"SELECT COALESCE(SUM(amount), 0) AS balance FROM {table} WHERE user_id = ?",
            (user_id,),
        )
        return 0 if row is None else int(_value(row, "balance", 0))

    @staticmethod
    async def _balance_conn(connection: Any, table: str, user_id: int) -> int:
        row = await EconomyService._fetchone_conn(
            connection,
            f"SELECT COALESCE(SUM(amount), 0) AS balance FROM {table} WHERE user_id = ?",
            (user_id,),
        )
        return 0 if row is None else int(_value(row, "balance", 0))

    async def _insert_ledger_conn(
        self,
        connection: Any,
        table: str,
        user_id: int,
        amount: int,
        *,
        reason: str,
        reference_type: str,
        reference_id: str,
    ) -> None:
        if table not in {"points_ledger", "wallet_ledger"}:
            raise ValueError("unsupported ledger")
        await connection.execute(
            f"""
            INSERT INTO {table}(
                entry_id, user_id, amount, reason, reference_type, reference_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                user_id,
                amount,
                reason,
                reference_type,
                reference_id,
                _iso(self._clock()),
            ),
        )

    @staticmethod
    async def _fetchone_conn(
        connection: Any, sql: str, parameters: Sequence[Any]
    ) -> Any:
        return await (await connection.execute(sql, parameters)).fetchone()

    @staticmethod
    async def _order_by_key_conn(connection: Any, key: str) -> Any:
        return await EconomyService._fetchone_conn(
            connection, _ORDER_SELECT + " WHERE o.idempotency_key = ?", (key,)
        )

    @staticmethod
    async def _order_by_id_conn(connection: Any, order_id: str) -> Any:
        return await EconomyService._fetchone_conn(
            connection, _ORDER_SELECT + " WHERE o.order_id = ?", (order_id,)
        )

    @staticmethod
    def _require_identity(user_id: int, idempotency_key: str) -> None:
        if int(user_id) <= 0:
            raise ValueError("user_id must be positive")
        if not idempotency_key.strip():
            raise ValueError("idempotency_key is required")


__all__ = [
    "EconomyService",
    "EconomyMemberNotEligible",
    "DEFAULT_SHOP_ITEMS",
    "IdempotencyConflict",
    "InsufficientBalance",
    "InsufficientStock",
    "InvalidAmount",
    "LedgerEntry",
    "OrderNotFound",
    "OrderStateError",
    "ShopItem",
    "ShopItemNotFound",
    "ShopItemUnavailable",
    "ShopOrder",
]
