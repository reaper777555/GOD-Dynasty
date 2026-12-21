"""Independent opt-in giveaways. Historical activity raffle tables stay intact."""

GIVEAWAY_SCHEMA = """
    CREATE TABLE god_giveaways (
        giveaway_id TEXT PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL,
        created_by INTEGER NOT NULL,
        idempotency_key TEXT NOT NULL,
        prize_title TEXT NOT NULL CHECK (length(prize_title) BETWEEN 1 AND 120),
        prize_points INTEGER CHECK (prize_points BETWEEN 1 AND 1000000),
        shop_item_id TEXT REFERENCES shop_items(item_id),
        shop_item_name TEXT,
        stock_reserved INTEGER NOT NULL CHECK (stock_reserved IN (0, 1)),
        draw_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'drawn', 'empty')),
        discord_message_id INTEGER,
        winner_user_id INTEGER,
        eligible_count INTEGER CHECK (eligible_count >= 0),
        drawn_at TEXT,
        result_message_id INTEGER,
        fulfillment_channel_id INTEGER,
        fulfillment_message_id INTEGER,
        fulfilled_at TEXT,
        fulfilled_by INTEGER,
        UNIQUE (guild_id, created_by, idempotency_key),
        CHECK (created_at < draw_at),
        CHECK ((prize_points IS NULL) <> (shop_item_id IS NULL)),
        CHECK ((shop_item_name IS NULL) = (shop_item_id IS NULL)),
        CHECK (shop_item_id IS NOT NULL OR stock_reserved = 0),
        CHECK ((status = 'open') = (drawn_at IS NULL)),
        CHECK (drawn_at IS NULL OR drawn_at >= draw_at),
        CHECK ((status = 'open') = (eligible_count IS NULL)),
        CHECK ((status = 'drawn') = (winner_user_id IS NOT NULL)),
        CHECK (status <> 'drawn' OR eligible_count > 0),
        CHECK (status <> 'empty' OR eligible_count = 0),
        CHECK (status <> 'open' OR result_message_id IS NULL),
        CHECK ((fulfillment_message_id IS NULL) = (fulfillment_channel_id IS NULL)),
        CHECK ((fulfilled_at IS NULL) = (fulfilled_by IS NULL)),
        CHECK ((fulfilled_at IS NULL AND fulfillment_message_id IS NULL)
               OR (status = 'drawn' AND shop_item_id IS NOT NULL))
    );
    CREATE INDEX god_giveaways_guild_schedule
        ON god_giveaways(guild_id, draw_at, giveaway_id) WHERE status = 'open';
    CREATE INDEX god_giveaways_guild_history ON god_giveaways(guild_id, created_at DESC);
    CREATE UNIQUE INDEX god_giveaways_announcement
        ON god_giveaways(guild_id, discord_message_id) WHERE discord_message_id IS NOT NULL;
    CREATE UNIQUE INDEX god_giveaways_result_notice
        ON god_giveaways(guild_id, result_message_id) WHERE result_message_id IS NOT NULL;
    CREATE UNIQUE INDEX god_giveaways_fulfillment_notice
        ON god_giveaways(guild_id, fulfillment_message_id) WHERE fulfillment_message_id IS NOT NULL;

    CREATE TABLE god_giveaway_entries (
        giveaway_id TEXT NOT NULL REFERENCES god_giveaways(giveaway_id),
        user_id INTEGER NOT NULL,
        joined_at TEXT NOT NULL,
        PRIMARY KEY (giveaway_id, user_id)
    ) WITHOUT ROWID;

    CREATE TRIGGER god_giveaway_entries_closed BEFORE INSERT ON god_giveaway_entries
    WHEN NOT EXISTS (
        SELECT 1 FROM god_giveaways
        WHERE giveaway_id = NEW.giveaway_id AND status = 'open'
          AND discord_message_id IS NOT NULL AND NEW.joined_at < draw_at
    )
    BEGIN SELECT RAISE(ABORT, 'This giveaway is closed'); END;
    CREATE TRIGGER god_giveaway_entries_no_update BEFORE UPDATE ON god_giveaway_entries
    BEGIN SELECT RAISE(ABORT, 'Giveaway entries are immutable'); END;
    CREATE TRIGGER god_giveaway_entries_no_delete BEFORE DELETE ON god_giveaway_entries
    BEGIN SELECT RAISE(ABORT, 'Giveaway entries are immutable'); END;

    CREATE TRIGGER god_giveaways_definition_no_update
    BEFORE UPDATE OF giveaway_id, guild_id, channel_id, created_by, idempotency_key,
                     prize_title, prize_points, shop_item_id, shop_item_name,
                     stock_reserved, draw_at, created_at ON god_giveaways
    BEGIN SELECT RAISE(ABORT, 'Giveaway definition is immutable'); END;
    CREATE TRIGGER god_giveaways_outcome_no_update
    BEFORE UPDATE OF status, winner_user_id, eligible_count, drawn_at ON god_giveaways
    WHEN OLD.status <> 'open'
    BEGIN SELECT RAISE(ABORT, 'Giveaway outcome is immutable'); END;
    CREATE TRIGGER god_giveaways_receipts_no_update
    BEFORE UPDATE OF discord_message_id, result_message_id, fulfilled_at, fulfilled_by,
                     fulfillment_channel_id, fulfillment_message_id ON god_giveaways
    WHEN (OLD.discord_message_id IS NOT NULL AND OLD.discord_message_id IS NOT NEW.discord_message_id)
         OR (OLD.result_message_id IS NOT NULL AND OLD.result_message_id IS NOT NEW.result_message_id)
         OR (OLD.fulfilled_at IS NOT NULL AND (OLD.fulfilled_at IS NOT NEW.fulfilled_at
                                             OR OLD.fulfilled_by IS NOT NEW.fulfilled_by))
         OR (OLD.fulfillment_message_id IS NOT NULL
             AND (OLD.fulfillment_message_id IS NOT NEW.fulfillment_message_id
                  OR OLD.fulfillment_channel_id IS NOT NEW.fulfillment_channel_id))
    BEGIN SELECT RAISE(ABORT, 'Giveaway receipt is immutable'); END;
    CREATE TRIGGER god_giveaways_no_delete BEFORE DELETE ON god_giveaways
    BEGIN SELECT RAISE(ABORT, 'Giveaway history is immutable'); END;

    CREATE TRIGGER live_economy_god_giveaways_insert AFTER INSERT ON god_giveaways
    BEGIN UPDATE live_topic_versions SET version = version + 1 WHERE topic = 'economy'; END;
    CREATE TRIGGER live_economy_god_giveaways_update AFTER UPDATE ON god_giveaways
    BEGIN UPDATE live_topic_versions SET version = version + 1 WHERE topic = 'economy'; END;
    CREATE TRIGGER live_economy_god_giveaway_entries_insert AFTER INSERT ON god_giveaway_entries
    BEGIN UPDATE live_topic_versions SET version = version + 1 WHERE topic = 'economy'; END;
"""
