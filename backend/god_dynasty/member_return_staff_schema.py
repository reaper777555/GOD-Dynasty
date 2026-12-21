MEMBER_RETURN_STAFF_SCHEMA = """
    CREATE TABLE member_return_assignments (
        application_id TEXT PRIMARY KEY REFERENCES applications(application_id) ON DELETE CASCADE,
        reviewer_user_id INTEGER NOT NULL,
        assigned_at TEXT NOT NULL,
        due_at TEXT NOT NULL,
        reassigned_count INTEGER NOT NULL DEFAULT 0 CHECK(reassigned_count >= 0),
        overdue_handoffs INTEGER NOT NULL DEFAULT 0 CHECK(overdue_handoffs >= 0)
    ) WITHOUT ROWID;
"""
