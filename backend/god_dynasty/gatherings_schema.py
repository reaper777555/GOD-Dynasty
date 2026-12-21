"""Private gathering records and append-only changes."""

GATHERINGS_SCHEMA = """
    CREATE TABLE family_gatherings (
        id TEXT PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 120),
        status TEXT NOT NULL CHECK (status IN ('active', 'saved')),
        version INTEGER NOT NULL CHECK (version > 0),
        created_at TEXT NOT NULL,
        saved_at TEXT,
        observed_at TEXT,
        source_status TEXT NOT NULL CHECK (
            source_status IN ('ready', 'stale', 'awaiting_capture', 'unavailable')
        ),
        CHECK ((status = 'saved') = (saved_at IS NOT NULL))
    );
    CREATE INDEX family_gatherings_archive ON family_gatherings(guild_id, created_at DESC, id DESC);

    CREATE TABLE family_gathering_participants (
        gathering_id TEXT NOT NULL REFERENCES family_gatherings(id),
        static_id TEXT NOT NULL,
        name TEXT NOT NULL,
        rank TEXT,
        online INTEGER CHECK (online IN (0, 1)),
        attendance TEXT NOT NULL CHECK (attendance IN ('unmarked', 'attended', 'absent')),
        PRIMARY KEY (gathering_id, static_id)
    ) WITHOUT ROWID;

    CREATE TABLE family_gathering_changes (
        gathering_id TEXT NOT NULL REFERENCES family_gatherings(id),
        guild_id INTEGER NOT NULL,
        version INTEGER NOT NULL CHECK (version > 0),
        actor_user_id INTEGER NOT NULL,
        action TEXT NOT NULL CHECK (action IN ('create', 'update', 'save', 'reopen')),
        operation_key TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_hash TEXT NOT NULL,
        detail_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (gathering_id, version),
        UNIQUE (guild_id, actor_user_id, operation_key, idempotency_key)
    ) WITHOUT ROWID;
    CREATE TRIGGER family_gathering_changes_no_update
      BEFORE UPDATE ON family_gathering_changes
      BEGIN SELECT RAISE(ABORT, 'gathering changes are append-only'); END;
    CREATE TRIGGER family_gathering_changes_no_delete
      BEFORE DELETE ON family_gathering_changes
      BEGIN SELECT RAISE(ABORT, 'gathering changes are append-only'); END;
"""

GATHERINGS_SCHEDULE_SCHEMA = """
    ALTER TABLE family_gatherings ADD COLUMN template_key TEXT
        CHECK (template_key IN ('capture','bank','meeting','custom'));
    ALTER TABLE family_gatherings ADD COLUMN starts_at TEXT;
    ALTER TABLE family_gatherings ADD COLUMN location TEXT CHECK (length(location) BETWEEN 1 AND 200);
    ALTER TABLE family_gatherings ADD COLUMN voice_channel_id TEXT;
    ALTER TABLE family_gatherings ADD COLUMN rsvp_snapshot_json TEXT;

    ALTER TABLE family_gathering_participants ADD COLUMN attendance_version INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE family_gathering_participants ADD COLUMN attendance_actor_user_id INTEGER;
    ALTER TABLE family_gathering_participants ADD COLUMN attendance_updated_at TEXT;
    ALTER TABLE family_gathering_participants ADD COLUMN canonical_static_id TEXT;
    ALTER TABLE family_gathering_participants ADD COLUMN characters_json TEXT;
    ALTER TABLE family_gathering_participants ADD COLUMN voice_state TEXT
        CHECK (voice_state IN ('in_channel','outside','unknown'));
    ALTER TABLE family_gathering_participants ADD COLUMN voice_observed_at TEXT;

    CREATE TABLE family_gathering_publications (
        gathering_id TEXT PRIMARY KEY REFERENCES family_gatherings(id),
        revision INTEGER NOT NULL CHECK (revision > 0),
        delivered_revision INTEGER NOT NULL DEFAULT 0 CHECK (delivered_revision BETWEEN 0 AND revision),
        discord_channel_id TEXT NOT NULL,
        discord_message_id TEXT,
        CHECK ((delivered_revision > 0) = (discord_message_id IS NOT NULL))
    ) WITHOUT ROWID;

    CREATE TABLE family_gathering_rsvps (
        gathering_id TEXT NOT NULL REFERENCES family_gatherings(id),
        user_id INTEGER NOT NULL,
        primary_static_id TEXT NOT NULL,
        binding_revision INTEGER NOT NULL,
        response TEXT NOT NULL CHECK (response IN ('going','late','declined')),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (gathering_id, user_id)
    ) WITHOUT ROWID;

    CREATE TABLE family_gathering_channels (
        guild_id INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('voice','text')),
        channel_id TEXT NOT NULL,
        name TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        PRIMARY KEY (guild_id, kind, channel_id)
    ) WITHOUT ROWID;

    CREATE TABLE family_gathering_voice_snapshots (
        guild_id INTEGER NOT NULL,
        channel_id TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        user_ids_json TEXT NOT NULL,
        PRIMARY KEY (guild_id, channel_id)
    ) WITHOUT ROWID;
"""

GATHERINGS_GROUP_SCHEMA = """
    ALTER TABLE family_gatherings ADD COLUMN template_extension TEXT CHECK (template_extension = 'drop');
    ALTER TABLE family_gatherings ADD COLUMN group_id TEXT
        CHECK (length(group_id) BETWEEN 1 AND 12 AND group_id NOT GLOB '*[^A-Z0-9]*');
    ALTER TABLE family_gatherings ADD COLUMN group_tag TEXT CHECK (length(group_tag) BETWEEN 1 AND 48);
    ALTER TABLE family_gatherings ADD COLUMN reminder_minutes_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_valid(reminder_minutes_json) AND json_type(reminder_minutes_json) = 'array');

    CREATE TABLE family_gathering_reminder_receipts (
        gathering_id TEXT NOT NULL REFERENCES family_gatherings(id),
        offset_minutes INTEGER NOT NULL CHECK (offset_minutes BETWEEN 1 AND 180),
        discord_channel_id TEXT NOT NULL,
        discord_message_id TEXT NOT NULL,
        sent_at TEXT NOT NULL,
        PRIMARY KEY (gathering_id, offset_minutes)
    ) WITHOUT ROWID;
"""

GATHERINGS_TELEGRAM_SCHEMA = """
    CREATE TABLE family_telegram_capture_receipts (
        guild_id INTEGER NOT NULL,
        message_key TEXT NOT NULL CHECK (length(message_key) = 64),
        event_key TEXT NOT NULL CHECK (length(event_key) = 64),
        gathering_id TEXT REFERENCES family_gatherings(id),
        created_at TEXT NOT NULL,
        PRIMARY KEY (guild_id, message_key)
    ) WITHOUT ROWID;
    CREATE INDEX family_telegram_capture_event ON family_telegram_capture_receipts(guild_id, event_key);
    CREATE INDEX family_telegram_capture_gathering ON family_telegram_capture_receipts(guild_id, gathering_id);
"""

GATHERINGS_CAPTURE_PROGRESS_SCHEMA = """
    ALTER TABLE family_telegram_capture_receipts ADD COLUMN received_at TEXT;

    CREATE TABLE family_gathering_capture_ping_receipts (
        gathering_id TEXT NOT NULL REFERENCES family_gatherings(id),
        number INTEGER NOT NULL CHECK (number BETWEEN 1 AND 5),
        discord_channel_id TEXT NOT NULL,
        discord_message_id TEXT NOT NULL,
        sent_at TEXT NOT NULL,
        PRIMARY KEY (gathering_id, number)
    ) WITHOUT ROWID;
"""
