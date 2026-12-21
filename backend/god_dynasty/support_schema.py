SUPPORT_SCHEMA = """
CREATE TABLE support_tickets (
    ticket_id TEXT PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    author_user_id INTEGER NOT NULL,
    category TEXT NOT NULL CHECK(category IN ('site','access','static_id','other')),
    status TEXT NOT NULL CHECK(status IN ('new','in_progress','waiting','closed')),
    assignee_user_id INTEGER,
    encrypted_details BLOB NOT NULL,
    static_decision TEXT CHECK(static_decision IN ('approved','declined')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version >= 1)
);
CREATE INDEX support_tickets_author ON support_tickets(guild_id, author_user_id, updated_at DESC, ticket_id DESC);
CREATE INDEX support_tickets_queue ON support_tickets(guild_id, status, updated_at DESC, ticket_id DESC);

CREATE TABLE support_messages (
    sequence INTEGER PRIMARY KEY,
    ticket_id TEXT NOT NULL REFERENCES support_tickets(ticket_id),
    author_user_id INTEGER NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('member','agent','system')),
    kind TEXT NOT NULL,
    encrypted_body BLOB,
    created_at TEXT NOT NULL
);
CREATE INDEX support_messages_ticket ON support_messages(ticket_id, sequence DESC);

CREATE TABLE support_attachments (
    sequence INTEGER PRIMARY KEY REFERENCES support_messages(sequence),
    media_type TEXT NOT NULL CHECK(media_type IN ('image/png','image/jpeg','image/webp')),
    encrypted_data BLOB NOT NULL
) WITHOUT ROWID;

CREATE TABLE support_operations (
    guild_id INTEGER NOT NULL,
    actor_user_id INTEGER NOT NULL,
    operation_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    ticket_id TEXT NOT NULL REFERENCES support_tickets(ticket_id),
    PRIMARY KEY(guild_id, actor_user_id, operation_key)
) WITHOUT ROWID;
"""

SUPPORT_LEGACY_REVIEW_RECEIPT_SCHEMA = """
CREATE TABLE support_legacy_review_receipts (
    guild_id INTEGER NOT NULL,
    actor_user_id INTEGER NOT NULL,
    operation_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    PRIMARY KEY (guild_id, actor_user_id, operation_key),
    FOREIGN KEY (guild_id, actor_user_id, operation_key)
        REFERENCES support_operations(guild_id, actor_user_id, operation_key) ON DELETE CASCADE
) WITHOUT ROWID;
"""

SUPPORT_FEEDBACK_SCHEMA = """
CREATE TABLE support_feedback (
    ticket_id TEXT PRIMARY KEY REFERENCES support_tickets(ticket_id),
    decision TEXT CHECK(decision IN ('approved','declined')),
    reviewed_by INTEGER CHECK(reviewed_by > 0),
    reviewed_at TEXT,
    reward_role_id INTEGER CHECK(reward_role_id > 0),
    role_status TEXT CHECK(role_status IN ('pending','granted','ineligible')),
    CHECK(
        (decision IS NULL AND reviewed_by IS NULL AND reviewed_at IS NULL
            AND reward_role_id IS NULL AND role_status IS NULL)
        OR
        (decision IS NOT NULL AND decision='declined' AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL
            AND reward_role_id IS NULL AND role_status IS NULL)
        OR
        (decision IS NOT NULL AND decision='approved' AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL
            AND reward_role_id IS NOT NULL AND role_status IS NOT NULL)
    )
) WITHOUT ROWID;
"""
