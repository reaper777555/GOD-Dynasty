from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from time import monotonic_ns
from typing import Any, TypeVar

import aiosqlite

from .application_delivery import APPLICATION_DELIVERY_SCHEMA
from .checkout_schema import SHOP_CHECKOUT_SCHEMA
from .family_leave import FAMILY_LEAVE_SCHEMA
from .leave_archive import LEAVE_ARCHIVE_SCHEMA
from .gatherings_schema import GATHERINGS_CAPTURE_PROGRESS_SCHEMA
from .gathering_voice_attendance import GATHERING_ANY_VOICE_SCHEMA, GATHERING_VOICE_ATTENDANCE_SCHEMA
from .gatherings_schema import GATHERINGS_GROUP_SCHEMA, GATHERINGS_SCHEDULE_SCHEMA, GATHERINGS_SCHEMA, GATHERINGS_TELEGRAM_SCHEMA
from .member_identity_schema import (
    APPLICATION_NICKNAME_RECEIPTS_MIGRATION,
    APPLICATION_STATIC_RESERVATION_MIGRATION,
    MEMBER_IDENTITY_BINDING_MIGRATION,
    MEMBER_IDENTITY_MIGRATION,
)
from .member_identity_transfer_schema import IDENTITY_TRANSFER_SCHEMA
from .member_return_staff_schema import MEMBER_RETURN_STAFF_SCHEMA
from .giveaway_schema import GIVEAWAY_SCHEMA
from .giveaway_multi_schema import GIVEAWAY_MULTI_WINNER_SCHEMA
from .sqlite_write_timing import SQLiteWriteTiming
from .notification_schema import BROWSER_NOTIFICATIONS_SCHEMA
from .support_schema import SUPPORT_FEEDBACK_SCHEMA, SUPPORT_LEGACY_REVIEW_RECEIPT_SCHEMA, SUPPORT_SCHEMA
from .operations_schema import OPERATION_BOX_LOADING_SCHEMA, OPERATION_MARATHON_SCHEMA, OPERATIONS_SCHEMA
from .task_board_schema import TASK_BOARD_SCHEMA, TASK_DISCUSSION_SCHEMA
from .task_board_work_schema import TASK_BOARD_WORK_SCHEMA


_WriteResult = TypeVar("_WriteResult")


def sqlite_lock_contention(error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
    return str(error) in {"database is locked", "database table is locked"}


async def retry_sqlite_lock(write: Callable[..., Awaitable[_WriteResult]], *args: Any,
                            retry_delays: Sequence[float], **kwargs: Any) -> _WriteResult:
    """Retry a database-only operation after transient SQLite lock contention."""
    for delay in retry_delays:
        try:
            return await write(*args, **kwargs)
        except sqlite3.OperationalError as error:
            if not sqlite_lock_contention(error):
                raise
            await asyncio.sleep(delay)
    return await write(*args, **kwargs)


_M14_LIVE_TOPICS = (
    "applications", "activity", "economy", "news", "news_public", "leaderboard",
    "roster", "audit", "settings",
)
LIVE_TOPICS = _M14_LIVE_TOPICS

_PRIVATE_UPLOAD_REMOVAL_MIGRATION = """
    ALTER TABLE private_uploads ADD COLUMN unclaimed_file_removed_at TEXT;
    CREATE INDEX IF NOT EXISTS idx_private_uploads_removal_due ON private_uploads(storage_name)
        WHERE claimed_application_id IS NULL AND deleted_at IS NOT NULL AND unclaimed_file_removed_at IS NULL;
"""


def _live_topic_migration() -> str:
    updates = {"INSERT": "", "UPDATE": "", "DELETE": ""}
    insert_only = {"INSERT": ""}
    active_role = "{row}.has_family_role=1 OR {row}.is_recruiter=1"
    public_news = "{row}.status='published' AND {row}.published_at IS NOT NULL"
    observations_relevant = " OR ".join(active_role.format(row=row) for row in ("OLD", "NEW"))
    observations_changed = " OR ".join(
        f"OLD.{field} IS NOT NEW.{field}" for field in ("has_family_role", "is_recruiter", "display_name", "assigned_at")
    )
    leaderboard_changed = " OR ".join(
        f"OLD.{field} IS NOT NEW.{field}" for field in ("user_id", "activity_date", "total_score")
    )
    sources = (
        ("applications", "applications", updates),
        ("applications", "web_audit_events", {"INSERT": "NEW.action='application_interview_call'"}),
        ("activity", "activity_daily", updates),
        ("activity", "text_activity_events", {"INSERT": "NEW.scoring_eligible=1"}),
        ("activity", "voice_activity_segments", insert_only),
        ("leaderboard", "activity_daily", {**updates, "UPDATE": leaderboard_changed}),
        ("economy", "shop_items", updates),
        ("economy", "shop_orders", updates),
        ("economy", "points_ledger", insert_only),
        ("economy", "wallet_ledger", insert_only),
        ("economy", "raffle_tickets", insert_only),
        ("economy", "raffle_weeks", updates),
        ("economy", "raffle_draws", insert_only),
        ("news", "project_news", updates),
        ("news_public", "project_news", {
            "INSERT": public_news.format(row="NEW"),
            "UPDATE": " OR ".join(f"({public_news.format(row=row)})" for row in ("OLD", "NEW")),
            "DELETE": public_news.format(row="OLD"),
        }),
        ("roster", "family_roster_snapshots", updates),
        ("roster", "family_member_observations", {
            "INSERT": active_role.format(row="NEW"),
            "UPDATE": f"({observations_relevant}) AND ({observations_changed})",
            "DELETE": active_role.format(row="OLD"),
        }),
        ("audit", "web_audit_events", insert_only),
        ("settings", "service_settings", updates),
        ("settings", "discord_channel_bindings", updates),
    )
    topics = ", ".join(f"'{topic}'" for topic in _M14_LIVE_TOPICS)
    defaults = ", ".join(f"('{topic}', 0)" for topic in _M14_LIVE_TOPICS)
    statements = [f"""
        CREATE TABLE live_topic_versions (
            topic TEXT PRIMARY KEY CHECK (topic IN ({topics})),
            version INTEGER NOT NULL CHECK (typeof(version)='integer' AND version >= 0)
        ) WITHOUT ROWID;
        INSERT INTO live_topic_versions(topic, version) VALUES {defaults};
    """]
    for topic, table, operations in sources:
        for operation, condition in operations.items():
            when = f"WHEN {condition}" if condition else ""
            statements.append(f"""
                CREATE TRIGGER live_{topic}_{table}_{operation.lower()}
                AFTER {operation} ON {table} {when}
                BEGIN
                    UPDATE live_topic_versions SET version=version+1 WHERE topic='{topic}';
                END;
            """)
    return "\n".join(statements)


MIGRATIONS: tuple[tuple[int, str, str], ...] = (
    (
        1,
        "initial_core",
        """
        CREATE TABLE IF NOT EXISTS text_activity_events (
            event_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            occurred_at INTEGER NOT NULL,
            activity_date TEXT NOT NULL,
            window_start INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_text_activity_day_user
            ON text_activity_events(activity_date, user_id);
        CREATE INDEX IF NOT EXISTS idx_text_activity_window_channel
            ON text_activity_events(activity_date, window_start, channel_id, user_id);
        CREATE INDEX IF NOT EXISTS idx_text_activity_cooldown
            ON text_activity_events(user_id, channel_id, occurred_at DESC);
        CREATE INDEX IF NOT EXISTS idx_text_activity_user_time
            ON text_activity_events(user_id, occurred_at DESC);

        CREATE TABLE IF NOT EXISTS voice_activity_segments (
            segment_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            started_at INTEGER NOT NULL,
            ended_at INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            CHECK (ended_at > started_at)
        );
        CREATE INDEX IF NOT EXISTS idx_voice_activity_overlap
            ON voice_activity_segments(started_at, ended_at, user_id);

        CREATE TABLE IF NOT EXISTS activity_daily (
            user_id INTEGER NOT NULL,
            activity_date TEXT NOT NULL,
            text_score INTEGER NOT NULL,
            voice_score INTEGER NOT NULL,
            total_score INTEGER NOT NULL,
            text_messages INTEGER NOT NULL,
            voice_seconds INTEGER NOT NULL,
            settled_at TEXT NOT NULL,
            PRIMARY KEY (user_id, activity_date),
            CHECK (text_score >= 0 AND voice_score >= 0 AND total_score = text_score + voice_score),
            CHECK (text_messages >= 0 AND voice_seconds >= 0)
        );
        CREATE TABLE IF NOT EXISTS activity_settlements (
            activity_date TEXT PRIMARY KEY,
            settled_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS points_ledger (
            entry_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL CHECK (amount <> 0),
            reason TEXT NOT NULL,
            reference_type TEXT NOT NULL,
            reference_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (user_id, reference_type, reference_id)
        );
        CREATE INDEX IF NOT EXISTS idx_points_ledger_user ON points_ledger(user_id, created_at);

        CREATE TABLE IF NOT EXISTS wallet_ledger (
            entry_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL CHECK (amount <> 0),
            reason TEXT NOT NULL,
            reference_type TEXT NOT NULL,
            reference_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (user_id, reference_type, reference_id)
        );
        CREATE INDEX IF NOT EXISTS idx_wallet_ledger_user ON wallet_ledger(user_id, created_at);

        CREATE TRIGGER IF NOT EXISTS points_ledger_no_update
        BEFORE UPDATE ON points_ledger BEGIN SELECT RAISE(ABORT, 'points ledger is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS points_ledger_no_delete
        BEFORE DELETE ON points_ledger BEGIN SELECT RAISE(ABORT, 'points ledger is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS wallet_ledger_no_update
        BEFORE UPDATE ON wallet_ledger BEGIN SELECT RAISE(ABORT, 'wallet ledger is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS wallet_ledger_no_delete
        BEFORE DELETE ON wallet_ledger BEGIN SELECT RAISE(ABORT, 'wallet ledger is append-only'); END;

        CREATE TABLE IF NOT EXISTS shop_items (
            item_id TEXT PRIMARY KEY,
            sku TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            price INTEGER NOT NULL CHECK (price > 0),
            stock INTEGER CHECK (stock IS NULL OR stock >= 0),
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS shop_orders (
            order_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            item_id TEXT NOT NULL REFERENCES shop_items(item_id),
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            total_cost INTEGER NOT NULL CHECK (total_cost > 0),
            status TEXT NOT NULL CHECK (status IN ('pending', 'fulfilled', 'cancelled', 'refunded')),
            idempotency_key TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            fulfilled_at TEXT,
            refunded_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_shop_orders_user ON shop_orders(user_id, created_at DESC);

        CREATE TABLE IF NOT EXISTS raffle_tickets (
            ticket_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            activity_date TEXT NOT NULL,
            week_key TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (user_id, activity_date)
        );
        CREATE INDEX IF NOT EXISTS idx_raffle_tickets_week ON raffle_tickets(week_key, ticket_id);
        CREATE TABLE IF NOT EXISTS raffle_weeks (
            week_key TEXT PRIMARY KEY,
            draw_date TEXT NOT NULL UNIQUE,
            prize_title TEXT NOT NULL DEFAULT '',
            prize_amount INTEGER NOT NULL DEFAULT 0 CHECK (prize_amount >= 0),
            enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
            updated_by INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS raffle_draws (
            draw_id TEXT PRIMARY KEY,
            week_key TEXT NOT NULL UNIQUE,
            winner_user_id INTEGER,
            winning_ticket_id TEXT REFERENCES raffle_tickets(ticket_id),
            prize_title TEXT NOT NULL,
            prize_amount INTEGER NOT NULL CHECK (prize_amount >= 0),
            ticket_count INTEGER NOT NULL CHECK (ticket_count >= 0),
            drawn_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS applications (
            application_id TEXT PRIMARY KEY,
            applicant_user_id INTEGER NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'new', 'in_review', 'needs_info', 'interview',
                'accepted_pending_role', 'accepted', 'rejected', 'withdrawn'
            )),
            encrypted_personal_blob BLOB,
            reviewer_user_id INTEGER,
            submitted_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            rejected_at TEXT,
            closed_at TEXT,
            redacted_at TEXT,
            version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_applications_one_active
            ON applications(applicant_user_id)
            WHERE status IN ('new', 'in_review', 'needs_info', 'interview', 'accepted_pending_role');
        CREATE INDEX IF NOT EXISTS idx_applications_queue ON applications(status, submitted_at);

        CREATE TABLE IF NOT EXISTS application_events (
            event_id TEXT PRIMARY KEY,
            application_id TEXT NOT NULL REFERENCES applications(application_id),
            event_type TEXT NOT NULL,
            from_status TEXT,
            to_status TEXT,
            actor_user_id INTEGER,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_application_events_app
            ON application_events(application_id, created_at, event_id);
        CREATE TRIGGER IF NOT EXISTS application_events_no_update
        BEFORE UPDATE ON application_events BEGIN SELECT RAISE(ABORT, 'application audit is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS application_events_no_delete
        BEFORE DELETE ON application_events BEGIN SELECT RAISE(ABORT, 'application audit is append-only'); END;

        CREATE TABLE IF NOT EXISTS application_event_sensitive (
            event_id TEXT PRIMARY KEY REFERENCES application_events(event_id) ON DELETE CASCADE,
            encrypted_detail_blob BLOB NOT NULL
        );

        CREATE TABLE IF NOT EXISTS outbox (
            message_id TEXT PRIMARY KEY,
            topic TEXT NOT NULL,
            aggregate_type TEXT NOT NULL,
            aggregate_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            dedupe_key TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'sent', 'dead')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            next_attempt_at TEXT NOT NULL,
            lock_token TEXT,
            locked_at TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL,
            sent_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_outbox_claim
            ON outbox(status, next_attempt_at, created_at);

        CREATE TABLE IF NOT EXISTS member_profiles (
            user_id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            avatar_url TEXT NOT NULL DEFAULT '',
            last_seen_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS web_sessions (
            session_hash TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            display_name TEXT NOT NULL,
            avatar_url TEXT NOT NULL DEFAULT '',
            role_ids_json TEXT NOT NULL DEFAULT '[]',
            csrf_token TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            revoked_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_web_sessions_user ON web_sessions(user_id, expires_at);
        CREATE TABLE IF NOT EXISTS oauth_states (
            state_hash TEXT PRIMARY KEY,
            browser_nonce_hash TEXT NOT NULL,
            code_verifier TEXT NOT NULL,
            return_path TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_oauth_states_expiry ON oauth_states(expires_at);
        CREATE TABLE IF NOT EXISTS private_uploads (
            upload_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            storage_name TEXT NOT NULL UNIQUE,
            media_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL CHECK(size_bytes > 0),
            sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL,
            claimed_application_id TEXT,
            deleted_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_private_uploads_owner
            ON private_uploads(user_id, created_at DESC);
        CREATE TABLE IF NOT EXISTS web_audit_events (
            event_id TEXT PRIMARY KEY,
            actor_user_id TEXT,
            action TEXT NOT NULL,
            target_type TEXT NOT NULL,
            target_id TEXT NOT NULL,
            detail_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_web_audit_created
            ON web_audit_events(created_at DESC, event_id DESC);
        CREATE TRIGGER IF NOT EXISTS web_audit_no_update
        BEFORE UPDATE ON web_audit_events BEGIN SELECT RAISE(ABORT, 'web audit is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS web_audit_no_delete
        BEFORE DELETE ON web_audit_events BEGIN SELECT RAISE(ABORT, 'web audit is append-only'); END;

        CREATE TABLE IF NOT EXISTS service_settings (
            setting_key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_by INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS discord_channel_bindings (
            binding_key TEXT PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            category_id INTEGER,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            updated_by INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (guild_id, channel_id)
        );
        CREATE TABLE IF NOT EXISTS bootstrap_snapshots (
            snapshot_id TEXT PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            phase TEXT NOT NULL CHECK (phase IN ('preview', 'applied', 'failed')),
            plan_json TEXT NOT NULL,
            result_json TEXT NOT NULL DEFAULT '{}',
            actor_user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bootstrap_snapshots_guild
            ON bootstrap_snapshots(guild_id, created_at DESC);
        CREATE TRIGGER IF NOT EXISTS bootstrap_snapshots_no_update
        BEFORE UPDATE ON bootstrap_snapshots BEGIN SELECT RAISE(ABORT, 'bootstrap snapshots are append-only'); END;
        CREATE TRIGGER IF NOT EXISTS bootstrap_snapshots_no_delete
        BEFORE DELETE ON bootstrap_snapshots BEGIN SELECT RAISE(ABORT, 'bootstrap snapshots are append-only'); END;
        """,
    ),
    (
        2,
        "project_news_and_service_status",
        """
        CREATE TABLE IF NOT EXISTS project_news (
            slug TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            body TEXT NOT NULL,
            cover_url TEXT,
            status TEXT NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'published')),
            author_user_id TEXT NOT NULL,
            published_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0)
        );
        CREATE INDEX IF NOT EXISTS idx_project_news_public
            ON project_news(status, published_at DESC, slug);

        CREATE TABLE IF NOT EXISTS news_delivery_receipts (
            slug TEXT PRIMARY KEY REFERENCES project_news(slug),
            discord_channel_id INTEGER NOT NULL,
            discord_message_id INTEGER NOT NULL,
            delivered_version INTEGER NOT NULL CHECK (delivered_version > 0),
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS service_heartbeats (
            service_key TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK (state IN ('online', 'degraded', 'offline', 'unknown')),
            observed_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """,
    ),
    (
        3,
        "miki_project_news_sync",
        """
        ALTER TABLE project_news ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'manual'
            CHECK (source_kind IN ('manual', 'miki_telegram'));
        ALTER TABLE project_news ADD COLUMN source_key TEXT;
        ALTER TABLE project_news ADD COLUMN upstream_post_id INTEGER;
        ALTER TABLE project_news ADD COLUMN upstream_source_id INTEGER;
        ALTER TABLE project_news ADD COLUMN upstream_external_id TEXT;
        ALTER TABLE project_news ADD COLUMN source_name TEXT;
        ALTER TABLE project_news ADD COLUMN source_url TEXT;
        ALTER TABLE project_news ADD COLUMN original_url TEXT;
        ALTER TABLE project_news ADD COLUMN canonical_url TEXT;
        ALTER TABLE project_news ADD COLUMN media_json TEXT NOT NULL DEFAULT '[]';
        ALTER TABLE project_news ADD COLUMN home_auto_eligible INTEGER NOT NULL DEFAULT 0
            CHECK (home_auto_eligible IN (0, 1));
        ALTER TABLE project_news ADD COLUMN project_scope TEXT NOT NULL DEFAULT 'unassigned';
        ALTER TABLE project_news ADD COLUMN content_hash TEXT NOT NULL DEFAULT '';
        ALTER TABLE project_news ADD COLUMN upstream_fingerprint TEXT NOT NULL DEFAULT '';
        ALTER TABLE project_news ADD COLUMN upstream_updated_at TEXT;

        CREATE UNIQUE INDEX IF NOT EXISTS idx_project_news_source_key
            ON project_news(source_key) WHERE source_key IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_project_news_upstream_post
            ON project_news(upstream_post_id) WHERE upstream_post_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_project_news_home
            ON project_news(status, home_auto_eligible, published_at DESC, slug);

        CREATE TABLE IF NOT EXISTS news_sync_state (
            feed_key TEXT PRIMARY KEY,
            scan_cursor INTEGER NOT NULL DEFAULT 0 CHECK (scan_cursor >= 0),
            baseline_ready INTEGER NOT NULL DEFAULT 0 CHECK (baseline_ready IN (0, 1)),
            upstream_head_id INTEGER NOT NULL DEFAULT 0 CHECK (upstream_head_id >= 0),
            last_poll_at TEXT,
            last_success_at TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
            last_error_code TEXT,
            source_status TEXT NOT NULL DEFAULT 'unknown'
                CHECK (source_status IN ('online', 'degraded', 'unknown')),
            source_last_success_at TEXT,
            updated_at TEXT NOT NULL
        );
        """,
    ),
    (
        4,
        "private_upload_admission",
        """
        ALTER TABLE private_uploads ADD COLUMN idempotency_hash TEXT;
        ALTER TABLE private_uploads ADD COLUMN ready_at TEXT;

        UPDATE private_uploads
        SET ready_at = created_at
        WHERE ready_at IS NULL;

        CREATE UNIQUE INDEX IF NOT EXISTS idx_private_uploads_idempotency
            ON private_uploads(user_id, idempotency_hash)
            WHERE idempotency_hash IS NOT NULL AND deleted_at IS NULL;
        CREATE INDEX IF NOT EXISTS idx_private_uploads_unclaimed
            ON private_uploads(claimed_application_id, deleted_at, created_at);
        """,
    ),
    (
        5,
        "discord_audit_delivery_receipts",
        """
        CREATE TABLE IF NOT EXISTS discord_audit_delivery_receipts (
            event_id TEXT PRIMARY KEY REFERENCES web_audit_events(event_id),
            discord_channel_id INTEGER NOT NULL,
            discord_message_id INTEGER NOT NULL,
            delivered_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_discord_audit_delivery_time
            ON discord_audit_delivery_receipts(delivered_at DESC, event_id DESC);
        CREATE TRIGGER IF NOT EXISTS discord_audit_delivery_no_update
        BEFORE UPDATE ON discord_audit_delivery_receipts
        BEGIN SELECT RAISE(ABORT, 'discord audit delivery receipts are append-only'); END;
        CREATE TRIGGER IF NOT EXISTS discord_audit_delivery_no_delete
        BEFORE DELETE ON discord_audit_delivery_receipts
        BEGIN SELECT RAISE(ABORT, 'discord audit delivery receipts are append-only'); END;
        """,
    ),
    (
        6,
        "web_economy_mutation_receipts",
        """
        CREATE TABLE IF NOT EXISTS web_economy_mutation_receipts (
            operation_id TEXT PRIMARY KEY,
            actor_user_id TEXT NOT NULL,
            route_key TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            response_json TEXT NOT NULL,
            status_code INTEGER NOT NULL CHECK (status_code BETWEEN 200 AND 299),
            audit_event_id TEXT NOT NULL REFERENCES web_audit_events(event_id),
            created_at TEXT NOT NULL,
            UNIQUE (actor_user_id, route_key, idempotency_key)
        );
        CREATE INDEX IF NOT EXISTS idx_web_economy_mutation_created
            ON web_economy_mutation_receipts(created_at DESC, operation_id DESC);
        CREATE TRIGGER IF NOT EXISTS web_economy_mutation_no_update
        BEFORE UPDATE ON web_economy_mutation_receipts
        BEGIN SELECT RAISE(ABORT, 'web economy mutation receipts are append-only'); END;
        CREATE TRIGGER IF NOT EXISTS web_economy_mutation_no_delete
        BEFORE DELETE ON web_economy_mutation_receipts
        BEGIN SELECT RAISE(ABORT, 'web economy mutation receipts are append-only'); END;
        """,
    ),
    (
        7,
        "application_terminal_resolution",
        """
        ALTER TABLE applications ADD COLUMN resolution TEXT
            CHECK (resolution IS NULL OR resolution IN ('check_refused'));
        CREATE INDEX IF NOT EXISTS idx_applications_resolution
            ON applications(resolution, closed_at);
        """,
    ),
    (
        8,
        "activity_scoring_v2",
        """
        ALTER TABLE text_activity_events ADD COLUMN scoring_eligible INTEGER NOT NULL DEFAULT 1
            CHECK (scoring_eligible IN (0, 1));
        CREATE INDEX IF NOT EXISTS idx_text_activity_scoring_cooldown
            ON text_activity_events(user_id, occurred_at) WHERE scoring_eligible = 1;
        CREATE INDEX IF NOT EXISTS idx_voice_activity_day_end
            ON voice_activity_segments(ended_at);
        CREATE INDEX IF NOT EXISTS idx_voice_activity_user_day_end
            ON voice_activity_segments(user_id, ended_at);
        """,
    ),
    (
        9,
        "family_reports",
        """
        CREATE TABLE IF NOT EXISTS family_birthday_profiles (
            user_id INTEGER PRIMARY KEY,
            encrypted_birthday BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS family_member_observations (
            user_id INTEGER PRIMARY KEY,
            has_family_role INTEGER NOT NULL DEFAULT 0 CHECK (has_family_role IN (0, 1)),
            is_recruiter INTEGER NOT NULL DEFAULT 0 CHECK (is_recruiter IN (0, 1)),
            display_name TEXT,
            assigned_at TEXT,
            last_voice_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS family_notification_receipts (
            notification_key TEXT PRIMARY KEY,
            status TEXT NOT NULL CHECK (status IN ('sent', 'unavailable')),
            recorded_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS family_presence_daily (
            activity_date TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            online_seconds INTEGER NOT NULL CHECK (online_seconds >= 0),
            PRIMARY KEY(activity_date,user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_application_events_recruitment
            ON application_events(actor_user_id, created_at)
            WHERE actor_user_id IS NOT NULL AND event_type <> 'submitted';
        """,
    ),
    (
        10,
        "discord_family_roster",
        """
        CREATE TABLE family_roster_panel (
            guild_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            content_sha256 TEXT NOT NULL
        );
        CREATE TABLE family_roster_snapshots (
            user_id INTEGER PRIMARY KEY,
            membership_key TEXT NOT NULL,
            encrypted_details BLOB NOT NULL
        );
        CREATE TABLE family_roster_actions (
            action_key TEXT PRIMARY KEY,
            action_kind TEXT NOT NULL CHECK (action_kind IN ('departure', 'reset_nick')),
            user_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            retry_after INTEGER NOT NULL DEFAULT 0,
            encrypted_details BLOB
        );
        CREATE INDEX idx_family_roster_actions_pending
            ON family_roster_actions(retry_after, created_at) WHERE encrypted_details IS NOT NULL;
        """,
    ),
    (
        11,
        "majestic_journal",
        """
        CREATE TABLE IF NOT EXISTS majestic_journal_checkpoints (
            section TEXT PRIMARY KEY CHECK (section IN ('journal', 'money')),
            last_observed_at TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('baseline', 'repeat', 'new', 'gap')),
            checkpoint_observed_at TEXT,
            encrypted_window BLOB,
            last_gap_at TEXT,
            CHECK ((checkpoint_observed_at IS NULL) = (encrypted_window IS NULL)),
            CHECK (checkpoint_observed_at IS NULL OR checkpoint_observed_at <= last_observed_at),
            CHECK (last_gap_at IS NULL OR last_gap_at <= last_observed_at)
        );
        CREATE TABLE IF NOT EXISTS majestic_journal_events (
            event_id TEXT PRIMARY KEY,
            section TEXT NOT NULL REFERENCES majestic_journal_checkpoints(section),
            observed_at TEXT NOT NULL,
            capture_ordinal INTEGER NOT NULL CHECK (capture_ordinal > 0),
            encrypted_details BLOB NOT NULL,
            UNIQUE (section, observed_at, capture_ordinal)
        );
        """,
    ),
    (
        12,
        "majestic_history",
        """
        CREATE TABLE majestic_history_sections (
            section TEXT PRIMARY KEY CHECK (section IN ('journal', 'money')),
            oldest_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (oldest_confirmed IN (0, 1))
        );
        CREATE TABLE majestic_history_entries (
            section TEXT NOT NULL REFERENCES majestic_history_sections(section),
            ordinal INTEGER NOT NULL,
            encrypted_details BLOB NOT NULL,
            PRIMARY KEY (section, ordinal)
        );
        CREATE TABLE majestic_history_imports (
            job_id TEXT NOT NULL,
            section TEXT NOT NULL REFERENCES majestic_history_sections(section),
            depth INTEGER NOT NULL CHECK (depth >= 0),
            encrypted_receipt BLOB NOT NULL,
            PRIMARY KEY (job_id, section, depth)
        );
        """,
    ),
    (
        13,
        "application_archive_previews",
        """
        CREATE TABLE application_archive_previews (
            application_id TEXT PRIMARY KEY REFERENCES applications(application_id) ON DELETE CASCADE,
            encrypted_preview BLOB NOT NULL
        );
        CREATE TRIGGER applications_invalidate_archive_preview
        AFTER UPDATE OF encrypted_personal_blob, redacted_at ON applications
        WHEN NEW.redacted_at IS NOT NULL OR NEW.encrypted_personal_blob IS NOT OLD.encrypted_personal_blob
        BEGIN
            DELETE FROM application_archive_previews WHERE application_id=NEW.application_id;
        END;
        """,
    ),
    (14, "live_topic_versions", _live_topic_migration()),
    (
        15,
        "event_timeline",
        """
        CREATE TABLE event_timeline (
            guild_id TEXT NOT NULL,
            source TEXT NOT NULL CHECK (source IN ('discord', 'interview', 'moderation')),
            source_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            actor_user_id TEXT,
            subject_user_id TEXT,
            application_id TEXT REFERENCES applications(application_id),
            channel_id TEXT,
            reference_id TEXT,
            facts_json TEXT NOT NULL,
            PRIMARY KEY (guild_id, source, source_id),
            CHECK (source != 'interview' OR (application_id IS NOT NULL AND subject_user_id IS NOT NULL))
        ) WITHOUT ROWID;
        CREATE INDEX idx_event_timeline_guild_time ON event_timeline(guild_id, occurred_at DESC, source_id DESC);
        CREATE INDEX idx_event_timeline_case_time ON event_timeline(guild_id, application_id, occurred_at DESC);
        CREATE INDEX idx_event_timeline_member_time ON event_timeline(guild_id, subject_user_id, occurred_at DESC);
        CREATE TRIGGER live_audit_event_timeline_insert AFTER INSERT ON event_timeline
        BEGIN
            UPDATE live_topic_versions SET version=version+1
            WHERE topic='audit' OR (topic='applications' AND NEW.application_id IS NOT NULL);
        END;
        """,
    ),
    (
        16,
        "moderation_cases",
        """
        CREATE TABLE god_moderation_cases (
            case_id TEXT PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            source_key TEXT NOT NULL,
            subject_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            message_id INTEGER,
            rule_id INTEGER,
            trigger_kind TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('open', 'executing', 'resolved', 'review')),
            notice TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (guild_id, source_key)
        );
        CREATE INDEX god_moderation_cases_queue ON god_moderation_cases(guild_id, state, updated_at DESC);
        CREATE INDEX god_moderation_cases_subject ON god_moderation_cases(guild_id, subject_id, created_at DESC);
        CREATE TABLE god_moderation_actions (
            action_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES god_moderation_cases(case_id),
            actor_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            reason TEXT NOT NULL,
            duration_seconds INTEGER,
            result TEXT NOT NULL CHECK (result IN ('pending', 'sent', 'failed', 'uncertain')),
            created_at TEXT NOT NULL,
            finished_at TEXT
        );
        CREATE INDEX god_moderation_actions_case ON god_moderation_actions(case_id, created_at DESC);
        """,
    ),
    (
        17,
        "majestic_presence_checkpoint",
        """
        CREATE TABLE majestic_presence_checkpoint (
            guild_id INTEGER PRIMARY KEY,
            observed_at TEXT NOT NULL,
            encrypted_members BLOB NOT NULL
        );
        """,
    ),
    (
        18,
        "capture_replays",
        """
        CREATE TABLE capture_replay_checkpoints (
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            last_message_id INTEGER NOT NULL,
            PRIMARY KEY (guild_id, channel_id)
        ) WITHOUT ROWID;
        CREATE TABLE capture_replay_submissions (
            replay_id TEXT PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            author_id INTEGER NOT NULL,
            source_fingerprint TEXT NOT NULL,
            submitted_at TEXT NOT NULL,
            UNIQUE (guild_id, channel_id, message_id, source_fingerprint)
        );
        CREATE INDEX capture_replay_queue ON capture_replay_submissions(
            guild_id, submitted_at DESC, message_id DESC, replay_id DESC
        );
        CREATE TABLE capture_replay_payloads (
            replay_id TEXT PRIMARY KEY REFERENCES capture_replay_submissions(replay_id),
            encrypted_details BLOB NOT NULL
        );
        CREATE TABLE capture_replay_identities (
            replay_id TEXT PRIMARY KEY REFERENCES capture_replay_submissions(replay_id),
            encrypted_identity BLOB NOT NULL,
            staff_id INTEGER NOT NULL,
            confirmed_at TEXT NOT NULL
        );
        CREATE TABLE capture_replay_feedback (
            feedback_id TEXT PRIMARY KEY,
            replay_id TEXT NOT NULL REFERENCES capture_replay_submissions(replay_id),
            request_id TEXT NOT NULL,
            staff_id INTEGER NOT NULL,
            mode TEXT NOT NULL CHECK(mode IN ('review','direct')),
            created_at TEXT NOT NULL,
            UNIQUE (replay_id, staff_id, request_id)
        );
        CREATE TABLE capture_replay_feedback_payloads (
            feedback_id TEXT PRIMARY KEY REFERENCES capture_replay_feedback(feedback_id),
            encrypted_details BLOB NOT NULL
        );
        CREATE TRIGGER capture_replay_submissions_no_update BEFORE UPDATE ON capture_replay_submissions
        BEGIN SELECT RAISE(ABORT, 'capture replay references are append-only'); END;
        CREATE TRIGGER capture_replay_submissions_no_delete BEFORE DELETE ON capture_replay_submissions
        BEGIN SELECT RAISE(ABORT, 'capture replay references are append-only'); END;
        CREATE TRIGGER capture_replay_feedback_no_update BEFORE UPDATE ON capture_replay_feedback
        BEGIN SELECT RAISE(ABORT, 'capture replay feedback is append-only'); END;
        CREATE TRIGGER capture_replay_feedback_no_delete BEFORE DELETE ON capture_replay_feedback
        BEGIN SELECT RAISE(ABORT, 'capture replay feedback is append-only'); END;
        CREATE TRIGGER capture_replay_payloads_no_update BEFORE UPDATE ON capture_replay_payloads
        BEGIN SELECT RAISE(ABORT, 'capture replay payloads cannot be edited'); END;
        CREATE TRIGGER capture_replay_feedback_payloads_no_update BEFORE UPDATE ON capture_replay_feedback_payloads
        BEGIN SELECT RAISE(ABORT, 'capture replay feedback cannot be edited'); END;
        CREATE INDEX capture_replay_feedback_review ON capture_replay_feedback(replay_id, mode);
        CREATE TABLE capture_replay_events (
            event_id TEXT PRIMARY KEY,
            replay_id TEXT NOT NULL REFERENCES capture_replay_submissions(replay_id),
            actor_id INTEGER NOT NULL,
            event_kind TEXT NOT NULL CHECK(event_kind IN ('submitted','identity_confirmed','review_queued','direct_queued')),
            feedback_id TEXT REFERENCES capture_replay_feedback(feedback_id),
            occurred_at TEXT NOT NULL
        );
        CREATE INDEX capture_replay_events_history ON capture_replay_events(replay_id, occurred_at, event_id);
        CREATE TRIGGER capture_replay_events_no_update
        BEFORE UPDATE ON capture_replay_events
        BEGIN SELECT RAISE(ABORT, 'capture replay events are append-only'); END;
        CREATE TRIGGER capture_replay_events_no_delete
        BEFORE DELETE ON capture_replay_events
        BEGIN SELECT RAISE(ABORT, 'capture replay events are append-only'); END;
        CREATE TABLE capture_replay_revision (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            revision INTEGER NOT NULL CHECK(revision>=0)
        );
        INSERT INTO capture_replay_revision(singleton,revision) VALUES (1,0);
        CREATE TRIGGER capture_replay_events_live AFTER INSERT ON capture_replay_events
        BEGIN UPDATE capture_replay_revision SET revision=revision+1 WHERE singleton=1; END;
        CREATE TRIGGER capture_replay_feedback_live AFTER UPDATE OF status ON outbox
        WHEN NEW.topic='capture.replay_feedback' AND OLD.status IS NOT NEW.status
        BEGIN UPDATE capture_replay_revision SET revision=revision+1 WHERE singleton=1; END;
        """,
    ),
    (
        19,
        "protect_source_audit_events",
        """
        CREATE TRIGGER event_timeline_no_update BEFORE UPDATE ON event_timeline
        BEGIN SELECT RAISE(ABORT, 'event timeline is append-only'); END;
        CREATE TRIGGER event_timeline_no_delete BEFORE DELETE ON event_timeline
        BEGIN SELECT RAISE(ABORT, 'event timeline is append-only'); END;
        CREATE TRIGGER majestic_journal_events_no_update BEFORE UPDATE ON majestic_journal_events
        BEGIN SELECT RAISE(ABORT, 'Majestic journal events are append-only'); END;
        CREATE TRIGGER majestic_journal_events_no_delete BEFORE DELETE ON majestic_journal_events
        BEGIN SELECT RAISE(ABORT, 'Majestic journal events are append-only'); END;
        """,
    ),
    (
        20,
        "capture_replay_member_bindings",
        """
        CREATE TABLE capture_replay_member_bindings (
            guild_id INTEGER NOT NULL,
            author_id INTEGER NOT NULL,
            replay_id TEXT NOT NULL UNIQUE REFERENCES capture_replay_submissions(replay_id),
            encrypted_static_id BLOB NOT NULL,
            staff_id INTEGER NOT NULL,
            confirmed_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, author_id)
        ) WITHOUT ROWID;
        CREATE TRIGGER capture_replay_member_bindings_no_update
        BEFORE UPDATE ON capture_replay_member_bindings
        BEGIN SELECT RAISE(ABORT, 'capture replay member bindings cannot be edited'); END;
        CREATE TRIGGER capture_replay_member_bindings_live
        AFTER INSERT ON capture_replay_member_bindings
        BEGIN UPDATE capture_replay_revision SET revision=revision+1 WHERE singleton=1; END;
        """,
    ),
    (21, "member_identity", MEMBER_IDENTITY_MIGRATION),
    (
        22,
        "discord_access_revisions",
        """
        CREATE TABLE discord_access_revisions (
            guild_id INTEGER NOT NULL,
            user_id TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK (revision > 0),
            PRIMARY KEY (guild_id, user_id)
        ) WITHOUT ROWID;
        """,
    ),
    (23, "private_support_tickets", SUPPORT_SCHEMA),
    (
        24,
        "majestic_family_departures",
        """
        CREATE TABLE majestic_departure_checkpoints (
            guild_id INTEGER PRIMARY KEY,
            last_ordinal INTEGER NOT NULL
        );
        CREATE TABLE majestic_membership_events (
            guild_id INTEGER NOT NULL,
            source_ordinal INTEGER NOT NULL,
            static_id TEXT,
            action TEXT NOT NULL CHECK (action IN ('left', 'removed', 'joined')),
            occurred_at INTEGER NOT NULL,
            user_id INTEGER,
            identity_revision INTEGER,
            result TEXT NOT NULL,
            planned_roles_json TEXT,
            blocked_roles INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, source_ordinal)
        ) WITHOUT ROWID;
        CREATE INDEX majestic_membership_static_recent
        ON majestic_membership_events (guild_id, static_id, source_ordinal DESC);
        """,
    ),
    (25, "independent_member_binding_revision", MEMBER_IDENTITY_BINDING_MIGRATION),
    (
        26,
        "majestic_departure_roster_observation",
        """
        ALTER TABLE majestic_membership_events ADD COLUMN roster_watch_until INTEGER;
        ALTER TABLE majestic_membership_events ADD COLUMN roster_watch_seen_at INTEGER;
        """,
    ),
    (27, "development_task_board", TASK_BOARD_SCHEMA),
    (28, "private_development_task_discussion", TASK_DISCUSSION_SCHEMA),
    (29, "development_task_work", TASK_BOARD_WORK_SCHEMA),
    (
        30,
        "applicant_static_support",
        """
        ALTER TABLE web_sessions ADD COLUMN support_static_only INTEGER NOT NULL DEFAULT 0
            CHECK(support_static_only IN (0,1));
        ALTER TABLE support_tickets ADD COLUMN application_id TEXT REFERENCES applications(application_id);
        CREATE INDEX support_tickets_application ON support_tickets(guild_id,author_user_id,application_id)
            WHERE application_id IS NOT NULL;
        """,
    ),
    (31, "family_gatherings", GATHERINGS_SCHEMA),
    (
        32,
        "discord_application_drafts",
        """
        CREATE TABLE discord_application_drafts (
            guild_id INTEGER NOT NULL,
            owner_id INTEGER NOT NULL,
            draft_id TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            encrypted_fields BLOB,
            encrypted_attachment BLOB,
            PRIMARY KEY (guild_id, owner_id)
        ) WITHOUT ROWID;
        CREATE INDEX discord_application_draft_expiry ON discord_application_drafts(expires_at);
        """,
    ),
    (
        33,
        "majestic_roster_join_dates",
        """
        CREATE TABLE majestic_roster_join_dates (
            guild_id INTEGER NOT NULL,
            static_id TEXT NOT NULL,
            joined_at TEXT,
            verified_snapshot_at INTEGER NOT NULL,
            absent_at INTEGER,
            PRIMARY KEY (guild_id, static_id)
        ) WITHOUT ROWID;
        CREATE TRIGGER live_roster_join_dates_insert AFTER INSERT ON majestic_roster_join_dates
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='roster'; END;
        CREATE TRIGGER live_roster_join_dates_update AFTER UPDATE ON majestic_roster_join_dates
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='roster'; END;
        """,
    ),
    (
        34,
        "nickname_sync_result",
        """
        ALTER TABLE member_identities ADD COLUMN nickname_sync_result TEXT
            CHECK (nickname_sync_result IN ('applied', 'blocked'));
        DROP INDEX member_identities_pending_nickname;
        CREATE INDEX member_identities_pending_nickname ON member_identities(guild_id, next_attempt, user_id)
            WHERE applied_revision<revision OR nickname_sync_result IS NOT 'applied';
        """,
    ),
    (
        35,
        "application_discord_departure",
        """
        ALTER TABLE applications ADD COLUMN closure_reason TEXT
            CHECK (closure_reason IS NULL OR
                   (closure_reason = 'candidate_left_guild' AND status = 'withdrawn'));
        """,
    ),
    (36, "application_static_reservation", APPLICATION_STATIC_RESERVATION_MIGRATION),
    (
        37,
        "application_web_submissions",
        """
        CREATE TABLE application_web_submissions (
            applicant_user_id INTEGER NOT NULL,
            key_digest TEXT NOT NULL,
            request_digest TEXT NOT NULL,
            application_id TEXT NOT NULL UNIQUE REFERENCES applications(application_id) ON DELETE CASCADE,
            PRIMARY KEY (applicant_user_id, key_digest)
        ) WITHOUT ROWID;
        """,
    ),
    (
        38,
        "majestic_member_name_observations",
        """
        CREATE TABLE majestic_member_name_observations (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            binding_revision INTEGER NOT NULL,
            observed_at INTEGER NOT NULL,
            given_name TEXT NOT NULL,
            PRIMARY KEY (guild_id, user_id),
            FOREIGN KEY (guild_id, user_id) REFERENCES member_identities(guild_id, user_id) ON DELETE CASCADE
        ) WITHOUT ROWID;
        """,
    ),
    (
        39,
        "member_nickname_application_name",
        """
        ALTER TABLE member_identities ADD COLUMN nickname_application_id TEXT
            REFERENCES applications(application_id) ON DELETE SET NULL;
        ALTER TABLE member_identities ADD COLUMN nickname_first_name_encrypted BLOB CHECK (
            (nickname_application_id IS NULL AND nickname_first_name_encrypted IS NULL)
            OR (nickname_application_id IS NOT NULL AND typeof(nickname_first_name_encrypted) = 'blob'
                AND length(nickname_first_name_encrypted) > 0)
        );
        CREATE INDEX member_identities_nickname_application ON member_identities(nickname_application_id)
            WHERE nickname_application_id IS NOT NULL;

        CREATE TRIGGER member_identities_nickname_application_insert
        BEFORE INSERT ON member_identities
        WHEN NEW.nickname_application_id IS NOT NULL AND (NEW.proof = 'submitted' OR NOT EXISTS (
            SELECT 1 FROM applications a WHERE a.application_id = NEW.nickname_application_id
                AND a.applicant_user_id = NEW.user_id AND a.status = 'accepted' AND a.redacted_at IS NULL
                AND a.encrypted_personal_blob IS NOT NULL AND a.resolution IS NULL
        )) BEGIN SELECT RAISE(ABORT, 'nickname requires an accepted application for this identity'); END;

        CREATE TRIGGER member_identities_nickname_application_update
        BEFORE UPDATE OF nickname_application_id, nickname_first_name_encrypted, user_id ON member_identities
        WHEN NEW.nickname_application_id IS NOT NULL AND (NEW.proof = 'submitted' OR NOT EXISTS (
            SELECT 1 FROM applications a WHERE a.application_id = NEW.nickname_application_id
                AND a.applicant_user_id = NEW.user_id AND a.status = 'accepted' AND a.redacted_at IS NULL
                AND a.encrypted_personal_blob IS NOT NULL AND a.resolution IS NULL
        )) BEGIN SELECT RAISE(ABORT, 'nickname requires an accepted application for this identity'); END;

        CREATE TRIGGER member_identities_nickname_application_removed
        AFTER UPDATE OF nickname_application_id ON member_identities
        WHEN OLD.nickname_application_id IS NOT NULL AND NEW.nickname_application_id IS NULL
        BEGIN
            UPDATE member_identities
            SET revision = max(revision, OLD.revision + 1), next_attempt = 0,
                failure_count = 0, nickname_sync_result = NULL
            WHERE guild_id = NEW.guild_id AND user_id = NEW.user_id;
        END;

        CREATE TRIGGER applications_nickname_source_changed
        AFTER UPDATE OF applicant_user_id, status, resolution, redacted_at, encrypted_personal_blob ON applications
        WHEN NEW.applicant_user_id IS NOT OLD.applicant_user_id OR NEW.status <> 'accepted'
            OR NEW.resolution IS NOT NULL OR NEW.redacted_at IS NOT NULL
            OR NEW.encrypted_personal_blob IS NOT OLD.encrypted_personal_blob
        BEGIN
            UPDATE member_identities SET nickname_application_id = NULL, nickname_first_name_encrypted = NULL
            WHERE nickname_application_id = OLD.application_id;
        END;

        -- Clear the paired columns before the foreign key runs ON DELETE SET NULL.
        CREATE TRIGGER applications_nickname_source_deleted
        BEFORE DELETE ON applications
        BEGIN
            UPDATE member_identities SET nickname_application_id = NULL, nickname_first_name_encrypted = NULL
            WHERE nickname_application_id = OLD.application_id;
        END;

        CREATE TRIGGER member_identities_nickname_binding_changed
        AFTER UPDATE OF binding_revision, guild_id ON member_identities
        WHEN (OLD.binding_revision, OLD.guild_id) IS NOT (NEW.binding_revision, NEW.guild_id)
            AND NEW.nickname_application_id IS NOT NULL
        BEGIN
            UPDATE member_identities SET nickname_application_id = NULL, nickname_first_name_encrypted = NULL
            WHERE guild_id = NEW.guild_id AND user_id = NEW.user_id;
        END;
        """,
    ),
    (40, "private_upload_file_removal", _PRIVATE_UPLOAD_REMOVAL_MIGRATION),
    (
        41,
        "majestic_roster_links",
        """
        CREATE TABLE majestic_roster_links (
            id TEXT PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            static_id TEXT NOT NULL,
            discord_user_id INTEGER NOT NULL,
            discord_joined_at TEXT NOT NULL,
            actor_user_id INTEGER NOT NULL,
            binding_revision INTEGER NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'linked', 'failed')),
            reason TEXT,
            source_given_name TEXT NOT NULL,
            key_digest TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            finished_at INTEGER,
            UNIQUE (guild_id, actor_user_id, key_digest)
        ) WITHOUT ROWID;
        CREATE UNIQUE INDEX majestic_roster_link_pending_user
            ON majestic_roster_links(guild_id, discord_user_id) WHERE status='pending';
        CREATE UNIQUE INDEX majestic_roster_link_pending_static
            ON majestic_roster_links(guild_id, static_id) WHERE status='pending';
        """,
    ),
    (
        42,
        "majestic_roster_secondary_characters",
        """
        ALTER TABLE majestic_roster_links ADD COLUMN character_kind TEXT NOT NULL DEFAULT 'primary'
            CHECK (character_kind IN ('primary','secondary'));
        ALTER TABLE majestic_roster_links ADD COLUMN primary_static_id TEXT;
        ALTER TABLE majestic_membership_events ADD COLUMN character_set_json TEXT;

        CREATE TABLE majestic_roster_secondary_characters (
            guild_id INTEGER NOT NULL,
            static_id TEXT NOT NULL,
            discord_user_id INTEGER NOT NULL,
            primary_binding_revision INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            link_id TEXT NOT NULL UNIQUE REFERENCES majestic_roster_links(id),
            PRIMARY KEY (guild_id, static_id),
            FOREIGN KEY (guild_id, discord_user_id) REFERENCES member_identities(guild_id,user_id) ON DELETE CASCADE
        ) WITHOUT ROWID;
        CREATE INDEX majestic_roster_secondary_account
            ON majestic_roster_secondary_characters(guild_id, discord_user_id);

        CREATE TRIGGER majestic_secondary_valid_identity
        BEFORE INSERT ON majestic_roster_secondary_characters
        WHEN NOT EXISTS (
            SELECT 1 FROM member_identities i JOIN majestic_roster_links l ON l.id=NEW.link_id
            WHERE i.guild_id=NEW.guild_id AND i.user_id=NEW.discord_user_id
                AND i.binding_revision=NEW.primary_binding_revision AND i.proof<>'submitted'
                AND i.static_id<>NEW.static_id AND l.guild_id=NEW.guild_id AND l.static_id=NEW.static_id
                AND l.discord_user_id=NEW.discord_user_id AND l.character_kind='secondary'
                AND l.binding_revision=NEW.primary_binding_revision AND l.primary_static_id=i.static_id
        ) OR EXISTS (
            SELECT 1 FROM member_identities WHERE guild_id=NEW.guild_id AND static_id=NEW.static_id AND proof<>'submitted'
        ) OR EXISTS (
            SELECT 1 FROM application_static_reservations WHERE guild_id=NEW.guild_id AND static_id=NEW.static_id
        ) BEGIN SELECT RAISE(ABORT, 'invalid or reserved secondary character'); END;

        CREATE TRIGGER majestic_secondary_revalidation
        BEFORE UPDATE ON majestic_roster_secondary_characters
        WHEN (OLD.guild_id,OLD.static_id,OLD.discord_user_id) IS NOT (NEW.guild_id,NEW.static_id,NEW.discord_user_id)
            OR NOT EXISTS (
                SELECT 1 FROM member_identities i JOIN majestic_roster_links l ON l.id=NEW.link_id
                WHERE i.guild_id=NEW.guild_id AND i.user_id=NEW.discord_user_id
                    AND i.binding_revision=NEW.primary_binding_revision AND i.proof<>'submitted'
                    AND i.static_id<>NEW.static_id AND l.guild_id=NEW.guild_id AND l.static_id=NEW.static_id
                    AND l.discord_user_id=NEW.discord_user_id AND l.character_kind='secondary'
                    AND l.binding_revision=NEW.primary_binding_revision AND l.primary_static_id=i.static_id
            ) BEGIN SELECT RAISE(ABORT, 'secondary character requires exact revalidation'); END;

        CREATE TRIGGER majestic_secondary_protect_primary_insert
        BEFORE INSERT ON member_identities
        WHEN EXISTS (
            SELECT 1 FROM majestic_roster_secondary_characters WHERE guild_id=NEW.guild_id AND static_id=NEW.static_id
        ) BEGIN SELECT RAISE(ABORT, 'Static ID is reserved for a secondary character'); END;

        CREATE TRIGGER majestic_secondary_protect_primary_update
        BEFORE UPDATE OF guild_id,static_id,proof ON member_identities
        WHEN (OLD.guild_id,OLD.static_id,OLD.proof) IS NOT (NEW.guild_id,NEW.static_id,NEW.proof)
            AND EXISTS (
                SELECT 1 FROM majestic_roster_secondary_characters WHERE guild_id=NEW.guild_id AND static_id=NEW.static_id
            ) BEGIN SELECT RAISE(ABORT, 'Static ID is reserved for a secondary character'); END;

        CREATE TRIGGER majestic_secondary_protect_approval
        BEFORE INSERT ON application_static_reservations
        WHEN EXISTS (
            SELECT 1 FROM majestic_roster_secondary_characters WHERE guild_id=NEW.guild_id AND static_id=NEW.static_id
        ) BEGIN SELECT RAISE(ABORT, 'Static ID is reserved for a secondary character'); END;
        """,
    ),
    (
        43,
        "verified_role_dispatch_and_roster_binding",
        """
        ALTER TABLE application_static_reservations ADD COLUMN role_dispatched_at TEXT;
        ALTER TABLE application_static_reservations ADD COLUMN role_confirmed_at TEXT;
        ALTER TABLE application_static_reservations ADD COLUMN role_review_required_at TEXT;
        UPDATE application_static_reservations
        SET role_dispatched_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
        WHERE discord_joined_at IS NOT NULL AND role_was_present=0;

        CREATE TRIGGER live_applications_role_review
        AFTER UPDATE OF role_review_required_at ON application_static_reservations
        WHEN OLD.role_review_required_at IS NOT NEW.role_review_required_at
        BEGIN
            UPDATE live_topic_versions SET version=version+1 WHERE topic='applications';
        END;

        ALTER TABLE majestic_roster_links ADD COLUMN needs_first_binding INTEGER NOT NULL DEFAULT 0
            CHECK (needs_first_binding IN (0,1));

        CREATE TRIGGER majestic_pending_primary_identity_insert
        BEFORE INSERT ON member_identities
        WHEN NOT EXISTS (SELECT 1 FROM member_identities WHERE guild_id=NEW.guild_id AND user_id=NEW.user_id)
          AND EXISTS (
            SELECT 1 FROM majestic_roster_links l WHERE l.guild_id=NEW.guild_id AND l.status='pending'
                AND l.needs_first_binding=1 AND (l.discord_user_id=NEW.user_id OR l.static_id=NEW.static_id)
        ) BEGIN SELECT RAISE(ABORT, 'Static ID reserved for a pending roster link'); END;

        CREATE TRIGGER majestic_pending_primary_identity_update
        BEFORE UPDATE OF guild_id,user_id,static_id,proof ON member_identities
        WHEN (OLD.guild_id,OLD.user_id,OLD.static_id,OLD.proof) IS NOT (NEW.guild_id,NEW.user_id,NEW.static_id,NEW.proof)
          AND EXISTS (
            SELECT 1 FROM majestic_roster_links l WHERE l.status='pending' AND l.needs_first_binding=1 AND (
                (l.guild_id=OLD.guild_id AND l.discord_user_id=OLD.user_id)
                OR (l.guild_id=NEW.guild_id AND (l.discord_user_id=NEW.user_id OR l.static_id=NEW.static_id))
            )
        ) BEGIN SELECT RAISE(ABORT, 'Static ID reserved for a pending roster link'); END;

        CREATE TRIGGER majestic_pending_primary_application_insert
        BEFORE INSERT ON application_static_reservations
        WHEN EXISTS (
            SELECT 1 FROM majestic_roster_links l WHERE l.guild_id=NEW.guild_id AND l.status='pending'
                AND l.needs_first_binding=1 AND (l.discord_user_id=NEW.user_id OR l.static_id=NEW.static_id)
        ) BEGIN SELECT RAISE(ABORT, 'Static ID reserved for a pending roster link'); END;
        """,
    ),
    (
        44,
        "majestic_roster_role_dispatch",
        """
        ALTER TABLE majestic_roster_links ADD COLUMN role_dispatch_started_at INTEGER;

        UPDATE majestic_roster_links AS l
        SET role_dispatch_started_at=CAST(strftime('%s','now') AS INTEGER)
        WHERE l.status='pending' AND EXISTS (
            SELECT 1 FROM outbox o
            WHERE o.dedupe_key='majestic.roster_link:' || l.id AND o.topic='majestic.roster_link'
              AND o.aggregate_type='majestic_roster_link' AND o.aggregate_id=l.id AND o.attempts>0
              AND CASE WHEN json_valid(o.payload_json) THEN
                  json_type(o.payload_json)='object'
                  AND (SELECT COUNT(*) FROM json_each(o.payload_json))=2
                  AND json_type(o.payload_json,'$.guild_id')='integer'
                  AND json_extract(o.payload_json,'$.guild_id')=l.guild_id
                  AND json_extract(o.payload_json,'$.link_id')=l.id
              END
        );
        """,
    ),
    (
        45,
        "application_attachment_purges",
        """
        CREATE TABLE application_attachment_purges (
            application_id TEXT PRIMARY KEY REFERENCES applications(application_id) ON DELETE CASCADE,
            applicant_user_id INTEGER NOT NULL,
            application_version INTEGER NOT NULL CHECK (application_version > 0),
            actor_user_id INTEGER NOT NULL CHECK (actor_user_id > 0),
            upload_id TEXT NOT NULL REFERENCES private_uploads(upload_id),
            encrypted_storage_key BLOB NOT NULL,
            requested_at INTEGER NOT NULL,
            next_attempt_at INTEGER NOT NULL
        ) WITHOUT ROWID;
        CREATE INDEX application_attachment_purges_due
            ON application_attachment_purges(next_attempt_at, requested_at, application_id);
        CREATE TRIGGER applications_attachment_purge_intent_guard
        BEFORE UPDATE OF application_id, applicant_user_id, version, status, resolution,
            closed_at, redacted_at, encrypted_personal_blob ON applications
        WHEN EXISTS (SELECT 1 FROM application_attachment_purges WHERE application_id=OLD.application_id)
          AND (OLD.application_id, OLD.applicant_user_id, OLD.version, OLD.status, OLD.resolution,
               OLD.closed_at, OLD.redacted_at, OLD.encrypted_personal_blob)
          IS NOT (NEW.application_id, NEW.applicant_user_id, NEW.version, NEW.status, NEW.resolution,
                  NEW.closed_at, NEW.redacted_at, NEW.encrypted_personal_blob)
        BEGIN SELECT RAISE(ABORT, 'application attachment purge is pending'); END;
        """,
    ),
    (
        46,
        "majestic_departure_reviews",
        """
        CREATE TABLE majestic_departure_reviews (
            review_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending','warn','departure','returned','superseded')),
            source TEXT NOT NULL CHECK (source IN ('roster_missing','left','family_removed','admin_removed')),
            static_id TEXT,
            display_name TEXT,
            source_ordinal INTEGER,
            first_missing_at INTEGER NOT NULL,
            opened_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            resolved_by INTEGER,
            binding_key TEXT NOT NULL,
            discord_joined_at INTEGER,
            role_assigned_at INTEGER,
            UNIQUE (guild_id, source_ordinal)
        );
        CREATE INDEX majestic_departure_reviews_member
            ON majestic_departure_reviews(guild_id,user_id,review_id DESC);
        CREATE INDEX majestic_departure_reviews_status
            ON majestic_departure_reviews(guild_id,status,review_id);
        CREATE TABLE majestic_departure_admission_observations (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            accepted_at INTEGER NOT NULL,
            binding_key TEXT NOT NULL,
            observed_at INTEGER NOT NULL,
            saw_character INTEGER NOT NULL CHECK (saw_character IN (0,1)),
            continuous INTEGER NOT NULL CHECK (continuous IN (0,1)),
            PRIMARY KEY (guild_id,user_id)
        ) WITHOUT ROWID;
        """,
    ),
    (
        47,
        "miki_marathon_event_receipts",
        """
        CREATE TABLE miki_marathon_event_receipts (
            event_id TEXT PRIMARY KEY,
            payload_digest TEXT NOT NULL CHECK (length(payload_digest)=64),
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        ) WITHOUT ROWID;
        CREATE INDEX miki_marathon_event_receipts_created
            ON miki_marathon_event_receipts(created_at);
        CREATE TRIGGER miki_marathon_event_receipts_no_update
        BEFORE UPDATE ON miki_marathon_event_receipts
        BEGIN SELECT RAISE(ABORT, 'Miki marathon receipts are append-only'); END;
        CREATE TRIGGER miki_marathon_event_receipts_no_delete
        BEFORE DELETE ON miki_marathon_event_receipts
        BEGIN SELECT RAISE(ABORT, 'Miki marathon receipts are append-only'); END;
        """,
    ),
    (48, "family_gathering_schedule", GATHERINGS_SCHEDULE_SCHEMA),
    (49, "family_gathering_group", GATHERINGS_GROUP_SCHEMA),
    (
        50,
        "family_capture_result_delivery",
        """
        CREATE TABLE family_capture_results_state (
            guild_id INTEGER PRIMARY KEY,
            activated_at TEXT NOT NULL,
            publish_from TEXT NOT NULL
        );
        CREATE TABLE family_capture_result_deliveries (
            guild_id INTEGER NOT NULL,
            match_id INTEGER NOT NULL,
            discord_channel_id INTEGER NOT NULL,
            result_json TEXT NOT NULL CHECK (json_valid(result_json) AND json_type(result_json)='object'),
            queued_at TEXT NOT NULL,
            attempt_started_at TEXT,
            discord_message_id TEXT,
            sent_at TEXT,
            CHECK ((discord_message_id IS NULL) = (sent_at IS NULL)),
            CHECK (discord_message_id IS NULL OR attempt_started_at IS NOT NULL),
            PRIMARY KEY (guild_id, match_id)
        ) WITHOUT ROWID;
        """,
    ),
    (
        51,
        "god_marathon_receipts",
        """
        CREATE TABLE god_marathon_receipts (
            guild_id INTEGER NOT NULL CHECK (guild_id > 0),
            message_id INTEGER NOT NULL CHECK (message_id > 0),
            channel_id INTEGER NOT NULL CHECK (channel_id > 0),
            user_id INTEGER NOT NULL CHECK (user_id > 0),
            media_kind TEXT NOT NULL CHECK (media_kind IN ('photo', 'video')),
            posted_at TEXT NOT NULL,
            awarded_points INTEGER NOT NULL CHECK (awarded_points BETWEEN 0 AND 10000),
            next_eligible_at TEXT,
            reaction TEXT NOT NULL CHECK (reaction IN ('✅', '📸', '🎥')),
            reaction_sent_at TEXT,
            reaction_unavailable_at TEXT,
            CHECK (awarded_points = 0 OR (reaction = '✅' AND next_eligible_at IS NOT NULL)),
            CHECK (reaction <> '✅' OR awarded_points > 0),
            CHECK (reaction_sent_at IS NULL OR reaction_unavailable_at IS NULL),
            PRIMARY KEY (guild_id, message_id)
        ) WITHOUT ROWID;
        CREATE INDEX god_marathon_last_award
            ON god_marathon_receipts(guild_id, user_id, posted_at DESC)
            WHERE awarded_points > 0;
        CREATE INDEX god_marathon_pending_reaction
            ON god_marathon_receipts(guild_id, channel_id, message_id)
            WHERE reaction_sent_at IS NULL AND reaction_unavailable_at IS NULL;
        CREATE TRIGGER god_marathon_receipts_no_update
        BEFORE UPDATE OF guild_id, channel_id, message_id, user_id, media_kind, posted_at,
            awarded_points, next_eligible_at, reaction ON god_marathon_receipts
        BEGIN SELECT RAISE(ABORT, 'Marathon award decisions are immutable'); END;
        CREATE TRIGGER god_marathon_receipts_no_delete BEFORE DELETE ON god_marathon_receipts
        BEGIN SELECT RAISE(ABORT, 'Marathon award decisions are immutable'); END;
        """,
    ),
    (
        52,
        "shop_order_stock_reservation",
        """
        ALTER TABLE shop_orders ADD COLUMN stock_reserved INTEGER CHECK (stock_reserved IN (0, 1));
        CREATE TRIGGER shop_order_stock_reservation_no_update
        BEFORE UPDATE OF stock_reserved ON shop_orders
        WHEN OLD.stock_reserved IS NOT NEW.stock_reserved
        BEGIN SELECT RAISE(ABORT, 'Shop order stock reservation is immutable'); END;
        """,
    ),
    (53, "optional_discord_giveaways", GIVEAWAY_SCHEMA),
    (54, "giveaway_multi_winner_and_web_entries", GIVEAWAY_MULTI_WINNER_SCHEMA),
    (
        55,
        "confirmed_departure_balance_resets",
        """
        CREATE TABLE IF NOT EXISTS god_departure_balance_jobs (
            review_id INTEGER PRIMARY KEY REFERENCES majestic_departure_reviews(review_id),
            revision INTEGER NOT NULL,
            started_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS god_departure_balance_resets (
            review_id INTEGER PRIMARY KEY REFERENCES majestic_departure_reviews(review_id),
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            score_before INTEGER NOT NULL,
            wallet_before INTEGER NOT NULL,
            confirmed_at INTEGER NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS god_departure_balance_resets_no_update
        BEFORE UPDATE ON god_departure_balance_resets
        BEGIN SELECT RAISE(ABORT, 'Departure balance receipts are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS god_departure_balance_resets_no_delete
        BEFORE DELETE ON god_departure_balance_resets
        BEGIN SELECT RAISE(ABORT, 'Departure balance receipts are immutable'); END;
        CREATE TRIGGER points_ledger_ranking_reset AFTER INSERT ON points_ledger
        WHEN NEW.reference_type IN ('idempotency:staff_reset', 'idempotency:family_departure_reset')
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='leaderboard'; END;
        CREATE TRIGGER god_departure_balance_resets_ranking AFTER INSERT ON god_departure_balance_resets
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='leaderboard'; END;
        CREATE TRIGGER god_giveaway_insert_economy AFTER INSERT ON god_giveaways
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='economy'; END;
        CREATE TRIGGER god_giveaway_update_economy AFTER UPDATE ON god_giveaways
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='economy'; END;
        CREATE TRIGGER god_giveaway_entry_insert_economy AFTER INSERT ON god_giveaway_entries
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='economy'; END;
        CREATE TRIGGER god_giveaway_entry_update_economy AFTER UPDATE ON god_giveaway_entries
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='economy'; END;
        """,
    ),
    (56, "shop_checkout_decline_receipts", SHOP_CHECKOUT_SCHEMA),
    (
        57,
        "giveaway_role_loss_receipts",
        """
        CREATE TABLE god_giveaway_role_loss_receipts (
            event_id TEXT PRIMARY KEY NOT NULL,
            guild_id INTEGER NOT NULL CHECK (guild_id > 0),
            user_id INTEGER NOT NULL CHECK (user_id > 0),
            lost_at TEXT NOT NULL
        );
        CREATE TRIGGER god_giveaway_role_loss_receipts_no_update
        BEFORE UPDATE ON god_giveaway_role_loss_receipts
        BEGIN SELECT RAISE(ABORT, 'Giveaway role-loss receipts are immutable'); END;
        CREATE TRIGGER god_giveaway_role_loss_receipts_no_delete
        BEFORE DELETE ON god_giveaway_role_loss_receipts
        BEGIN SELECT RAISE(ABORT, 'Giveaway role-loss receipts are immutable'); END;
        """,
    ),
    (
        58,
        "activity_live_credit_totals",
        """
        CREATE TABLE activity_live_credits (
            activity_date TEXT NOT NULL,
            ledger TEXT NOT NULL CHECK (ledger IN ('score', 'wallet')),
            user_id INTEGER NOT NULL CHECK (user_id > 0),
            reset_ms INTEGER NOT NULL CHECK (reset_ms >= 0),
            credited_total INTEGER NOT NULL CHECK (credited_total > 0),
            updated_at TEXT NOT NULL,
            PRIMARY KEY (activity_date, ledger, user_id, reset_ms)
        );
        """,
    ),
    (
        59,
        "activity_pending_closures",
        """
        CREATE TABLE activity_pending_closures (
            activity_date TEXT PRIMARY KEY NOT NULL
        );
        INSERT INTO activity_pending_closures (activity_date)
        SELECT DISTINCT credit.activity_date
        FROM activity_live_credits AS credit
        WHERE NOT EXISTS (
            SELECT 1 FROM activity_settlements AS settled
            WHERE settled.activity_date = credit.activity_date
        );
        """,
    ),
    (
        60,
        "application_discord_submissions",
        """
        CREATE TABLE application_discord_submissions (
            guild_id INTEGER NOT NULL CHECK (guild_id > 0),
            applicant_user_id INTEGER NOT NULL CHECK (applicant_user_id > 0),
            draft_id TEXT NOT NULL,
            application_id TEXT NOT NULL UNIQUE REFERENCES applications(application_id) ON DELETE CASCADE,
            PRIMARY KEY (guild_id, applicant_user_id, draft_id)
        ) WITHOUT ROWID;
        """,
    ),
    (
        61,
        "family_capture_result_revisions",
        """
        CREATE TABLE family_capture_result_revisions (
            guild_id INTEGER NOT NULL,
            match_id INTEGER NOT NULL,
            observed_at TEXT NOT NULL,
            desired_revision INTEGER NOT NULL CHECK (desired_revision >= 0),
            applied_revision INTEGER NOT NULL DEFAULT 0 CHECK (applied_revision BETWEEN 0 AND desired_revision),
            desired_json TEXT NOT NULL CHECK (json_valid(desired_json) AND json_type(desired_json)='object'),
            applied_at TEXT,
            CHECK ((applied_revision=0) = (applied_at IS NULL)),
            PRIMARY KEY (guild_id, match_id),
            FOREIGN KEY (guild_id, match_id) REFERENCES family_capture_result_deliveries(guild_id, match_id)
        ) WITHOUT ROWID;
        """,
    ),
    (62, "support_legacy_review_receipts", SUPPORT_LEGACY_REVIEW_RECEIPT_SCHEMA),
    (
        63,
        "shop_inventory_delivery_request",
        """
        -- NULL means the owner still holds the item in inventory. The empty
        -- default preserves queue behavior for inserts by an older runtime.
        ALTER TABLE shop_orders ADD COLUMN delivery_requested_at TEXT DEFAULT '';
        UPDATE shop_orders SET delivery_requested_at = created_at;
        CREATE TRIGGER shop_orders_require_delivery_before_fulfillment
        BEFORE UPDATE OF status ON shop_orders
        WHEN NEW.status = 'fulfilled' AND OLD.delivery_requested_at IS NULL
        BEGIN
            SELECT RAISE(ABORT, 'shop delivery was not requested');
        END;
        CREATE TRIGGER shop_orders_preserve_delivery_request
        BEFORE UPDATE OF delivery_requested_at ON shop_orders
        WHEN OLD.delivery_requested_at IS NOT NULL
             AND NEW.delivery_requested_at IS NOT OLD.delivery_requested_at
        BEGIN
            SELECT RAISE(ABORT, 'shop delivery request is immutable');
        END;
        """,
    ),
    (
        64,
        "candidate_application_progress",
        """
        CREATE TABLE application_ticket_receipts (
            application_id TEXT PRIMARY KEY NOT NULL REFERENCES applications(application_id) ON DELETE CASCADE,
            guild_id INTEGER NOT NULL CHECK (guild_id > 0),
            discord_channel_id INTEGER NOT NULL CHECK (discord_channel_id > 0),
            UNIQUE (guild_id, discord_channel_id)
        ) WITHOUT ROWID;
        CREATE TRIGGER live_application_ticket_receipts_insert AFTER INSERT ON application_ticket_receipts
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='applications'; END;
        CREATE TRIGGER live_application_ticket_receipts_update AFTER UPDATE ON application_ticket_receipts
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='applications'; END;
        CREATE TRIGGER live_application_ticket_receipts_delete AFTER DELETE ON application_ticket_receipts
        BEGIN UPDATE live_topic_versions SET version=version+1 WHERE topic='applications'; END;

        CREATE TABLE application_draft_starts (
            guild_id INTEGER NOT NULL CHECK (guild_id > 0),
            draft_id TEXT NOT NULL,
            opened_at INTEGER NOT NULL,
            PRIMARY KEY (guild_id, draft_id)
        ) WITHOUT ROWID;
        CREATE INDEX application_draft_starts_by_time ON application_draft_starts(guild_id, opened_at);
        """,
    ),
    (65, "family_telegram_capture_receipts", GATHERINGS_TELEGRAM_SCHEMA),
    (
        66,
        "family_gathering_capture_links",
        """
        ALTER TABLE family_capture_result_deliveries ADD COLUMN capture_direction TEXT
            CHECK (capture_direction IN ('attack','defense'));

        CREATE TABLE family_gathering_capture_links (
            gathering_id TEXT PRIMARY KEY REFERENCES family_gatherings(id),
            guild_id INTEGER NOT NULL,
            match_id INTEGER NOT NULL,
            linked_at TEXT NOT NULL,
            actor_user_id INTEGER NOT NULL,
            UNIQUE (guild_id, match_id),
            FOREIGN KEY (guild_id, match_id) REFERENCES family_capture_result_deliveries(guild_id, match_id)
        ) WITHOUT ROWID;
        """,
    ),
    # Retired extensions keep their migration numbers reserved on upgraded installations.
    (70, "support_feedback", SUPPORT_FEEDBACK_SCHEMA),
    (71, "browser_notifications", BROWSER_NOTIFICATIONS_SCHEMA),
    (74, "family_operations", OPERATIONS_SCHEMA),
    (75, "application_delivery_steps", APPLICATION_DELIVERY_SCHEMA),
    (
        76,
        "recruitment_case_tracking",
        """
        CREATE TABLE recruitment_cases (
            guild_id INTEGER NOT NULL,
            static_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('unlinked','outside_server','without_role','conflict')),
            name TEXT NOT NULL,
            opened_at TEXT NOT NULL,
            assignee INTEGER,
            closed_at TEXT,
            verified INTEGER NOT NULL DEFAULT 1 CHECK (verified IN (0,1)),
            PRIMARY KEY (guild_id,static_id,kind)
        ) WITHOUT ROWID;
        CREATE TABLE recruitment_case_sync (
            guild_id INTEGER PRIMARY KEY,
            checked_at TEXT NOT NULL,
            source_at TEXT,
            roster_ready INTEGER NOT NULL CHECK (roster_ready IN (0,1)),
            discord_checked INTEGER NOT NULL CHECK (discord_checked IN (0,1))
        );
        CREATE TABLE recruitment_report_deliveries (
            guild_id INTEGER NOT NULL,
            dispatch_day TEXT NOT NULL,
            message_id TEXT NOT NULL,
            delivered_at TEXT NOT NULL,
            complete INTEGER CHECK (complete IN (0,1)),
            PRIMARY KEY (guild_id,dispatch_day)
        ) WITHOUT ROWID;
        """,
    ),
    (77, "family_gathering_capture_progress", GATHERINGS_CAPTURE_PROGRESS_SCHEMA),
    (
        78,
        "god_member_return_cases",
        """
        CREATE TABLE member_return_cases (
            case_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            source_key TEXT NOT NULL,
            exit_kind TEXT NOT NULL CHECK (exit_kind IN (
                'discord_departure','discord_kick','discord_ban','majestic_departure','majestic_expulsion','fq_removed'
            )),
            exit_at INTEGER NOT NULL,
            former_joined_at TEXT,
            current_joined_at TEXT,
            returned_at INTEGER,
            closed_at INTEGER,
            requires_leadership INTEGER NOT NULL CHECK (requires_leadership IN (0,1)),
            actor_id INTEGER,
            reason TEXT,
            CHECK ((returned_at IS NULL) = (current_joined_at IS NULL))
        );
        CREATE UNIQUE INDEX member_return_one_open ON member_return_cases(guild_id,user_id) WHERE closed_at IS NULL;
        CREATE INDEX member_return_member_history ON member_return_cases(guild_id,user_id,case_id DESC);
        CREATE TABLE member_return_exit_evidence (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            source_key TEXT NOT NULL,
            case_id INTEGER NOT NULL REFERENCES member_return_cases(case_id),
            kind TEXT NOT NULL,
            exit_at INTEGER NOT NULL,
            actor_id INTEGER,
            reason TEXT,
            PRIMARY KEY (guild_id,user_id,source_key)
        ) WITHOUT ROWID;
        CREATE TABLE member_return_applications (
            application_id TEXT PRIMARY KEY REFERENCES applications(application_id) ON DELETE CASCADE,
            case_id INTEGER NOT NULL REFERENCES member_return_cases(case_id),
            joined_at TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX member_return_applications_case ON member_return_applications(case_id,created_at DESC);
        CREATE TABLE member_return_memberships (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            joined_at TEXT NOT NULL,
            family_confirmed INTEGER NOT NULL CHECK (family_confirmed IN (0,1)),
            PRIMARY KEY (guild_id,user_id)
        ) WITHOUT ROWID;
        CREATE INDEX member_return_confirmed_journal_exits
        ON majestic_membership_events(guild_id,user_id,occurred_at DESC)
        WHERE action IN ('left','removed') AND result IN ('applied','already_clear');
        CREATE TABLE member_return_role_loss_checks (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            joined_at TEXT NOT NULL,
            observed_at INTEGER NOT NULL,
            PRIMARY KEY (guild_id,user_id)
        ) WITHOUT ROWID;
        """,
    ),
    (79, "god_member_return_staff", MEMBER_RETURN_STAFF_SCHEMA),
    (
        80,
        "departure_accounting",
        """
        CREATE TABLE god_departure_accounting (
            review_id INTEGER PRIMARY KEY REFERENCES majestic_departure_reviews(review_id),
            revision INTEGER NOT NULL,
            checked_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            cutoff TEXT NOT NULL,
            reason TEXT NOT NULL CHECK (reason IN ('confirmed','new_membership','unattributed_postings')),
            score INTEGER NOT NULL,
            wallet INTEGER NOT NULL
        );
        CREATE TRIGGER god_departure_accounting_immutable_update
        BEFORE UPDATE ON god_departure_accounting BEGIN SELECT RAISE(ABORT, 'Departure assessment is immutable'); END;
        CREATE TRIGGER god_departure_accounting_immutable_delete
        BEFORE DELETE ON god_departure_accounting BEGIN SELECT RAISE(ABORT, 'Departure assessment is immutable'); END;
        CREATE TABLE god_departure_order_issues (
            review_id INTEGER NOT NULL REFERENCES god_departure_accounting(review_id),
            order_id TEXT NOT NULL REFERENCES shop_orders(order_id),
            amount INTEGER NOT NULL CHECK (amount>0),
            PRIMARY KEY (review_id,order_id)
        ) WITHOUT ROWID;
        """,
    ),
    (81, "member_identity_transfers", IDENTITY_TRANSFER_SCHEMA),
    (82, "operation_box_loading", OPERATION_BOX_LOADING_SCHEMA),
    (83, "gathering_voice_attendance", GATHERING_VOICE_ATTENDANCE_SCHEMA),
    (84, "gathering_attendance_any_family_voice", GATHERING_ANY_VOICE_SCHEMA),
    (85, "application_nickname_receipts", APPLICATION_NICKNAME_RECEIPTS_MIGRATION),
    (
        86,
        "capture_result_deferred_publication",
        """
        ALTER TABLE family_capture_result_revisions ADD COLUMN publication_deferred
            INTEGER NOT NULL DEFAULT 0 CHECK (publication_deferred IN (0,1));
        """,
    ),
    (87, "operation_marathon_evidence", OPERATION_MARATHON_SCHEMA),
    (88, "god_return_queue_receipts", """
        CREATE TABLE member_return_queue_receipts (
            case_id INTEGER NOT NULL REFERENCES member_return_cases(case_id) ON DELETE CASCADE,
            visit TEXT NOT NULL, exit_at INTEGER NOT NULL,
            assignee INTEGER NOT NULL, claimed_at INTEGER NOT NULL,
            outcome TEXT CHECK(outcome IN ('keep','restore')), reason TEXT,
            resolved_by INTEGER, resolved_at INTEGER,
            PRIMARY KEY(case_id,visit,exit_at)
        );
    """),
    (89, "family_leave", FAMILY_LEAVE_SCHEMA),
    (90, "family_leave_archive", LEAVE_ARCHIVE_SCHEMA),
    (91, "family_leave_review_notifications", """
        CREATE TABLE family_leave_review_notifications (
            notice_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL REFERENCES family_leave_requests(id),
            -- Zero reserves a new request until the bot has a complete guild roster.
            recipient_id INTEGER NOT NULL CHECK (recipient_id >= 0),
            next_attempt_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL CHECK (state IN ('pending','sending','sent','blocked','failed','cancelled')),
            token TEXT,
            CHECK ((state = 'sending') = (token IS NOT NULL)),
            UNIQUE (request_id,recipient_id)
        );
        CREATE INDEX family_leave_review_ready ON family_leave_review_notifications(next_attempt_at)
            WHERE state IN ('pending','sending');
        CREATE INDEX family_leave_review_dispatch ON family_leave_review_notifications(next_attempt_at)
            WHERE recipient_id=0 AND state='pending';
        CREATE TRIGGER family_leave_review_close AFTER UPDATE OF status,binding_deleted ON family_leave_requests
        WHEN NEW.status <> 'pending' OR NEW.binding_deleted <> 0
        BEGIN
            UPDATE family_leave_review_notifications SET state='cancelled',token=NULL
            WHERE request_id=NEW.id AND state IN ('pending','sending');
        END;
    """),
)


class Database:
    """Small async SQLite boundary with WAL, migrations and explicit transactions."""

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5_000) -> None:
        self.path = Path(path)
        self.busy_timeout_ms = busy_timeout_ms
        self._readers: asyncio.Queue[aiosqlite.Connection] | None = None
        self._read_pool_lock = asyncio.Lock()

    async def connect(self) -> aiosqlite.Connection:
        connection = await aiosqlite.connect(self.path.absolute(), uri=True, isolation_level=None)
        try:
            connection.row_factory = aiosqlite.Row
            await connection.execute("PRAGMA foreign_keys = ON")
            await connection.execute("PRAGMA recursive_triggers = ON")
            await connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
            return connection
        except BaseException as setup_error:
            # The caller does not own the handle yet. Finish its queued work even
            # if a second cancellation arrives while its worker is closing.
            close = asyncio.create_task(connection.close())
            while not close.done():
                try:
                    await asyncio.wait((close,))
                except asyncio.CancelledError:
                    continue
            if close.cancelled():
                setup_error.add_note("SQLite connection cleanup was cancelled")
            elif (close_error := close.exception()) is not None:
                setup_error.add_note(f"SQLite connection cleanup raised {type(close_error).__name__}")
            raise

    @asynccontextmanager
    async def read_pool(self) -> AsyncIterator[None]:
        """Reuse a small set of read-only connection workers for a running web app."""
        if self._read_pool_lock.locked():
            raise RuntimeError("Database read pool is already active")
        async with self._read_pool_lock, AsyncExitStack() as resources:
            readers: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue(maxsize=4)
            for _ in range(readers.maxsize):
                connection = await self.connect()
                resources.push_async_callback(connection.close)
                async with connection.execute("PRAGMA query_only = ON"):
                    pass
                readers.put_nowait(connection)
            self._readers = readers
            try:
                yield
            finally:
                self._readers = None
                # Finish any queries already using this pool before closing workers.
                for _ in range(readers.maxsize):
                    await readers.get()

    @asynccontextmanager
    async def _read_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        readers = self._readers
        if readers is None:
            connection = await self.connect()
            try:
                yield connection
            finally:
                await connection.close()
        else:
            connection = await readers.get()
            try:
                yield connection
            finally:
                readers.put_nowait(connection)

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = await self.connect()
        try:
            await connection.execute("PRAGMA journal_mode = WAL")
            await connection.execute("PRAGMA synchronous = NORMAL")
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                )
                """
            )
            rows = await (await connection.execute("SELECT version FROM schema_migrations")).fetchall()
            applied = {int(row["version"]) for row in rows}
            for version, name, sql in MIGRATIONS:
                if version in applied:
                    continue
                escaped_name = name.replace("'", "''")
                script = (
                    "BEGIN IMMEDIATE;\n"
                    f"{sql}\n"
                    "INSERT INTO schema_migrations(version, name) "
                    f"VALUES ({version}, '{escaped_name}');\n"
                    "COMMIT;"
                )
                await connection.executescript(script)
        finally:
            await connection.close()

    @asynccontextmanager
    async def transaction(self, *, immediate: bool = True) -> AsyncIterator[aiosqlite.Connection]:
        timing = SQLiteWriteTiming() if immediate else None
        connection = None
        try:
            connection = await self.connect()
            if timing is not None:
                timing.begin_ns = monotonic_ns()
                timing.outcome = "begin_failed"
            await connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            if timing is not None:
                timing.acquired_ns = monotonic_ns()
                timing.outcome = "body_failed"
            yield connection
            if timing is not None:
                timing.commit_ns = monotonic_ns()
                timing.outcome = "commit_failed"
            await connection.commit()
            if timing is not None:
                timing.released_ns = monotonic_ns()
                timing.outcome = "committed"
        except BaseException as error:
            if timing is not None:
                timing.phase_exit_ns = monotonic_ns()
                timing.cancelled = isinstance(error, asyncio.CancelledError)
                if isinstance(error, sqlite3.OperationalError) and sqlite_lock_contention(error):
                    timing.outcome = timing.outcome.removesuffix("_failed") + "_busy"
            if connection is not None:
                if timing is not None:
                    timing.rollback_start_ns = monotonic_ns()
                    timing.rollback_result = "failed"
                try:
                    await connection.rollback()
                    if timing is not None:
                        timing.rollback_result = "returned"
                finally:
                    if timing is not None:
                        timing.released_ns = monotonic_ns()
            raise
        finally:
            try:
                if connection is not None:
                    await connection.close()
            finally:
                if timing is not None:
                    timing.report()

    @asynccontextmanager
    async def read_transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Hold a consistent read snapshot across related short queries."""
        async with self._read_connection() as connection:
            try:
                async with connection.execute("BEGIN"):
                    yield connection
            finally:
                await connection.rollback()

    async def execute(
        self,
        sql: str,
        parameters: Sequence[Any] | Mapping[str, Any] = (),
    ) -> int:
        async with self.transaction() as connection:
            cursor = await connection.execute(sql, parameters)
            return cursor.rowcount

    async def fetchone(
        self,
        sql: str,
        parameters: Sequence[Any] | Mapping[str, Any] = (),
    ) -> aiosqlite.Row | None:
        async with self._read_connection() as connection:
            async with connection.execute(sql, parameters) as cursor:
                return await cursor.fetchone()

    async def fetchall(
        self,
        sql: str,
        parameters: Sequence[Any] | Mapping[str, Any] = (),
    ) -> list[aiosqlite.Row]:
        async with self._read_connection() as connection:
            return list(await connection.execute_fetchall(sql, parameters))

    async def fetchval(
        self,
        sql: str,
        parameters: Sequence[Any] | Mapping[str, Any] = (),
        *,
        default: Any = None,
    ) -> Any:
        row = await self.fetchone(sql, parameters)
        return default if row is None else row[0]
