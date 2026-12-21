IDENTITY_TRANSFER_SCHEMA = """
    CREATE TABLE member_identity_transfer_claims (
        application_id TEXT PRIMARY KEY REFERENCES applications(application_id),
        guild_id INTEGER NOT NULL,
        static_id TEXT NOT NULL,
        old_user_id INTEGER NOT NULL,
        new_user_id INTEGER NOT NULL,
        old_binding_revision INTEGER NOT NULL,
        old_secondary INTEGER NOT NULL CHECK (old_secondary IN (0,1)),
        new_joined_at TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        confirmed_at INTEGER,
        confirmed_by INTEGER,
        source_case_id INTEGER REFERENCES member_return_cases(case_id),
        CHECK (old_user_id<>new_user_id),
        CHECK ((confirmed_at IS NULL) = (confirmed_by IS NULL)),
        CHECK ((confirmed_at IS NULL) = (source_case_id IS NULL))
    ) WITHOUT ROWID;
    CREATE INDEX member_identity_transfer_old_owner
        ON member_identity_transfer_claims(guild_id,old_user_id,confirmed_at);
"""
