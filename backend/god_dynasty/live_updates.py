from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .db import Database
from .discord_access import ACCESS_TOPIC, TASK_BOARD_TOPIC, AccessVersion, access_versions
from .live_versions import fetch_versions
from .majestic_auctions import AUCTIONS_FILE_NAME
from .majestic_family_members import MEMBERS_FILE_NAME
from .majestic_family_ranks import RANKS_FILE_NAME


_LOGGER = logging.getLogger(__name__)
Revision = int | tuple[int, str | None]
UPDATE_INTERVAL = 2.0
MAX_SUBSCRIBERS = 320
MAX_PUBLIC_SUBSCRIBERS = 100
MAX_PUBLIC_SUBSCRIBERS_PER_IP = 4
MAX_SUBSCRIBERS_PER_USER = 3
PUBLIC_TOPICS = frozenset({"leaderboard", "news_public"})
MEMBER_TOPICS = frozenset({"activity", "economy", "majestic", "majestic_auctions", "majestic_presence", "roster"})
STAFF_TOPICS = frozenset({"applications", "news", "roster"})
LEADERSHIP_TOPICS = frozenset({"audit", "majestic", "majestic_presence", "majestic_ranks", "settings"})


@dataclass(slots=True)
class _Subscription:
    topics: frozenset[str]
    user_id: str | None
    access_version: AccessVersion | None
    client_key: str | None = None
    disconnected: Callable[[], bool] | None = None


class LiveUpdates:
    """Broadcast changed topics, without sending the revision values or records."""

    def __init__(
        self, database: Database, snapshot_path: Path | None, *, guild_id: int | None = None,
        activity_date: Callable[[], date] | None = None,
    ) -> None:
        self.database = database
        self.snapshot_path = snapshot_path
        self.guild_id = guild_id
        self._activity_date = activity_date
        self._observed_activity_date: date | None = None
        self._subscribers: dict[asyncio.Queue[set[str]], _Subscription] = {}
        self._subscriber_counts: Counter[str | None] = Counter()
        self._public_ip_counts: Counter[str] = Counter()
        self._versions: dict[str, Revision] | None = None
        self._closed = asyncio.Event()

    @staticmethod
    def _signal_stop(queue: asyncio.Queue[set[str]]) -> None:
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(set())

    def _drop_disconnected(self) -> None:
        # A navigation closes the socket before the next 15 s heartbeat.
        # Release only transports known to have closed, never a live tab.
        for queue, item in tuple(self._subscribers.items()):
            if item.disconnected is not None and item.disconnected():
                self.unsubscribe(queue)
                self._signal_stop(queue)

    def subscribe(
        self, topics: frozenset[str], *, user_id: str | None = None,
        access_version: AccessVersion | None = None, client_key: str | None = None,
        disconnected: Callable[[], bool] | None = None,
    ) -> asyncio.Queue[set[str]] | None:
        self._drop_disconnected()
        limit = MAX_PUBLIC_SUBSCRIBERS if user_id is None else MAX_SUBSCRIBERS_PER_USER
        public_key = client_key if user_id is None and client_key else None
        if (
            self._closed.is_set()
            or len(self._subscribers) >= MAX_SUBSCRIBERS
            or self._subscriber_counts[user_id] >= limit
            or (public_key is not None and self._public_ip_counts[public_key] >= MAX_PUBLIC_SUBSCRIBERS_PER_IP)
        ):
            return None
        queue: asyncio.Queue[set[str]] = asyncio.Queue(maxsize=1)
        self._subscribers[queue] = _Subscription(topics, user_id, access_version, public_key, disconnected)
        self._subscriber_counts[user_id] += 1
        if public_key is not None:
            self._public_ip_counts[public_key] += 1
        return queue

    def set_topics(self, queue: asyncio.Queue[set[str]], topics: frozenset[str]) -> None:
        # A role lookup may have yielded while the reader went away.
        subscription = self._subscribers.get(queue)
        if subscription is not None:
            subscription.topics = topics

    def unsubscribe(self, queue: asyncio.Queue[set[str]]) -> None:
        subscription = self._subscribers.pop(queue, None)
        if subscription is not None:
            user_id = subscription.user_id
            self._subscriber_counts[user_id] -= 1
            if self._subscriber_counts[user_id] == 0:
                del self._subscriber_counts[user_id]
            if subscription.client_key is not None:
                self._public_ip_counts[subscription.client_key] -= 1
                if self._public_ip_counts[subscription.client_key] == 0:
                    del self._public_ip_counts[subscription.client_key]

    def close(self) -> None:
        self._closed.set()
        for queue in self._subscribers:
            self._signal_stop(queue)

    async def run(self) -> None:
        checks = (("Discord access", self._check_for_access_changes), ("site data", self._check_for_changes))
        failed: set[str] = set()
        while not self._closed.is_set():
            for source, check in checks:
                try:
                    await check()
                except (OSError, sqlite3.Error):
                    if source not in failed:
                        _LOGGER.warning("GOD live update revisions for %s are temporarily unavailable", source)
                    failed.add(source)
                else:
                    failed.discard(source)
            try:
                await asyncio.wait_for(self._closed.wait(), timeout=UPDATE_INTERVAL)
            except TimeoutError:
                pass

    @staticmethod
    def _notify(queue: asyncio.Queue[set[str]], topics: set[str]) -> None:
        if queue.full():
            topics.update(queue.get_nowait())
        queue.put_nowait(topics)

    async def _check_for_access_changes(self) -> None:
        if self.guild_id is None or self._closed.is_set():
            return
        users = {item.user_id for item in self._subscribers.values() if item.user_id is not None}
        if not users:
            return
        access = await access_versions(self.database, self.guild_id, users)
        if self._closed.is_set():
            return
        for queue, subscription in self._subscribers.items():
            if subscription.user_id is not None and (current := access.get(subscription.user_id)) is not None:
                if subscription.access_version is not None and subscription.access_version != current:
                    self._notify(queue, {ACCESS_TOPIC})
                subscription.access_version = current

    async def _check_for_changes(self) -> None:
        if self._closed.is_set() or (not self._subscribers and self._versions is not None):
            return
        previous = self._versions
        versions: dict[str, Revision] = dict(await fetch_versions(self.database))
        versions["capture_replays"] = await self.database.fetchval(
            "SELECT revision FROM capture_replay_revision WHERE singleton=1"
        ) or 0
        versions[TASK_BOARD_TOPIC] = await self.database.fetchval(
            "SELECT revision FROM task_board_revision WHERE singleton=1"
        ) or 0
        if self.snapshot_path is not None:
            versions["majestic"] = await asyncio.to_thread(self._snapshot_revision, self.snapshot_path)
            versions["majestic_auctions"] = await asyncio.to_thread(
                self._snapshot_revision, self.snapshot_path.with_name(AUCTIONS_FILE_NAME),
            )
            versions["majestic_presence"] = (
                await asyncio.to_thread(self._snapshot_revision, self.snapshot_path.with_name(MEMBERS_FILE_NAME)),
                await self.database.fetchval("SELECT max(observed_at) FROM majestic_presence_checkpoint"),
            )
            versions["majestic_ranks"] = await asyncio.to_thread(
                self._snapshot_revision, self.snapshot_path.with_name(RANKS_FILE_NAME),
            )
        if self._closed.is_set():
            return
        self._versions = versions
        changed = {
            topic for topic, revision in versions.items() if revision != previous.get(topic)
        } if previous is not None else set()
        if self._activity_date is not None:
            day = self._activity_date()
            if self._observed_activity_date is not None and day != self._observed_activity_date:
                changed.add("activity")
            self._observed_activity_date = day
        if changed & {"activity", "roster"}:
            changed.add("leaderboard")
        for queue, subscription in self._subscribers.items():
            notify = changed.intersection(subscription.topics)
            if notify:
                self._notify(queue, notify)

    @staticmethod
    def _snapshot_revision(path: Path) -> int:
        try:
            return path.stat().st_mtime_ns
        except FileNotFoundError:
            return 0
