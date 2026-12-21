"""Exercise discord.py components locally. No gateway, credentials or live database."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from cryptography.fernet import Fernet

from god_dynasty import family_leave_discord as leave
from god_dynasty.admission_panel import button_ids
from god_dynasty.db import Database
from god_dynasty.family_leave import LeaveError, LeaveStore


NOW = int(datetime(2032, 12, 31, 23, 45, tzinfo=leave._MSK).timestamp())


@pytest.fixture
async def cog(monkeypatch, tmp_path):
    monkeypatch.setattr(leave, "time", SimpleNamespace(time=lambda: NOW))
    settings = SimpleNamespace(guild_id=10, member_role_id=20, discord_enabled=True, shadow_mode=False,
                               public_base_url="https://god.example")
    guild = SimpleNamespace(id=10, unavailable=False)
    member = SimpleNamespace(id=30, guild=guild, roles=[SimpleNamespace(id=20)], pending=False, bot=False,
                             create_dm=AsyncMock())
    guild.fetch_member = AsyncMock(return_value=member)
    bot = MagicMock()
    bot.get_guild.return_value = guild
    bot._find_marker_message = AsyncMock(return_value=None)
    store = AsyncMock(spec=LeaveStore)
    store.database = Database(tmp_path / "leave-access.sqlite")
    await store.database.initialize()
    store.is_notification_current.return_value = True
    result = leave.LeaveCog(bot, store, settings, 40)
    bot.get_cog.return_value = result
    return result


def interaction(cog, *, owner=30, channel=40, guild=None):
    return SimpleNamespace(
        user=SimpleNamespace(id=owner, bot=False), guild=guild or cog.bot.get_guild(10),
        channel_id=channel, client=cog.bot, message=SimpleNamespace(flags=discord.MessageFlags(ephemeral=True)),
        response=AsyncMock(), edit_original_response=AsyncMock(), data={},
    )


async def click(cog, view, item, *, value=None, **options):
    event = interaction(cog, **options)
    if value is not None:
        event.data = {"values": [value]}
    await view._scheduled_task(item, event)
    return event


async def open_panel(cog, action):
    item = next(button for button in cog.panel.walk_children() if getattr(button, "custom_id", None) == action)
    event = await click(cog, cog.panel, item)
    event.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    return event.edit_original_response.await_args.kwargs


def row(**changes):
    return dict(dict(id="test", revision=3, user_id="30", starts_at=NOW, ends_at=NOW + 1200, kind="leave",
                     status="approved", reason="@everyone PRIVATE", comment="PRIVATE"), **changes)


@pytest.mark.asyncio
async def test_panel_is_one_persistent_card_with_optional_attachment_and_safe_link(cog):
    view = leave.leave_panel(art_name="leave.gif", site="https://god.example/")
    assert view.is_persistent()
    card, = view.to_components()
    assert card["type"] == 17
    assert card["components"][0]["items"][0]["media"]["url"] == "attachment://leave.gif"
    assert button_ids([card]) == button_ids(cog.panel.to_components()) == [leave.AFK, leave.LEAVE, leave.STATUS]
    assert card["components"][-1]["components"][-1]["url"] == "https://god.example/dashboard/leave"
    buttons = [item for item in view.walk_children() if isinstance(item, discord.ui.Button)]
    assert len(buttons) == 4 and len(list(view.walk_children())) <= 40 and view.content_length() <= 4000
    assert all(len(item.label) <= 80 and len(item.custom_id or "") <= 100 for item in buttons)
    text = "\n".join(item["content"] for item in card["components"] if item["type"] == 10)
    assert "Играть можно" in text and "Вход в игру не завершает отпуск" in text
    assert "добровольное" in text and "до объявления" in text and "одобрен и действует" in text
    assert "15 июня в 00:00" in text and "лидер или заместитель" in text
    fallback = leave.leave_panel(art_name=None, site="http://invalid.test").to_components()
    assert "attachment://" not in str(fallback) and "invalid.test" not in str(fallback)
    cog.notifications.start = MagicMock()
    cog.review_notifications.start = MagicMock()
    await cog.cog_load()
    cog.bot.add_view.assert_called_once_with(cog.panel)
    cog.notifications.start.assert_called_once()
    cog.review_notifications.start.assert_called_once()
    await cog.cog_unload()


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["discord_enabled", "shadow_mode"])
async def test_disabled_starts_nothing(cog, flag):
    setattr(cog.settings, flag, flag == "shadow_mode")
    cog.notifications.start = MagicMock()
    cog.review_notifications.start = MagicMock()
    await cog.cog_load()
    await cog.deliver_pending()
    await cog.deliver_pending(review=True)
    cog.notifications.start.assert_not_called()
    cog.review_notifications.start.assert_not_called()
    cog.bot.add_view.assert_not_called()
    cog.store.claim_notifications.assert_not_awaited()
    await cog.open(interaction(cog), leave.STATUS)
    cog.store.list_for.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_guild_channel_and_fresh_role_at_confirmation(cog):
    guild = cog.bot.get_guild(10)
    view = (await open_panel(cog, leave.AFK))["view"]
    assert [x.value for x in view.duration.options] == ["15", "30", "40", "60", "90", "120", "180"]
    selection = await click(cog, view, view.duration, value="40")
    confirm = selection.edit_original_response.await_args.kwargs["view"]
    cog.store.submit.assert_not_awaited()
    for bad in [dict(owner=31), dict(channel=41), dict(guild=SimpleNamespace(id=11))]:
        refused = await click(cog, confirm, confirm.confirm, **bad)
        assert refused.response.send_message.await_args.kwargs["ephemeral"]
        refused.edit_original_response.assert_not_awaited()
    guild.fetch_member.return_value.roles.clear()
    rejected = await click(cog, confirm, confirm.confirm)
    assert "FQ" in rejected.edit_original_response.await_args.kwargs["content"]
    cog.store.submit.assert_not_awaited()
    assert guild.fetch_member.await_count == 3


@pytest.mark.asyncio
async def test_afk_starts_on_confirm_once_even_on_double_click(cog, monkeypatch):
    view = (await open_panel(cog, leave.AFK))["view"]
    event = await click(cog, view, view.duration, value="40")
    assert "01.01.2033 в 00:25 МСК" in event.edit_original_response.await_args.kwargs["content"]
    confirm = event.edit_original_response.await_args.kwargs["view"]
    monkeypatch.setattr(leave.time, "time", lambda: NOW + 25)
    results = await asyncio.gather(*(click(cog, confirm, confirm.confirm) for _ in range(2)))
    cog.store.submit.assert_awaited_once_with(30, starts_at=NOW + 25, ends_at=NOW + 25 + 2400,
                                             reason="", availability="away", kind="afk")
    reply, = [event.edit_original_response.await_args.kwargs for event in results if event.edit_original_response.await_count]
    assert "01.01.2033 в 00:25:25 МСК" in reply["content"]


@pytest.mark.asyncio
async def test_abort_consumes_confirmation_and_overlap_is_not_retried(cog):
    view = (await open_panel(cog, leave.AFK))["view"]
    event = await click(cog, view, view.duration, value="15")
    confirm = event.edit_original_response.await_args.kwargs["view"]
    await click(cog, confirm, confirm.cancel)
    await click(cog, confirm, confirm.confirm)
    cog.store.submit.assert_not_awaited()
    event = await click(cog, view, view.duration, value="15")
    confirm = event.edit_original_response.await_args.kwargs["view"]
    cog.store.submit.side_effect = LeaveError("Период пересекается с другой заявкой.", "overlap")
    result = await click(cog, confirm, confirm.confirm)
    assert "пересекается" in result.edit_original_response.await_args.kwargs["content"]
    assert isinstance(result.edit_original_response.await_args.kwargs["view"], leave._Away)
    cog.store.submit.assert_awaited_once()


@pytest.mark.parametrize("first,last", [
    ("30.12.2032", ""), ("31.12.2032", "30.12.2032"), ("31.12.2032", "31.12.2032 23:44"),
    ("31.02.2033", ""), ("01.01.2033 15:00", "01.01.2033 15:00"), ("01.01.2033", "31.12.9999"),
])
def test_reject_bad_dates(first, last):
    with pytest.raises(LeaveError):
        leave._dates(first, last, NOW)


@pytest.mark.asyncio
async def test_date_error_keeps_draft_only_for_the_owner(cog):
    choice = (await open_panel(cog, leave.LEAVE))["view"]
    event = await click(cog, choice, choice.manual)
    modal = event.response.send_modal.await_args.args[0]
    data = modal.to_components()
    data[0]["component"]["value"] = "31.02.2033"
    data[1]["component"]["value"] = ""
    data[2]["component"]["value"] = "PRIVATE"
    event = interaction(cog)
    await modal._scheduled_task(event, data, {})
    reply = event.edit_original_response.await_args.kwargs
    assert "Проверь даты" in reply["content"] and "PRIVATE" not in reply["content"]
    view = reply["view"]
    foreign = await click(cog, view, view.manual, owner=31)
    foreign.response.send_modal.assert_not_awaited()
    owner = await click(cog, view, view.manual)
    again = owner.response.send_modal.await_args.args[0]
    assert again.reason.default == "PRIVATE" and again.first.default == "31.02.2033"
    assert not hasattr(again, "availability")
    cog.store.submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("manual,first,last,start_offset,end_offset", [
    (False, "31.12.2032", "01.01.2033", -85500, 87300),
    (False, "01.01.2033", "open", 900, None),
    (True, "01.01.2033 01:15", "01.01.2033 05:00", 5400, 18900),
    (True, "31.12.2032", "", -85500, None),
])
async def test_leave_modal_and_confirmation(cog, manual, first, last, start_offset, end_offset):
    choice = (await open_panel(cog, leave.LEAVE))["view"]
    event = await click(cog, choice, choice.manual if manual else choice.quick)
    modal = event.response.send_modal.await_args.args[0]
    components = modal.to_components()
    assert len(components) == 3 and len(modal.title) <= 45 and len(modal.custom_id) <= 100
    assert "доступност" not in str(components) and "капты" not in str(components)
    for label in components:
        assert len(label["label"]) <= 45 and len(label.get("description", "")) <= 100
        child = label["component"]
        assert len(child["custom_id"]) <= 100 and len(child.get("placeholder", "")) <= 100
        assert child.get("max_length", 0) <= 4000 and len(child.get("options", [])) <= 25
        assert all(len(item["label"]) <= 100 and len(item["value"]) <= 100 for item in child.get("options", []))
    if not manual:
        assert len(components[1]["component"]["options"]) == 25
    data = []
    for field, value in zip(components, [first, last, "PRIVATE @everyone"], strict=True):
        child = field["component"]
        child.update({"values": [value]} if child["type"] == 3 else {"value": value})
        data.append(field)
    event = interaction(cog)
    await modal._scheduled_task(event, data, {})
    draft = event.edit_original_response.await_args.kwargs
    assert "МСК" in draft["content"] and "PRIVATE" not in draft["content"]
    assert "лидер или заместитель" in draft["content"] and len(draft["content"]) <= 2000
    if last == "01.01.2033":
        assert "01.01.2033 включительно" in draft["content"]
        assert "02.01.2033 в 00:00 МСК" in draft["content"]
    elif last.endswith("05:00"):
        assert "01.01.2033 в 05:00 МСК" in draft["content"]
    if end_offset is None:
        assert "без даты окончания" in draft["content"]
    cog.store.submit.assert_not_awaited()
    confirm = draft["view"]
    result = await click(cog, confirm, confirm.confirm)
    assert not result.edit_original_response.await_args.kwargs["allowed_mentions"].to_dict()["parse"]
    reply = result.edit_original_response.await_args.kwargs["content"]
    assert len(reply) <= 2000 and "Вход в игру не завершает отпуск" in reply and "PRIVATE" not in reply
    assert leave._period(confirm.request) in reply
    cog.store.submit.assert_awaited_once_with(
        30, starts_at=NOW + start_offset, ends_at=NOW + end_offset if end_offset else None,
        reason="PRIVATE @everyone", availability="away",
    )


@pytest.mark.asyncio
async def test_edit_before_submission_and_after_overlap_keeps_manual_draft(cog):
    choice = (await open_panel(cog, leave.LEAVE))["view"]
    for attempt in range(2):
        event = await click(cog, choice, choice.manual)
        modal = event.response.send_modal.await_args.args[0]
        fields = modal.to_components()
        for field, value in zip(fields, ["01.01.2033 11:30", "02.01.2033 12:45", "PRIVATE"], strict=True):
            field["component"]["value"] = value
        interaction_event = interaction(cog)
        await modal._scheduled_task(interaction_event, fields, {})
        confirm = interaction_event.edit_original_response.await_args.kwargs["view"]
        if attempt:
            cog.store.submit.side_effect = LeaveError("Период пересекается.", "overlap")
            back = await click(cog, confirm, confirm.confirm)
        else:
            back = await click(cog, confirm, confirm.cancel)
            cog.store.submit.assert_not_awaited()
        choice = back.edit_original_response.await_args.kwargs["view"]
        assert choice.draft == {"first": "01.01.2033 11:30", "last": "02.01.2033 12:45", "reason": "PRIVATE"}
        assert "PRIVATE" not in back.edit_original_response.await_args.kwargs["content"]


@pytest.mark.asyncio
async def test_approved_status_shows_return_and_never_legacy_availability(cog):
    cog.store.list_for.return_value = [row(ends_at=NOW + 900, availability="capt")]
    content = (await open_panel(cog, leave.STATUS))["content"]
    assert "01.01.2033 в 00:00 МСК" in content and "Вход в игру не завершает отпуск" in content
    assert "капты" not in content and "PRIVATE" not in content
    cog.store.list_for.return_value = [row(ends_at=None, availability="away")]
    content = (await open_panel(cog, leave.STATUS))["content"]
    assert "бессрочно" in content and "14 дней" in content and "Меня не будет в игре" not in content


@pytest.mark.asyncio
@pytest.mark.parametrize("status,start,action,final", [
    ("pending", NOW, "Отменить заявку", "cancelled"),
    ("approved", NOW + 5, "Отменить заявку", "cancelled"),
    ("approved", NOW, "Я вернулся", "finished"),
])
async def test_status_and_finish_only_current_owned_revision(cog, status, start, action, final):
    cog.store.list_for.return_value = [
        row(id="foreign", user_id="31"), row(id="old", status="declined"),
        row(starts_at=start, status=status, dm_status="blocked"),
    ]
    cog.store.finish.return_value = row(status=final)
    state = await open_panel(cog, leave.STATUS)
    cog.store.list_for.assert_awaited_once_with(30, mine=True)
    assert "PRIVATE" not in state["content"] and "1 из 2" in state["content"] and "ЛС" in state["content"]
    view = state["view"]
    assert view.finish.label == action
    event = await click(cog, view, view.finish)
    confirm = event.edit_original_response.await_args.kwargs["view"]
    cog.store.finish.assert_not_awaited()
    await click(cog, confirm, confirm.confirm)
    cog.store.finish.assert_awaited_once_with(30, "test", revision=3)


def notice(cog, **changes):
    item = row(notice_type="decision", notice_id="notice", token="claim", attempts=1)
    item.update(changes)
    cog.store.claim_notifications.return_value = [item]
    member = cog.bot.get_guild(10).fetch_member.return_value
    channel = SimpleNamespace(send=AsyncMock())
    member.create_dm.return_value = channel
    return channel


async def _open_return(cog):
    await cog.store.database.execute(
        """INSERT INTO member_return_cases(guild_id,user_id,source_key,exit_kind,exit_at,requires_leadership)
           VALUES(10,30,'fixture','discord_departure',?,0)""", (NOW,),
    )


@pytest.mark.asyncio
async def test_open_return_denies_even_issued_confirmations_and_status(cog):
    away = (await open_panel(cog, leave.AFK))["view"]
    action = await click(cog, away, away.duration, value="15")
    apply = action.edit_original_response.await_args.kwargs["view"]
    cog.store.list_for.return_value = [row()]
    status = (await open_panel(cog, leave.STATUS))["view"]
    action = await click(cog, status, status.finish)
    finish = action.edit_original_response.await_args.kwargs["view"]
    await _open_return(cog)
    await click(cog, apply, apply.confirm)
    await click(cog, finish, finish.confirm)
    await open_panel(cog, leave.STATUS)
    cog.store.submit.assert_not_awaited()
    cog.store.finish.assert_not_awaited()
    assert cog.store.list_for.await_count == 1
    await cog.store.database.execute("UPDATE member_return_cases SET closed_at=?", (NOW + 1,))
    await open_panel(cog, leave.STATUS)
    assert cog.store.list_for.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("during_delivery", [False, True])
async def test_open_return_blocks_dm_before_and_during_delivery(cog, during_delivery):
    channel = notice(cog)
    member = cog.bot.get_guild(10).fetch_member.return_value
    if during_delivery:
        async def open_dm():
            await _open_return(cog)
            return channel

        member.create_dm.side_effect = open_dm
    else:
        await _open_return(cog)
    await cog.deliver_pending()
    if not during_delivery:
        member.create_dm.assert_not_awaited()
    channel.send.assert_not_awaited()
    cog.store.complete_notification.assert_awaited_once_with("notice", "claim", delivered=False, blocked=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,expected", [
    (dict(status="approved"), "одобрен"), (dict(status="declined"), "отклонена"),
    (dict(notice_type="reminder", ends_at=None), "14 дней"),
    (dict(notice_type="finish", status="finished", ended_at=NOW + 60), "Руководство завершило отпуск"),
    (dict(notice_type="finish", kind="afk", status="finished", ended_at=NOW + 60), "Руководство завершило АФК"),
])
async def test_dm_uses_only_status_and_stable_nonce(cog, changes, expected):
    channel = notice(cog, **changes)
    await cog.deliver_pending()
    supplied = channel.send.await_args.kwargs
    assert expected in str(supplied["embed"].to_dict())
    if changes.get("notice_type") == "finish":
        assert "Досрочный возврат" in supplied["embed"].description
        assert "23:46 МСК" in supplied["embed"].description
    assert "PRIVATE" not in str(supplied["embed"].to_dict())
    assert not supplied["allowed_mentions"].to_dict()["parse"]
    cog.store.complete_notification.assert_awaited_once_with("notice", "claim", delivered=True, blocked=False)
    retry = notice(cog, attempts=2, **changes)
    await cog.deliver_pending()
    cog.bot._find_marker_message.assert_awaited_once_with(
        retry, "god:leave:notice:notice", bot_authored=True, history_limit=None,
    )
    assert retry.send.await_args.kwargs["nonce"] == supplied["nonce"]
    cog.bot._find_marker_message.return_value = SimpleNamespace(id=65)
    await cog.deliver_pending()
    assert retry.send.await_count == 1
    assert cog.store.complete_notification.await_args.kwargs["delivered"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,blocked", [("closed", True), ("network", False), ("role", True)])
async def test_dm_failures_never_publish_or_change_a_decision(cog, failure, blocked):
    channel = notice(cog)
    if failure == "closed":
        channel.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"),
                                                    {"message": "Cannot DM", "code": 50007})
    elif failure == "network":
        channel.send.side_effect = TimeoutError()
    else:
        cog.bot.get_guild(10).fetch_member.return_value.roles.clear()
    await cog.deliver_pending()
    if failure == "role":
        channel.send.assert_not_awaited()
    cog.store.complete_notification.assert_awaited_once_with("notice", "claim", delivered=False, blocked=blocked)
    cog.store.finish.assert_not_awaited()
    cog.store.decide.assert_not_awaited()
    cog.bot.get_channel.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [[False], [True, False]])
async def test_cancelled_notice_is_neither_sent_nor_marked_blocked(cog, current):
    channel = notice(cog)
    cog.store.is_notification_current.side_effect = current
    await cog.deliver_pending()
    channel.send.assert_not_awaited()
    cog.store.complete_notification.assert_not_awaited()


@pytest.fixture
async def review_cog(cog):
    settings = cog.settings
    settings.leader_role_id, settings.deputy_role_id = 21, 22
    settings.superadmin_user_id, settings.superadmin_user_ids = 56, {56, 57}
    settings.pii_encryption_key, settings.timezone = Fernet.generate_key(), "Europe/Moscow"
    guild = cog.bot.get_guild(10)
    guild.chunked, guild.owner_id, guild.chunk = True, 57, AsyncMock()
    members = {}
    for uid, roles in {30: [20, 21], 51: [21, 22], 52: [22], 53: [21], 54: [22], 55: [21],
                       56: [], 57: [20, 23]}.items():
        channel = MagicMock(spec=discord.DMChannel)
        channel.send, channel.recipients = AsyncMock(), [SimpleNamespace(id=uid)]
        members[uid] = SimpleNamespace(
            id=uid, guild=guild, roles=[SimpleNamespace(id=rid) for rid in roles],
            bot=uid == 54, pending=uid == 55, create_dm=AsyncMock(return_value=channel),
        )
    guild.get_role = lambda rid: SimpleNamespace(
        members=[member for member in members.values() if any(r.id == rid for r in member.roles)],
    )
    guild.fetch_member.side_effect = members.__getitem__
    db = cog.store.database
    await db.execute(
        """INSERT INTO member_identities(guild_id,user_id,static_id,display_name,proof,revision,changed_at)
           VALUES (10,30,'991234','PRIVATE NAME','roster',1,?)""", (NOW,),
    )
    cog.store = LeaveStore(db, settings, clock=lambda: leave.time.time())
    item = await cog.store.submit(30, starts_at=NOW, ends_at=None, reason="PRIVATE REASON", availability="away")
    return cog, members, item


async def test_review_only_exact_live_recipients_private_link_and_isolated_failure(review_cog, caplog):
    cog, members, item = review_cog
    blocked = members[53].create_dm.return_value
    blocked.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"),
                                                 {"message": "PRIVATE ERROR", "code": 50007})
    await cog.deliver_pending(review=True)
    await cog.deliver_pending(review=True)
    for uid in (30, 54, 55, 57):
        members[uid].create_dm.assert_not_awaited()
    for uid in (51, 52, 53, 56):
        send = members[uid].create_dm.return_value.send
        send.assert_awaited_once()
        data = send.await_args.kwargs
        assert not data["allowed_mentions"].to_dict()["parse"]
        embed = data["embed"].to_dict()
        assert embed["title"] == "Новая заявка на отпуск"
        button, = data["view"].children
        assert button.url == "https://god.example/dashboard/leave?tab=review&request=" + item["id"]
        assert "PRIVATE" not in repr(embed) + caplog.text and "991234" not in repr(embed)
    assert dict(await cog.store.database.fetchall(
        "SELECT recipient_id,state FROM family_leave_review_notifications",
    )) == {51: "sent", 52: "sent", 53: "blocked", 56: "sent"}
    assert (await cog.store.list_for(30, mine=True))[0]["dm_status"] is None
    cog.bot.get_channel.assert_not_called()


async def test_reviewer_retry_checks_marker_without_resending_to_other_recipients(review_cog, monkeypatch, caplog):
    cog, members, _ = review_cog
    channel = members[51].create_dm.return_value
    channel.send.side_effect = TimeoutError("PRIVATE")
    members[52].create_dm.return_value.send.side_effect = OSError("PRIVATE")
    await cog.deliver_pending(review=True)
    nonce = members[52].create_dm.return_value.send.await_args.kwargs["nonce"]
    members[52].create_dm.return_value.send.side_effect = None
    cog.bot._find_marker_message.side_effect = lambda dm, *a, **kw: "PRIVATE DM" if dm is channel else None
    monkeypatch.setattr(leave.time, "time", lambda: NOW + 60)
    await cog.deliver_pending(review=True)
    assert cog.bot._find_marker_message.await_count == 2
    assert all(call.kwargs == {"bot_authored": True, "history_limit": None, "after": datetime.fromtimestamp(NOW - 60, UTC)}
               for call in cog.bot._find_marker_message.await_args_list)
    assert "PRIVATE" not in caplog.text
    assert members[52].create_dm.return_value.send.await_count == 2
    assert members[52].create_dm.return_value.send.await_args.kwargs["nonce"] == nonce
    for uid in (51, 53, 56):
        members[uid].create_dm.return_value.send.assert_awaited_once()
    assert await cog.store.database.fetchval(
        "SELECT count(*) FROM family_leave_review_notifications WHERE state='sent'",
    ) == 4


async def test_review_waits_for_roster_and_rechecks_role_and_dm_after_open(review_cog, caplog):
    cog, members, _ = review_cog
    guild = cog.bot.get_guild(10)
    guild.chunked, guild.chunk.side_effect = False, TimeoutError("PRIVATE")
    await cog.deliver_pending(review=True)
    assert await cog.store.needs_review_recipients()
    assert "PRIVATE" not in caplog.text
    guild.chunked = True
    await cog._plan_reviews(guild)
    members[51].roles.clear()
    members[52].create_dm.return_value.recipients = [SimpleNamespace(id=57)]
    members[53].create_dm.return_value.recipients.append(SimpleNamespace(id=57))
    owner = members[56]
    async def lose_access():
        owner.pending = True
        return owner.create_dm.return_value

    owner.create_dm.side_effect = lose_access
    await cog.deliver_pending(review=True)
    members[51].create_dm.assert_not_awaited()
    for uid in (52, 53, 56):
        members[uid].create_dm.return_value.send.assert_not_awaited()


async def test_leave_decision_refreshes_missing_dm_and_delivers_once(review_cog, monkeypatch):
    cog, members, item = review_cog
    await cog.store.decide(51, item["id"], revision=1, approve=True)
    owner = members[30]
    stale = owner.create_dm.return_value
    owner.dm_channel, stale.recipient, stale._state = stale, owner, MagicMock()
    stale.send.side_effect = discord.NotFound(
        SimpleNamespace(status=404, reason="Unknown Channel"), {"code": 10003},
    )
    await cog.deliver_pending()
    stale._state._remove_private_channel.assert_called_once_with(stale)
    assert (await cog.store.list_for(30, mine=True))[0]["dm_status"] == "pending"
    replacement = SimpleNamespace(send=AsyncMock())
    owner.create_dm.return_value = replacement
    monkeypatch.setattr(leave.time, "time", lambda: NOW + 60)
    await cog.deliver_pending()
    await cog.deliver_pending()
    replacement.send.assert_awaited_once()
    assert replacement.send.await_args.kwargs["nonce"] == stale.send.await_args.kwargs["nonce"]
    assert (await cog.store.list_for(30, mine=True))[0]["dm_status"] == "sent"


async def test_review_decision_during_discord_lookup_cancels_delivery(review_cog):
    cog, members, item = review_cog
    await cog.store.plan_review_notifications({51})

    async def decide():
        await cog.store.decide(52, item["id"], revision=1, approve=True)
        return members[51].create_dm.return_value

    members[51].create_dm.side_effect = decide
    await cog.deliver_pending(review=True)
    members[51].create_dm.return_value.send.assert_not_awaited()
    await cog.deliver_pending()
    members[30].create_dm.return_value.send.assert_awaited_once()


async def test_review_unexpected_recipient_error_is_private_and_does_not_stop_the_loop(review_cog, caplog):
    cog, members, _ = review_cog
    cog.settings.public_base_url = "http://invalid.test"
    members[51].create_dm.side_effect = RuntimeError("PRIVATE")
    await cog.review_notifications()
    members[52].create_dm.return_value.send.assert_awaited_once()
    assert members[52].create_dm.return_value.send.await_args.kwargs["view"] is None
    assert "PRIVATE" not in caplog.text
    assert await cog.store.database.fetchval(
        "SELECT state FROM family_leave_review_notifications WHERE recipient_id=51",
    ) == "pending"


@pytest.mark.asyncio
async def test_leave_to_return_with_real_temporary_queue(cog, tmp_path, monkeypatch):
    channel = notice(cog)
    db = Database(tmp_path / "leave-panel.sqlite")
    await db.initialize()
    await db.execute(
        """INSERT INTO member_identities(guild_id,user_id,static_id,display_name,proof,revision,changed_at)
           VALUES (10,30,'9001','Тест','roster',1,?)""", (NOW,),
    )
    cog.settings.pii_encryption_key = Fernet.generate_key()
    cog.settings.timezone = "Europe/Moscow"
    cog.store = LeaveStore(db, cog.settings, clock=lambda: leave.time.time())
    choice = (await open_panel(cog, leave.LEAVE))["view"]
    event = await click(cog, choice, choice.quick)
    modal = event.response.send_modal.await_args.args[0]
    fields = modal.to_components()
    fields[0]["component"]["values"] = ["31.12.2032"]
    fields[1]["component"]["values"] = ["open"]
    fields[2]["component"]["value"] = "PRIVATE"
    event = interaction(cog)
    await modal._scheduled_task(event, fields, {})
    confirm = event.edit_original_response.await_args.kwargs["view"]
    await click(cog, confirm, confirm.confirm)
    pending, = await cog.store.list_for(30, mine=True)
    assert pending["status"] == "pending" and pending["ends_at"] is None
    assert await db.fetchval(
        "SELECT request_id FROM family_leave_review_notifications WHERE recipient_id=0",
    ) == pending["id"]
    await cog.store.decide(51, pending["id"], revision=pending["revision"], approve=True)
    await cog.deliver_pending()
    await cog.deliver_pending()
    channel.send.assert_awaited_once()
    assert "одобрен" in channel.send.await_args.kwargs["embed"].title
    monkeypatch.setattr(leave.time, "time", lambda: NOW + 14 * 86400)
    await cog.deliver_pending()
    assert channel.send.await_count == 2
    assert "14 дней" in channel.send.await_args.kwargs["embed"].description
    status = (await open_panel(cog, leave.STATUS))["view"]
    finish = (await click(cog, status, status.finish)).edit_original_response.await_args.kwargs["view"]
    await click(cog, finish, finish.confirm)
    monkeypatch.setattr(leave.time, "time", lambda: NOW + 28 * 86400)
    await cog.deliver_pending()
    assert channel.send.await_count == 2
    assert (await cog.store.list_for(30, mine=True))[0]["status"] == "finished"

async def test_site_notifications_do_not_need_a_discord_panel(cog):
    cog.channel_id = None
    cog.notifications.start = MagicMock()
    cog.review_notifications.start = MagicMock()
    await cog.cog_load()
    cog.bot.add_view.assert_not_called()
    cog.notifications.start.assert_called_once_with()
    cog.review_notifications.start.assert_called_once_with()
    assert not cog.enabled and cog.notifications_enabled
    await cog.cog_unload()
    assert not cog.notifications_enabled
