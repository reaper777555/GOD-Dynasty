from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from sqlite3 import IntegrityError, OperationalError

import pytest

from god_dynasty.db import Database
from god_dynasty.event_timeline import EventTimeline
from god_dynasty.live_versions import fetch_versions


GUILD = (10**17 + 1000)
APPLICANT = (10**17 + 2000)
RECRUITER = (10**17 + 3000)
CHANNEL = (10**17 + 4000)
AT = datetime(2026, 11, 23, 9, 0, tzinfo=UTC)


@pytest.fixture
async def timeline_database(tmp_path):
    db = Database(tmp_path / "timeline.sqlite3")
    await db.initialize()
    await db.execute(
        """
        INSERT INTO applications(application_id, applicant_user_id, status, submitted_at, updated_at)
        VALUES ('case-1', ?, 'in_review', ?, ?)
        """,
        (APPLICANT, AT.isoformat(), AT.isoformat()),
    )
    return db, EventTimeline(db)


async def _audit(db: Database, event_id: str, action: str, detail: dict, *, seconds: int = 0) -> None:
    await db.execute(
        """
        INSERT INTO web_audit_events(event_id, actor_user_id, action, target_type, target_id, detail_json, created_at)
        VALUES (?, ?, ?, 'application', 'case-1', ?, ?)
        """,
        (event_id, str(RECRUITER), action, json.dumps(detail), (AT + timedelta(seconds=seconds)).isoformat()),
    )


async def test_recheck_deadline_is_projected_only_for_pending_roster_review(timeline_database):
    _, timeline = timeline_database
    deadline = int((AT + timedelta(minutes=15)).timestamp())
    facts = {"operation": "majestic_departure", "reason_code": "roster_wait", "result": "pending",
             "recheck_until": deadline, "static_id": "123", "raw_content": "private"}
    for source_id, patch in (
        ("valid", {}), ("wrong-reason", {"reason_code": "newer_join_event"}),
        ("final", {"result": "uncertain"}), ("invalid-value", {"recheck_until": True}),
    ):
        assert await timeline.record(guild_id=GUILD, source="discord", source_id=source_id,
                                     kind="family_departure_review", occurred_at=AT, subject_user_id=APPLICANT,
                                     facts=facts | patch)
    entries = {item["event_id"]: item["detail"] for item in await timeline.recent(GUILD, source="discord")}
    assert entries["discord:valid"] == {"operation": "majestic_departure", "reason_code": "roster_wait",
                                        "result": "pending", "recheck_until": deadline}
    assert all("recheck_until" not in detail for event, detail in entries.items() if event != "discord:valid")


async def test_case_projection_dedupes_receipts_and_excludes_sensitive_audit_data(timeline_database):
    db, timeline = timeline_database
    await db.execute(
        """
        INSERT INTO application_events(event_id, application_id, event_type, to_status, actor_user_id, created_at)
        VALUES ('domain-submitted', 'case-1', 'submitted', 'new', ?, ?)
        """,
        (APPLICANT, AT.isoformat()),
    )
    await _audit(db, "domain-submitted", "application_submitted", {"status": "new"})
    await _audit(db, "legacy-call", "application_interview_call", {
        "voice_channel_id": CHANNEL, "result": "success", "dm_delivery": "sent", "answers": "private",
    }, seconds=1)
    await _audit(db, "typed-call", "application_interview_call", {"result": "success"}, seconds=2)
    await _audit(db, "role-error", "application_role_grant", {
        "result": "failure", "notes": "recruiter-only private detail",
    }, seconds=3)
    receipt = dict(
        guild_id=GUILD, source="interview", source_id="typed-call", kind="interview_invited",
        occurred_at=AT + timedelta(seconds=2), actor_user_id=RECRUITER, subject_user_id=APPLICANT,
        application_id="case-1", channel_id=CHANNEL,
        facts={"dm_delivery": "sent", "interview_id": "int-1", "raw_content": "private"},
    )
    assert await timeline.record(**receipt)
    version = await fetch_versions(db)
    assert not await timeline.record(**receipt)
    assert await fetch_versions(db) == version
    assert not await timeline.record(**(receipt | {"source_id": "bad-link", "subject_user_id": 3}))
    for mutation in (
        "UPDATE event_timeline SET facts_json='{}' WHERE source_id='typed-call'",
        "DELETE FROM event_timeline WHERE source_id='typed-call'",
        "INSERT OR REPLACE INTO event_timeline SELECT * FROM event_timeline WHERE source_id='typed-call'",
    ):
        with pytest.raises(IntegrityError, match="event timeline is append-only"):
            await db.execute(mutation)

    entries = await timeline.for_application(GUILD, "case-1")
    assert [item["event_id"] for item in entries] == ["role-error", "interview:typed-call", "legacy-call", "domain-submitted"]
    assert entries[0]["detail"] == {"result": "failure"}
    assert entries[1]["detail"] == {"dm_delivery": "sent", "interview_id": "int-1"}
    assert entries[2]["channel_id"] == str(CHANNEL)
    assert entries[2]["detail"] == {"result": "success", "dm_delivery": "sent"}
    recent = await timeline.recent(GUILD, application_id="case-1", source="interview")
    assert [item["event_id"] for item in recent] == ["interview:typed-call", "legacy-call"]


async def test_active_interview_uses_match_of_latest_delivered_open_case(timeline_database):
    db, timeline = timeline_database
    first = await timeline.record(
        guild_id=GUILD, source="interview", source_id="first", kind="interview_invited", occurred_at=AT,
        subject_user_id=APPLICANT, application_id="case-1", channel_id=CHANNEL,
        facts={"ticket_delivery": "sent"},
    )
    assert first
    assert await timeline.active_interview(GUILD, APPLICANT, CHANNEL, as_of=AT) == {
        "application_id": "case-1", "interview_id": "first",
    }
    for source_id, channel, delivery in (("reroute", CHANNEL + 1, "sent"), ("blocked", CHANNEL, "blocked")):
        assert await timeline.record(
            guild_id=GUILD, source="interview", source_id=source_id, kind="interview_invited",
            occurred_at=AT + timedelta(seconds=1 if source_id == "reroute" else 2), subject_user_id=APPLICANT,
            application_id="case-1", channel_id=channel, facts={"dm_delivery": delivery},
        )
    now = AT + timedelta(seconds=3)
    assert await timeline.active_interview(GUILD, APPLICANT, CHANNEL, as_of=now) is None
    assert (await timeline.active_interview(GUILD, APPLICANT, CHANNEL + 1, as_of=now))["interview_id"] == "reroute"
    assert await timeline.active_interview(GUILD, APPLICANT, CHANNEL + 1, as_of=AT + timedelta(hours=3)) is None
    await db.execute("UPDATE applications SET status='rejected' WHERE application_id='case-1'")
    assert await timeline.active_interview(GUILD, APPLICANT, CHANNEL + 1, as_of=now) is None


async def test_interview_audit_receipt_and_timeline_are_atomic_and_replay_exactly(timeline_database, monkeypatch):
    db, timeline = timeline_database
    receipt = dict(
        guild_id=GUILD, event_id="interview-atomic", occurred_at=AT, actor_user_id=RECRUITER,
        subject_user_id=APPLICANT, application_id="case-1", channel_id=CHANNEL,
        dm_delivery="sent", ticket_delivery="unavailable",
    )
    record = timeline.record

    async def postpone_after_insert(**kwargs):
        assert await record(**kwargs)
        raise OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(timeline, "record", postpone_after_insert)
        with pytest.raises(OperationalError, match="database is locked"):
            await timeline.record_application_interview(**receipt)
    assert await db.fetchone("SELECT event_id FROM web_audit_events WHERE event_id='interview-atomic'") is None
    assert await timeline.for_application(GUILD, "case-1") == []

    await timeline.record_application_interview(**receipt)
    versions = await fetch_versions(db)
    await timeline.record_application_interview(**receipt)
    assert await fetch_versions(db) == versions
    with pytest.raises(ValueError, match="audit identity does not match"):
        await timeline.record_application_interview(**(receipt | {"dm_delivery": "failed"}))
    [entry] = await timeline.for_application(GUILD, "case-1")
    assert entry["event_id"] == "interview:interview-atomic"
    assert entry["detail"] == {"result": "success", "interview_id": "interview-atomic",
                               "dm_delivery": "sent", "ticket_delivery": "unavailable"}
    assert await timeline.active_interview(GUILD, APPLICANT, CHANNEL, as_of=AT) == {
        "application_id": "case-1", "interview_id": "interview-atomic",
    }


async def test_voice_read_repairs_only_confirmed_interview_audit_with_original_identity(timeline_database):
    db, timeline = timeline_database
    confirmed = {"source": "discord_select", "result": "success", "voice_channel_id": CHANNEL,
                 "dm_delivery": "failed", "ticket_delivery": "sent"}
    await _audit(db, "int-recovered", "application_interview_call", confirmed)
    await _audit(db, "call-failed", "application_interview_call",
                 confirmed | {"result": "failure", "ticket_delivery": "failed"}, seconds=1)
    await _audit(db, "other-source", "application_interview_call",
                 confirmed | {"source": "other", "voice_channel_id": CHANNEL + 1}, seconds=2)
    await _audit(db, "bad-channel", "application_interview_call", confirmed | {"voice_channel_id": True}, seconds=3)
    as_of = AT + timedelta(seconds=4)

    assert await timeline.active_interview(GUILD, APPLICANT, CHANNEL, as_of=as_of) == {
        "application_id": "case-1", "interview_id": "int-recovered",
    }
    assert await timeline.reconcile_interview_receipts(GUILD, application_id="case-1") == 0
    rows = await db.fetchall("SELECT source_id, occurred_at FROM event_timeline WHERE source='interview'")
    assert [tuple(row) for row in rows] == [("int-recovered", AT.isoformat(timespec="microseconds"))]


async def test_moderation_event_is_metadata_only_and_isolated_from_application_reviews(timeline_database):
    db, timeline = timeline_database
    before = await fetch_versions(db)
    with pytest.raises(RuntimeError, match="rollback"):
        async with db.transaction() as connection:
            assert await timeline.record(
                guild_id=GUILD, source="moderation", source_id="rollback", kind="moderation_flagged",
                occurred_at=AT, subject_user_id=APPLICANT, connection=connection,
            )
            raise RuntimeError("rollback")
    assert await fetch_versions(db) == before
    assert await timeline.recent(GUILD, source="moderation") == []
    assert await timeline.record(
        guild_id=GUILD, source="moderation", source_id="case:mod-1", kind="moderation_timeout", occurred_at=AT,
        actor_user_id=RECRUITER, subject_user_id=APPLICANT, channel_id=CHANNEL, application_id="case-1",
        facts={"case_id": "mod-1", "rule_id": "swearing-v1", "duration_seconds": 300, "text": "private"},
    )
    assert await timeline.for_application(GUILD, "case-1") == []
    assert await timeline.recent(GUILD + 1, source="moderation") == []
    assert await timeline.recent(GUILD, source="moderation", member_id=APPLICANT + 1) == []
    entries = await timeline.recent(GUILD, source="moderation", member_id=str(APPLICANT))
    assert len(entries) == 1
    assert entries[0]["detail"] == {"case_id": "mod-1", "rule_id": "swearing-v1", "duration_seconds": 300}
