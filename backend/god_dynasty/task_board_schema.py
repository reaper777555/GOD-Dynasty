TASK_BOARD_SCHEMA = """
CREATE TABLE development_tasks (
    id TEXT PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    search_text TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('todo','in_progress','review','done')),
    priority TEXT NOT NULL CHECK(priority IN ('low','normal','high','urgent')),
    assignee_user_id TEXT,
    assignee_name TEXT,
    due_date TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version > 0),
    CHECK((assignee_user_id IS NULL) = (assignee_name IS NULL))
);
CREATE INDEX development_tasks_guild_status ON development_tasks(guild_id,status,updated_at DESC,id);
CREATE INDEX development_tasks_guild_assignee ON development_tasks(guild_id,assignee_user_id,updated_at DESC,id);

CREATE TABLE development_task_events (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES development_tasks(id),
    actor_user_id TEXT NOT NULL,
    actor_name TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('created','updated')),
    changes_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX development_task_events_task ON development_task_events(task_id,id DESC);

CREATE TABLE development_task_requests (
    guild_id INTEGER NOT NULL,
    actor_user_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES development_tasks(id),
    PRIMARY KEY(guild_id,actor_user_id,request_key)
) WITHOUT ROWID;

CREATE TABLE task_board_revision (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    revision INTEGER NOT NULL CHECK(revision>=0)
);
INSERT INTO task_board_revision VALUES (1,0);
CREATE TRIGGER development_task_events_live AFTER INSERT ON development_task_events
BEGIN UPDATE task_board_revision SET revision=revision+1 WHERE singleton=1; END;
CREATE TRIGGER development_task_events_no_update BEFORE UPDATE ON development_task_events
BEGIN SELECT RAISE(ABORT,'task history is append-only'); END;
CREATE TRIGGER development_task_events_no_delete BEFORE DELETE ON development_task_events
BEGIN SELECT RAISE(ABORT,'task history is append-only'); END;
"""

TASK_DISCUSSION_SCHEMA = """
CREATE TABLE development_task_comments (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES development_tasks(id),
    author_user_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    encrypted_body BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX development_task_comments_task ON development_task_comments(task_id,id DESC);

CREATE TABLE development_task_attachments (
    id INTEGER PRIMARY KEY,
    comment_id INTEGER NOT NULL REFERENCES development_task_comments(id),
    media_type TEXT NOT NULL CHECK(media_type IN ('image/png','image/jpeg','image/webp')),
    size INTEGER NOT NULL CHECK(size BETWEEN 1 AND 4194304),
    encrypted_data BLOB NOT NULL
);
CREATE INDEX development_task_attachments_comment ON development_task_attachments(comment_id,id);

CREATE TABLE development_task_comment_requests (
    guild_id INTEGER NOT NULL,
    actor_user_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    comment_id INTEGER NOT NULL REFERENCES development_task_comments(id),
    PRIMARY KEY(guild_id,actor_user_id,request_key)
) WITHOUT ROWID;

CREATE TRIGGER development_task_comments_live AFTER INSERT ON development_task_comments
BEGIN UPDATE task_board_revision SET revision=revision+1 WHERE singleton=1; END;
"""
