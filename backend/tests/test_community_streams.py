"""A new page should not compete with the previous page's closed socket."""
from __future__ import annotations

from pathlib import Path

import pytest

from god_dynasty.db import Database
from god_dynasty.live_updates import (
    LiveUpdates,
    MAX_PUBLIC_SUBSCRIBERS_PER_IP,
    MAX_SUBSCRIBERS_PER_USER,
    PUBLIC_TOPICS,
)


@pytest.mark.parametrize("guest", [True, False])
def test_closed_stream_releases_only_its_slot(tmp_path: Path, guest: bool) -> None:
    updates = LiveUpdates(Database(tmp_path / "live.sqlite3"), None)
    limit = MAX_PUBLIC_SUBSCRIBERS_PER_IP if guest else MAX_SUBSCRIBERS_PER_USER
    options = {"client_key": "test-client"} if guest else {"user_id": "member"}
    closed = False
    first = updates.subscribe(PUBLIC_TOPICS, **options, disconnected=lambda: closed)
    assert first is not None
    first.put_nowait({"leaderboard"})
    rest = [updates.subscribe(PUBLIC_TOPICS, **options) for _ in range(limit - 1)]
    assert all(rest)
    assert updates.subscribe(PUBLIC_TOPICS, **options) is None
    closed = True
    new_page = updates.subscribe(PUBLIC_TOPICS, **options)
    assert new_page is not None and first.get_nowait() == set()
    assert all(queue.empty() for queue in rest)
    updates.set_topics(first, PUBLIC_TOPICS)
    updates.unsubscribe(first)
    assert updates.subscribe(PUBLIC_TOPICS, **options) is None
    updates.unsubscribe(new_page)
    assert updates.subscribe(PUBLIC_TOPICS, **options) is not None
    updates.close()
    assert updates.subscribe(PUBLIC_TOPICS, **options) is None
