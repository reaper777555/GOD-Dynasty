TASK_BOARD_WORK_SCHEMA = """
CREATE TABLE development_task_work (
    task_id TEXT PRIMARY KEY REFERENCES development_tasks(id),
    criteria TEXT NOT NULL,
    checklist_json TEXT NOT NULL CHECK(json_valid(checklist_json) AND json_type(checklist_json)='array'),
    version INTEGER NOT NULL CHECK(version>0),
    updated_at TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE development_task_work_requests (
    guild_id INTEGER NOT NULL,
    actor_user_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES development_tasks(id),
    PRIMARY KEY(guild_id,actor_user_id,request_key)
) WITHOUT ROWID;
"""
