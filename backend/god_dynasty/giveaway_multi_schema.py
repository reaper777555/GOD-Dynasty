"""Extend the standalone v53 giveaway history to support manual prizes and multiple winners."""

GIVEAWAY_MULTI_WINNER_SCHEMA = """
    CREATE TABLE god_giveaways_next (
        giveaway_id TEXT PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL,
        created_by INTEGER NOT NULL,
        idempotency_key TEXT NOT NULL,
        prize_title TEXT NOT NULL CHECK (length(prize_title) BETWEEN 1 AND 120),
        prize_description TEXT NOT NULL DEFAULT '' CHECK (length(prize_description) <= 500),
        prize_kind TEXT NOT NULL CHECK (prize_kind IN ('points', 'shop', 'manual')),
        prize_points INTEGER CHECK (prize_points BETWEEN 1 AND 1000000),
        shop_item_id TEXT REFERENCES shop_items(item_id),
        shop_item_name TEXT,
        winner_limit INTEGER NOT NULL DEFAULT 1 CHECK (winner_limit BETWEEN 1 AND 100),
        stock_reserved INTEGER NOT NULL CHECK (stock_reserved BETWEEN 0 AND winner_limit),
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
        CHECK ((prize_kind = 'points') = (prize_points IS NOT NULL)),
        CHECK ((prize_kind = 'shop') = (shop_item_id IS NOT NULL)),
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
               OR (status = 'drawn' AND prize_kind IN ('shop', 'manual')))
    );
    INSERT INTO god_giveaways_next (
        giveaway_id, guild_id, channel_id, created_by, idempotency_key, prize_title,
        prize_kind, prize_points, shop_item_id, shop_item_name, stock_reserved, draw_at, created_at,
        status, discord_message_id, winner_user_id, eligible_count, drawn_at, result_message_id,
        fulfillment_channel_id, fulfillment_message_id, fulfilled_at, fulfilled_by
    ) SELECT giveaway_id, guild_id, channel_id, created_by, idempotency_key, prize_title,
        CASE WHEN prize_points IS NOT NULL THEN 'points' ELSE 'shop' END, prize_points, shop_item_id,
        shop_item_name, stock_reserved, draw_at, created_at, status, discord_message_id,
        winner_user_id, eligible_count, drawn_at, result_message_id, fulfillment_channel_id,
        fulfillment_message_id, fulfilled_at, fulfilled_by FROM god_giveaways;

    CREATE TABLE god_giveaway_entries_next (
        giveaway_id TEXT NOT NULL REFERENCES god_giveaways_next(giveaway_id),
        user_id INTEGER NOT NULL,
        joined_at TEXT NOT NULL,
        last_joined_at TEXT NOT NULL,
        withdrawn_at TEXT,
        PRIMARY KEY (giveaway_id, user_id),
        CHECK (last_joined_at >= joined_at),
        CHECK (withdrawn_at IS NULL OR withdrawn_at >= last_joined_at)
    ) WITHOUT ROWID;
    INSERT INTO god_giveaway_entries_next(giveaway_id, user_id, joined_at, last_joined_at)
        SELECT giveaway_id, user_id, joined_at, joined_at FROM god_giveaway_entries;

    DROP TABLE god_giveaway_entries;
    DROP TABLE god_giveaways;
    ALTER TABLE god_giveaways_next RENAME TO god_giveaways;
    ALTER TABLE god_giveaway_entries_next RENAME TO god_giveaway_entries;

    CREATE INDEX god_giveaways_guild_schedule
        ON god_giveaways(guild_id, draw_at, giveaway_id) WHERE status = 'open';
    CREATE INDEX god_giveaways_guild_history ON god_giveaways(guild_id, created_at DESC);
    CREATE UNIQUE INDEX god_giveaways_announcement
        ON god_giveaways(guild_id, discord_message_id) WHERE discord_message_id IS NOT NULL;
    CREATE UNIQUE INDEX god_giveaways_result_notice
        ON god_giveaways(guild_id, result_message_id) WHERE result_message_id IS NOT NULL;
    CREATE UNIQUE INDEX god_giveaways_fulfillment_notice
        ON god_giveaways(guild_id, fulfillment_message_id) WHERE fulfillment_message_id IS NOT NULL;
    CREATE INDEX god_giveaway_entries_user ON god_giveaway_entries(user_id, giveaway_id);

    CREATE TABLE god_giveaway_winners (
        giveaway_id TEXT NOT NULL REFERENCES god_giveaways(giveaway_id),
        position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 100),
        user_id INTEGER NOT NULL,
        fulfilled_at TEXT,
        fulfilled_by INTEGER,
        PRIMARY KEY (giveaway_id, position),
        UNIQUE (giveaway_id, user_id),
        CHECK ((fulfilled_at IS NULL) = (fulfilled_by IS NULL))
    ) WITHOUT ROWID;
    INSERT INTO god_giveaway_winners(giveaway_id, position, user_id, fulfilled_at, fulfilled_by)
        SELECT giveaway_id, 1, winner_user_id, fulfilled_at, fulfilled_by
        FROM god_giveaways WHERE winner_user_id IS NOT NULL;

    CREATE TABLE god_giveaway_entry_events (
        event_id INTEGER PRIMARY KEY,
        giveaway_id TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('joined', 'fq_lost')),
        recorded_at TEXT NOT NULL,
        FOREIGN KEY (giveaway_id, user_id) REFERENCES god_giveaway_entries(giveaway_id, user_id)
    );
    CREATE INDEX god_giveaway_entry_event_history ON god_giveaway_entry_events(giveaway_id, user_id, event_id);
    INSERT INTO god_giveaway_entry_events(giveaway_id, user_id, state, recorded_at)
        SELECT giveaway_id, user_id, 'joined', joined_at FROM god_giveaway_entries;

    CREATE TRIGGER god_giveaway_entries_closed BEFORE INSERT ON god_giveaway_entries
    WHEN NOT EXISTS (
        SELECT 1 FROM god_giveaways
        WHERE giveaway_id = NEW.giveaway_id AND status = 'open'
          AND discord_message_id IS NOT NULL AND NEW.joined_at < draw_at
    )
    BEGIN SELECT RAISE(ABORT, 'This giveaway is closed'); END;
    CREATE TRIGGER god_giveaway_entries_no_update
    BEFORE UPDATE OF giveaway_id, user_id, joined_at ON god_giveaway_entries
    BEGIN SELECT RAISE(ABORT, 'Giveaway entry identity is immutable'); END;
    CREATE TRIGGER god_giveaway_entries_open_only BEFORE UPDATE OF last_joined_at, withdrawn_at ON god_giveaway_entries
    WHEN NOT EXISTS (SELECT 1 FROM god_giveaways WHERE giveaway_id = NEW.giveaway_id AND status = 'open')
    BEGIN SELECT RAISE(ABORT, 'Giveaway entry is closed'); END;
    CREATE TRIGGER god_giveaway_entries_no_delete BEFORE DELETE ON god_giveaway_entries
    BEGIN SELECT RAISE(ABORT, 'Giveaway entries are immutable'); END;
    CREATE TRIGGER god_giveaway_entry_events_no_update BEFORE UPDATE ON god_giveaway_entry_events
    BEGIN SELECT RAISE(ABORT, 'Giveaway entry history is immutable'); END;
    CREATE TRIGGER god_giveaway_entry_events_no_delete BEFORE DELETE ON god_giveaway_entry_events
    BEGIN SELECT RAISE(ABORT, 'Giveaway entry history is immutable'); END;

    CREATE TRIGGER god_giveaway_winners_validate BEFORE INSERT ON god_giveaway_winners
    WHEN NOT EXISTS (
        SELECT 1 FROM god_giveaways WHERE giveaway_id = NEW.giveaway_id
          AND status = 'open' AND NEW.position <= winner_limit
    )
    BEGIN SELECT RAISE(ABORT, 'Giveaway winner slot is closed'); END;
    CREATE TRIGGER god_giveaway_winners_no_update BEFORE UPDATE OF giveaway_id, position, user_id ON god_giveaway_winners
    BEGIN SELECT RAISE(ABORT, 'Giveaway winner is immutable'); END;
    CREATE TRIGGER god_giveaway_winners_fulfillment_once BEFORE UPDATE OF fulfilled_at, fulfilled_by ON god_giveaway_winners
    WHEN OLD.fulfilled_at IS NOT NULL OR NOT EXISTS (
        SELECT 1 FROM god_giveaways WHERE giveaway_id = NEW.giveaway_id
          AND status = 'drawn' AND prize_kind IN ('shop', 'manual')
    )
    BEGIN SELECT RAISE(ABORT, 'Giveaway winner fulfillment is immutable'); END;
    CREATE TRIGGER god_giveaway_winners_no_delete BEFORE DELETE ON god_giveaway_winners
    BEGIN SELECT RAISE(ABORT, 'Giveaway winner is immutable'); END;

    CREATE TRIGGER god_giveaways_definition_no_update
    BEFORE UPDATE OF giveaway_id, guild_id, channel_id, created_by, idempotency_key,
                     prize_title, prize_description, prize_kind, prize_points, shop_item_id, shop_item_name,
                     winner_limit, stock_reserved, draw_at, created_at ON god_giveaways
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
    CREATE TRIGGER live_economy_god_giveaway_entries_update AFTER UPDATE ON god_giveaway_entries
    BEGIN UPDATE live_topic_versions SET version = version + 1 WHERE topic = 'economy'; END;
    CREATE TRIGGER live_economy_god_giveaway_winners_update AFTER UPDATE ON god_giveaway_winners
    BEGIN UPDATE live_topic_versions SET version = version + 1 WHERE topic = 'economy'; END;
"""
