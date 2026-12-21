"""Capture replay inbox, identity verification and durable Discord feedback."""

from __future__ import annotations

from .community_settings import PUBLIC_ORIGIN

import asyncio
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from .capture_replay_links import MOMENT, ReplayLink, replay_link, replay_links, replay_start_seconds
from .db import Database
from .discord_access import AccessVersion, access_versions
from .majestic_family import present_journal_entries
from .majestic_family_members import read_current_members
from .majestic_history import MajesticHistoryFilters, MajesticHistoryStore, normalize_journal_search
from .outbox import CAPTURE_REPLAY_NOTICE_TOPIC, OutboxService
from .security import PersonalDataCipher, PersonalDataError


CAPTURE_REPLAY_FEEDBACK_TOPIC = "capture.replay_feedback"
ACK_TEXT = "Твой откат посмотрели и закрыли без отзыва."
ARCHIVE_TEXT = "Откат закрыт без ЛС."
_FEEDBACK_DELIVERED = "capture_replay_feedback_delivered"
_ACCEPTED_BINDING_LIMIT = 1_000
_ACCEPTED_BINDING_BYTES = 24 * 1024 * 1024
REPLAY_ID = re.compile(r"[0-9a-f]{32}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{16,80}")
_NICKNAME_STATIC = re.compile(
    r"(?:^|[\s|/#№·—–-])(?:static\s*id\s*[:#]?\s*)?[\[(]?[#№]?\s*([0-9]{1,10})\s*[\])]?$",
    re.IGNORECASE,
)
_STATIC_ID = re.compile(r"[0-9]{1,10}")
_SOURCE_EVENTS = {
    "discord_form": "capture_replay_source_private",
    "removed": "capture_replay_source_removed",
    "unavailable": "capture_replay_source_unavailable",
    "retained": "capture_replay_source_retained",
}
_SOURCE_JOIN = """
    LEFT JOIN web_audit_events src ON src.event_id=(
        'capture-replay-source:' || r.guild_id || ':' || r.channel_id || ':' || r.message_id
    )
"""
_REVIEW_PRESENT = "EXISTS (SELECT 1 FROM capture_replay_feedback f WHERE f.replay_id=r.replay_id AND f.mode='review')"
_SUBMISSION_SQL = f"""
    SELECT r.*, p.encrypted_details, src.action AS source_action, {_REVIEW_PRESENT} AS reviewed
    FROM capture_replay_submissions r
    JOIN capture_replay_payloads p USING(replay_id)
    {_SOURCE_JOIN}
"""
_FEEDBACK_SQL = """
    SELECT f.*, p.encrypted_details, coalesce(o.status,'dead') AS status
    FROM capture_replay_feedback f
    JOIN capture_replay_feedback_payloads p USING(feedback_id)
    LEFT JOIN outbox o ON o.dedupe_key='capture-replay-feedback:' || f.feedback_id
"""


class ReplayConflict(ValueError):
    """The request conflicts with retained replay evidence."""


class ReplayFeedbackUnavailable(PermissionError):
    """A recipient or reviewer no longer has access, or the recipient closed DMs."""


class ReplayFormInputError(ValueError):
    """A safe validation message for the sender of a private replay form."""


@dataclass(frozen=True, slots=True)
class _IdentityBindings:
    accepted: dict[int, str]
    remembered: dict[int, str]

    def for_author(self, author_id: int) -> str | None:
        return self.accepted.get(author_id) or self.remembered.get(author_id)

    def conflict(self, author_id: int, candidate: str | None) -> str | None:
        accepted = self.accepted.get(author_id)
        remembered = self.remembered.get(author_id)
        if accepted and remembered and accepted != remembered:
            return "accepted_member_binding_mismatch"
        if candidate is None:
            return None
        if accepted and accepted != candidate:
            return "application_mismatch"
        if remembered and remembered != candidate:
            return "remembered_static_mismatch"
        if any(person != author_id and value == candidate for person, value in self.accepted.items()):
            return "duplicate_accepted_static"
        if any(person != author_id and value == candidate for person, value in self.remembered.items()):
            return "duplicate_remembered_static"
        return None


def _static_id(value: object) -> str | None:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    raw = str(value)
    return str(int(raw)) if _STATIC_ID.fullmatch(raw) and int(raw) else None


def nickname_static_id(value: str) -> str | None:
    match = _NICKNAME_STATIC.search(value.strip())
    return _static_id(match[1]) if match is not None else None


def _snowflake(value: int) -> bool:
    return type(value) is int and 0 < value < (1 << 63)


def _feedback_mode(row: Any, content: dict[str, Any]) -> str:
    if row["mode"] == "review" and content.get("kind") in ("ack", "archive"):
        return content["kind"]
    return row["mode"]


def _delivery_event_id(feedback_id: str) -> str:
    return hashlib.sha256(f"{_FEEDBACK_DELIVERED}:{feedback_id}".encode("ascii")).hexdigest()[:32]


def _stamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("replay timestamp must have a time zone")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _plain(value: str, limit: int) -> str:
    visible = "".join(char for char in value if not unicodedata.category(char).startswith("C") or char.isspace())
    return " ".join(visible.split())[:limit]


def _legacy_cleanup_link(value: str, *, public_origin: str) -> ReplayLink | None:
    raw = value[1:-1] if value.startswith("<") and value.endswith(">") else value
    link = replay_link(raw, public_origin=public_origin)
    if link is None or "#" in raw:
        return None
    parsed = urlsplit(raw)
    parameters = parse_qs(parsed.query, max_num_fields=24, keep_blank_values=True)
    allowed = set()
    if link.provider == "youtube":
        if parsed.path.rstrip("/") == "/watch" and parsed.hostname != "youtu.be":
            allowed.add("v")
        if len(parameters.get("si", ())) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", parameters["si"][0]):
            allowed.add("si")  # Opaque YouTube sharing identifier, not a playback setting.
    elif link.provider == "rutube":
        allowed.add("p")
    elif link.provider == "vk":
        allowed.update(("oid", "id", "hash") if parsed.path.rstrip("/") == "/video_ext.php" else ("hash",))
    elif link.provider == "twitch" and parsed.path.rstrip("/") == "/embed":
        allowed.add("clip")
    return link if parameters.keys() <= allowed else None


async def _event(connection: Any, *, replay_id: str, kind: str, actor_id: int, at: str, feedback_id: str | None = None) -> None:
    await connection.execute(
        "INSERT INTO capture_replay_events(event_id,replay_id,actor_id,event_kind,feedback_id,occurred_at) "
        "VALUES (?,?,?,?,?,?)",
        (uuid4().hex, replay_id, actor_id, kind, feedback_id, at),
    )


async def _source_event(connection: Any, guild_id: int, channel_id: int, source_id: int, kind: str, at: str) -> bool:
    key = f"{guild_id}:{channel_id}:{source_id}"
    cursor = await connection.execute(
        """
        INSERT INTO web_audit_events(event_id,action,target_type,target_id,detail_json,created_at)
        VALUES (?,?,'capture_replay_source',?,'{}',?) ON CONFLICT(event_id) DO NOTHING
        """, (f"capture-replay-source:{key}", _SOURCE_EVENTS[kind], key, at),
    )
    return cursor.rowcount == 1


class CaptureReplayStore:
    def __init__(
        self, database: Database, cipher: PersonalDataCipher, outbox: OutboxService, members_path: Path | None = None,
        *, source_timezone: str | None = None, public_origin: str = PUBLIC_ORIGIN,
    ) -> None:
        self.database = database
        self.cipher = cipher
        self.outbox = outbox
        self.members_path = members_path
        self.source_timezone = source_timezone
        self.public_origin = public_origin
        self.history = MajesticHistoryStore(database, cipher)

    async def _roster(self) -> tuple[dict[str, str] | None, str | None]:
        if self.members_path is None:
            return None, None
        capture = await asyncio.to_thread(read_current_members, self.members_path)
        if capture["status"] == "ready":
            roster = {item["static_id"]: item["name"] for item in capture["members"]}
            return roster, capture.get("observed_at")
        return None, capture.get("observed_at") if capture["status"] == "stale" else None

    async def _identity_bindings(self, guild_id: int, connection: Any) -> _IdentityBindings | None:
        accepted = await self._accepted_bindings(connection)
        if accepted is None:
            return None
        retired_rows = await connection.execute_fetchall(
            """SELECT t.old_user_id,t.static_id FROM member_identity_transfer_claims t
               WHERE t.guild_id=? AND t.confirmed_at IS NOT NULL AND NOT EXISTS (
                  SELECT 1 FROM member_identities i WHERE i.guild_id=t.guild_id AND i.user_id=t.old_user_id
                  AND i.static_id=t.static_id AND i.proof<>'submitted'
               )""", (guild_id,),
        )
        retired = {(row["old_user_id"], row["static_id"]) for row in retired_rows}
        accepted = {owner: static_id for owner, static_id in accepted.items() if (owner, static_id) not in retired}
        rows = await (await connection.execute(
            """
            SELECT b.author_id,b.encrypted_static_id FROM capture_replay_member_bindings b
            JOIN capture_replay_submissions r ON r.replay_id=b.replay_id
                AND r.guild_id=b.guild_id AND r.author_id=b.author_id
            WHERE b.guild_id=? LIMIT ?
            """, (guild_id, _ACCEPTED_BINDING_LIMIT + 1),
        )).fetchall()
        if len(rows) > _ACCEPTED_BINDING_LIMIT:
            return None
        remembered = await asyncio.to_thread(self._read_remembered_bindings, rows, retired)
        return _IdentityBindings(accepted, remembered) if remembered is not None else None

    async def _accepted_bindings(self, connection: Any) -> dict[int, str] | None:
        # Use the latest accepted authorization per Discord account. Read encrypted
        # previews when available so legacy photos do not inflate routine lookups.
        pointers = await (await connection.execute(
            """
            WITH latest AS (
                SELECT application_id, applicant_user_id,
                       row_number() OVER (
                           PARTITION BY applicant_user_id
                           ORDER BY julianday(coalesce(closed_at,submitted_at)) DESC, application_id DESC
                       ) AS recency
                FROM applications WHERE status='accepted'
            )
            SELECT a.application_id,
                   coalesce(length(p.encrypted_preview),length(a.encrypted_personal_blob)) AS size
            FROM latest l JOIN applications a USING(application_id)
            LEFT JOIN application_archive_previews p USING(application_id)
            WHERE l.recency=1 AND a.redacted_at IS NULL AND a.encrypted_personal_blob IS NOT NULL
            ORDER BY a.application_id LIMIT ?
            """, (_ACCEPTED_BINDING_LIMIT + 1,),
        )).fetchall()
        if len(pointers) > _ACCEPTED_BINDING_LIMIT or sum(row["size"] for row in pointers) > _ACCEPTED_BINDING_BYTES:
            return None
        if not pointers:
            return {}
        rows = await (await connection.execute(
            """
            SELECT a.applicant_user_id,coalesce(p.encrypted_preview,a.encrypted_personal_blob) AS identity_blob
            FROM applications a LEFT JOIN application_archive_previews p USING(application_id)
            WHERE a.application_id IN (SELECT value FROM json_each(?))
            """, (json.dumps([row["application_id"] for row in pointers]),),
        )).fetchall()
        return await asyncio.to_thread(self._read_accepted_bindings, rows)

    def _read_accepted_bindings(self, rows: list[Any]) -> dict[int, str] | None:
        bindings = {}
        for row in rows:
            try:
                personal = self.cipher.decrypt_mapping(row["identity_blob"])
            except PersonalDataError:
                # An unreadable accepted record makes the uniqueness check incomplete.
                return None
            answers = personal.get("answers")
            if not isinstance(answers, dict):
                answers = personal
            if static_id := _static_id(answers.get("static_id")):
                bindings[row["applicant_user_id"]] = static_id
        return bindings

    def _read_remembered_bindings(self, rows: list[Any], retired: set[tuple[int, str]]) -> dict[int, str] | None:
        bindings = {}
        for row in rows:
            try:
                candidate = self.cipher.decrypt_mapping(row["encrypted_static_id"]).get("static_id")
            except PersonalDataError:
                return None
            static_id = _static_id(candidate)
            if static_id is None:
                return None
            if (row["author_id"], static_id) in retired:
                continue
            bindings[row["author_id"]] = static_id
        return bindings if len(set(bindings.values())) == len(bindings) else None

    async def submit_message(
        self, guild_id: int, channel_id: int, message_id: int, author_id: int, display_name: str, content: str,
        submitted_at: datetime, *, claimed_static_ids: dict[int, str] | None = None, trusted_nickname: bool = False,
        submission_source: str = "discord_message", moment: str | None = None, static_id_hint: str | None = None,
        notify_since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        if (not all(_snowflake(value) for value in (guild_id, channel_id, message_id, author_id))
                or type(trusted_nickname) is not bool
                or submission_source not in {"discord_message", "discord_form"}):
            raise ValueError("invalid replay message identifiers")
        form_static_id = None
        if submission_source == "discord_form":
            link = replay_link(content.strip(), public_origin=self.public_origin)
            if link is None:
                raise ReplayFormInputError("Вставь одну ссылку на YouTube, Twitch Clips, Rutube, VK Видео или Streamable.")
            moment = moment.strip() if isinstance(moment, str) else None
            if moment and not MOMENT.fullmatch(moment):
                raise ReplayFormInputError("Укажи момент в формате ММ:СС или ЧЧ:ММ:СС.")
            if static_id_hint is not None:
                if not isinstance(static_id_hint, str):
                    raise ReplayFormInputError("Укажи Static ID цифрами или оставь поле пустым.")
                supplied = static_id_hint.strip()
                if supplied:
                    if supplied.startswith(("#", "№")):
                        supplied = supplied[1:].strip()
                    form_static_id = _static_id(supplied)
                    if form_static_id is None:
                        raise ReplayFormInputError("Укажи Static ID цифрами или оставь поле пустым.")
            links = [link]
        else:
            links = replay_links(content, public_origin=self.public_origin)
            moment = None
        if not links:
            return []
        timestamp = _stamp(submitted_at)
        display_name = _plain(display_name, 100) or "Участник GOD"
        suffix = nickname_static_id(display_name)
        async with self.database.read_transaction() as connection:
            bindings = await self._identity_bindings(guild_id, connection)
        trusted = bindings.for_author(author_id) if bindings is not None else None
        candidate = form_static_id or suffix or trusted
        conflict = bindings.conflict(author_id, candidate) if bindings is not None else None
        if conflict is None and form_static_id and suffix and form_static_id != suffix:
            conflict = "form_nickname_mismatch"
        duplicate_nickname = not trusted and candidate is not None and any(
            person != author_id and _static_id(static) == candidate
            for person, static in (claimed_static_ids or {}).items()
        )
        if conflict is None and duplicate_nickname:
            conflict = "duplicate_discord_nickname"
        roster, _ = await self._roster() if candidate is not None and not conflict else (None, None)
        matched_name = roster.get(candidate) if roster is not None else None
        managed_nickname = trusted_nickname and suffix is not None
        verified = bool(trusted and matched_name and not conflict)
        basis = None
        if verified and bindings is not None:
            basis = "accepted_application" if author_id in bindings.accepted else "staff_member_confirmation"
        state = "conflict" if conflict else "verified" if verified else "unverified"
        result = []
        async with self.database.transaction() as connection:
            for link in links:
                replay_id = uuid4().hex
                fingerprint = hashlib.sha256(f"{link.provider}:{link.key}".encode("ascii")).hexdigest()
                cursor = await connection.execute(
                    "INSERT INTO capture_replay_submissions("
                    "replay_id,guild_id,channel_id,message_id,author_id,source_fingerprint,submitted_at"
                    ") VALUES (?,?,?,?,?,?,?) ON CONFLICT(guild_id,channel_id,message_id,source_fingerprint) DO NOTHING",
                    (replay_id, guild_id, channel_id, message_id, author_id, fingerprint, timestamp),
                )
                if cursor.rowcount == 1:
                    payload = self.cipher.encrypt_mapping({
                        "url": link.url, "display_name": display_name, "static_id": candidate,
                        "character_name": matched_name, "identity_status": state, "managed_nickname": managed_nickname,
                        "verification_basis": basis,
                        "submission_source": submission_source, "moment": moment or link.moment,
                    })
                    await connection.execute(
                        "INSERT INTO capture_replay_payloads(replay_id,encrypted_details) VALUES (?,?)",
                        (replay_id, payload),
                    )
                    await _event(connection, replay_id=replay_id, kind="submitted", actor_id=author_id, at=timestamp)
                    if notify_since is not None and submitted_at >= notify_since:
                        await self.outbox.enqueue(
                            CAPTURE_REPLAY_NOTICE_TOPIC, "replay_new", replay_id,
                            {"guild_id": guild_id, "channel_id": channel_id},
                            dedupe_key=f"replay-new:{replay_id}", connection=connection,
                        )
                    if submission_source == "discord_form":
                        await _source_event(connection, guild_id, channel_id, message_id, "discord_form", timestamp)
                    if conflict:
                        await connection.execute(
                            """
                            INSERT INTO web_audit_events(event_id,actor_user_id,action,target_type,target_id,detail_json,created_at)
                            VALUES (?,NULL,'capture_replay_identity_conflict','capture_replay',?,json_object('reason',?),?)
                            """, (uuid4().hex, replay_id, conflict, timestamp),
                        )
                row = await (await connection.execute(
                    f"{_SUBMISSION_SQL} WHERE r.guild_id=? AND r.channel_id=? AND r.message_id=? AND r.source_fingerprint=?",
                    (guild_id, channel_id, message_id, fingerprint),
                )).fetchone()
                if row is not None:
                    result.append(self._summary(row))
        return result

    def _summary(self, row: Any) -> dict[str, Any]:
        payload = self.cipher.decrypt_mapping(row["encrypted_details"])
        link = replay_link(payload["url"], public_origin=self.public_origin)
        if link is None:
            raise PersonalDataError("stored replay has no supported link")
        identifier = row["replay_id"]
        identity_status = payload["identity_status"]
        if identity_status == "verified" and "verification_basis" not in payload and payload.get("managed_nickname"):
            identity_status = "unverified"
        submission_source = payload.get("submission_source", "discord_message")
        jump_url = None
        if submission_source == "discord_message" and row["source_action"] not in (
            _SOURCE_EVENTS["removed"], _SOURCE_EVENTS["unavailable"],
        ):
            jump_url = f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{row['message_id']}"
        summary = {
            "id": identifier, "author_id": str(row["author_id"]), "submitted_at": row["submitted_at"],
            "display_name": payload["display_name"], "static_id": payload["static_id"],
            "character_name": payload["character_name"], "identity_status": identity_status,
            "provider": link.provider, "url": link.url, "embed_url": f"/api/admin/capture-replays/{identifier}/player",
            "discord_url": jump_url, "submission_source": submission_source, "moment": payload.get("moment"),
            "review_status": "reviewed" if row["reviewed"] else "pending",
        }
        if link.provider == "youtube":
            if not isinstance(summary["moment"], str) or not summary["moment"].strip():
                summary["moment"] = link.moment
            summary["start_seconds"] = replay_start_seconds(summary["moment"])
        return summary

    async def pending_legacy_sources(self, guild_id: int, channel_id: int, *, limit: int = 12) -> list[tuple[int, int]]:
        rows = await self.database.fetchall(
            f"""
            SELECT DISTINCT r.message_id,r.author_id FROM capture_replay_submissions r
            JOIN capture_replay_payloads p USING(replay_id)
            {_SOURCE_JOIN}
            WHERE r.guild_id=? AND r.channel_id=? AND src.event_id IS NULL
            ORDER BY r.message_id LIMIT ?
            """, (guild_id, channel_id, limit),
        )
        return [(row["message_id"], row["author_id"]) for row in rows]

    async def legacy_source_matches(
        self, guild_id: int, channel_id: int, message_id: int, author_id: int, content: str,
    ) -> bool:
        # Automatic cleanup is intentionally limited to standalone link posts. Any
        # prose or unsupported link prevents deletion of the entire Discord message.
        parts = content.split()
        if not 1 <= len(parts) <= 5:
            return False
        links = [_legacy_cleanup_link(part, public_origin=self.public_origin) for part in parts]
        if any(link is None for link in links):
            return False
        rows = await self.database.fetchall(
            f"{_SUBMISSION_SQL} WHERE r.guild_id=? AND r.channel_id=? AND r.message_id=? AND r.author_id=?",
            (guild_id, channel_id, message_id, author_id),
        )
        kept = [self._summary(row) for row in rows]
        return (
            bool(kept) and all(item["submission_source"] == "discord_message" for item in kept)
            and {item["url"] for item in kept} == {link.url for link in links if link is not None}
        )

    async def record_legacy_source(self, guild_id: int, channel_id: int, message_id: int, kind: str) -> None:
        if kind not in {"removed", "unavailable", "retained"}:
            raise ValueError("invalid legacy replay source result")
        async with self.database.transaction() as connection:
            recorded = await _source_event(connection, guild_id, channel_id, message_id, kind, _stamp(datetime.now(UTC)))
            if recorded and kind != "retained":
                await connection.execute("UPDATE capture_replay_revision SET revision=revision+1 WHERE singleton=1")

    def _match(self, item: dict[str, Any], query: str) -> bool:
        if query.startswith(("#", "№")) and query[1:].isdigit():
            static_id = _static_id(query[1:])
            return static_id is not None and static_id == item["static_id"]
        if query.isdigit():
            static_id = _static_id(query)
            return query == item["author_id"] or (static_id is not None and static_id == item["static_id"])
        return any(query in normalize_journal_search(str(item[field] or "")) for field in ("display_name", "character_name"))

    async def list(
        self, guild_id: int, *, query: str = "", status: str = "", offset: int = 0, limit: int = 24,
    ) -> dict[str, Any]:
        if status not in {"", "pending", "reviewed"} or not 1 <= limit <= 50 or not 0 <= offset <= 500_000:
            raise ValueError("invalid replay list bounds")
        query = normalize_journal_search(query)
        condition = {"": "", "pending": f"AND NOT {_REVIEW_PRESENT}", "reviewed": f"AND {_REVIEW_PRESENT}"}[status]
        # Search decrypts only the current page window. The next offset resumes at
        # the first unread row even when few records match this window.
        window = max(250, limit) if query else limit
        rows = await self.database.fetchall(
            f"{_SUBMISSION_SQL} WHERE r.guild_id=? {condition} "
            "ORDER BY r.submitted_at DESC,r.message_id DESC,r.replay_id DESC LIMIT ? OFFSET ?",
            (guild_id, window + 1, offset),
        )
        summaries = [self._summary(row) for row in rows[:window]]
        await self._apply_confirmations(summaries)
        items = []
        examined = 0
        for item in summaries:
            examined += 1
            if not query or self._match(item, query):
                items.append(item)
                if len(items) == limit:
                    break
        return {"items": items, "next_offset": offset + examined if examined < len(rows) else None}

    async def _apply_confirmations(self, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        placeholders = ",".join("?" for _ in items)
        rows = await self.database.fetchall(
            f"SELECT replay_id,encrypted_identity FROM capture_replay_identities WHERE replay_id IN ({placeholders})",
            tuple(item["id"] for item in items),
        )
        verified = {row["replay_id"]: self.cipher.decrypt_mapping(row["encrypted_identity"]) for row in rows}
        for item in items:
            if identity := verified.get(item["id"]):
                item.update(identity_status="verified", character_name=identity["character_name"])

    async def get(self, guild_id: int, replay_id: str) -> dict[str, Any] | None:
        row = await self.database.fetchone(
            f"{_SUBMISSION_SQL} WHERE r.guild_id=? AND r.replay_id=?",
            (guild_id, replay_id),
        )
        if row is None:
            return None
        item = self._summary(row)
        await self._apply_confirmations([item])
        return item

    async def confirm_identity(
        self, guild_id: int, replay_id: str, staff_id: int, static_id: str, *,
        remember: bool = False, audit: Any = None, access_proof: dict[str, AccessVersion] | None = None,
    ) -> dict[str, Any] | None:
        item = await self.get(guild_id, replay_id)
        if item is None:
            return None
        static_id = _static_id(static_id)
        if item["identity_status"] == "conflict" or not static_id or static_id != item["static_id"]:
            raise ReplayConflict("Static ID расходится с данными отката.")
        author_id = int(item["author_id"])
        verified = item["identity_status"] == "verified"
        character = None
        if remember or not verified:
            roster, _ = await self._roster()
            character = roster.get(static_id) if roster is not None else None
            if character is None:
                raise ReplayConflict("Static ID не подтверждён свежим составом Majestic.")
        instant = _stamp(datetime.now(UTC))
        async with self.database.transaction() as connection:
            if access_proof is not None:
                accounts = (str(staff_id), str(author_id))
                if access_proof != await access_versions(self.database, guild_id, accounts, connection=connection):
                    raise ReplayConflict("Роли Discord изменились. Обновите карточку отката.")
            bindings = await self._identity_bindings(guild_id, connection)
            if bindings is None:
                raise ReplayConflict("Не удалось полностью проверить связь с персонажем. Попробуйте позже.")
            if bindings.conflict(author_id, static_id):
                raise ReplayConflict("Static ID уже связан с другой записью об участнике.")
            if not verified:
                result = await connection.execute(
                    "INSERT INTO capture_replay_identities(replay_id,encrypted_identity,staff_id,confirmed_at) "
                    "VALUES (?,?,?,?) ON CONFLICT(replay_id) DO NOTHING",
                    (replay_id, self.cipher.encrypt_mapping({"static_id": static_id, "character_name": character}),
                     staff_id, instant),
                )
                if result.rowcount == 1:
                    await _event(connection, replay_id=replay_id, kind="identity_confirmed", actor_id=staff_id, at=instant)
                    if audit is not None:
                        await audit(actor_user_id=str(staff_id), action="capture_replay_identity_confirmed",
                                    target_type="capture_replay", target_id=replay_id, connection=connection)
            if remember and author_id not in bindings.remembered:
                await connection.execute(
                    "INSERT INTO capture_replay_member_bindings"
                    "(guild_id,author_id,replay_id,encrypted_static_id,staff_id,confirmed_at) VALUES (?,?,?,?,?,?)",
                    (guild_id, author_id, replay_id, self.cipher.encrypt_mapping({"static_id": static_id}), staff_id, instant),
                )
                if audit is not None:
                    await audit(actor_user_id=str(staff_id), action="capture_replay_identity_remembered",
                                target_type="capture_replay", target_id=replay_id, connection=connection)
        return await self.get(guild_id, replay_id)

    async def participant_logs(self, item: dict[str, Any], *, before: int | None = None) -> dict[str, Any]:
        static_id = item["static_id"]
        if not static_id or item["identity_status"] == "conflict":
            return {"status": "identity_unverified", "entries": []}
        snapshot, observed_at = await self._roster()
        if snapshot is not None and static_id not in snapshot:
            return {"status": "identity_unverified", "entries": []}
        proof = await self.database.fetchone(
            "SELECT r.guild_id,r.author_id, "
            "EXISTS(SELECT 1 FROM capture_replay_identities i WHERE i.replay_id=r.replay_id) AS manual "
            "FROM capture_replay_submissions r JOIN capture_replay_payloads p USING(replay_id) WHERE r.replay_id=?",
            (item["id"],),
        )
        if proof is None or str(proof["author_id"]) != item["author_id"]:
            return {"status": "identity_unverified", "entries": []}
        author_id = proof["author_id"]
        async with self.database.read_transaction() as connection:
            bindings = await self._identity_bindings(proof["guild_id"], connection)
        if bindings is None:
            item["identity_status"] = "unverified"
            return {"status": "unavailable", "entries": []}
        if bindings.conflict(author_id, static_id):
            item["identity_status"] = "conflict"
            return {"status": "identity_unverified", "entries": []}
        has_identity = proof["manual"] or bindings.for_author(author_id) == static_id
        if not has_identity:
            item["identity_status"] = "unverified"
        if snapshot is None and item["identity_status"] != "verified":
            return {
                "status": "identity_unverified", "entries": [],
                "verification": {"status": "awaiting_roster", "observed_at": observed_at},
            }
        if not has_identity:
            return {"status": "identity_unverified", "entries": []}
        item["identity_status"] = "verified"
        if snapshot is not None:
            item["character_name"] = snapshot[static_id]
        page = await self.history.page(
            "journal", limit=20, before=before, filters=MajesticHistoryFilters(static_id=static_id),
            source_timezone=self.source_timezone,
        )
        entries = present_journal_entries(page["entries"], source_timezone=self.source_timezone)
        cursor = page["next_cursor"]
        return {
            "status": "ready", "coverage": page["coverage"],
            "next_before": int(cursor.removeprefix("journal:")) if cursor is not None else None,
            "entries": [
                {
                    "ordinal": entry["ordinal"], "operation": entry["operation"], "occurred_local": entry["occurred_local"],
                    "occurred_at": entry.get("occurred_at"),
                    **{label: entry[role] for role, label in (("actor", "initiator"), ("target", "participant")) if role in entry},
                }
                for entry in entries
            ],
        }

    def _feedback(self, row: Any) -> dict[str, Any]:
        payload = self.cipher.decrypt_mapping(row["encrypted_details"])
        mode = _feedback_mode(row, payload)
        return {
            "id": row["feedback_id"], "mode": mode, "text": payload["text"],
            "staff_id": str(row["staff_id"]), "created_at": row["created_at"],
            "status": "skipped" if mode == "archive" else row["status"],
        }

    async def feedback(self, replay_id: str) -> list[dict[str, Any]]:
        rows = await self.database.fetchall(
            f"{_FEEDBACK_SQL} WHERE f.replay_id=? ORDER BY f.created_at DESC, f.feedback_id DESC LIMIT 60",
            (replay_id,),
        )
        return [self._feedback(row) for row in rows]

    async def submit_feedback(
        self, guild_id: int, replay_id: str, staff_id: int, *, request_id: str, mode: str, text: str, audit: Any = None,
        channel_id: int | None = None, pending_only: bool = True,
        access_proof: dict[str, AccessVersion] | None = None,
    ) -> dict[str, Any] | None:
        closing = mode in {"ack", "archive"}
        if closing and text:
            raise ValueError("Для закрытия отката без отзыва текст не требуется.")
        if mode == "archive" and (access_proof is None or channel_id is None or audit is None):
            raise ReplayConflict("Для архивации заново проверьте доступ в Discord.")
        body = text.replace("\r\n", "\n").strip()
        if closing:
            body = ACK_TEXT if mode == "ack" else ARCHIVE_TEXT
        # Preserve the append-only review index. Only the server sets the encrypted subtype.
        journal_mode = "review" if closing else mode
        if (not _snowflake(staff_id) or not _REQUEST_ID.fullmatch(request_id)
                or journal_mode not in {"review", "direct"} or not 1 <= len(body) <= 1300
                or any(unicodedata.category(char).startswith("C") and char not in "\n\t" for char in body)):
            raise ValueError("Проверьте текст сообщения и попробуйте ещё раз.")
        timestamp = _stamp(datetime.now(UTC))
        async with self.database.transaction() as connection:
            replay = await (await connection.execute(
                f"SELECT r.channel_id, r.author_id, {_REVIEW_PRESENT} AS reviewed FROM capture_replay_submissions r "
                "JOIN capture_replay_payloads p USING(replay_id) "
                "WHERE r.guild_id=? AND r.replay_id=?",
                (guild_id, replay_id),
            )).fetchone()
            if replay is None:
                return None
            if channel_id is not None and replay["channel_id"] != channel_id:
                raise ReplayConflict("Отправка сообщений для этого канала откатов приостановлена.")
            if access_proof is not None:
                accounts = (str(staff_id), str(replay["author_id"]))
                if access_proof != await access_versions(self.database, guild_id, accounts, connection=connection):
                    raise ReplayConflict("Роли Discord изменились. Обновите карточку отката.")
            previous = await (await connection.execute(
                f"{_FEEDBACK_SQL} WHERE f.replay_id=? AND f.staff_id=? AND f.request_id=?",
                (replay_id, staff_id, request_id),
            )).fetchone()
            if previous is not None:
                result = self._feedback(previous)
                if result["text"] != body or result["mode"] != mode:
                    raise ReplayConflict("Этот запрос уже отправлен с другим текстом.")
                return result
            # BEGIN IMMEDIATE serializes two reviewers. Check after replaying a
            # successful idempotency key so that a lost response remains safe.
            if replay["reviewed"] and (closing or (pending_only and mode == "review")):
                raise ReplayConflict("Откат уже закрыт. Проверьте историю сообщений.")
            identifier = uuid4().hex
            await connection.execute(
                "INSERT INTO capture_replay_feedback(feedback_id,replay_id,request_id,staff_id,mode,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (identifier, replay_id, request_id, staff_id, journal_mode, timestamp),
            )
            await connection.execute(
                "INSERT INTO capture_replay_feedback_payloads(feedback_id,encrypted_details) VALUES (?,?)",
                (identifier, self.cipher.encrypt_mapping({"text": body, "kind": mode} if closing else {"text": body})),
            )
            if mode == "archive":
                # The event table only knows queued messages. Refresh the inbox without recording a fake send.
                await connection.execute("UPDATE capture_replay_revision SET revision=revision+1 WHERE singleton=1")
                action = "capture_replay_archived"
            else:
                kind = "review_queued" if journal_mode == "review" else "direct_queued"
                await _event(connection, replay_id=replay_id, actor_id=staff_id, kind=kind, at=timestamp, feedback_id=identifier)
                action = f"capture_replay_{mode}_queued"
                await self.outbox.enqueue(
                    CAPTURE_REPLAY_FEEDBACK_TOPIC, "capture_replay", replay_id, {"feedback_id": identifier},
                    dedupe_key=f"capture-replay-feedback:{identifier}", connection=connection,
                )
            if audit is not None:
                await audit(actor_user_id=str(staff_id), action=action, target_type="capture_replay",
                            target_id=replay_id, detail={"feedback_id": identifier}, connection=connection)
        return {"id": identifier, "mode": mode, "text": body, "staff_id": str(staff_id),
                "created_at": timestamp, "status": "skipped" if mode == "archive" else "pending"}

    async def feedback_delivery(self, feedback_id: str) -> dict[str, Any] | None:
        if not REPLAY_ID.fullmatch(feedback_id):
            return None
        row = await self.database.fetchone(
            "SELECT f.*, p.encrypted_details, r.guild_id,r.channel_id,r.message_id,r.author_id, "
            "v.encrypted_details AS replay_details, "
            "json_extract(a.detail_json,'$.discord_message_id') AS delivery_receipt "
            "FROM capture_replay_feedback f JOIN capture_replay_feedback_payloads p USING(feedback_id) "
            "JOIN capture_replay_submissions r USING(replay_id) JOIN capture_replay_payloads v USING(replay_id) "
            "LEFT JOIN web_audit_events a ON a.event_id=? AND a.action=? AND a.target_id=f.replay_id "
            "WHERE f.feedback_id=?",
            (_delivery_event_id(feedback_id), _FEEDBACK_DELIVERED, feedback_id),
        )
        if row is None:
            return None
        content = self.cipher.decrypt_mapping(row["encrypted_details"])
        mode = _feedback_mode(row, content)
        if mode == "archive":
            return None
        replay = self.cipher.decrypt_mapping(row["replay_details"])
        return {
            "id": feedback_id, "replay_id": row["replay_id"], "author_id": str(row["author_id"]),
            "staff_id": str(row["staff_id"]), "mode": mode, "text": content["text"], "source_url": replay["url"],
            "created_at": row["created_at"],
            "guild_id": str(row["guild_id"]), "channel_id": str(row["channel_id"]), "message_id": str(row["message_id"]),
            "delivery_receipt": row["delivery_receipt"],
        }

    async def record_feedback_receipt(self, feedback_id: str, discord_message_id: int) -> None:
        if not REPLAY_ID.fullmatch(feedback_id) or not _snowflake(discord_message_id):
            raise ValueError("invalid replay feedback receipt")
        # Keep exactly one terminal delivery receipt in the existing append-only audit.
        # Only opaque IDs enter the journal. The encrypted message remains in its own table.
        await self.database.execute(
            """
            INSERT INTO web_audit_events(event_id,actor_user_id,action,target_type,target_id,detail_json,created_at)
            SELECT ?,CAST(staff_id AS TEXT),?,'capture_replay',replay_id,
                   json_object('feedback_id',feedback_id,'discord_message_id',?),?
            FROM capture_replay_feedback f WHERE feedback_id=?
              AND EXISTS (SELECT 1 FROM outbox o WHERE o.dedupe_key='capture-replay-feedback:' || f.feedback_id)
            ON CONFLICT(event_id) DO NOTHING
            """,
            (_delivery_event_id(feedback_id), _FEEDBACK_DELIVERED, str(discord_message_id),
             _stamp(datetime.now(UTC)), feedback_id),
        )
