from __future__ import annotations

import os

import hashlib
import ipaddress
import json
import re
from datetime import UTC, datetime
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qs, urlsplit

import aiosqlite

from .db import Database
from .outbox import OutboxService


SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,78}[a-z0-9])?$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
MEDIA_PATH_RE = re.compile(r"^/news/media/([1-9][0-9]*)/(image|video)$")
SYNC_ERROR_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
MIKI_FEED_KEY = "miki:god:majestic-v1"
MIKI_SOURCE_KIND = "miki_telegram"
MIKI_NEWS_ALLOWED_SOURCE_URLS = tuple(
    value.strip() for value in os.getenv("GOD_NEWS_ALLOWED_URLS", "").split(",")
    if re.fullmatch(r"https://t[.]me/[A-Za-z0-9_]{5,32}", value.strip())
)
MIKI_NEWS_ALLOWED_SCOPES = frozenset({"majestic", "all"})
MIKI_NEWS_DUPLICATE_WINDOW_SECONDS = 48 * 60 * 60
MIKI_ITEM_KEYS = frozenset(
    {
        "upstream_id", "source_id", "external_id", "source_name", "source_url",
        "original_url", "canonical_url", "title", "body", "published_at",
        "media", "media_type", "home_auto_eligible", "project_scope", "content_hash",
    }
)
NEWS_COLUMNS = """
    slug, title, summary, body, cover_url, status, author_user_id,
    published_at, created_at, updated_at, version, source_kind, source_key,
    upstream_post_id, upstream_source_id, upstream_external_id, source_name,
    source_url, original_url, canonical_url, media_json, home_auto_eligible,
    project_scope, content_hash, upstream_fingerprint, upstream_updated_at
"""


class NewsValidationError(ValueError):
    """Editorial or upstream news input is invalid."""


_NEWS_STOP_WORDS = frozenset(
    {
        "будет", "были", "было", "быть", "вами", "вас", "ведь", "весь",
        "вот", "время", "всего", "все", "года", "году", "даже", "для",
        "если", "есть", "еще", "ещё", "когда", "котор", "majestic", "majes",
        "можно", "наш", "наша", "наши", "него", "после", "проект", "role",
        "play", "сейчас", "свой", "свои", "теперь", "только", "этого", "этот",
        "этой", "это", "чтобы", "через", "также", "сегодня", "завтра",
    }
)


def _news_word_token(word: str) -> str:
    normalized = word.casefold().replace("ё", "е")
    if normalized.startswith("halloween") or normalized.startswith("хэллоу"):
        return "хэлло"
    if normalized.isdecimal():
        return normalized if len(normalized) >= 2 else ""
    if normalized in _NEWS_STOP_WORDS or len(normalized) < 4:
        return ""
    # A conservative five-character stem joins ordinary Russian inflections
    # (продлен/продление/продлили, ивент/ивента) without language generation.
    return normalized[:5] if len(normalized) > 5 else normalized


def _news_topic_tokens(title: object, body: object) -> tuple[set[str], set[str]]:
    raw = f"{str(title or '')} {str(body or '')[:2000]}"
    values = {
        token
        for word in re.findall(r"[0-9A-Za-zА-Яа-яЁё]+", raw)
        if (token := _news_word_token(word))
    }
    return ({token for token in values if not token.isdecimal()},
            {token for token in values if token.isdecimal()})


def _is_semantic_news_duplicate(
    candidate: Mapping[str, Any], existing: Mapping[str, Any]
) -> bool:
    if str(candidate.get("content_hash") or "") == str(existing["content_hash"] or ""):
        return True
    candidate_words, candidate_numbers = _news_topic_tokens(
        candidate.get("title"), candidate.get("body")
    )
    existing_words, existing_numbers = _news_topic_tokens(
        existing["title"], existing["body"]
    )
    if not candidate_words or not existing_words:
        return False
    common = candidate_words & existing_words
    containment = len(common) / max(1, min(len(candidate_words), len(existing_words)))
    # Five shared topic stems with strong containment is intentionally strict.
    if len(common) >= 5 and containment >= 0.42:
        return True
    # Exact dates/times make a slightly smaller shared topic set safe. This is
    # what collapses several sources repeating one timed event announcement.
    return bool(
        candidate_numbers & existing_numbers
        and len(common) >= 3
        and containment >= 0.32
    )


def _is_automatic_advertisement(title: object, body: object) -> bool:
    normalized_title = " ".join(str(title or "").casefold().replace("ё", "е").split())
    normalized_body = str(body or "").lstrip().casefold().replace("ё", "е")
    return normalized_title in {"реклама", "advertisement", "advertising"} or bool(
        re.match(r"^реклама(?:[\s.:—-]|$)", normalized_body)
    )


def _iso(value: datetime | None = None) -> str:
    return (value or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _text(value: object, *, field: str, minimum: int, maximum: int) -> str:
    result = str(value or "").replace("\x00", "").strip()
    if len(result) < minimum or len(result) > maximum:
        raise NewsValidationError(f"{field} must contain {minimum}..{maximum} characters")
    return result


def _cover_url(value: object) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if len(raw) > 500 or any(character in raw for character in ("\r", "\n", "\x00")):
        raise NewsValidationError("cover_url is invalid")
    if raw.startswith("/") and not raw.startswith("//"):
        return raw
    parsed = urlsplit(raw)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise NewsValidationError("cover_url must be a relative path or an HTTPS URL")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise NewsValidationError("cover_url cannot use a private or reserved address")
    if (parsed.hostname or "").lower() not in {"cdn.discordapp.com", "media.discordapp.net"}:
        raise NewsValidationError("cover_url host is not approved")
    return raw


def _row_value(row: Mapping[str, Any], key: str, default: Any = None) -> Any:
    return row[key] if key in row.keys() else default


def _media_from_json(value: object) -> list[dict[str, str]]:
    try:
        parsed = json.loads(str(value or "[]"))
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, dict)][:12]


def _article(row: Mapping[str, Any], *, include_body: bool = True) -> dict[str, Any]:
    result = {
        "slug": str(row["slug"]),
        "title": str(row["title"]),
        "summary": str(row["summary"]),
        "cover_url": str(row["cover_url"]) if row["cover_url"] else None,
        "status": str(row["status"]),
        "published_at": str(row["published_at"]) if row["published_at"] else None,
        "updated_at": str(row["updated_at"]),
        "version": int(_row_value(row, "version", 1)),
        "source_kind": str(_row_value(row, "source_kind", "manual")),
        "source_name": str(_row_value(row, "source_name", "") or ""),
        "source_url": str(_row_value(row, "source_url", "") or ""),
        "original_url": str(_row_value(row, "original_url", "") or ""),
        "canonical_url": str(_row_value(row, "canonical_url", "") or ""),
        "media": _media_from_json(_row_value(row, "media_json", "[]")),
        "home_auto_eligible": bool(_row_value(row, "home_auto_eligible", 0)),
        "project_scope": str(_row_value(row, "project_scope", "unassigned")),
        "upstream_post_id": (
            int(_row_value(row, "upstream_post_id"))
            if _row_value(row, "upstream_post_id") is not None else None
        ),
        "content_hash": str(_row_value(row, "content_hash", "") or ""),
        "read_only": str(_row_value(row, "source_kind", "manual")) != "manual",
    }
    if include_body:
        result["body"] = str(row["body"])
    return result


def _safe_absolute_url(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) > 1000 or any(character in raw for character in ("\r", "\n", "\x00")):
        raise NewsValidationError("upstream URL is invalid")
    parsed = urlsplit(raw)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise NewsValidationError("upstream URL must be an absolute HTTPS URL")
    return raw


def _safe_original_url(value: object, source_url: str) -> str:
    raw = _safe_absolute_url(value)
    if not raw:
        raise NewsValidationError("original_url is required")
    parsed = urlsplit(raw)
    source = urlsplit(source_url)
    prefix = source.path.rstrip("/") + "/"
    if ((parsed.hostname or "").lower() != "t.me" or not parsed.path.startswith(prefix)
            or parsed.query or parsed.fragment):
        raise NewsValidationError("original_url is outside the allowed Telegram source")
    return raw


def _safe_media_path(value: object, upstream_id: int, *, required: bool = False) -> str:
    raw = str(value or "").strip()
    if not raw:
        if required:
            raise NewsValidationError("media src is required")
        return ""
    if len(raw) > 1000 or any(character in raw for character in ("\r", "\n", "\x00")):
        raise NewsValidationError("media path is invalid")
    parsed = urlsplit(raw)
    match = MEDIA_PATH_RE.fullmatch(parsed.path)
    if parsed.scheme or parsed.netloc or parsed.fragment or not match:
        raise NewsValidationError("media path must use the MIKI same-origin route")
    if int(match.group(1)) != upstream_id:
        raise NewsValidationError("media path does not match the upstream item")
    query = parse_qs(parsed.query, keep_blank_values=True)
    if set(query) - {"v", "i"} or any(len(values) != 1 for values in query.values()):
        raise NewsValidationError("media query is invalid")
    version = query.get("v", [""])[0]
    index = query.get("i", ["0"])[0]
    if version and not HASH_RE.fullmatch(version):
        raise NewsValidationError("media version is invalid")
    if not index.isascii() or not index.isdecimal() or int(index) > 19:
        raise NewsValidationError("media index is invalid")
    return raw


def _published_at(value: object) -> str:
    raw = str(value or "").strip()
    if not raw or len(raw) > 80:
        raise NewsValidationError("published_at is invalid")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise NewsValidationError("published_at is invalid") from exc
    if parsed.tzinfo is None:
        raise NewsValidationError("published_at must contain a timezone")
    return _iso(parsed)


def normalize_miki_item(item: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the exact private bridge contract without rewriting its text."""
    if set(item) != MIKI_ITEM_KEYS:
        raise NewsValidationError("upstream item keys do not match the allowlist")
    try:
        upstream_id = int(item["upstream_id"])
        source_id = int(item["source_id"])
    except (TypeError, ValueError) as exc:
        raise NewsValidationError("upstream identity is invalid") from exc
    if isinstance(item["upstream_id"], bool) or isinstance(item["source_id"], bool):
        raise NewsValidationError("upstream identity is invalid")
    if upstream_id <= 0 or source_id <= 0:
        raise NewsValidationError("upstream identity is invalid")
    source_url = str(item["source_url"] or "").strip()
    if source_url not in MIKI_NEWS_ALLOWED_SOURCE_URLS:
        raise NewsValidationError("upstream source is outside the GOD allowlist")
    project_scope = str(item["project_scope"] or "").strip().lower()
    if project_scope not in MIKI_NEWS_ALLOWED_SCOPES:
        raise NewsValidationError("upstream project scope is outside the GOD allowlist")
    external_id = str(item["external_id"] or "").strip().lower()
    content_hash = str(item["content_hash"] or "").strip().lower()
    if not HASH_RE.fullmatch(external_id) or not HASH_RE.fullmatch(content_hash):
        raise NewsValidationError("upstream hashes are invalid")
    source_name = str(item["source_name"] or "").strip()
    title = str(item["title"] or "")
    body = str(item["body"] or "")
    if not source_name or len(source_name) > 120 or "\x00" in source_name:
        raise NewsValidationError("source_name is invalid")
    if not title.strip() or len(title) > 240 or "\x00" in title:
        raise NewsValidationError("title is invalid")
    if len(body) > 20_000 or "\x00" in body:
        raise NewsValidationError("body is invalid")
    media_type = str(item["media_type"] or "text").strip().lower()
    if media_type not in {"text", "image", "video", "album"}:
        raise NewsValidationError("media_type is invalid")
    raw_media = item["media"]
    if not isinstance(raw_media, list) or len(raw_media) > 12:
        raise NewsValidationError("media is invalid")
    media: list[dict[str, str]] = []
    for entry in raw_media:
        if not isinstance(entry, Mapping) or set(entry) != {"type", "src", "poster", "title"}:
            raise NewsValidationError("media item keys do not match the allowlist")
        kind = str(entry["type"] or "").strip().lower()
        if kind not in {"image", "video"}:
            raise NewsValidationError("media type is invalid")
        media.append({
            "type": kind,
            "src": _safe_media_path(entry["src"], upstream_id, required=True),
            "poster": _safe_media_path(entry["poster"], upstream_id),
            "title": str(entry["title"] or "")[:240],
        })
    if not isinstance(item["home_auto_eligible"], bool):
        raise NewsValidationError("home_auto_eligible must be boolean")
    original_url = _safe_original_url(item["original_url"], source_url)
    canonical_url = _safe_absolute_url(item["canonical_url"])
    normalized = {
        "slug": f"miki-{upstream_id}",
        "source_key": f"miki:{source_url}:{external_id}",
        "upstream_post_id": upstream_id,
        "upstream_source_id": source_id,
        "upstream_external_id": external_id,
        "source_name": source_name,
        "source_url": source_url,
        "original_url": original_url,
        "canonical_url": canonical_url,
        "title": title,
        "body": body,
        "summary": (body or title)[:320],
        "published_at": _published_at(item["published_at"]),
        "media": media,
        "media_json": json.dumps(media, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
        "media_type": media_type,
        "cover_url": next((entry["src"] if entry["type"] == "image" else entry["poster"]
                           for entry in media
                           if entry["type"] == "image" or entry["poster"]), None),
        "home_auto_eligible": bool(item["home_auto_eligible"]),
        "project_scope": project_scope,
        "content_hash": content_hash,
    }
    fingerprint_fields = {key: normalized[key] for key in (
        "upstream_post_id", "upstream_source_id", "upstream_external_id", "source_name",
        "source_url", "original_url", "canonical_url", "title", "body", "published_at",
        "media", "media_type", "home_auto_eligible", "project_scope", "content_hash",
    )}
    normalized["upstream_fingerprint"] = hashlib.sha256(
        json.dumps(fingerprint_fields, ensure_ascii=False, separators=(",", ":"),
                   sort_keys=True).encode("utf-8")
    ).hexdigest()
    return normalized


def _health_fields(health: Mapping[str, Any] | None) -> tuple[str, str | None]:
    if not health:
        return "unknown", None
    status = str(health.get("status") or "unknown").strip().lower()
    if status not in {"online", "degraded", "unknown"}:
        status = "unknown"
    last_success = str(health.get("last_success_at") or "").strip()[:80] or None
    return status, last_success


class NewsService:
    """Manual news plus an immutable projection of the canonical MIKI archive."""

    def __init__(self, database: Database, outbox: OutboxService, public_base_url: str) -> None:
        self.database = database
        self.outbox = outbox
        self.public_base_url = public_base_url.rstrip("/")

    async def list_public(self, *, limit: int = 50,
                          home_only: bool = False) -> list[dict[str, Any]]:
        home_clause = "AND home_auto_eligible = 1" if home_only else ""
        rows = await self.database.fetchall(
            f"""SELECT {NEWS_COLUMNS} FROM project_news
            WHERE status = 'published' AND published_at IS NOT NULL {home_clause}
            ORDER BY published_at DESC, slug LIMIT ?""",
            (max(1, min(int(limit), 100)),),
        )
        return [_article(row, include_body=False) for row in rows]

    async def get_public(self, slug: str) -> dict[str, Any] | None:
        row = await self.database.fetchone(
            f"""SELECT {NEWS_COLUMNS} FROM project_news
            WHERE slug = ? AND status = 'published' AND published_at IS NOT NULL""",
            (slug,),
        )
        return _article(row) if row is not None else None

    async def list_staff(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self.database.fetchall(
            f"SELECT {NEWS_COLUMNS} FROM project_news ORDER BY updated_at DESC, slug LIMIT ?",
            (max(1, min(int(limit), 200)),),
        )
        return [_article(row) for row in rows]

    async def put(self, slug: str, payload: Mapping[str, Any], *,
                  actor_user_id: str) -> dict[str, Any]:
        normalized_slug = str(slug or "").strip().lower()
        if not SLUG_RE.fullmatch(normalized_slug):
            raise NewsValidationError("slug must use lowercase Latin letters, digits and hyphens")
        if normalized_slug.startswith("miki-"):
            raise NewsValidationError("miki- slugs are reserved for the canonical news archive")
        title = _text(payload.get("title"), field="title", minimum=3, maximum=120)
        summary = _text(payload.get("summary"), field="summary", minimum=10, maximum=320)
        body = _text(payload.get("body"), field="body", minimum=20, maximum=20_000)
        cover_url = _cover_url(payload.get("cover_url"))
        now = _iso()
        async with self.database.transaction() as connection:
            existing = await (await connection.execute(
                "SELECT * FROM project_news WHERE slug = ?", (normalized_slug,))).fetchone()
            if existing is not None and str(existing["source_kind"]) != "manual":
                raise NewsValidationError("imported news is read-only; it may only be hidden")
            if existing is None:
                await connection.execute(
                    """INSERT INTO project_news(
                    slug, title, summary, body, cover_url, status, author_user_id,
                    created_at, updated_at, source_kind)
                    VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?, 'manual')""",
                    (normalized_slug, title, summary, body, cover_url, actor_user_id, now, now),
                )
            else:
                changed = any((str(existing["title"]) != title,
                               str(existing["summary"]) != summary,
                               str(existing["body"]) != body,
                               (str(existing["cover_url"]) if existing["cover_url"] else None)
                               != cover_url))
                if changed:
                    version = int(existing["version"]) + 1
                    await connection.execute(
                        """UPDATE project_news SET title = ?, summary = ?, body = ?, cover_url = ?,
                        author_user_id = ?, updated_at = ?, version = ? WHERE slug = ?""",
                        (title, summary, body, cover_url, actor_user_id, now, version,
                         normalized_slug),
                    )
                    if str(existing["status"]) == "published":
                        await self._enqueue_publication(
                            connection, await self._fetch(connection, normalized_slug))
            row = await self._fetch(connection, normalized_slug)
        return _article(row)

    async def set_publication(self, slug: str, *, action: str,
                              actor_user_id: str) -> dict[str, Any]:
        if action not in {"publish", "unpublish"}:
            raise NewsValidationError("action must be publish or unpublish")
        now = _iso()
        async with self.database.transaction() as connection:
            row = await (await connection.execute(
                "SELECT * FROM project_news WHERE slug = ?", (slug,))).fetchone()
            if row is None:
                raise KeyError(slug)
            if action == "unpublish" and str(row["status"]) == "published":
                version = int(row["version"]) + 1
                await connection.execute(
                    """UPDATE project_news SET status = 'draft', updated_at = ?,
                    author_user_id = ?, version = ? WHERE slug = ?""",
                    (now, actor_user_id, version, slug),
                )
                await self.outbox.enqueue(
                    "news.unpublished", "project_news", slug,
                    {"slug": slug, "version": version},
                    dedupe_key=f"news.unpublished:{slug}:v{version}", connection=connection,
                )
            elif action == "publish" and str(row["status"]) != "published":
                version = int(row["version"]) + 1
                published_at = (str(row["published_at"])
                                if str(row["source_kind"]) == MIKI_SOURCE_KIND
                                and row["published_at"] else now)
                await connection.execute(
                    """UPDATE project_news SET status = 'published', published_at = ?,
                    updated_at = ?, author_user_id = ?, version = ? WHERE slug = ?""",
                    (published_at, now, actor_user_id, version, slug),
                )
                await self._enqueue_publication(connection, await self._fetch(connection, slug))
            current = await self._fetch(connection, slug)
        return _article(current)

    async def sync_state(self) -> dict[str, Any]:
        row = await self.database.fetchone(
            "SELECT * FROM news_sync_state WHERE feed_key = ?", (MIKI_FEED_KEY,))
        if row is None:
            return {"feed_key": MIKI_FEED_KEY, "scan_cursor": 0, "baseline_ready": False,
                    "upstream_head_id": 0, "last_poll_at": None, "last_success_at": None,
                    "consecutive_failures": 0, "last_error_code": None,
                    "source_status": "unknown", "source_last_success_at": None}
        return {"feed_key": str(row["feed_key"]), "scan_cursor": int(row["scan_cursor"]),
                "baseline_ready": bool(row["baseline_ready"]),
                "upstream_head_id": int(row["upstream_head_id"]),
                "last_poll_at": str(row["last_poll_at"]) if row["last_poll_at"] else None,
                "last_success_at": str(row["last_success_at"]) if row["last_success_at"] else None,
                "consecutive_failures": int(row["consecutive_failures"]),
                "last_error_code": str(row["last_error_code"]) if row["last_error_code"] else None,
                "source_status": str(row["source_status"]),
                "source_last_success_at": (str(row["source_last_success_at"])
                                           if row["source_last_success_at"] else None)}

    async def bootstrap_upstream(self, items: Sequence[Mapping[str, Any]], *, head_id: int,
                                 health: Mapping[str, Any] | None = None) -> dict[str, Any]:
        normalized = [normalize_miki_item(item) for item in items]
        ids = [int(item["upstream_post_id"]) for item in normalized]
        keys = [str(item["source_key"]) for item in normalized]
        if ids != sorted(set(ids)) or len(keys) != len(set(keys)):
            raise NewsValidationError("bootstrap archive is not strictly ordered and unique")
        safe_head = max(0, int(head_id))
        if ids and safe_head < ids[-1]:
            raise NewsValidationError("bootstrap head is behind the archive")
        now = _iso()
        source_status, source_last_success = _health_fields(health)
        async with self.database.transaction() as connection:
            existing_state = await (await connection.execute(
                "SELECT baseline_ready FROM news_sync_state WHERE feed_key = ?",
                (MIKI_FEED_KEY,))).fetchone()
            if existing_state is not None and bool(existing_state["baseline_ready"]):
                return await self._state_in_connection(connection)
            for item in normalized:
                await self._upsert_imported(connection, item, enqueue=False, now=now)
            await connection.execute(
                """INSERT INTO news_sync_state(
                feed_key, scan_cursor, baseline_ready, upstream_head_id, last_poll_at,
                last_success_at, consecutive_failures, last_error_code, source_status,
                source_last_success_at, updated_at)
                VALUES (?, ?, 1, ?, ?, ?, 0, NULL, ?, ?, ?)
                ON CONFLICT(feed_key) DO UPDATE SET
                scan_cursor = MAX(news_sync_state.scan_cursor, excluded.scan_cursor),
                baseline_ready = 1,
                upstream_head_id = MAX(news_sync_state.upstream_head_id, excluded.upstream_head_id),
                last_poll_at = excluded.last_poll_at, last_success_at = excluded.last_success_at,
                consecutive_failures = 0, last_error_code = NULL,
                source_status = excluded.source_status,
                source_last_success_at = excluded.source_last_success_at,
                updated_at = excluded.updated_at""",
                (MIKI_FEED_KEY, safe_head, safe_head, now, now, source_status,
                 source_last_success, now),
            )
        return await self.sync_state()

    async def ingest_upstream(self, item: Mapping[str, Any], *,
                              health: Mapping[str, Any] | None = None
                              ) -> tuple[dict[str, Any], bool]:
        normalized = normalize_miki_item(item)
        now = _iso()
        source_status, source_last_success = _health_fields(health)
        async with self.database.transaction() as connection:
            state = await (await connection.execute(
                "SELECT baseline_ready FROM news_sync_state WHERE feed_key = ?",
                (MIKI_FEED_KEY,))).fetchone()
            if state is None or not bool(state["baseline_ready"]):
                raise RuntimeError("news sync baseline is not ready")
            row, changed = await self._upsert_imported(
                connection, normalized, enqueue=True, now=now)
            await connection.execute(
                """UPDATE news_sync_state SET scan_cursor = MAX(scan_cursor, ?),
                upstream_head_id = MAX(upstream_head_id, ?), last_poll_at = ?,
                last_success_at = ?, consecutive_failures = 0, last_error_code = NULL,
                source_status = ?, source_last_success_at = ?, updated_at = ?
                WHERE feed_key = ?""",
                (normalized["upstream_post_id"], normalized["upstream_post_id"], now, now,
                 source_status, source_last_success, now, MIKI_FEED_KEY),
            )
        return _article(row), changed

    async def advance_cursor(self, head_id: int, *,
                             health: Mapping[str, Any] | None = None) -> dict[str, Any]:
        safe_head = max(0, int(head_id))
        now = _iso()
        source_status, source_last_success = _health_fields(health)
        async with self.database.transaction() as connection:
            state = await (await connection.execute(
                "SELECT baseline_ready FROM news_sync_state WHERE feed_key = ?",
                (MIKI_FEED_KEY,))).fetchone()
            if state is None or not bool(state["baseline_ready"]):
                raise RuntimeError("news sync baseline is not ready")
            await connection.execute(
                """UPDATE news_sync_state SET scan_cursor = MAX(scan_cursor, ?),
                upstream_head_id = MAX(upstream_head_id, ?), last_poll_at = ?,
                last_success_at = ?, consecutive_failures = 0, last_error_code = NULL,
                source_status = ?, source_last_success_at = ?, updated_at = ?
                WHERE feed_key = ?""",
                (safe_head, safe_head, now, now, source_status, source_last_success,
                 now, MIKI_FEED_KEY),
            )
        return await self.sync_state()

    async def record_sync_failure(self, code: str, *,
                                  health: Mapping[str, Any] | None = None) -> dict[str, Any]:
        safe_code = str(code or "sync_error").strip().lower()
        if not SYNC_ERROR_RE.fullmatch(safe_code):
            safe_code = "sync_error"
        now = _iso()
        source_status, source_last_success = _health_fields(health)
        async with self.database.transaction() as connection:
            await connection.execute(
                """INSERT INTO news_sync_state(
                feed_key, scan_cursor, baseline_ready, upstream_head_id, last_poll_at,
                consecutive_failures, last_error_code, source_status,
                source_last_success_at, updated_at)
                VALUES (?, 0, 0, 0, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(feed_key) DO UPDATE SET last_poll_at = excluded.last_poll_at,
                consecutive_failures = news_sync_state.consecutive_failures + 1,
                last_error_code = excluded.last_error_code, source_status = excluded.source_status,
                source_last_success_at = excluded.source_last_success_at,
                updated_at = excluded.updated_at""",
                (MIKI_FEED_KEY, now, safe_code, source_status, source_last_success, now),
            )
        return await self.sync_state()

    async def _fetch(self, connection: aiosqlite.Connection, slug: str) -> aiosqlite.Row:
        row = await (await connection.execute(
            f"SELECT {NEWS_COLUMNS} FROM project_news WHERE slug = ?", (slug,))).fetchone()
        if row is None:
            raise RuntimeError("news row disappeared after write")
        return row

    async def _state_in_connection(self, connection: aiosqlite.Connection) -> dict[str, Any]:
        row = await (await connection.execute(
            "SELECT * FROM news_sync_state WHERE feed_key = ?", (MIKI_FEED_KEY,))).fetchone()
        if row is None:
            raise RuntimeError("news sync state disappeared")
        return {"feed_key": str(row["feed_key"]), "scan_cursor": int(row["scan_cursor"]),
                "baseline_ready": bool(row["baseline_ready"]),
                "upstream_head_id": int(row["upstream_head_id"])}

    @staticmethod
    async def _has_announcement_history(
        connection: aiosqlite.Connection, slug: str
    ) -> bool:
        row = await (await connection.execute(
            """SELECT 1
            WHERE EXISTS(
                SELECT 1 FROM news_delivery_receipts WHERE slug = ?
            ) OR EXISTS(
                SELECT 1 FROM outbox
                WHERE topic = 'news.published' AND aggregate_id = ?
            )""",
            (slug, slug),
        )).fetchone()
        return row is not None

    @staticmethod
    async def _has_announced_semantic_duplicate(
        connection: aiosqlite.Connection, item: Mapping[str, Any]
    ) -> bool:
        rows = await (await connection.execute(
            f"""SELECT {NEWS_COLUMNS} FROM project_news AS candidate
            WHERE candidate.slug <> ?
              AND candidate.source_kind = ?
              AND candidate.published_at IS NOT NULL
              AND ABS(
                    CAST(strftime('%s', candidate.published_at) AS INTEGER)
                    - CAST(strftime('%s', ?) AS INTEGER)
                  ) <= ?
              AND (
                    EXISTS(
                        SELECT 1 FROM news_delivery_receipts AS receipt
                        WHERE receipt.slug = candidate.slug
                    )
                    OR EXISTS(
                        SELECT 1 FROM outbox AS queued
                        WHERE queued.topic = 'news.published'
                          AND queued.aggregate_id = candidate.slug
                    )
                  )
            ORDER BY candidate.published_at DESC, candidate.slug
            LIMIT 100""",
            (
                item["slug"],
                MIKI_SOURCE_KIND,
                item["published_at"],
                MIKI_NEWS_DUPLICATE_WINDOW_SECONDS,
            ),
        )).fetchall()
        return any(_is_semantic_news_duplicate(item, row) for row in rows)

    async def _upsert_imported(self, connection: aiosqlite.Connection,
                               item: Mapping[str, Any], *, enqueue: bool,
                               now: str) -> tuple[aiosqlite.Row, bool]:
        matches = await (await connection.execute(
            """SELECT * FROM project_news
            WHERE slug = ? OR source_key = ? OR upstream_post_id = ? ORDER BY slug""",
            (item["slug"], item["source_key"], item["upstream_post_id"]))).fetchall()
        if len(matches) > 1:
            raise NewsValidationError("upstream identity collides with multiple news rows")
        existing = matches[0] if matches else None
        changed = existing is None
        was_announced = bool(
            existing is not None
            and await self._has_announcement_history(connection, str(existing["slug"]))
        )
        automatic_advertisement = _is_automatic_advertisement(
            item["title"], item["body"]
        )
        new_semantic_duplicate = bool(
            existing is None
            and enqueue
            and await self._has_announced_semantic_duplicate(connection, item)
        )
        new_status = (
            "draft"
            if existing is None
            and enqueue
            and (automatic_advertisement or new_semantic_duplicate)
            else "published"
        )
        if existing is not None:
            if str(existing["source_kind"]) != MIKI_SOURCE_KIND:
                raise NewsValidationError("upstream news collides with an editorial row")
            if (str(existing["slug"]) != item["slug"]
                    or str(existing["source_key"]) != item["source_key"]
                    or int(existing["upstream_post_id"]) != item["upstream_post_id"]):
                raise NewsValidationError("upstream identity changed")
            changed = str(existing["upstream_fingerprint"]) != item["upstream_fingerprint"]
        if existing is None:
            await connection.execute(
                """INSERT INTO project_news(
                slug, title, summary, body, cover_url, status, author_user_id,
                published_at, created_at, updated_at, version, source_kind,
                source_key, upstream_post_id, upstream_source_id, upstream_external_id,
                source_name, source_url, original_url, canonical_url, media_json,
                home_auto_eligible, project_scope, content_hash, upstream_fingerprint,
                upstream_updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'miki-news-sync', ?, ?, ?, 1, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (item["slug"], item["title"], item["summary"], item["body"],
                 item["cover_url"], new_status, item["published_at"], now, now,
                 MIKI_SOURCE_KIND,
                 item["source_key"], item["upstream_post_id"], item["upstream_source_id"],
                 item["upstream_external_id"], item["source_name"], item["source_url"],
                 item["original_url"], item["canonical_url"], item["media_json"],
                 int(item["home_auto_eligible"]), item["project_scope"], item["content_hash"],
                 item["upstream_fingerprint"], now),
            )
        elif changed:
            version = int(existing["version"]) + 1
            await connection.execute(
                """UPDATE project_news SET title = ?, summary = ?, body = ?, cover_url = ?,
                upstream_source_id = ?, upstream_external_id = ?, source_name = ?, source_url = ?,
                original_url = ?, canonical_url = ?, media_json = ?, home_auto_eligible = ?,
                project_scope = ?, content_hash = ?, upstream_fingerprint = ?,
                upstream_updated_at = ?, updated_at = ?, published_at = ?, version = ?
                WHERE slug = ?""",
                (item["title"], item["summary"], item["body"], item["cover_url"],
                 item["upstream_source_id"], item["upstream_external_id"], item["source_name"],
                 item["source_url"], item["original_url"], item["canonical_url"],
                 item["media_json"], int(item["home_auto_eligible"]), item["project_scope"],
                 item["content_hash"], item["upstream_fingerprint"], now, now,
                 item["published_at"], version, item["slug"]),
            )
        row = await self._fetch(connection, str(item["slug"]))
        should_announce = False
        if enqueue and changed and str(row["status"]) == "published" and not (
            automatic_advertisement
        ):
            if existing is None:
                should_announce = not new_semantic_duplicate
            else:
                # Baseline imports intentionally created no Discord outbox row.
                # A later fingerprint/media refresh must not turn that archive
                # into a historical notification flood. Updates are announced
                # only when this slug already has a delivery/outbox history.
                should_announce = was_announced
        if should_announce:
            await self._enqueue_publication(connection, row)
        return row, changed

    async def _enqueue_publication(self, connection: aiosqlite.Connection,
                                   row: Mapping[str, Any]) -> None:
        slug = str(row["slug"])
        version = int(row["version"])
        payload: dict[str, Any] = {
            "slug": slug, "title": str(row["title"]),
            "cover_url": str(row["cover_url"]) if row["cover_url"] else None,
            "published_at": str(row["published_at"]),
            "url": f"{self.public_base_url}/news/{slug}",
            "canonical_url": f"{self.public_base_url}/news/{slug}", "version": version,
        }
        if str(row["source_kind"]) == MIKI_SOURCE_KIND:
            payload.update({
                "excerpt": str(row["body"])[:4096],
                "author_name": str(row["source_name"] or "GOD Dynasty"),
                "original_url": str(row["original_url"] or ""),
                "source_url": str(row["source_url"] or ""),
                "upstream_post_id": int(row["upstream_post_id"]),
                "media": _media_from_json(row["media_json"]),
                "content_hash": str(row["content_hash"]),
            })
        else:
            payload["summary"] = str(row["summary"])
        await self.outbox.enqueue(
            "news.published", "project_news", slug, payload,
            dedupe_key=f"news.published:{slug}:v{version}", connection=connection)
