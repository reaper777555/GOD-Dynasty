"""No Discord or service configuration: fresh local SQLite and synthetic identities."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from god_dynasty import db as database_module
from god_dynasty.db import Database
from god_dynasty.family_leave import LeaveError, LeaveStore, active_leaves
from god_dynasty.gathering_leave import gathering_leaves


NOW = int(datetime(2026, 12, 19, 12, tzinfo=UTC).timestamp())
DAY = 86400
USER = (10**17 + 1000)


@pytest.fixture
async def leave(tmp_path):
    db = Database(tmp_path / "leave.sqlite3")
    await db.initialize()
    await db.execute(
        """INSERT INTO member_identities(guild_id,user_id,static_id,display_name,proof,revision,changed_at)
           VALUES (1,?,'9001','Тест','roster',1,?), (2,?,'9001','Копия','accepted',1,?),
                  (1,22,'9002','Кандидат','submitted',1,?)""",
        (USER, NOW, USER, NOW, NOW),
    )
    settings = SimpleNamespace(guild_id=1, pii_encryption_key=Fernet.generate_key(), timezone="Europe/Moscow")
    clock = SimpleNamespace(now=NOW)
    return LeaveStore(db, settings, clock=lambda: clock.now), clock


async def submit(store, *, start=NOW, end=NOW + DAY, user=USER):
    return await store.submit(user, starts_at=start, ends_at=end, reason="Приватное основание", availability="capt")


async def afk(store, start, end):
    return await store.submit(
        USER, starts_at=start, ends_at=end, reason="", availability="away", kind="afk",
    )


async def test_migration_old_reader_and_private_calendar(leave, tmp_path):
    store, clock = leave
    assert await active_leaves(Database(tmp_path / "old.sqlite"), 1) == {}
    await store.database.initialize()
    midnight = NOW - 15 * 3600
    with pytest.raises(LeaveError):
        await submit(store, start=midnight - 1)
    request = await submit(store, start=midnight)
    assert request["status"] == "pending" and request["revision"] == 1
    assert request["static_id"] == "9001" and request["user_id"] == str(USER)
    assert await store.list_for(33) == await store.list_for(33, mine=True) == []
    assert await store.list_for(USER, mine=True) == await store.list_for(33, staff=True) == [request]
    assert not await store.active()
    result = await store.decide(33, request["id"], revision=1, approve=True, comment="Личная заметка")
    assert result["reason"] == "Приватное основание" and result["dm_status"] == "pending"
    assert (await store.list_for(USER, mine=True))[0]["comment"] == "Личная заметка"
    public, = await store.list_for(44)
    assert public == (await store.active(USER))[USER]
    assert not set(public) & {"reason", "comment", "encrypted_detail", "dm_status"}
    assert not await store.active(44) and not await active_leaves(store.database, 2, now=NOW)
    for table in ("family_leave_requests", "family_leave_history", "family_leave_notifications",
                  "family_leave_review_notifications"):
        records = await store.database.fetchall(f"SELECT * FROM {table}")
        stored = repr([dict(row) for row in records])
        assert "Приватное основание" not in stored and "Личная заметка" not in stored
    clock.now += DAY
    assert not await store.active()
    assert (await store.list_for(33))[0]["status"] == "finished"
    assert not await store.list_for(33, since=clock.now)
    clock.now += 91 * DAY
    assert not await store.list_for(33)
    assert await store.list_for(33, since=NOW, until=NOW + DAY)


async def test_no_unconfirmed_binding_and_validation(leave):
    store, _ = leave
    for user in (22, 99):
        with pytest.raises(LeaveError, match="Static ID"):
            await submit(store, user=user)
    for invalid in (
        {"starts_at": True}, {"ends_at": NOW}, {"starts_at": NOW + DAY}, {"availability": "other"},
        {"kind": "other"}, {"reason": "  "}, {"reason": "я" * 501}, {"starts_at": NOW + 0.2},
    ):
        data = dict(starts_at=NOW, ends_at=NOW + DAY, availability="limited", reason="Тест")
        with pytest.raises(LeaveError):
            await store.submit(USER, **{**data, **invalid})
    assert not await store.list_for(33, staff=True)


async def test_concurrent_submissions_decisions_and_history(leave):
    store, _ = leave
    submitted = await asyncio.gather(submit(store), submit(store), return_exceptions=True)
    request, = [row for row in submitted if isinstance(row, dict)]
    assert [error.code for error in submitted if isinstance(error, LeaveError)] == ["overlap"]
    key = request["id"]
    with pytest.raises(LeaveError, match="руководитель"):
        await store.decide(USER, key, revision=1, approve=True)
    with pytest.raises(LeaveError):
        await store.decide(33, key, revision=True, approve=True)
    with pytest.raises(LeaveError):
        await store.decide(33, key, revision=1, approve=True, comment="x" * 301)
    decided = await asyncio.gather(
        store.decide(33, key, revision=1, approve=True), store.decide(44, key, revision=1, approve=False),
        return_exceptions=True,
    )
    saved, = [row for row in decided if isinstance(row, dict)]
    assert [error.code for error in decided if isinstance(error, LeaveError)] == ["conflict"]
    history = await store.database.fetchall("SELECT * FROM family_leave_history ORDER BY revision")
    assert [(row["revision"], row["status"]) for row in history] == [(1, "pending"), (2, saved["status"])]
    assert history[-1]["actor_id"] == (33 if saved["status"] == "approved" else 44)
    assert len(await store.claim_notifications()) == 1


async def test_cancel_and_replace_then_finish_early(leave):
    store, clock = leave
    old = await submit(store, end=None)
    with pytest.raises(LeaveError):
        await store.finish(33, old["id"], revision=1)
    assert (await store.finish(USER, old["id"], revision=1))["status"] == "cancelled"
    new = await submit(store, start=NOW + 60)
    await store.decide(33, new["id"], revision=1, approve=True)
    assert not await store.active()
    clock.now += 60
    assert (await store.active())[USER]["id"] == new["id"]
    with pytest.raises(LeaveError):
        await store.finish(USER, new["id"], revision=1)
    clock.now += 60
    done = await store.finish(USER, new["id"], revision=2)
    assert done["ended_at"] == clock.now and done["ends_at"] == NOW + DAY
    assert done["status"] == "finished" and not await store.active()
    await submit(store, start=clock.now, end=None)
    assert len(await store.list_for(USER, mine=True)) == 3
    assert not await store.claim_notifications()


async def test_afk_continuous_limit_with_both_neighbors_and_no_daily_limit(leave):
    store, _ = leave
    hour = 3600
    for stop in (None, NOW + 3 * hour + 1):
        with pytest.raises(LeaveError, match="3 часа"):
            await afk(store, NOW, stop)
    first = await afk(store, NOW, NOW + hour)
    assert first["status"] == "approved" and first["reason"] == ""
    await afk(store, NOW + 2 * hour, NOW + 4 * hour)
    with pytest.raises(LeaveError, match="3 часа"):
        await afk(store, NOW + hour, NOW + 2 * hour)
    await afk(store, NOW + 4 * hour, NOW + 5 * hour)
    with pytest.raises(LeaveError, match="3 часа"):
        await afk(store, NOW + 5 * hour, NOW + 5 * hour + 1)
    await afk(store, NOW + 5 * hour + 1, NOW + 8 * hour + 1)
    assert not await store.claim_notifications()
    assert not await store.needs_review_recipients()
    assert await store.database.fetchval("SELECT count(*) FROM family_leave_review_notifications") == 0


async def test_review_migration_does_not_notify_old_requests_or_change_legacy_data(tmp_path, monkeypatch):
    db = Database(tmp_path / "before.sqlite")
    previous = tuple(m for m in database_module.MIGRATIONS if m[0] < 91)
    with monkeypatch.context() as old:
        old.setattr(database_module, "MIGRATIONS", previous)
        await db.initialize()
    store = LeaveStore(db, SimpleNamespace(
        guild_id=1, pii_encryption_key=Fernet.generate_key(), timezone="Europe/Moscow",
    ), clock=lambda: NOW)
    await db.execute(
        """INSERT INTO member_identities(guild_id,user_id,static_id,display_name,proof,revision,changed_at)
           VALUES (1,?,'9001','Тест','roster',1,?)""", (USER, NOW),
    )
    detail = store.cipher.encrypt_mapping({"reason": "Старая заявка", "comment": ""})
    await db.execute(
        """INSERT INTO family_leave_requests(
               id,guild_id,user_id,static_id,binding_revision,kind,starts_at,ends_at,availability,
               status,revision,created_at,encrypted_detail
           ) SELECT ?,guild_id,user_id,static_id,binding_revision,'leave',?,?,'capt','pending',1,?,?
             FROM member_identities WHERE user_id=?""", ("a" * 32, NOW, NOW + DAY, NOW, detail, USER),
    )
    restored = Database(tmp_path / "restored.sqlite")
    with closing(sqlite3.connect(db.path)) as origin, closing(sqlite3.connect(restored.path)) as copy:
        origin.backup(copy)
    await db.initialize()
    assert not await store.needs_review_recipients()
    assert (await store.list_for(USER, mine=True))[0]["reason"] == "Старая заявка"
    await submit(store, start=NOW + DAY, end=None)
    assert await store.needs_review_recipients()
    with monkeypatch.context() as old:
        old.setattr(database_module, "MIGRATIONS", previous)
        await db.initialize()
        await restored.initialize()
    assert await db.fetchval("SELECT COUNT(*) FROM family_leave_requests") == 2
    assert await restored.fetchval("SELECT MAX(version) FROM schema_migrations") == 90
    assert await restored.fetchval("SELECT encrypted_detail FROM family_leave_requests") == detail
    assert await restored.fetchval("PRAGMA integrity_check") == "ok"


async def test_review_jobs_are_atomic_bound_and_unique_across_workers(leave):
    store, clock = leave
    await store.database.execute(
        """CREATE TRIGGER fail_plan BEFORE INSERT ON family_leave_review_notifications
           BEGIN SELECT RAISE(ABORT,'no queue'); END"""
    )
    with pytest.raises(sqlite3.IntegrityError):
        await submit(store)
    assert not await store.list_for(USER, mine=True)
    await store.database.execute("DROP TRIGGER fail_plan")
    request = await submit(store)
    await asyncio.gather(*(store.plan_review_notifications({USER, 44}) for _ in range(2)))
    assert not await store.needs_review_recipients()
    await store.plan_review_notifications({55})
    assert not await store.claim_notifications()
    batches = await asyncio.gather(*(store.claim_notifications(review=True) for _ in range(2)))
    notice, = batches[0] + batches[1]
    assert notice["id"] == request["id"] and notice["recipient_id"] == 44
    assert not set(notice) & {"name", "static_id", "reason", "encrypted_detail", "comment"}
    key, token = notice["notice_id"], notice["token"]
    assert await store.is_notification_current(key, token, review=notice)
    for field in ("user_id", "recipient_id", "id"):
        assert not await store.is_notification_current(key, token, review={**notice, field: 999})
    clock.now += 301
    retry, = await store.claim_notifications(review=True)
    assert retry["attempts"] == 2 and retry["notice_id"] == key
    assert not await store.complete_notification(key, token, delivered=True)
    assert await store.complete_notification(key, retry["token"], delivered=True)
    assert not await store.claim_notifications(review=True)
    assert (await store.list_for(USER, mine=True))[0]["dm_status"] is None


@pytest.mark.parametrize("event", ["decline", "approve", "cancel", "rebind", "expire"])
async def test_outdated_review_never_delivered_or_retried(leave, event):
    store, clock = leave
    request = await submit(store)
    await store.plan_review_notifications({44, 55})
    notice, = await store.claim_notifications(limit=1, review=True)
    if event in ("decline", "approve"):
        await store.decide(44, request["id"], revision=1, approve=event == "approve")
        decision, = await store.claim_notifications()
        assert decision["notice_type"] == "decision"
    elif event == "cancel":
        await store.finish(USER, request["id"], revision=1)
    elif event == "rebind":
        await store.database.execute(
            "UPDATE member_identities SET static_id='1200' WHERE guild_id=1 AND user_id=?", (USER,),
        )
    else:
        clock.now += DAY
    assert not await store.is_notification_current(notice["notice_id"], notice["token"], review=notice)
    clock.now += 301
    assert not await store.claim_notifications(review=True)


async def test_static_revision_invalidates_calendar_decision_and_dm(leave):
    store, _ = leave
    approved = await submit(store)
    pending = await submit(store, start=NOW + DAY, end=None)
    await store.decide(33, approved["id"], revision=1, approve=True)
    message, = await store.claim_notifications()
    await store.database.execute(
        "UPDATE member_identities SET display_name='Переименован',revision=revision+1 WHERE guild_id=1"
    )
    assert (await store.active())[USER]["name"] == "Переименован"
    for static in ("9010", "9001"):
        await store.database.execute(
            "UPDATE member_identities SET static_id=? WHERE guild_id=1 AND user_id=?", (static, USER),
        )
    assert not await store.active() and not await store.list_for(USER, mine=True)
    assert not await store.is_notification_current(message["notice_id"], message["token"])
    with pytest.raises(LeaveError, match="Static ID"):
        await store.decide(33, pending["id"], revision=1, approve=True)
    assert (await submit(store))["binding_revision"] != approved["binding_revision"]


async def test_recreated_binding_cannot_resurrect_a_previous_leave(leave):
    store, _ = leave
    row = await submit(store, end=None)
    await store.decide(33, row["id"], revision=1, approve=True)
    # Annulment removes the identity. A fresh identity can reuse the same revision.
    await store.database.execute("DELETE FROM member_identities WHERE guild_id=1 AND user_id=?", (USER,))
    await store.database.execute(
        """INSERT INTO member_identities(guild_id,user_id,static_id,display_name,proof,revision,changed_at)
           VALUES(1,?,'9001','Повторный вход','roster',1,?)""", (USER, NOW),
    )
    assert not await store.active() and not await store.claim_notifications()
    assert not await store.list_for(USER, mine=True)
    assert (await submit(store))["id"] != row["id"]
    assert len(await store.database.fetchall("SELECT * FROM family_leave_history")) == 3


async def test_transaction_rolls_back_when_delivery_cannot_be_queued(leave):
    store, _ = leave
    request = await submit(store)
    await store.database.execute(
        """CREATE TRIGGER fail_insert BEFORE INSERT ON family_leave_notifications
           BEGIN SELECT RAISE(ABORT,'test fault'); END"""
    )
    with pytest.raises(sqlite3.IntegrityError):
        await store.decide(33, request["id"], revision=1, approve=True)
    assert await store.list_for(USER, mine=True) == [request]
    assert len(await store.database.fetchall("SELECT * FROM family_leave_history")) == 1


async def test_decision_lease_retry_and_blocked_dm(leave):
    store, clock = leave
    request = await submit(store)
    await store.decide(33, request["id"], revision=1, approve=False, comment="Нет")
    assert not await store.list_for(44)
    batches = await asyncio.gather(store.claim_notifications(), store.claim_notifications())
    message, = batches[0] + batches[1]
    assert message["status"] == "declined" and "reason" not in message and "comment" not in message
    key, token = message["notice_id"], message["token"]
    assert await store.is_notification_current(key, token)
    clock.now += 300
    retry, = await store.claim_notifications()
    assert retry["notice_id"] == key and retry["attempts"] == 2
    assert not await store.complete_notification(key, token, delivered=True)
    assert await store.complete_notification(key, retry["token"], delivered=False)
    assert not await store.claim_notifications()
    clock.now += 120
    retry, = await store.claim_notifications()
    assert await store.complete_notification(key, retry["token"], delivered=False, blocked=True)
    assert (await store.list_for(USER, mine=True))[0]["dm_status"] == "blocked"
    clock.now += 20 * DAY
    assert not await store.claim_notifications()


async def test_indefinite_reminders_from_start_and_cancel_delivery_on_return(leave):
    store, clock = leave
    row = await submit(store, start=NOW + DAY, end=None)
    await store.decide(33, row["id"], revision=1, approve=True)
    decision, = await store.claim_notifications()
    assert decision["notice_type"] == "decision"
    assert await store.complete_notification(decision["notice_id"], decision["token"], delivered=True)
    clock.now += 15 * DAY - 1
    assert not await store.claim_notifications()
    clock.now += 1
    reminder, = await store.claim_notifications()
    assert reminder["notice_type"] == "reminder"
    assert await store.complete_notification(reminder["notice_id"], reminder["token"], delivered=True)
    assert not await store.claim_notifications()
    clock.now += 14 * DAY
    following, = await store.claim_notifications()
    assert following["notice_id"] != reminder["notice_id"]
    await store.finish(USER, row["id"], revision=2)
    assert not await store.is_notification_current(following["notice_id"], following["token"])
    clock.now += 30 * DAY
    assert not await store.claim_notifications()


async def test_staff_finish_preserves_decision_and_replaces_outstanding_delivery(leave):
    store, clock = leave
    request = await submit(store, end=None)
    key = request["id"]
    await store.decide(33, key, revision=1, approve=True, comment="Приватное решение")
    original_detail = await store.database.fetchval("SELECT encrypted_detail FROM family_leave_requests")
    approval, = await store.claim_notifications()
    # Approval and early return can share a timestamp. The original delivery
    # must not be overwritten or send stale information after the return.
    closed = await store.finish_by_staff(44, key, revision=2)
    assert closed["closed_by"] == "44" and closed["closed_at"] == clock.now
    assert closed["comment"] == "Приватное решение" and closed["dm_status"] == "pending"
    assert await store.database.fetchval("SELECT encrypted_detail FROM family_leave_requests") == original_detail
    assert not await store.is_notification_current(approval["notice_id"], approval["token"])
    assert not await store.complete_notification(approval["notice_id"], approval["token"], delivered=True)
    history = await store.database.fetchall("SELECT revision,status,actor_id FROM family_leave_history ORDER BY revision")
    assert [tuple(row) for row in history] == [(1, "pending", USER), (2, "approved", 33), (3, "finished", 44)]
    assert not await store.active()
    assert await store.database.fetchval(
        "SELECT count(*) FROM family_leave_notifications WHERE state='cancelled' AND token IS NULL"
    ) == 2
    batches = await asyncio.gather(store.claim_notifications(), store.claim_notifications())
    notice, = batches[0] + batches[1]
    assert notice["notice_type"] == "finish" and notice["notice_id"] != approval["notice_id"]
    assert notice["user_id"] == str(USER) and notice["ended_at"] == NOW
    assert not set(notice) & {"closed_by", "reason", "comment", "encrypted_detail"}
    assert await store.complete_notification(notice["notice_id"], notice["token"], delivered=False)
    clock.now += 60
    retry, = await store.claim_notifications()
    assert retry["notice_id"] == notice["notice_id"] and retry["attempts"] == 2
    assert await store.complete_notification(retry["notice_id"], retry["token"], delivered=False, blocked=True)
    assert (await store.list_for(USER, mine=True))[0]["dm_status"] == "blocked"
    clock.now += 15 * DAY
    assert not await store.claim_notifications()


async def test_staff_finish_only_active_bound_requests_and_no_delivery_after_rebinding(leave):
    store, clock = leave
    key = (await submit(store, start=NOW + 60))["id"]
    with pytest.raises(LeaveError, match="действующий"):
        await store.finish_by_staff(33, key, revision=1)
    await store.decide(33, key, revision=1, approve=True)
    with pytest.raises(LeaveError, match="действующий"):
        await store.finish_by_staff(33, key, revision=2)
    clock.now += DAY
    with pytest.raises(LeaveError, match="завершена"):
        await store.finish_by_staff(33, key, revision=2)
    first = await afk(store, clock.now, clock.now + 600)
    db = store.database
    await db.execute("UPDATE member_identities SET static_id='9020' WHERE guild_id=1 AND user_id=?", (USER,))
    with pytest.raises(LeaveError, match="привязка"):
        await store.finish_by_staff(33, first["id"], revision=1)
    second = await afk(store, clock.now, clock.now + 600)
    await store.finish_by_staff(33, second["id"], revision=1)
    notice, = await store.claim_notifications()
    await db.execute("DELETE FROM member_identities WHERE guild_id=1 AND user_id=?", (USER,))
    await db.execute(
        """INSERT INTO member_identities(guild_id,user_id,static_id,display_name,proof,revision,changed_at)
           VALUES (1,?,'9020','Новая привязка','admin',1,?)""", (USER, clock.now),
    )
    assert not await store.is_notification_current(notice["notice_id"], notice["token"])
    clock.now += 600
    assert not await store.claim_notifications()


async def test_staff_finish_rolls_back_if_notice_fails_and_serializes_owner_race(leave):
    store, _ = leave
    request = await afk(store, NOW, NOW + 600)
    key = request["id"]
    await store.database.execute(
        """CREATE TRIGGER fail_finish BEFORE INSERT ON family_leave_notifications
           BEGIN SELECT RAISE(ABORT,'test fault'); END"""
    )
    with pytest.raises(sqlite3.IntegrityError):
        await store.finish_by_staff(33, key, revision=1)
    assert await store.list_for(USER, mine=True) == [request]
    await store.database.execute("DROP TRIGGER fail_finish")
    results = await asyncio.gather(
        store.finish_by_staff(33, key, revision=1), store.finish(USER, key, revision=1), return_exceptions=True,
    )
    finished, = [result for result in results if isinstance(result, dict)]
    assert [error.code for error in results if isinstance(error, LeaveError)] == ["conflict"]
    assert await store.database.fetchval("SELECT count(*) FROM family_leave_history") == 2
    assert len(await store.claim_notifications()) == int("closed_by" in finished)


@pytest.mark.parametrize("kind", ["leave", "afk"])
@pytest.mark.parametrize("offset", [-1, 0, 1])
async def test_staff_finish_keeps_exemption_only_after_gathering_start(leave, kind, offset):
    store, clock = leave
    if kind == "afk":
        request = await afk(store, NOW, NOW + 900)
    else:
        request = await submit(store)
        request = await store.decide(33, request["id"], revision=1, approve=True)
    clock.now = NOW + 600 + offset
    await store.finish_by_staff(44, request["id"], revision=request["revision"])
    async with store.database.read_transaction() as connection:
        result = await gathering_leaves(
            connection, 1, "example", datetime.fromtimestamp(NOW + 600, UTC).isoformat(),
            datetime.fromtimestamp(NOW + 30, UTC).isoformat(),
        )
    assert bool(result.get("9001", {}).get("exempt")) is (offset > 0)
