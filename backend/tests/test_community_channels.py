"""Synthetic Discord channels. No client, HTTP session or database is started."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from god_dynasty import admission_panel, bot, community_log, community_welcome, discord_access
from god_dynasty import capture_replay_discord as replays
from god_dynasty import capture_results_discord as results
from god_dynasty import family_report_discord as reports
from god_dynasty.community_channels import channel_pair, configured_name, optional_id


def test_optional_settings_and_pairing(monkeypatch):
    channel, other = "GOD_TEST_CHANNEL_ID", "GOD_TEST_CATEGORY_ID"
    monkeypatch.setenv(channel, "  ")
    monkeypatch.delenv(other, raising=False)
    assert channel_pair(channel, other) == (None, None)
    for invalid in ("0", "01", "-1", "４", "bad", str(2**63)):
        monkeypatch.setenv(channel, invalid)
        with pytest.raises(ValueError, match=channel):
            optional_id(channel)
    monkeypatch.setenv(channel, " 51 ")
    assert channel_pair(channel, other, optional_message=True) == (51, None)
    with pytest.raises(ValueError, match=other):
        channel_pair(channel, other)
    monkeypatch.setenv(other, "52")
    assert channel_pair(channel, other) == (51, 52)
    monkeypatch.delenv(channel)
    with pytest.raises(ValueError, match=channel):
        channel_pair(channel, other, optional_message=True)
    monkeypatch.setenv("GOD_TEST_NAME", " наши-панели ")
    assert configured_name("GOD_TEST_NAME", "default") == "наши-панели"


def _guild():
    return NS(id=91, default_role=discord.Object(91), me=discord.Object(92),
              get_role=discord.Object, channels=[], fetch_channel=AsyncMock())


def _channel(guild, key, channel_id):
    channel = Mock(spec=discord.TextChannel)
    channel.id, channel.guild, channel.type = channel_id, guild, discord.ChannelType.text
    channel.name = next(item.name for item in bot.APPROVED_CHANNELS if item.key == key)
    channel.overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
    channel.permissions_for.side_effect = lambda subject: discord.Permissions(
        view_channel=subject.id != guild.id, send_messages=subject.id == guild.me.id,
        read_message_history=True, embed_links=True, pin_messages=True,
    )
    guild.channels.append(channel)
    return channel


async def test_setup_checks_every_binding_before_writing(monkeypatch):
    guild = _guild()
    instance = object.__new__(bot.GodDynastyBot)
    instance.settings = NS(guild_id=guild.id, shadow_mode=False)
    instance.access = NS(member_role_id=93, recruiter_role_ids={94}, leadership_role_ids={95}, superadmin_user_ids={96})
    instance._ensure_system_panel = AsyncMock(return_value=True)
    ids = {item.key: None for item in bot.APPROVED_CHANNELS}
    monkeypatch.setattr(bot, "APPROVED_CHANNEL_IDS", ids)
    shop, status = _channel(guild, "shop", 51), _channel(guild, "status", 52)
    assert all(item.action == "skip" for item in await instance.run_bootstrap(guild, apply=True))
    ids.update(shop=51, status=52)
    assert not any(item.action == "conflict" for item in await instance.run_bootstrap(guild, apply=False))
    for field, value in (("id", 75), ("name", "unexpected"), ("guild", NS(id=99)), ("type", discord.ChannelType.voice)):
        with monkeypatch.context() as patch:
            patch.setattr(status, field, value)
            assert any(item.action == "conflict" for item in await instance.run_bootstrap(guild, apply=True))
    stranger = discord.Object(99)
    status.overwrites[stranger] = discord.PermissionOverwrite(view_channel=True)
    assert any(item.action == "conflict" for item in await instance.run_bootstrap(guild, apply=True))
    status.overwrites.pop(stranger)
    instance._ensure_system_panel.assert_not_awaited()
    await instance.run_bootstrap(guild, apply=True)
    assert [call.args[1] for call in instance._ensure_system_panel.await_args_list] == ["shop", "status"]
    shop.edit.assert_not_called()
    status.edit.assert_not_called()
    instance.settings.shadow_mode = True
    with pytest.raises(RuntimeError):
        await instance.run_bootstrap(guild, apply=True)


def test_absent_optional_roles_and_panels(monkeypatch):
    monkeypatch.setattr(discord_access, "KOLLER_ROLE_ID", None)
    settings = NS(member_role_id=11, staff_role_ids={12}, leadership_role_ids={13},
                  economy_admin_role_ids=set(), tech_support_agent_role_ids=set())
    assert discord_access.observed_site_roles(settings) == {11, 12, 13}
    monkeypatch.setattr(discord_access, "KOLLER_ROLE_ID", 14)
    assert discord_access.observed_site_roles(settings) == {11, 12, 13, 14}
    monkeypatch.setattr(admission_panel, "PANEL_ID", None)
    with pytest.raises(RuntimeError, match="not configured"):
        admission_panel.check_pin(NS(), 1, capture_access=False)
    assert community_welcome._visible_channel(NS(), None, NS()) is None


async def test_recruitment_requires_own_guild_and_configured_category(monkeypatch):
    guild = _guild()
    cog = object.__new__(reports.FamilyReportCog)
    cog.guild_id, cog.bot = guild.id, NS(settings=NS(guild_id=guild.id, shadow_mode=False))
    monkeypatch.setattr(reports, "_RECRUITER_NEWS_CHANNEL_ID", 56)
    monkeypatch.setattr(reports, "_RECRUITER_NEWS_CATEGORY_ID", None)
    assert await cog._recruiter_news_channel(guild) is None
    monkeypatch.setattr(reports, "_RECRUITER_NEWS_CATEGORY_ID", 57)
    cog.bot.settings.guild_id = 88
    assert await cog._recruiter_news_channel(guild) is None
    guild.fetch_channel.assert_not_awaited()
    cog.bot.settings.guild_id = guild.id
    guild.fetch_channel.return_value = _channel(guild, "shop", 56)
    guild.fetch_channel.return_value.category_id = 58
    assert await cog._recruiter_news_channel(guild) is None
    guild.fetch_channel.assert_awaited_once_with(56)


def test_uncategorized_capture_results_never_match(monkeypatch):
    guild = _guild()
    channel = _channel(guild, "status", 55)
    channel.category_id = None
    cog = NS(bot=NS(user=guild.me), settings=NS(guild_id=guild.id, shadow_mode=False, capture_results_channel_id=55))
    monkeypatch.setattr(results, "CAPTURE_RESULTS_CHANNEL_ID", 55)
    monkeypatch.setattr(results, "CAPTURE_RESULTS_CATEGORY_ID", None)
    with pytest.raises(results.CaptureResultsDestinationUnavailable, match="category"):
        results.CaptureResultsDiscord._private_channel(cog, guild, channel)


async def test_missing_replay_pin_does_not_create_a_replacement(monkeypatch):
    guild = _guild()
    channel = _channel(guild, "shop", 51)
    cog = object.__new__(replays.CaptureReplayDiscord)
    cog.guild_id, cog._panel_lock, cog.database = guild.id, asyncio.Lock(), NS(fetchval=AsyncMock(return_value=None))
    cog._trusted_channel = lambda target: target is channel
    monkeypatch.setattr(replays, "PANEL_CHANNEL_ID", channel.id)
    monkeypatch.setattr(replays, "PANEL_ID", 53)
    channel.fetch_message.side_effect = discord.NotFound(NS(status=404, reason="gone"), "gone")
    await cog.ensure_panel(channel)
    channel.fetch_message.assert_awaited_once_with(53)
    channel.send.assert_not_awaited()
    assert not cog.panel_embed().image.url


async def test_community_log_rechecks_readers_before_delivery():
    guild = _guild()
    channel = _channel(guild, "audit", 61)
    channel.permissions_for.side_effect = lambda subject: (
        discord.Permissions.all() if subject == guild.me else discord.Permissions.none()
    )
    channel.overwrites_for.side_effect = channel.overwrites.get
    channel.send.return_value = NS(id=62)
    guild.fetch_channel.return_value = channel
    log = community_log.CommunityLog(
        NS(), outbox=None, logo_url="https://example.test/logo", guild_id=guild.id,
        channel_id=channel.id, family_role_id=93, reader_ids={94},
    )
    payload = {"guild_id": guild.id, "channel_id": channel.id, "embed": {}}
    channel.overwrites[discord.Object(94)] = discord.PermissionOverwrite(view_channel=True)
    assert await log.deliver_queued(guild, payload, message_id="authorized", attempts=1) == 62
    channel.send.reset_mock()
    channel.overwrites[discord.Object(95)] = discord.PermissionOverwrite(view_channel=True)
    with pytest.raises(PermissionError):
        await log.deliver_queued(guild, payload, message_id="outsider", attempts=1)
    channel.send.assert_not_awaited()


@pytest.mark.parametrize("outsider", ["cached", "fresh", "none"])
async def test_birthday_channel_only_for_family(outsider):
    guild = _guild()
    member = NS(id=94, bot=False, roles=[discord.Object(93)], mention="member", create_dm=AsyncMock())
    guild.members = [member]
    cached, fresh = _channel(guild, "shop", 63), _channel(guild, "shop", 63)
    guild.get_channel = lambda _: cached
    guild.fetch_channel.return_value = fresh
    for channel, stage in ((cached, "cached"), (fresh, "fresh")):
        channel.overwrites_for.side_effect = channel.overwrites.get
        if outsider == stage:
            channel.overwrites[discord.Object(95)] = discord.PermissionOverwrite(view_channel=True)
    cog = object.__new__(reports.FamilyReportCog)
    cog.guild_id, cog.family_role_id, cog.birthday_channel_id = guild.id, 93, cached.id
    cog._last_birthday_check = None
    now = datetime.now(UTC)
    greeting = NS(user_id=94, next_on_or_after=lambda day: day, public_greeting=True)
    cog.reports = NS(birthdays=AsyncMock(return_value=[greeting]), notification_recorded=AsyncMock(return_value=False),
                     day_start=lambda _: now, record_notification=AsyncMock())
    cog._find_message = AsyncMock(return_value=None)
    await cog._birthday_greetings(guild, now.date(), now)
    if outsider == "none":
        cached.send.assert_awaited_once()
        member.create_dm.assert_not_awaited()
    else:
        cached.send.assert_not_awaited()
        member.create_dm.return_value.send.assert_awaited_once()
        assert member.create_dm.return_value.send.await_args.args == (None,)
    cog.reports.record_notification.assert_awaited_once()
