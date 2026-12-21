from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
import discord
from PIL import Image
import pytest

from god_dynasty import application_draft_ui as ui
from god_dynasty.application_drafts import ApplicationDraftStore, DraftStorageError
from god_dynasty.applications import ActiveApplicationError, ApplicationService, ApplicationStatus
from god_dynasty.db import Database
from god_dynasty.member_return import ReturnCaseConflict, joined_key, load_open_return, observe_return_presence, record_return_exit
from god_dynasty.outbox import OutboxService
from god_dynasty.security import PersonalDataCipher


def _interaction(owner: int = 55, guild: int = 12) -> SimpleNamespace:
    return SimpleNamespace(
        user=SimpleNamespace(id=owner), guild_id=guild, message=None,
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()),
    )


async def _open(store: ApplicationDraftStore, *, owner: int = 55, guild: int = 12) -> ui.GODApplicationDraftSession:
    interaction = _interaction(owner, guild)
    draft = await ui.open_application_draft(
        interaction, store=store, submit_callback=AsyncMock(), recruiter_validator=AsyncMock(),
    )
    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    return draft


async def test_return_draft_preserves_only_the_current_case_forms(tmp_path) -> None:
    database = Database(tmp_path / "drafts.db")
    await database.initialize()
    store = ApplicationDraftStore(database, PersonalDataCipher(Fernet.generate_key()))
    old = await store.open(12, 55, ttl=900)
    await store.save(old, {"fields": {"city": "Старый город"}}, attachment=b"old screenshot")
    now = datetime.now(UTC)
    first_join, later_join = now - timedelta(minutes=5), now - timedelta(minutes=1)
    async with database.transaction() as connection:
        case = await record_return_exit(connection, guild_id=12, user_id=55, source_key="confirmed-exit",
                                        kind="discord_departure", exit_at=now - timedelta(hours=1))
    assert case is not None
    await observe_return_presence(database, 12, 55, first_join, now=now)
    options = dict(store=store, submit_callback=AsyncMock(), recruiter_validator=AsyncMock(),
                   return_case_id=case.case_id, return_joined_at=joined_key(first_join),
                   initial_fields={"character_first_name": "Мария", "static_id": "1234567890"})
    first = await ui.open_application_draft(_interaction(), **options)
    try:
        assert first.draft_id != old.draft_id
        assert first.data.static_id == "1234567890"
        assert ui.GODApplicationMainModal(first).static_id.default == "1234567890"
        assert first.data.character_first_name == "Мария"
        assert not first.data.city and not first.data.screenshot_complete and not first.data.main_complete
        assert (await ui.open_application_draft(_interaction(), **options)).draft_id == first.draft_id
        await first.save_form(_interaction(), "profile", values={"city": "Новый город"})
    finally:
        first.release()
    restored = await ui.open_application_draft(_interaction(), **options)
    try:
        assert restored.draft_id == first.draft_id and restored.data.city == "Новый город"
        assert restored.data.character_first_name == "Мария" and restored.return_case_id == case.case_id
        await observe_return_presence(database, 12, 55, later_join, now=now + timedelta(seconds=1))
        options["return_joined_at"] = joined_key(later_join)
        later = await ui.open_application_draft(_interaction(), **options)
        try:
            assert later.draft_id != first.draft_id and not later.data.city
            with pytest.raises(ReturnCaseConflict):
                await store.open(12, 55, ttl=900, return_case_id=case.case_id, return_joined_at=joined_key(first_join))
            assert (await store.resume(12, 55)).draft_id == later.draft_id
        finally:
            await later.discard()
    finally:
        restored.release()


async def test_return_submission_demands_own_current_case_and_preserves_receipt(tmp_path) -> None:
    database = Database(tmp_path / "drafts.db")
    await database.initialize()
    cipher = PersonalDataCipher(Fernet.generate_key())
    store = ApplicationDraftStore(database, cipher)
    service = ApplicationService(database, cipher, OutboxService(database), identity_guild_id=12)
    now = datetime.now(UTC)
    old_join, new_join = now - timedelta(days=7), now - timedelta(minutes=5)
    async with database.transaction() as connection:
        case = await record_return_exit(connection, guild_id=12, user_id=55, source_key="exit-55",
                                        kind="discord_departure", exit_at=now - timedelta(hours=1),
                                        former_joined_at=old_join)
        await service.identities.accept_application(
            connection, guild_id=12, user_id=55, role_confirmed=True,
            personal={"static_id": "42", "character_name": "Иван Петров",
                      "character_first_name": "Иван", "character_surname": "Петров"},
        )
    assert case is not None
    await observe_return_presence(database, 12, 55, new_join, now=now)
    assert await service.return_identity_fields(12, 55) == {"static_id": "42", "character_first_name": "Иван"}
    assert await service.return_identity_fields(12, 56) == {}
    draft = await store.open(12, 55, ttl=900, return_case_id=case.case_id, return_joined_at=joined_key(new_join))
    answers = {"static_id": "42", "character_name": "Иван Петров"}
    with pytest.raises(ReturnCaseConflict):
        await service.submit(55, answers)
    with pytest.raises(ReturnCaseConflict):
        await service.submit(55, answers, discord_draft_id=draft.draft_id, discord_draft_guild_id=12,
                             return_case_id=case.case_id, return_joined_at=joined_key(old_join))
    assert await store.resume(12, 55) is not None
    options = dict(discord_draft_id=draft.draft_id, discord_draft_guild_id=12,
                   return_case_id=case.case_id, return_joined_at=joined_key(new_join))
    first = await service.submit(55, answers, **options)
    replay = await service.submit(55, answers, **options)
    assert first.application_id == replay.application_id
    assert await database.fetchval("SELECT count(*) FROM member_return_applications") == 1
    pending = await service.transition(first.application_id, ApplicationStatus.ACCEPTED_PENDING_ROLE,
                                       actor_user_id=99, allow_return_review=True)
    assert (await load_open_return(database, 12, 55)).case_id == case.case_id
    evidence = {"applicant_user_id": 55, "expected_version": pending.version, "joined_at": new_join}
    await service.begin_discord_role_dispatch(first.application_id, **evidence, role_was_present=False)
    await service.mark_discord_role_dispatch(first.application_id, **evidence)
    await service.confirm_discord_role_readback(first.application_id, **evidence)
    await service.transition(first.application_id, ApplicationStatus.ACCEPTED, actor_user_id=99,
                             role_grant_receipt="fixture-confirmed-role", expected_version=pending.version,
                             allow_return_review=True)
    assert await load_open_return(database, 12, 55) is None
    assert await service.return_identity_fields(12, 55) == {"static_id": "42", "character_name": "Иван Петров"}


async def test_reopen_old_draft_and_keep_new_compound_name_parts_across_restarts(tmp_path) -> None:
    database = Database(tmp_path / "drafts.db")
    await database.initialize()
    store = ApplicationDraftStore(database, PersonalDataCipher(Fernet.generate_key()))
    legacy = await store.open(12, 56, ttl=900)
    await store.save(legacy, {
        "fields": {"character_name": "Мария Луиза Фамилия", "static_id": "41", "age": 20, "source": "Друзья"},
        "retry": {},
    })
    old_draft = await _open(store, owner=56)
    try:
        assert old_draft.data.main_complete
        old_modal = ui.GODApplicationMainModal(old_draft)
        assert old_modal.character_name.default == "Мария Луиза Фамилия"
        assert not old_draft.data.character_first_name
    finally:
        old_draft.release()

    draft = await _open(store)
    try:
        modal = ui.GODApplicationMainModal(draft)
        modal.character_first_name._value = "Мария Луиза"
        modal.character_surname._value = "де ла Крус"
        modal.static_id._value = "42"
        modal.age._value = "20"
        modal.source._values = [modal.SOURCES[0]]
        await modal.on_submit(_interaction())
        assert draft.data.main_complete
    finally:
        draft.release()

    reopened = await _open(store)
    try:
        assert reopened.data.character_name == "Мария Луиза де ла Крус"
        modal = ui.GODApplicationMainModal(reopened)
        assert modal.character_first_name.default == "Мария Луиза"
        assert modal.character_surname.default == "де ла Крус"
    finally:
        reopened.release()


@pytest.mark.asyncio
async def test_restore_and_submit_application_with_encrypted_screenshot(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ui, "SCREENSHOT_TEMP_DIR", tmp_path)
    monkeypatch.setattr(ui, "SCREENSHOT_FREE_SPACE_RESERVE_BYTES", 0)
    database = Database(tmp_path / "drafts.db")
    await database.initialize()
    cipher = PersonalDataCipher(Fernet.generate_key())
    store = ApplicationDraftStore(database, cipher)
    draft = await _open(store)
    original_id = draft.draft_id
    form = ui.GODApplicationProfileModal(draft)
    form.birthday_day._value = "31"
    form.birthday_month._values = ["4"]
    form.city._value = "Город для проверки"
    await form.on_submit(_interaction())
    assert draft.data.profile_complete is False
    assert "Такого дня" in draft.error
    draft.release()

    draft = await _open(ApplicationDraftStore(database, cipher))
    try:
        assert draft.draft_id == original_id
        form = ui.GODApplicationProfileModal(draft)
        fields = form.to_dict()["components"]
        assert fields[0]["component"]["value"] == "31"
        assert fields[1]["component"]["options"][3]["default"] is True
        assert fields[3]["component"]["value"] == "Город для проверки"
        form.birthday_day._value = "29"
        form.birthday_month._values = ["2"]
        form.irl_name._value = "Иван"
        form.city._value = "Мой город"
        form.about._value = "Играю на Majestic по вечерам."
        await form.on_submit(_interaction())
        assert draft.data.profile_complete and draft.data.birthday_day == 29 and draft.data.birthday_month == 2
        await draft.save_form(_interaction(), "main", values={
            "character_name": "Candidate Example", "static_id": "42", "age": 20, "source": "Друзья",
        })
        await draft.save_form(_interaction(), "questions", values={
            "family_games": "Не играю", "join_reason": "Друзья в семье",
        })
        recruiter = ui.GODApplicationRecruiterModal(draft)
        recruiter.invitation._values = ["none"]
        await recruiter.on_submit(_interaction())
        assert draft.data.missing_sections() == ["Скриншот персонажа"]
        source = tmp_path / "god-family-test.upload"
        Image.new("RGB", (8, 8), "red").save(source, format="PNG")
        expected = source.read_bytes()
        assert draft.reserve_screenshot_capacity(len(expected)) is None
        assert await draft.save_screenshot(str(source), "proof.png", "image/png", len(expected)) is None
        assert not source.exists()
        assert draft.data.screenshot_complete
    finally:
        draft.release()

    draft = await _open(store)
    foreign = await _open(store, guild=99)
    try:
        assert draft.draft_id == original_id and draft.data.city == "Мой город"
        assert draft.data.birthday_day == 29 and draft.data.birthday_month == 2
        assert (draft.data.character_name, draft.data.static_id) == ("Candidate Example", "42")
        assert draft.data.join_reason == "Друзья в семье"
        assert draft.data.screenshot_path == ""
        assert await draft.read_screenshot() == expected
        assert not foreign.data.screenshot_complete
        row = await database.fetchone(
            "SELECT encrypted_fields,encrypted_attachment FROM discord_application_drafts WHERE guild_id=? AND owner_id=?",
            (12, 55),
        )
        assert row is not None
        assert "Мой город".encode() not in row["encrypted_fields"]
        assert expected not in row["encrypted_attachment"]
        with pytest.raises(DraftStorageError):
            await foreign.read_screenshot()
        interaction = _interaction()
        await draft.submit(interaction)
        draft.submit_callback.assert_awaited_once_with(interaction, draft)
        assert not draft.error
        await draft.discard()
        assert await database.fetchval("SELECT COUNT(*) FROM discord_application_drafts WHERE guild_id=12") == 0
    finally:
        draft.release()
        await foreign.discard()


@pytest.mark.asyncio
async def test_expiry_and_atomic_one_owner_draft_consumption(tmp_path) -> None:
    database = Database(tmp_path / "drafts.db")
    await database.initialize()
    cipher = PersonalDataCipher(Fernet.generate_key())
    now = 1000
    store = ApplicationDraftStore(database, cipher, clock=lambda: now)
    service = ApplicationService(
        database, cipher, OutboxService(database), clock=lambda: datetime.fromtimestamp(now, UTC),
    )
    expired = await store.open(12, 55, ttl=900)
    now += 900
    assert await store.resume(12, 55, draft_id=expired.draft_id) is None
    with pytest.raises(ActiveApplicationError, match="draft expired"):
        await service.submit(55, {"game_nickname": "Candidate"}, discord_draft_guild_id=12, discord_draft_id=expired.draft_id)
    assert await database.fetchval("SELECT COUNT(*) FROM outbox") == 0
    await store.purge_expired()
    current = await store.open(12, 55, ttl=900)
    assert current.draft_id != expired.draft_id
    with pytest.raises(DraftStorageError):
        await store.save(expired, {"invalid": "stale write"})
    other = await store.open(12, 69, ttl=900)
    with pytest.raises(ActiveApplicationError):
        await service.submit(55, {"game_nickname": "Candidate"}, discord_draft_guild_id=12, discord_draft_id=other.draft_id)
    assert await database.fetchval("SELECT COUNT(*) FROM applications") == 0
    first, second = await asyncio.gather(*(
        service.submit(55, {"game_nickname": "Candidate"}, discord_draft_guild_id=12, discord_draft_id=current.draft_id)
        for _ in range(2)
    ))
    assert first.application_id == second.application_id
    now += 900
    replayed = await service.submit(55, {"game_nickname": "Candidate"}, discord_draft_guild_id=12, discord_draft_id=current.draft_id)
    assert replayed.application_id == first.application_id
    assert await database.fetchval("SELECT COUNT(*) FROM applications") == 1
    assert await database.fetchval("SELECT COUNT(*) FROM application_discord_submissions") == 1
    assert await database.fetchval("SELECT COUNT(*) FROM outbox WHERE topic='application.submitted'") == 1
    assert await database.fetchval("SELECT COUNT(*) FROM discord_application_drafts WHERE owner_id=55") == 0
    assert await database.fetchval("SELECT COUNT(*) FROM discord_application_drafts WHERE owner_id=69") == 1


async def test_discord_submit_recovers_an_exact_receipt_after_reopening_sqlite(tmp_path, monkeypatch) -> None:
    database = Database(tmp_path / "drafts.db")
    await database.initialize()
    cipher = PersonalDataCipher(Fernet.generate_key())
    store = ApplicationDraftStore(database, cipher)
    draft = await store.open(12, 55, ttl=900)
    service = ApplicationService(database, cipher, OutboxService(database))
    personal = {"game_nickname": "Candidate", "note": "private form content"}
    submission_key = {"discord_draft_guild_id": 12, "discord_draft_id": draft.draft_id}

    def lose_response(_row, *, include_personal):
        raise TimeoutError("submission response did not arrive")

    with monkeypatch.context() as failure:
        failure.setattr(service, "_record_from_row", lose_response)
        with pytest.raises(TimeoutError, match="submission response did not arrive"):
            await service.submit(55, personal, **submission_key)

    database = Database(database.path)
    await database.initialize()
    service = ApplicationService(database, cipher, OutboxService(database))
    receipt = await service.get_discord_submission(12, 55, draft.draft_id)
    assert receipt is not None and receipt.personal_data is None
    assert await service.get_discord_submission(13, 55, draft.draft_id) is None
    assert await service.get_discord_submission(12, 69, draft.draft_id) is None
    replayed = await service.submit(55, personal, **submission_key)
    assert replayed.application_id == receipt.application_id and replayed.personal_data == personal

    await service.transition(receipt.application_id, "withdrawn", actor_user_id=55)
    next_draft = await ApplicationDraftStore(database, cipher).open(12, 55, ttl=900)
    later = await service.submit(
        55, {"game_nickname": "Candidate again"}, discord_draft_guild_id=12, discord_draft_id=next_draft.draft_id,
    )
    historic = await service.get_discord_submission(12, 55, draft.draft_id)
    assert historic is not None and historic.application_id == receipt.application_id and historic.status == "withdrawn"
    assert later.application_id != historic.application_id
    assert await database.fetchval("SELECT COUNT(*) FROM outbox WHERE topic='application.submitted'") == 2


async def test_discord_submit_keeps_original_draft_when_receipt_write_fails(tmp_path) -> None:
    database = Database(tmp_path / "drafts.db")
    await database.initialize()
    cipher = PersonalDataCipher(Fernet.generate_key())
    drafts = ApplicationDraftStore(database, cipher)
    draft = await drafts.open(12, 55, ttl=900)
    await drafts.save(draft, {"fields": {"character_name": "Candidate Example"}}, attachment=b"screen data")
    service = ApplicationService(database, cipher, OutboxService(database))
    await database.execute("""
        CREATE TRIGGER reject_test_receipt BEFORE INSERT ON application_discord_submissions
        BEGIN SELECT RAISE(ABORT, 'test receipt write failure'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="test receipt write failure"):
        await service.submit(
            55, {"game_nickname": "Candidate"}, discord_draft_guild_id=12, discord_draft_id=draft.draft_id,
        )
    assert await drafts.read_attachment(draft) == b"screen data"
    assert await database.fetchval("SELECT COUNT(*) FROM applications") == 0
    assert await database.fetchval("SELECT COUNT(*) FROM outbox") == 0
    assert await service.get_discord_submission(12, 55, draft.draft_id) is None


def _not_found_interaction(code: int = 10062) -> discord.NotFound:
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"code": code})


@pytest.mark.parametrize("discord_error_code", [10062, 10008])
async def test_main_modal_preserves_answers_only_for_expired_interaction_ack(tmp_path, discord_error_code: int) -> None:
    database = Database(tmp_path / "draft-ack.db")
    await database.initialize()
    store = ApplicationDraftStore(database, PersonalDataCipher(Fernet.generate_key()))
    draft = await _open(store)
    original_id = draft.draft_id
    interaction = _interaction()
    interaction.id = 1000
    interaction.response.defer.side_effect = _not_found_interaction(discord_error_code)
    try:
        modal = ui.GODApplicationMainModal(draft)
        modal.character_first_name._value = "Иван"
        modal.character_surname._value = "Петров"
        modal.static_id._value = "42"
        modal.age._value = "20"
        modal.source._values = [modal.SOURCES[0]]
        if discord_error_code == 10062:
            await modal.on_submit(interaction)
            assert draft.data.main_complete
        else:
            with pytest.raises(discord.NotFound):
                await modal.on_submit(interaction)
            assert not draft.data.main_complete
        interaction.response.defer.assert_awaited_once()
        interaction.response.send_message.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()
        interaction.edit_original_response.assert_not_awaited()
    finally:
        draft.release()

    reopened = await _open(store)
    try:
        assert reopened.draft_id == original_id
        if discord_error_code == 10062:
            assert reopened.data.character_name == "Иван Петров"
            assert reopened.data.static_id == "42"
            assert reopened.data.main_complete
        else:
            assert not reopened.data.main_complete
    finally:
        reopened.release()


async def test_slow_expired_ack_cannot_overwrite_newer_or_discarded_draft(tmp_path) -> None:
    database = Database(tmp_path / "draft-ack-order.db")
    await database.initialize()
    store = ApplicationDraftStore(database, PersonalDataCipher(Fernet.generate_key()))
    draft = await _open(store)
    defer_pending = asyncio.Event()
    resume_defer = asyncio.Event()

    async def expire_after_new_edit(**_kwargs):
        defer_pending.set()
        await resume_defer.wait()
        raise _not_found_interaction()

    old_interaction = _interaction()
    old_interaction.id = 1000
    old_interaction.response.defer.side_effect = expire_after_new_edit
    newer_interaction = _interaction()
    newer_interaction.id = 1001
    old = asyncio.create_task(draft.save_form(old_interaction, "questions", values={"family_games": "Старый ответ"}))
    try:
        await defer_pending.wait()
        await draft.save_form(newer_interaction, "questions", values={"family_games": "Новый ответ"})
        resume_defer.set()
        await old
        saved = await store.resume(12, 55, draft_id=draft.draft_id)
        assert saved is not None
        assert saved.state["fields"]["family_games"] == "Новый ответ"
        old_interaction.edit_original_response.assert_not_awaited()

        await draft.discard()
        replacement = await _open(store)
        try:
            with pytest.raises(discord.NotFound):
                await draft.save_form(old_interaction, "questions", values={"family_games": "Старый ответ"})
            assert replacement.draft_id != draft.draft_id
            assert not replacement.data.family_games
        finally:
            replacement.release()
    finally:
        resume_defer.set()
        await asyncio.gather(old, return_exceptions=True)
        draft.release()


async def test_open_recovers_existing_draft_while_another_writer_holds_sqlite(tmp_path) -> None:
    database = Database(tmp_path / "draft-existing-under-lock.db", busy_timeout_ms=50)
    await database.initialize()
    store = ApplicationDraftStore(database, PersonalDataCipher(Fernet.generate_key()))
    original = await store.open(12, 55, ttl=900)
    await store.save(original, {"fields": {"static_id": "42"}})

    async with database.transaction() as writer:
        await writer.execute("UPDATE discord_application_drafts SET expires_at = expires_at + 1 WHERE owner_id = 55")
        reopened = await store.open(12, 55, ttl=900)
        assert reopened.draft_id == original.draft_id
        assert reopened.state["fields"]["static_id"] == "42"
        assert reopened.expires_at == original.expires_at

    counts = await database.fetchval("SELECT count(*) FROM application_draft_starts WHERE guild_id=12")
    assert counts == 1


async def test_concurrent_new_draft_opens_create_one_draft_and_start_record(tmp_path) -> None:
    database = Database(tmp_path / "draft-open-concurrent.db")
    await database.initialize()
    store = ApplicationDraftStore(database, PersonalDataCipher(Fernet.generate_key()))
    opened = await asyncio.gather(*(store.open(12, 55, ttl=900) for _ in range(5)))
    assert len({record.draft_id for record in opened}) == 1
    counts = await database.fetchval("SELECT count(*) FROM application_draft_starts WHERE guild_id=12")
    assert counts == 1


async def test_late_successful_ack_cannot_replace_newer_expired_ack_answers(tmp_path) -> None:
    database = Database(tmp_path / "draft-ack-reordered.db")
    await database.initialize()
    store = ApplicationDraftStore(database, PersonalDataCipher(Fernet.generate_key()))
    draft = await _open(store)
    defer_pending = asyncio.Event()
    resume_defer = asyncio.Event()

    async def acknowledge_after_new_edit(**_kwargs):
        defer_pending.set()
        await resume_defer.wait()

    old_interaction = _interaction()
    old_interaction.id = 1000
    old_interaction.response.defer.side_effect = acknowledge_after_new_edit
    newer_interaction = _interaction()
    newer_interaction.id = 1001
    newer_interaction.response.defer.side_effect = _not_found_interaction()
    old = asyncio.create_task(draft.save_form(old_interaction, "questions", values={"family_games": "Старый ответ"}))
    try:
        await defer_pending.wait()
        await draft.save_form(newer_interaction, "questions", values={"family_games": "Новый ответ"})
        resume_defer.set()
        await old
        saved = await store.resume(12, 55, draft_id=draft.draft_id)
        assert saved is not None
        assert saved.state["fields"]["family_games"] == "Новый ответ"
        assert draft.data.family_games == "Новый ответ"
        old_interaction.edit_original_response.assert_awaited_once()
        newer_interaction.edit_original_response.assert_not_awaited()
    finally:
        resume_defer.set()
        await asyncio.gather(old, return_exceptions=True)
        draft.release()
