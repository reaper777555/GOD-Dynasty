"""Terminal checkout declines retain the original decision across retries."""

SHOP_CHECKOUT_SCHEMA = """
    CREATE TABLE god_shop_purchase_declines (
        idempotency_key TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL CHECK (user_id > 0),
        item_id TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity > 0),
        expected_unit_price INTEGER CHECK (expected_unit_price > 0),
        code TEXT NOT NULL CHECK (code IN ('quote_required', 'price_changed', 'item_not_found',
                                           'item_unavailable', 'insufficient_balance', 'insufficient_stock')),
        current_unit_price INTEGER CHECK (current_unit_price > 0),
        created_at TEXT NOT NULL,
        CHECK ((code = 'quote_required') = (expected_unit_price IS NULL)),
        CHECK ((code = 'price_changed') = (current_unit_price IS NOT NULL))
    ) WITHOUT ROWID;
    CREATE TRIGGER god_shop_purchase_declines_no_update BEFORE UPDATE ON god_shop_purchase_declines
    BEGIN SELECT RAISE(ABORT, 'Checkout decline is immutable'); END;
    CREATE TRIGGER god_shop_purchase_declines_no_delete BEFORE DELETE ON god_shop_purchase_declines
    BEGIN SELECT RAISE(ABORT, 'Checkout decline is immutable'); END;
    CREATE TRIGGER god_shop_purchase_declines_no_order BEFORE INSERT ON god_shop_purchase_declines
    WHEN EXISTS (SELECT 1 FROM shop_orders WHERE idempotency_key = NEW.idempotency_key)
    BEGIN SELECT RAISE(ABORT, 'Checkout already has an order'); END;
    CREATE TRIGGER god_shop_orders_no_decline BEFORE INSERT ON shop_orders
    WHEN EXISTS (SELECT 1 FROM god_shop_purchase_declines WHERE idempotency_key = NEW.idempotency_key)
    BEGIN SELECT RAISE(ABORT, 'Checkout was declined'); END;
    CREATE TRIGGER god_shop_orders_no_decline_update BEFORE UPDATE OF idempotency_key ON shop_orders
    WHEN EXISTS (SELECT 1 FROM god_shop_purchase_declines WHERE idempotency_key = NEW.idempotency_key)
    BEGIN SELECT RAISE(ABORT, 'Checkout was declined'); END;
"""
