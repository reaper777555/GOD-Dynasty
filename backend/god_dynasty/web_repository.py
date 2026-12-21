from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from sqlite3 import Row
from typing import Any, Mapping, Sequence

from .activity import ActivityService, SCORE_ACTIVITY_AFTER_RESET, SCORE_ACTIVITY_RESET_CTES, SCORE_ACTIVITY_RESET_JOINS
from .audit import sanitize_audit_detail
from .db import Database
from .discord_access import record_access_change


UTC = timezone.utc


def _safe_return_path(return_path: str) -> str:
    """Keep OAuth redirects as browser-safe, same-origin absolute paths."""
    if (
        not return_path.startswith("/")
        or return_path.startswith("//")
        or "\\" in return_path
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in return_path)
    ):
        return "/"
    return return_path


WEB_SCHEMA_SQL = """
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
    revoked_at TEXT,
    support_static_only INTEGER NOT NULL DEFAULT 0 CHECK(support_static_only IN (0,1))
);
CREATE INDEX IF NOT EXISTS idx_web_sessions_user
    ON web_sessions(user_id, expires_at);

CREATE TABLE IF NOT EXISTS oauth_states (
    state_hash TEXT PRIMARY KEY,
    browser_nonce_hash TEXT NOT NULL,
    code_verifier TEXT NOT NULL,
    return_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_oauth_states_expiry
    ON oauth_states(expires_at);

CREATE TABLE IF NOT EXISTS private_uploads (
    upload_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    storage_name TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK(size_bytes > 0),
    sha256 TEXT NOT NULL,
    idempotency_hash TEXT,
    created_at TEXT NOT NULL,
    ready_at TEXT,
    claimed_application_id TEXT,
    deleted_at TEXT,
    unclaimed_file_removed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_private_uploads_owner
    ON private_uploads(user_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_private_uploads_idempotency
    ON private_uploads(user_id, idempotency_hash)
    WHERE idempotency_hash IS NOT NULL AND deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_private_uploads_unclaimed
    ON private_uploads(claimed_application_id, deleted_at, created_at);
CREATE INDEX IF NOT EXISTS idx_private_uploads_removal_due ON private_uploads(storage_name)
    WHERE claimed_application_id IS NULL AND deleted_at IS NOT NULL AND unclaimed_file_removed_at IS NULL;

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
BEFORE UPDATE ON web_audit_events
BEGIN SELECT RAISE(ABORT, 'web audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS web_audit_no_delete
BEFORE DELETE ON web_audit_events
BEGIN SELECT RAISE(ABORT, 'web audit is append-only'); END;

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
"""


@dataclass(frozen=True, slots=True)
class WebSession:
    user_id: str
    display_name: str
    avatar_url: str
    role_ids: frozenset[int]
    csrf_token: str
    created_at: str
    expires_at: str
    support_static_only: bool = False


class OAuthStateCapacityError(RuntimeError):
    """The bounded anonymous OAuth state pool is full."""


class UploadQuotaError(RuntimeError):
    """A private-upload resource quota would be exceeded."""


class UploadIdempotencyConflict(RuntimeError):
    """An idempotency key was reused for different bytes or metadata."""


@dataclass(frozen=True, slots=True)
class UploadReservation:
    upload_id: str
    storage_name: str
    created: bool
    ready: bool


def _iso(value: datetime | None = None) -> str:
    return (value or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class WebRepository:
    """Server-side sessions and privacy-minimized web projections.

    Raw session and OAuth state values are never stored.  The HMAC key is the
    independent web session secret, so a read-only database leak cannot be used
    to mint a cookie or recover a one-time OAuth state.
    """

    def __init__(self, database: Database, session_secret: str | bytes) -> None:
        self.db = database
        self._secret = (
            session_secret.encode("utf-8")
            if isinstance(session_secret, str)
            else bytes(session_secret)
        )
        if len(self._secret) < 32:
            raise ValueError("session secret must contain at least 32 bytes")

    async def initialize(self) -> None:
        connection = await self.db.connect()
        try:
            await connection.executescript(WEB_SCHEMA_SQL)
        finally:
            await connection.close()

    def digest(self, purpose: str, raw: str) -> str:
        return hmac.new(
            self._secret,
            f"{purpose}:{raw}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    async def create_oauth_state(
        self,
        *,
        state: str,
        browser_nonce: str,
        code_verifier: str,
        return_path: str,
        now: datetime | None = None,
        ttl: timedelta = timedelta(minutes=10),
        max_outstanding: int = 256,
    ) -> None:
        current = now or datetime.now(UTC)
        safe_return = _safe_return_path(return_path)
        async with self.db.transaction() as connection:
            await connection.execute(
                "DELETE FROM oauth_states WHERE expires_at < ? OR used_at IS NOT NULL",
                (_iso(current),),
            )
            cursor = await connection.execute(
                "SELECT COUNT(*) FROM oauth_states WHERE expires_at >= ? AND used_at IS NULL",
                (_iso(current),),
            )
            row = await cursor.fetchone()
            if int(row[0] if row is not None else 0) >= max(1, int(max_outstanding)):
                raise OAuthStateCapacityError("oauth_state_capacity_reached")
            await connection.execute(
                """
                INSERT INTO oauth_states(
                    state_hash, browser_nonce_hash, code_verifier, return_path,
                    created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    self.digest("oauth-state", state),
                    self.digest("oauth-browser", browser_nonce),
                    code_verifier,
                    safe_return,
                    _iso(current),
                    _iso(current + ttl),
                ),
            )

    async def consume_oauth_state(
        self,
        *,
        state: str,
        browser_nonce: str,
        now: datetime | None = None,
    ) -> tuple[str, str] | None:
        current = now or datetime.now(UTC)
        state_hash = self.digest("oauth-state", state)
        browser_hash = self.digest("oauth-browser", browser_nonce)
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                """
                UPDATE oauth_states
                SET used_at = ?
                WHERE state_hash = ? AND browser_nonce_hash = ?
                  AND used_at IS NULL AND expires_at >= ?
                RETURNING code_verifier, return_path
                """,
                (_iso(current), state_hash, browser_hash, _iso(current)),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return str(row["code_verifier"]), str(row["return_path"])

    async def create_session(
        self,
        *,
        user_id: str,
        display_name: str,
        avatar_url: str,
        role_ids: Sequence[int],
        now: datetime | None = None,
        ttl: timedelta = timedelta(days=14),
        support_static_only: bool = False,
        tradehelper_only: bool = False,
    ) -> tuple[str, WebSession]:
        current = now or datetime.now(UTC)
        raw = secrets.token_urlsafe(48)
        csrf = secrets.token_urlsafe(32)
        expires = current + ttl
        normalized_roles = [] if tradehelper_only else sorted({int(role_id) for role_id in role_ids if int(role_id) > 0})
        normalized_name = display_name.strip()[:80] or f"Участник {user_id[-4:]}"
        async with self.db.transaction() as connection:
            await connection.execute(
                """
                INSERT INTO web_sessions(
                    session_hash, user_id, display_name, avatar_url,
                    role_ids_json, csrf_token, created_at, last_seen_at, expires_at, support_static_only
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.digest("tradehelper-session" if tradehelper_only else "session", raw),
                    user_id,
                    normalized_name,
                    avatar_url[:500],
                    _json(normalized_roles),
                    csrf,
                    _iso(current),
                    _iso(current),
                    _iso(expires),
                    int(support_static_only),
                ),
            )
            if not tradehelper_only:
                await connection.execute(
                    """
                    INSERT INTO member_profiles(user_id, display_name, avatar_url, last_seen_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        display_name = excluded.display_name,
                        avatar_url = excluded.avatar_url,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (user_id, normalized_name, avatar_url[:500], _iso(current)),
                )
        return raw, WebSession(
            user_id=user_id,
            display_name=normalized_name,
            avatar_url=avatar_url[:500],
            role_ids=frozenset(normalized_roles),
            csrf_token=csrf,
            created_at=_iso(current),
            expires_at=_iso(expires),
            support_static_only=support_static_only,
        )

    async def get_session(
        self,
        raw: str,
        *,
        now: datetime | None = None,
        touch: bool = True,
        tradehelper_only: bool = False,
    ) -> WebSession | None:
        current = now or datetime.now(UTC)
        result = await self._active_session_row(raw, current, tradehelper_only=tradehelper_only)
        if result is None:
            return None
        session_hash, row = result
        if touch:
            await self.db.execute(
                "UPDATE web_sessions SET last_seen_at = ? WHERE session_hash = ?",
                (_iso(current), session_hash),
            )
        return self._session_from_row(row)

    async def get_session_profile(self, raw: str) -> tuple[WebSession, int, int] | None:
        result = await self._active_session_row(raw, datetime.now(UTC), include_balances=True)
        if result is None:
            return None
        _, row = result
        return self._session_from_row(row), int(row["score"]), int(row["wallet"])

    async def _active_session_row(
        self, raw: str, current: datetime, *, include_balances: bool = False, tradehelper_only: bool = False,
    ) -> tuple[str, Row] | None:
        if len(raw) < 32 or len(raw) > 256:
            return None
        session_hash = self.digest("tradehelper-session" if tradehelper_only else "session", raw)
        balance_columns = """, (
            SELECT coalesce(sum(amount), 0) FROM points_ledger WHERE user_id=s.user_id
        ) AS score, (
            SELECT coalesce(sum(amount), 0) FROM wallet_ledger WHERE user_id=s.user_id
        ) AS wallet""" if include_balances else ""
        row = await self.db.fetchone(
            f"""
            SELECT s.user_id, s.display_name, s.avatar_url, s.role_ids_json,
                   s.csrf_token, s.created_at, s.expires_at, s.support_static_only {balance_columns}
            FROM web_sessions s
            WHERE s.session_hash = ? AND s.revoked_at IS NULL AND s.expires_at >= ?
            """,
            (session_hash, _iso(current)),
        )
        return (session_hash, row) if row is not None else None

    @staticmethod
    def _session_from_row(row: Row) -> WebSession:
        try:
            role_ids = frozenset(int(value) for value in json.loads(row["role_ids_json"]))
        except (TypeError, ValueError, json.JSONDecodeError):
            role_ids = frozenset()
        return WebSession(
            user_id=str(row["user_id"]),
            display_name=str(row["display_name"]),
            avatar_url=str(row["avatar_url"]),
            role_ids=role_ids,
            csrf_token=str(row["csrf_token"]),
            created_at=str(row["created_at"]),
            expires_at=str(row["expires_at"]),
            support_static_only=bool(row["support_static_only"]),
        )

    async def revoke_session(
        self, raw: str, *, now: datetime | None = None, guild_id: int | None = None, tradehelper_only: bool = False,
    ) -> None:
        if not raw:
            return
        async with self.db.transaction() as connection:
            async with connection.execute(
                "UPDATE web_sessions SET revoked_at = ? WHERE session_hash = ? AND revoked_at IS NULL RETURNING user_id",
                (_iso(now), self.digest("tradehelper-session" if tradehelper_only else "session", raw)),
            ) as cursor:
                revoked = await cursor.fetchone()
            if revoked is not None and guild_id is not None:
                await record_access_change(self.db, guild_id, int(revoked["user_id"]), connection=connection)

    async def update_session_roles(self, raw: str, role_ids: Sequence[int]) -> bool:
        normalized = sorted({int(role_id) for role_id in role_ids if int(role_id) > 0})
        # This metadata only selects the next Discord lookup path. Skip waiting
        # for another writer and let the caller verify the session on contention.
        async with self.db.transaction(immediate=False) as connection:
            await connection.execute("PRAGMA busy_timeout = 0")
            async with connection.execute(
                "UPDATE web_sessions SET role_ids_json = ? WHERE session_hash = ? "
                "AND revoked_at IS NULL AND expires_at >= ?",
                (_json(normalized), self.digest("session", raw), _iso()),
            ) as cursor:
                return cursor.rowcount == 1

    async def add_upload(
        self,
        *,
        upload_id: str,
        user_id: str,
        storage_name: str,
        media_type: str,
        size_bytes: int,
        sha256: str,
    ) -> None:
        await self.db.execute(
            """
            INSERT INTO private_uploads(
                upload_id, user_id, storage_name, media_type, size_bytes, sha256,
                created_at, ready_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                upload_id,
                user_id,
                storage_name,
                media_type,
                size_bytes,
                sha256,
                _iso(),
                _iso(),
            ),
        )

    async def reserve_upload(
        self,
        *,
        upload_id: str,
        user_id: str,
        storage_name: str,
        media_type: str,
        size_bytes: int,
        sha256: str,
        idempotency_key: str,
        max_user_count: int = 3,
        max_user_bytes: int = 24 * 1024 * 1024,
        max_global_count: int = 512,
        max_global_bytes: int = 256 * 1024 * 1024,
        now: datetime | None = None,
    ) -> UploadReservation:
        """Atomically deduplicate and reserve bounded private-upload capacity."""

        current = now or datetime.now(UTC)
        idempotency_hash = self.digest(f"upload-idempotency:{user_id}", idempotency_key)
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                """
                SELECT upload_id, storage_name, media_type, size_bytes, sha256,
                       ready_at
                FROM private_uploads
                WHERE user_id = ? AND idempotency_hash = ? AND deleted_at IS NULL
                LIMIT 1
                """,
                (user_id, idempotency_hash),
            )
            existing = await cursor.fetchone()
            if existing is not None:
                if (
                    str(existing["media_type"]) != media_type
                    or int(existing["size_bytes"]) != int(size_bytes)
                    or not hmac.compare_digest(str(existing["sha256"]), sha256)
                ):
                    raise UploadIdempotencyConflict("upload_idempotency_conflict")
                return UploadReservation(
                    upload_id=str(existing["upload_id"]),
                    storage_name=str(existing["storage_name"]),
                    created=False,
                    ready=bool(existing["ready_at"]),
                )

            cursor = await connection.execute(
                """
                SELECT COUNT(*), COALESCE(SUM(size_bytes), 0)
                FROM private_uploads
                WHERE user_id = ? AND claimed_application_id IS NULL
                  AND deleted_at IS NULL
                """,
                (user_id,),
            )
            user_usage = await cursor.fetchone()
            user_count = int(user_usage[0] if user_usage is not None else 0)
            user_bytes = int(user_usage[1] if user_usage is not None else 0)
            if (
                user_count >= max_user_count
                or user_bytes + int(size_bytes) > max_user_bytes
            ):
                raise UploadQuotaError("upload_user_quota_reached")

            cursor = await connection.execute(
                """
                SELECT COUNT(*), COALESCE(SUM(size_bytes), 0)
                FROM private_uploads
                WHERE claimed_application_id IS NULL AND deleted_at IS NULL
                """
            )
            global_usage = await cursor.fetchone()
            global_count = int(global_usage[0] if global_usage is not None else 0)
            global_bytes = int(global_usage[1] if global_usage is not None else 0)
            if (
                global_count >= max_global_count
                or global_bytes + int(size_bytes) > max_global_bytes
            ):
                raise UploadQuotaError("upload_global_quota_reached")

            await connection.execute(
                """
                INSERT INTO private_uploads(
                    upload_id, user_id, storage_name, media_type, size_bytes,
                    sha256, idempotency_hash, created_at, ready_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    upload_id,
                    user_id,
                    storage_name,
                    media_type,
                    int(size_bytes),
                    sha256,
                    idempotency_hash,
                    _iso(current),
                ),
            )
        return UploadReservation(upload_id, storage_name, True, False)

    async def complete_upload(self, upload_id: str, user_id: str) -> bool:
        changed = await self.db.execute(
            """
            UPDATE private_uploads SET ready_at = ?
            WHERE upload_id = ? AND user_id = ? AND ready_at IS NULL
              AND deleted_at IS NULL
            """,
            (_iso(), upload_id, user_id),
        )
        return changed == 1

    async def abandon_upload(self, upload_id: str, user_id: str) -> None:
        await self.db.execute(
            """
            UPDATE private_uploads SET deleted_at = COALESCE(deleted_at, ?)
            WHERE upload_id = ? AND user_id = ? AND claimed_application_id IS NULL
            """,
            (_iso(), upload_id, user_id),
        )

    async def upload_status(
        self, upload_id: str, user_id: str
    ) -> Mapping[str, Any] | None:
        row = await self.db.fetchone(
            """
            SELECT upload_id, storage_name, ready_at, deleted_at
            FROM private_uploads WHERE upload_id = ? AND user_id = ?
            """,
            (upload_id, user_id),
        )
        return dict(row) if row is not None else None

    async def expire_unclaimed_uploads(
        self,
        *,
        now: datetime | None = None,
        ready_ttl: timedelta = timedelta(hours=24),
        reservation_ttl: timedelta = timedelta(minutes=10),
    ) -> list[str]:
        current = now or datetime.now(UTC)
        async with self.db.transaction() as connection:
            await connection.execute(
                """
                UPDATE private_uploads
                SET deleted_at = ?
                WHERE claimed_application_id IS NULL AND deleted_at IS NULL
                  AND (
                    (ready_at IS NULL AND created_at < ?)
                    OR (ready_at IS NOT NULL AND created_at < ?)
                  )
                """,
                (
                    _iso(current),
                    _iso(current - reservation_ttl),
                    _iso(current - ready_ttl),
                ),
            )
            # Unlinking happens outside SQLite. Keep tombstones due until the file is gone.
            rows = await connection.execute_fetchall(
                """
                SELECT storage_name FROM private_uploads
                WHERE claimed_application_id IS NULL AND deleted_at IS NOT NULL
                  AND unclaimed_file_removed_at IS NULL
                """,
            )
        return [str(row["storage_name"]) for row in rows]

    async def mark_unclaimed_upload_files_removed(self, storage_names: Sequence[str]) -> None:
        await self.db.execute(
            """
            UPDATE private_uploads SET unclaimed_file_removed_at = ?
            WHERE storage_name IN (SELECT value FROM json_each(?))
              AND claimed_application_id IS NULL AND deleted_at IS NOT NULL
              AND unclaimed_file_removed_at IS NULL
            """,
            (_iso(), _json(list(storage_names))),
        )

    async def get_upload(self, upload_id: str, user_id: str) -> Mapping[str, Any] | None:
        row = await self.db.fetchone(
            """
            SELECT * FROM private_uploads
            WHERE upload_id = ? AND user_id = ? AND deleted_at IS NULL
              AND claimed_application_id IS NULL AND ready_at IS NOT NULL
            """,
            (upload_id, user_id),
        )
        return dict(row) if row is not None else None

    async def get_application_upload(
        self, application_id: str, upload_id: str, user_id: str,
    ) -> Mapping[str, Any] | None:
        row = await self.db.fetchone(
            """
            SELECT storage_name, media_type, size_bytes, sha256 FROM private_uploads
            WHERE claimed_application_id = ? AND upload_id = ? AND user_id = ?
              AND deleted_at IS NULL AND ready_at IS NOT NULL
            """,
            (application_id, upload_id, user_id),
        )
        return dict(row) if row is not None else None

    async def claim_upload(self, upload_id: str, user_id: str, application_id: str) -> bool:
        changed = await self.db.execute(
            """
            UPDATE private_uploads SET claimed_application_id = ?
            WHERE upload_id = ? AND user_id = ? AND deleted_at IS NULL
              AND claimed_application_id IS NULL AND ready_at IS NOT NULL
            """,
            (application_id, upload_id, user_id),
        )
        return changed == 1

    async def audit(
        self,
        *,
        actor_user_id: str | None,
        action: str,
        target_type: str,
        target_id: str,
        detail: Mapping[str, Any] | None = None,
        connection: Any | None = None,
        event_id: str | None = None,
    ) -> str:
        event_id = event_id or secrets.token_hex(16)
        statement = """
            INSERT INTO web_audit_events(
                event_id, actor_user_id, action, target_type, target_id,
                detail_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """
        parameters = (
            event_id,
            actor_user_id,
            action[:80],
            target_type[:80],
            target_id[:160],
            _json(sanitize_audit_detail(dict(detail or {}))),
            _iso(),
        )
        if connection is None:
            await self.db.execute(statement, parameters)
        else:
            await connection.execute(statement, parameters)
        return event_id

    async def economy_mutation_receipt(
        self,
        *,
        actor_user_id: str,
        route_key: str,
        idempotency_key: str,
        connection: Any,
    ) -> dict[str, Any] | None:
        cursor = await connection.execute(
            """
            SELECT operation_id, request_hash, response_json, status_code, audit_event_id
            FROM web_economy_mutation_receipts
            WHERE actor_user_id = ? AND route_key = ? AND idempotency_key = ?
            """,
            (actor_user_id, route_key, idempotency_key),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "operation_id": str(row["operation_id"]),
            "request_hash": str(row["request_hash"]),
            "response": json.loads(str(row["response_json"])),
            "status_code": int(row["status_code"]),
            "audit_event_id": str(row["audit_event_id"]),
        }

    async def save_economy_mutation_receipt(
        self,
        *,
        actor_user_id: str,
        route_key: str,
        idempotency_key: str,
        request_hash: str,
        response: Mapping[str, Any],
        status_code: int,
        audit_event_id: str,
        connection: Any,
    ) -> str:
        operation_id = hashlib.sha256(
            f"{actor_user_id}\0{route_key}\0{idempotency_key}".encode("utf-8")
        ).hexdigest()
        await connection.execute(
            """
            INSERT INTO web_economy_mutation_receipts(
                operation_id, actor_user_id, route_key, idempotency_key,
                request_hash, response_json, status_code, audit_event_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                operation_id,
                actor_user_id,
                route_key,
                idempotency_key,
                request_hash,
                _json(dict(response)),
                int(status_code),
                audit_event_id,
                _iso(),
            ),
        )
        return operation_id

    async def leaderboard(
        self, period: str, *, as_of: date, show_profiles: bool = False, limit: int = 100,
        live_activity: ActivityService | None = None,
    ) -> list[dict[str, Any]]:
        days = {"7d": 7, "30d": 30, "all": None}.get(period)
        if period not in {"7d", "30d", "all"}:
            raise ValueError("unsupported leaderboard period")
        cutoff = as_of - timedelta(days=days - 1) if days is not None else None
        within_period = " AND a.activity_date >= ?" if cutoff else ""
        starts = (cutoff.isoformat(),) if cutoff else ()
        async with self.db.read_transaction() as connection:
            preview = await live_activity.open_ranking_scores(as_of, connection=connection, since=cutoff) if live_activity else []
            extras = await (live_activity or ActivityService(self.db)).ranking_adjustments(as_of, connection=connection, since=cutoff, open_scores=preview)
            async with connection.execute(
                SCORE_ACTIVITY_RESET_CTES + f"""
            , contributions AS (
                SELECT a.user_id, a.total_score FROM activity_daily AS a
                {SCORE_ACTIVITY_RESET_JOINS}
                WHERE a.activity_date <= ?{within_period} AND {SCORE_ACTIVITY_AFTER_RESET}
                UNION ALL
                SELECT json_extract(p.value, '$[1]'), json_extract(p.value, '$[2]')
                FROM json_each(?) AS p
                WHERE NOT EXISTS (
                    SELECT 1 FROM activity_daily d
                    WHERE d.activity_date = json_extract(p.value, '$[0]') AND d.user_id = json_extract(p.value, '$[1]')
                )
                UNION ALL
                SELECT json_extract(p.value, '$[1]'), json_extract(p.value, '$[2]') FROM json_each(?) AS p
            )
            SELECT CAST(a.user_id AS TEXT) AS user_id,
                   CASE WHEN ? THEN nullif(trim(o.display_name), '') END AS display_name,
                   CASE WHEN ? THEN coalesce(p.avatar_url, '') ELSE '' END AS avatar_url,
                   SUM(a.total_score) AS score
            FROM contributions AS a
            JOIN family_member_observations AS o ON o.user_id = a.user_id AND o.has_family_role = 1
            LEFT JOIN member_profiles AS p ON p.user_id = CAST(a.user_id AS TEXT)
            GROUP BY a.user_id, o.display_name, p.avatar_url
            HAVING SUM(a.total_score) > 0
            ORDER BY score DESC, a.user_id ASC
            LIMIT ?
            """,
                (as_of.isoformat(), *starts, json.dumps(preview), json.dumps(extras), show_profiles, show_profiles, max(1, min(limit, 100))),
            ) as cursor:
                rows = await cursor.fetchall()
        return [
            {
                "rank": index,
                "display_name": row["display_name"],
                "avatar_url": str(row["avatar_url"]) if row["display_name"] else "",
                "profile_state": "available" if row["display_name"] else (
                    "unavailable" if show_profiles else "hidden"
                ),
                "score": int(row["score"] or 0),
            }
            for index, row in enumerate(rows, start=1)
        ]

    async def list_activity(
        self, user_id: str, period: str, *, as_of: date, live_activity: ActivityService | None = None,
        include_today_progress: bool = False,
    ) -> list[dict[str, Any]]:
        days = {"7d": 7, "30d": 30, "all": None}.get(period)
        if period not in {"7d", "30d", "all"}:
            raise ValueError("unsupported activity period")
        since = as_of - timedelta(days=days - 1) if days is not None else date.min
        async with self.db.read_transaction() as connection:
            async with connection.execute(
                """SELECT activity_date, text_score, voice_score, total_score, text_messages, voice_seconds
                   FROM activity_daily WHERE user_id = ? AND activity_date BETWEEN ? AND ?""",
                (user_id, since.isoformat(), as_of.isoformat()),
            ) as cursor:
                by_date = {row["activity_date"]: dict(row) for row in await cursor.fetchall()}
            if live_activity is not None:
                today_key = as_of.isoformat()
                if include_today_progress and today_key not in by_date:
                    today, progress = await live_activity.preview_progress(as_of, user_id=int(user_id), connection=connection)
                    today_row = asdict(today)
                    del today_row["user_id"]
                    today_row.update(activity_date=today_key, progress={key: asdict(value) for key, value in progress.items()})
                    by_date[today_key] = today_row
                open_days = await live_activity.open_activity_dates(as_of, connection=connection, since=since)
                for day in open_days:
                    key = day.isoformat()
                    if key in by_date:
                        continue
                    preview = await live_activity.preview_day(day, user_id=int(user_id), connection=connection)
                    if preview:
                        row = asdict(preview[0])
                        del row["user_id"]
                        row["activity_date"] = key
                        by_date[key] = row
        return [by_date[key] for key in sorted(by_date, reverse=True)]

    async def audit_page(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            """
            SELECT event_id, actor_user_id, action, target_type, target_id,
                   detail_json, created_at
            FROM web_audit_events ORDER BY created_at DESC, event_id DESC LIMIT ?
            """,
            (max(1, min(limit, 250)),),
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["detail"] = json.loads(item.pop("detail_json"))
            except (TypeError, json.JSONDecodeError):
                item["detail"] = {}
            result.append(item)
        return result
