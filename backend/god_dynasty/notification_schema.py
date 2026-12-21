BROWSER_NOTIFICATIONS_SCHEMA = """
CREATE TABLE browser_notification_preferences (
    user_id INTEGER PRIMARY KEY CHECK(user_id > 0),
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
    staff_access INTEGER NOT NULL CHECK(staff_access IN (0,1)),
    categories TEXT NOT NULL CHECK(json_valid(categories) AND json_type(categories) = 'array'),
    updated_at INTEGER NOT NULL
);

CREATE TABLE browser_push_devices (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES browser_notification_preferences(user_id) ON DELETE CASCADE,
    endpoint_hash TEXT NOT NULL UNIQUE,
    encrypted_subscription BLOB NOT NULL,
    created_at INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX browser_push_devices_user ON browser_push_devices(user_id,created_at,id);

CREATE TABLE browser_notification_events (
    user_id INTEGER NOT NULL REFERENCES browser_notification_preferences(user_id) ON DELETE CASCADE,
    event_key TEXT NOT NULL,
    category TEXT NOT NULL,
    path TEXT NOT NULL,
    staff_only INTEGER NOT NULL CHECK(staff_only IN (0,1)),
    push_tag TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY(user_id,event_key)
) WITHOUT ROWID;
CREATE INDEX browser_notification_events_expiration ON browser_notification_events(expires_at);

CREATE TABLE browser_push_deliveries (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    event_key TEXT NOT NULL,
    device_id TEXT NOT NULL REFERENCES browser_push_devices(id) ON DELETE CASCADE,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    due_at INTEGER NOT NULL,
    claim_token TEXT,
    claim_until INTEGER,
    FOREIGN KEY(user_id,event_key) REFERENCES browser_notification_events(user_id,event_key) ON DELETE CASCADE,
    UNIQUE(user_id,event_key,device_id),
    CHECK((claim_token IS NULL) = (claim_until IS NULL))
);
CREATE INDEX browser_push_deliveries_due ON browser_push_deliveries(due_at,id);
CREATE INDEX browser_push_deliveries_device ON browser_push_deliveries(device_id);
"""
