"""Storage for the Static ID binding and deferred Discord nickname updates."""

MEMBER_IDENTITY_MIGRATION = """
    CREATE TABLE member_identities (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        static_id TEXT NOT NULL,
        display_name TEXT NOT NULL,
        proof TEXT NOT NULL CHECK (proof IN ('submitted', 'accepted', 'roster', 'admin')),
        revision INTEGER NOT NULL CHECK (revision > 0),
        applied_revision INTEGER NOT NULL DEFAULT 0 CHECK (applied_revision BETWEEN 0 AND revision),
        next_attempt INTEGER NOT NULL DEFAULT 0,
        failure_count INTEGER NOT NULL DEFAULT 0,
        changed_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id)
    ) WITHOUT ROWID;
    CREATE UNIQUE INDEX member_identities_verified_static
        ON member_identities(guild_id, static_id) WHERE proof<>'submitted';
    CREATE INDEX member_identities_pending_nickname
        ON member_identities(guild_id, next_attempt, user_id) WHERE applied_revision<revision;
    CREATE TABLE member_identity_legacy_runs (
        guild_id INTEGER PRIMARY KEY,
        completed_at INTEGER NOT NULL
    );
    CREATE TABLE member_identity_legacy_conflicts (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        detected_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id)
    ) WITHOUT ROWID;
    CREATE TABLE member_identity_changes (
        guild_id INTEGER NOT NULL,
        ticket_id TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        actor_user_id INTEGER NOT NULL,
        encrypted_detail BLOB NOT NULL,
        occurred_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, ticket_id)
    ) WITHOUT ROWID;
    CREATE TRIGGER member_identity_changes_no_update
        BEFORE UPDATE ON member_identity_changes BEGIN SELECT RAISE(ABORT, 'identity change audit is append-only'); END;
    CREATE TRIGGER member_identity_changes_no_delete
        BEFORE DELETE ON member_identity_changes BEGIN SELECT RAISE(ABORT, 'identity change audit is append-only'); END;
"""

MEMBER_IDENTITY_BINDING_MIGRATION = """
    ALTER TABLE member_identities ADD COLUMN binding_revision INTEGER NOT NULL DEFAULT 1 CHECK (binding_revision > 0);
    ALTER TABLE member_identities ADD COLUMN binding_changed_at INTEGER NOT NULL DEFAULT 0 CHECK (binding_changed_at >= 0);
    UPDATE member_identities SET binding_revision=revision, binding_changed_at=changed_at;

    CREATE TRIGGER member_identities_binding_insert AFTER INSERT ON member_identities
    BEGIN
        UPDATE member_identities SET binding_revision=NEW.revision, binding_changed_at=NEW.changed_at
        WHERE guild_id=NEW.guild_id AND user_id=NEW.user_id;
    END;

    CREATE TRIGGER member_identities_binding_update AFTER UPDATE OF static_id,proof ON member_identities
    WHEN OLD.static_id IS NOT NEW.static_id OR OLD.proof IS NOT NEW.proof
    BEGIN
        UPDATE member_identities SET binding_revision=max(NEW.revision,OLD.binding_revision+1),
            binding_changed_at=max(NEW.changed_at,OLD.binding_changed_at)
        WHERE guild_id=NEW.guild_id AND user_id=NEW.user_id;
    END;

    CREATE TRIGGER member_identities_binding_approved AFTER INSERT ON member_identity_changes
    BEGIN
        UPDATE member_identities SET binding_revision=max(binding_revision+1,revision),
            binding_changed_at=max(binding_changed_at,NEW.occurred_at)
        WHERE guild_id=NEW.guild_id AND user_id=NEW.user_id AND proof='admin';
    END;
"""

APPLICATION_STATIC_RESERVATION_MIGRATION = """
    CREATE TABLE application_static_reservations (
        application_id TEXT PRIMARY KEY REFERENCES applications(application_id) ON DELETE CASCADE,
        application_version INTEGER NOT NULL CHECK (application_version > 0),
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        static_id TEXT NOT NULL,
        binding_revision INTEGER NOT NULL CHECK (binding_revision >= 0),
        discord_joined_at TEXT,
        role_was_present INTEGER CHECK (role_was_present IN (0, 1)),
        CHECK ((discord_joined_at IS NULL) = (role_was_present IS NULL)),
        UNIQUE (guild_id, static_id),
        UNIQUE (guild_id, user_id)
    ) WITHOUT ROWID;

    CREATE TRIGGER member_identities_reserved_insert BEFORE INSERT ON member_identities
    WHEN NOT EXISTS (SELECT 1 FROM member_identities WHERE guild_id=NEW.guild_id AND user_id=NEW.user_id)
      AND EXISTS (
        SELECT 1 FROM application_static_reservations r WHERE r.guild_id=NEW.guild_id
          AND (r.user_id=NEW.user_id OR (NEW.proof<>'submitted' AND r.static_id=NEW.static_id))
    ) BEGIN SELECT RAISE(ABORT, 'Static ID reserved for a pending application'); END;

    CREATE TRIGGER member_identities_reserved_update BEFORE UPDATE OF guild_id, user_id, static_id, proof ON member_identities
    WHEN (OLD.guild_id, OLD.user_id, OLD.static_id, OLD.proof) IS NOT (NEW.guild_id, NEW.user_id, NEW.static_id, NEW.proof)
      AND EXISTS (
        SELECT 1 FROM application_static_reservations r WHERE
          (r.guild_id=OLD.guild_id AND r.user_id=OLD.user_id)
          OR (r.guild_id=NEW.guild_id AND (r.user_id=NEW.user_id OR (NEW.proof<>'submitted' AND r.static_id=NEW.static_id)))
    ) BEGIN SELECT RAISE(ABORT, 'Static ID reserved for a pending application'); END;
"""


APPLICATION_NICKNAME_RECEIPTS_MIGRATION = """
    CREATE TABLE application_nickname_receipts (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        application_id TEXT NOT NULL REFERENCES applications(application_id) ON DELETE CASCADE,
        receipt_id TEXT NOT NULL,
        discord_joined_at TEXT NOT NULL,
        encrypted_nicknames BLOB NOT NULL,
        next_attempt INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id,user_id)
    ) WITHOUT ROWID;
"""
