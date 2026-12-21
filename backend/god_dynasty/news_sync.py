from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Mapping, Protocol
from urllib.parse import urlencode, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout

from .news import NewsService


LOGGER = logging.getLogger("god_dynasty.news_sync")
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
RESPONSE_KEYS = frozenset(
    {"ok", "after", "next_after", "head_id", "filtered_head_id", "has_more", "items"}
)
HEALTH_KEYS = frozenset(
    {"ok", "status", "checked_at", "head_id", "filtered_head_id", "allowed_sources",
     "active_sources", "stale_sources", "error_sources", "last_success_at"}
)


class NewsSyncError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _bool(raw: str, name: str) -> bool:
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"{name} must be boolean")


@dataclass(frozen=True, slots=True)
class NewsSyncSettings:
    enabled: bool
    service_token: str
    base_url: str = "http://127.0.0.1:8791"
    interval_seconds: int = 60
    batch_size: int = 200
    overlap_items: int = 100
    timeout_seconds: int = 10

    def __post_init__(self) -> None:
        parsed = urlsplit(self.base_url)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}):
            raise ValueError("GOD_NEWS_BRIDGE_URL must be a loopback HTTP origin")
        if self.enabled and len(self.service_token.encode("utf-8")) < 32:
            raise ValueError("GOD_NEWS_SERVICE_TOKEN must contain at least 32 bytes")
        if not 30 <= self.interval_seconds <= 3600:
            raise ValueError("GOD_NEWS_SYNC_INTERVAL_SECONDS must be 30..3600")
        if not 1 <= self.batch_size <= 200:
            raise ValueError("GOD_NEWS_SYNC_BATCH_SIZE must be 1..200")
        if not 0 <= self.overlap_items <= 1000:
            raise ValueError("GOD_NEWS_SYNC_OVERLAP_ITEMS must be 0..1000")
        if not 2 <= self.timeout_seconds <= 60:
            raise ValueError("GOD_NEWS_SYNC_TIMEOUT_SECONDS must be 2..60")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "NewsSyncSettings":
        env = os.environ if environ is None else environ
        return cls(
            enabled=_bool(env.get("GOD_NEWS_SYNC_ENABLED", "0"), "GOD_NEWS_SYNC_ENABLED"),
            service_token=env.get("GOD_NEWS_SERVICE_TOKEN", "").strip(),
            base_url=env.get("GOD_NEWS_BRIDGE_URL", "http://127.0.0.1:8791").strip().rstrip("/"),
            interval_seconds=int(env.get("GOD_NEWS_SYNC_INTERVAL_SECONDS", "60")),
            batch_size=int(env.get("GOD_NEWS_SYNC_BATCH_SIZE", "200")),
            overlap_items=int(env.get("GOD_NEWS_SYNC_OVERLAP_ITEMS", "100")),
            timeout_seconds=int(env.get("GOD_NEWS_SYNC_TIMEOUT_SECONDS", "10")),
        )


class NewsBridge(Protocol):
    async def fetch_news(self, after: int, limit: int) -> dict[str, Any]: ...
    async def fetch_health(self) -> dict[str, Any]: ...
    async def close(self) -> None: ...


class MikiNewsBridgeClient:
    """Bounded loopback client. It never logs tokens or response content."""

    def __init__(self, settings: NewsSyncSettings) -> None:
        self.settings = settings
        self._session: ClientSession | None = None

    async def _get(self, path: str, query: Mapping[str, int] | None = None) -> dict[str, Any]:
        if self._session is None:
            self._session = ClientSession(timeout=ClientTimeout(total=self.settings.timeout_seconds))
        suffix = f"?{urlencode(query)}" if query else ""
        try:
            async with self._session.get(
                f"{self.settings.base_url}{path}{suffix}",
                headers={"Authorization": f"Bearer {self.settings.service_token}"},
            ) as response:
                if response.status != 200:
                    await response.content.read(1024)
                    raise NewsSyncError("bridge_http")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.content.iter_chunked(64 * 1024):
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        raise NewsSyncError("bridge_too_large")
                    chunks.append(chunk)
                raw = b"".join(chunks)
        except NewsSyncError:
            raise
        except (asyncio.TimeoutError, ClientError, OSError) as exc:
            raise NewsSyncError("bridge_unavailable") from exc
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise NewsSyncError("bridge_json") from exc
        if not isinstance(value, dict):
            raise NewsSyncError("bridge_contract")
        return value

    async def fetch_news(self, after: int, limit: int) -> dict[str, Any]:
        value = await self._get("/v1/news", {"after": int(after), "limit": int(limit)})
        if set(value) != RESPONSE_KEYS or value.get("ok") is not True or not isinstance(value["items"], list):
            raise NewsSyncError("bridge_contract")
        try:
            returned_after = int(value["after"])
            next_after = int(value["next_after"])
            head_id = int(value["head_id"])
            filtered_head = int(value["filtered_head_id"])
        except (TypeError, ValueError) as exc:
            raise NewsSyncError("bridge_contract") from exc
        if returned_after != after or min(next_after, head_id, filtered_head) < 0:
            raise NewsSyncError("bridge_contract")
        return value

    async def fetch_health(self) -> dict[str, Any]:
        value = await self._get("/healthz")
        if set(value) != HEALTH_KEYS or value.get("ok") is not True:
            raise NewsSyncError("bridge_health_contract")
        return value

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


class NewsSyncWorker:
    def __init__(self, service: NewsService, bridge: NewsBridge,
                 settings: NewsSyncSettings) -> None:
        self.service = service
        self.bridge = bridge
        self.settings = settings
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="god-news-sync")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.bridge.close()

    async def _run(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code = exc.code if isinstance(exc, NewsSyncError) else "sync_error"
                await self.service.record_sync_failure(code)
                LOGGER.warning("GOD news sync cycle failed: %s", code)
            await asyncio.sleep(self.settings.interval_seconds)

    async def poll_once(self) -> dict[str, Any]:
        state = await self.service.sync_state()
        health = await self.bridge.fetch_health()
        if not state["baseline_ready"]:
            return await self._bootstrap(health)
        cursor = int(state["scan_cursor"])
        after = max(0, cursor - self.settings.overlap_items)
        highest_head = cursor
        pages = 0
        while True:
            page = await self.bridge.fetch_news(after, self.settings.batch_size)
            pages += 1
            if pages > 1000:
                raise NewsSyncError("page_limit")
            items = page["items"]
            ids = [int(item.get("upstream_id") or 0) for item in items
                   if isinstance(item, Mapping)]
            if len(ids) != len(items) or ids != sorted(set(ids)) or any(value <= after for value in ids):
                raise NewsSyncError("bridge_order")
            for item in items:
                try:
                    await self.service.ingest_upstream(item, health=health)
                except Exception as exc:
                    raise NewsSyncError("item_ingest") from exc
            highest_head = max(highest_head, int(page["head_id"]))
            next_after = int(page["next_after"])
            if not bool(page["has_more"]):
                break
            if next_after <= after:
                raise NewsSyncError("bridge_cursor")
            after = next_after
        return await self.service.advance_cursor(highest_head, health=health)

    async def _bootstrap(self, health: Mapping[str, Any]) -> dict[str, Any]:
        after = 0
        archive: list[Mapping[str, Any]] = []
        highest_head = 0
        for _ in range(1000):
            page = await self.bridge.fetch_news(after, self.settings.batch_size)
            items = page["items"]
            ids = [int(item.get("upstream_id") or 0) for item in items
                   if isinstance(item, Mapping)]
            if len(ids) != len(items) or ids != sorted(set(ids)) or any(value <= after for value in ids):
                raise NewsSyncError("bridge_order")
            archive.extend(items)
            highest_head = max(highest_head, int(page["head_id"]))
            next_after = int(page["next_after"])
            if not bool(page["has_more"]):
                return await self.service.bootstrap_upstream(
                    archive, head_id=highest_head, health=health)
            if next_after <= after:
                raise NewsSyncError("bridge_cursor")
            after = next_after
        raise NewsSyncError("page_limit")
