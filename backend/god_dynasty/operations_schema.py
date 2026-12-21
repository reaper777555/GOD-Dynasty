"""Storage for family operations and their tournament results."""

OPERATIONS_SCHEMA = """
    CREATE TABLE family_operations (
        id TEXT PRIMARY KEY NOT NULL,
        title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 120),
        starts_at INTEGER NOT NULL,
        ends_at INTEGER NOT NULL CHECK (ends_at > starts_at),
        channel_ids TEXT NOT NULL CHECK (json_valid(channel_ids) AND json_type(channel_ids) = 'array'),
        voice_step_minutes INTEGER NOT NULL CHECK (voice_step_minutes BETWEEN 1 AND 240),
        voice_max_points INTEGER NOT NULL CHECK (voice_max_points BETWEEN 0 AND 1000),
        prizes TEXT NOT NULL CHECK (json_valid(prizes) AND json_type(prizes) = 'object'),
        state TEXT NOT NULL CHECK (state IN ('draft', 'published', 'finalized', 'cancelled')),
        created_by INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        finalized_at INTEGER,
        create_request_hash TEXT CHECK (create_request_hash IS NULL OR length(create_request_hash) = 64),
        CHECK ((state = 'finalized') = (finalized_at IS NOT NULL))
    );
    CREATE INDEX family_operations_state_starts ON family_operations(state, starts_at DESC);

    CREATE TABLE family_operation_submissions (
        operation_id TEXT NOT NULL REFERENCES family_operations(id),
        user_id INTEGER NOT NULL,
        ticket_id TEXT NOT NULL UNIQUE REFERENCES support_tickets(ticket_id),
        submitted_at INTEGER NOT NULL,
        PRIMARY KEY (operation_id, user_id)
    ) WITHOUT ROWID;

    CREATE TABLE family_operation_reviews (
        operation_id TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        challenge_evenings INTEGER NOT NULL CHECK (challenge_evenings BETWEEN 0 AND 2),
        duo INTEGER NOT NULL CHECK (duo IN (0, 1)),
        frame INTEGER NOT NULL CHECK (frame IN (0, 1)),
        market INTEGER NOT NULL CHECK (market IN (0, 1)),
        site INTEGER NOT NULL CHECK (site IN (0, 1)),
        market_merit INTEGER NOT NULL CHECK (market_merit BETWEEN 0 AND 100),
        site_merit INTEGER NOT NULL CHECK (site_merit BETWEEN 0 AND 100),
        reviewed_by INTEGER NOT NULL,
        reviewed_at INTEGER NOT NULL,
        PRIMARY KEY (operation_id, user_id),
        FOREIGN KEY (operation_id, user_id) REFERENCES family_operation_submissions(operation_id, user_id)
    ) WITHOUT ROWID;

    CREATE TABLE family_operation_winners (
        operation_id TEXT NOT NULL REFERENCES family_operations(id),
        slot TEXT NOT NULL CHECK (slot IN ('first', 'second', 'third', 'market', 'site')),
        user_id INTEGER NOT NULL,
        amount INTEGER NOT NULL CHECK (amount > 0),
        paid_at INTEGER,
        paid_by INTEGER,
        PRIMARY KEY (operation_id, slot),
        UNIQUE (operation_id, user_id),
        CHECK ((paid_at IS NULL) = (paid_by IS NULL))
    ) WITHOUT ROWID;

    CREATE TABLE family_operation_results (
        operation_id TEXT NOT NULL REFERENCES family_operations(id),
        user_id INTEGER NOT NULL,
        result TEXT NOT NULL CHECK (json_valid(result) AND json_type(result) = 'object'),
        PRIMARY KEY (operation_id, user_id)
    ) WITHOUT ROWID;
"""

OPERATION_BOX_LOADING_SCHEMA = """
    ALTER TABLE family_operations ADD COLUMN box_loading_points_per_day INTEGER NOT NULL DEFAULT 0
        CHECK (box_loading_points_per_day IN (0, 5, 10));
    ALTER TABLE family_operations ADD COLUMN box_loading_enabled_at INTEGER
        CHECK (box_loading_enabled_at IS NULL OR (box_loading_points_per_day > 0
            AND box_loading_enabled_at >= starts_at AND box_loading_enabled_at < ends_at));

    ALTER TABLE family_gatherings ADD COLUMN template_activity TEXT
        CHECK (template_activity IS NULL OR (template_activity = 'box_loading'
            AND template_key IS 'custom' AND template_extension IS NULL AND starts_at IS NOT NULL));
"""

OPERATION_MARATHON_SCHEMA = """
    ALTER TABLE family_operations ADD COLUMN marathon_evidence_enabled INTEGER NOT NULL DEFAULT 0
        CHECK (marathon_evidence_enabled IN (0, 1));

    CREATE TABLE family_operation_marathon_posts (
        operation_id TEXT NOT NULL,
        guild_id INTEGER NOT NULL CHECK (guild_id > 0),
        channel_id INTEGER NOT NULL CHECK (channel_id > 0),
        user_id INTEGER NOT NULL CHECK (user_id > 0),
        message_id INTEGER NOT NULL CHECK (message_id > 0),
        posted_at INTEGER NOT NULL,
        support_message_id INTEGER NOT NULL UNIQUE REFERENCES support_messages(sequence),
        reviewed_at INTEGER,
        PRIMARY KEY (operation_id, message_id),
        FOREIGN KEY (operation_id, user_id) REFERENCES family_operation_submissions(operation_id, user_id)
    ) WITHOUT ROWID;
    CREATE INDEX family_operation_marathon_posts_user
        ON family_operation_marathon_posts(operation_id, user_id, support_message_id);

    CREATE TABLE family_operation_marathon_scans (
        operation_id TEXT NOT NULL REFERENCES family_operations(id),
        guild_id INTEGER NOT NULL CHECK (guild_id > 0),
        channel_id INTEGER NOT NULL CHECK (channel_id > 0),
        cursor_snowflake INTEGER NOT NULL CHECK (cursor_snowflake >= 0),
        covered_until INTEGER NOT NULL CHECK (covered_until >= 0),
        PRIMARY KEY (operation_id, guild_id, channel_id)
    ) WITHOUT ROWID;
"""
