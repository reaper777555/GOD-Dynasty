import asyncio
import sqlite3
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from cryptography.fernet import Fernet

from god_dynasty.db import Database
from god_dynasty.family_roster import FamilyRosterCog, RosterBrowseView, RosterEntry, _nickname, _roster_content, _search
from god_dynasty.security import PersonalDataCipher


@pytest.fixture
async def cog(tmp_path):
    database = Database(tmp_path / "roster.sqlite3")
    await database.initialize()
    settings = SimpleNamespace(
        guild_id=42, family_roster_channel_id=80, family_blacklist_channel_id=81, member_role_id=50,
        recruiter_role_id=51, senior_role_id=52, deputy_role_id=53, leader_role_id=54,
        leadership_role_ids=frozenset({52, 53, 54}), superadmin_user_ids=frozenset({55}),
        family_blacklist_reader_role_ids=frozenset(), timezone="Europe/Moscow",
    )
    return FamilyRosterCog(SimpleNamespace(user=SimpleNamespace(id=900)), database,
                           PersonalDataCipher(Fernet.generate_key()), settings)


def member(*, uid=123, family=True, nick="Старый ник", rank=None):
    roles = [SimpleNamespace(id=42, name="@everyone")]
    if family:
        roles.append(SimpleNamespace(id=50, name="Семья"))
    if rank:
        roles.append(SimpleNamespace(id=rank, name="Старший"))
    return SimpleNamespace(
        id=uid, bot=False, guild=SimpleNamespace(id=42), mention=f"<@{uid}>", roles=roles,
        nick=nick, joined_at=datetime(2026, 11, 1, tzinfo=UTC), display_name=nick or "Имя аккаунта",
        edit=AsyncMock(), top_role=5,
    )


class Message:
    def __init__(self, message_id, embed, *, view=None, file=None):
        self.id = message_id
        self.author = SimpleNamespace(id=900)
        self.embeds = [embed]
        self.attachments = []
        self.components = []
        self.file_content = None
        self._set_components(view, file)
        self.pinned = False
        self.edits = 0
        self.pins = 0

    def _set_components(self, view, file):
        self.components = [SimpleNamespace(children=view.children)] if view else []
        self.attachments = [SimpleNamespace(filename=file.filename)] if file else []
        self.file_content = file.fp.getvalue() if file else None

    async def edit(self, *, embed, view=None, attachments=None, **kwargs):
        self.edits += 1
        self.embeds = [embed]
        self._set_components(view, attachments[0] if attachments else None)
        return self

    async def pin(self, **kwargs):
        self.pinned = True
        self.pins += 1


class Channel:
    def __init__(self, channel_id):
        self.id = channel_id
        self.messages = []
        self.calls = []

    async def send(self, *args, embed, **kwargs):
        self.calls.append((args, kwargs))
        message = Message(len(self.messages) + 1, embed, view=kwargs.get("view"), file=kwargs.get("file"))
        self.messages.append(message)
        return message

    async def fetch_message(self, message_id):
        return next(message for message in self.messages if message.id == message_id)

    async def history(self, **kwargs):
        for message in reversed(self.messages):
            yield message


def worker_guild(cog, **attrs):
    guild = SimpleNamespace(id=42, unavailable=False, chunked=True, members=[member()], **attrs)
    cog.bot.get_guild = lambda guild_id: guild if guild_id == guild.id else None
    cog.database.busy_timeout_ms = 5
    return guild


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnect", [False, True])
async def test_worker_recovers_initial_snapshot_after_writer_lock(cog, monkeypatch, reconnect):
    guild = worker_guild(cog)
    monkeypatch.setattr(cog, "_channel", lambda *args, **kwargs: None)
    async with cog.database.transaction():
        await cog.on_ready()
        assert not await cog.database.fetchval("SELECT count(*) FROM family_roster_snapshots")
    if reconnect:
        await cog.on_disconnect()
        await cog.worker()
        assert not await cog.database.fetchval("SELECT count(*) FROM family_roster_snapshots")
        await cog.on_resumed()
    guild.chunked = False
    await cog.worker()
    assert not await cog.database.fetchval("SELECT count(*) FROM family_roster_snapshots")
    guild.chunked = True
    guild.members.append(member(uid=124))
    await cog.worker()
    assert await cog.database.fetchval("SELECT count(*) FROM family_roster_snapshots") == 2


@pytest.mark.asyncio
async def test_worker_persists_panel_after_busy_without_republishing_or_editing(cog, monkeypatch):
    worker_guild(cog)
    channel = Channel(80)
    monkeypatch.setattr(cog, "_channel", lambda *args, **kwargs: channel)
    cog._ready = True
    async with cog.database.transaction():
        await cog.worker()
        await cog.worker()
        assert len(channel.calls) == 1
        assert not await cog.database.fetchval("SELECT count(*) FROM family_roster_panel")
    await cog.worker()
    panel, = channel.messages
    assert panel.pins == 1 and panel.edits == 0
    assert await cog.database.fetchval("SELECT message_id FROM family_roster_panel") == panel.id


@pytest.mark.asyncio
async def test_worker_busy_after_nick_reset_only_retries_the_receipt(cog):
    before, after = member(), member(family=False)
    await cog.on_member_update(before, after)
    guild = worker_guild(cog, owner_id=300, fetch_member=AsyncMock(return_value=after),
                         me=SimpleNamespace(top_role=10, guild_permissions=SimpleNamespace(manage_nicknames=True)))
    cog.settings.family_roster_channel_id = None
    cog._ready = True
    async with cog.database.transaction():
        await cog.worker()
        assert await cog.database.fetchval("SELECT count(*) FROM family_roster_actions WHERE encrypted_details IS NOT NULL") == 1
    await cog.worker()
    after.edit.assert_awaited_once()
    guild.fetch_member.assert_awaited_once()
    assert not await cog.database.fetchval("SELECT count(*) FROM family_roster_actions WHERE encrypted_details IS NOT NULL")


@pytest.mark.asyncio
async def test_running_worker_survives_busy_after_departure_and_only_commits_once(cog, monkeypatch):
    departed = member()
    await cog.on_member_join(departed)
    await cog.on_raw_member_remove(SimpleNamespace(guild_id=42, user=SimpleNamespace(id=departed.id, bot=False)))
    guild = worker_guild(cog, get_role=Mock(return_value=SimpleNamespace(id=51, mention="<@&51>")))
    channel = Channel(81)
    monkeypatch.setattr(cog, "_channel", lambda *args, **kwargs: channel)
    cog.settings.family_roster_channel_id = None
    cog.bot.wait_until_ready = AsyncMock()
    cog._ready = True
    busy, committed = asyncio.Event(), asyncio.Event()
    execute = cog.database.execute

    async def observe_write(sql, params):
        try:
            result = await execute(sql, params)
        except sqlite3.OperationalError:
            busy.set()
            raise
        committed.set()
        return result

    monkeypatch.setattr(cog.database, "execute", observe_write)
    cog.worker.change_interval(seconds=0.05)
    task = None
    try:
        async with cog.database.transaction():
            task = cog.worker.start()
            await asyncio.wait_for(busy.wait(), timeout=3)
        await asyncio.wait_for(committed.wait(), timeout=3)
        assert cog.worker.is_running() and not cog.worker.failed()
        assert len(channel.calls) == 1
        guild.get_role.assert_called_once_with(51)
        assert await cog.database.fetchval("SELECT encrypted_details FROM family_roster_actions") is None
    finally:
        if task is not None:
            cog.worker.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_worker_does_not_hide_unrelated_sqlite_errors(cog, monkeypatch):
    worker_guild(cog)
    cog._ready = True
    monkeypatch.setattr(cog, "_refresh_roster", AsyncMock(side_effect=sqlite3.OperationalError("no such table")))
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        await cog.worker()


@pytest.mark.asyncio
async def test_roster_edits_one_pinned_message_after_role_loss(cog, monkeypatch):
    channel = Channel(80)
    monkeypatch.setattr(cog, "_channel", lambda guild, *, roster: channel)
    guild = SimpleNamespace(id=42, members=[member(), member(uid=124, rank=52), member(uid=125, family=False)])
    await cog._refresh_roster(guild)
    await cog._refresh_roster(guild)
    assert len(channel.messages) == 1
    panel = channel.messages[0]
    assert panel.pins == 1 and panel.edits == 0
    assert panel.embeds[0].description.startswith("Всего участников **2**\n")
    assert panel.embeds[0].fields[0].value == "**0**"
    assert all("<@" not in field.value for field in panel.embeds[0].fields)
    assert b"Discord ID: 124" in panel.file_content and b"Discord ID: 125" not in panel.file_content
    assert len(panel.components[0].children) == 2
    guild.members.pop(0)
    await cog._refresh_roster(guild)
    assert len(channel.messages) == 1 and panel.pins == 1 and panel.edits == 1
    assert b"Discord ID: 123" not in panel.file_content


def test_large_roster_has_four_counters_and_one_complete_attachment():
    entries = [RosterEntry(uid, "member", "Ник", "123456789", None, None) for uid in range(10**17, 10**17 + 240)]
    embed, file = _roster_content(entries)
    assert embed.description.startswith("Всего участников **240**")
    assert len(embed.fields) == 4 and len(embed) < 300
    assert file.startswith(b"\xef\xbb\xbf")
    assert file.decode("utf-8-sig").count("Static ID: 123456789") == 240


@pytest.mark.parametrize("nick", ["Ира | 5894", "Ира|5894", "Ира #5894", "Ира [5894]", "Ира(5894)", "Ира Static ID: 5894"])
def test_verified_static_id_is_not_repeated_in_nick_or_details(nick):
    entry = RosterEntry(123, "senior", _nickname(nick, "5894"), "5894", date(2026, 11, 1), date(2026, 11, 2))
    assert entry.nickname == "Ира"
    assert entry.details() == ["Старший состав", "Static ID: 5894", "В составе с 02.11.2026", "На сервере с 01.11.2026"]
    assert _roster_content([entry])[1].decode().count("5894") == 1


def test_search_supports_verified_id_legacy_nickname_tokens_and_discord_id():
    verified = RosterEntry(123, "senior", "Ира", "5894", None, None)
    legacy = RosterEntry(124, "member", "IrisHka|5894", None, None, None)
    unrelated = RosterEntry(125, "member", "Иван 158940", None, None, None)
    entries = [verified, legacy, unrelated]
    assert _search(entries, "5894") == [verified, legacy]
    assert _search(entries, "124") == _search(entries, "<@!124>") == _search(entries, " IRISH ") == [legacy]
    assert all("Static ID" not in value for value in legacy.details())


@pytest.mark.asyncio
async def test_panel_view_registers_persistent_buttons_and_pages_are_role_guarded(cog, monkeypatch):
    cog.bot.add_view = Mock()
    monkeypatch.setattr(cog.worker, "start", Mock())
    await cog.cog_load()
    cog.bot.add_view.assert_called_once_with(cog.roster_view)
    assert cog.roster_view.is_persistent()
    assert [item.custom_id for item in cog.roster_view.children] == ["god:roster:open:v1", "god:roster:search:v1"]
    user = Mock(spec=discord.Member)
    for key, value in vars(member()).items():
        setattr(user, key, value)
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=42, get_member=lambda _: user), user=user, channel_id=80,
        response=SimpleNamespace(send_message=AsyncMock()), edit_original_response=AsyncMock(),
    )
    assert cog.can_view_roster(interaction, owner_id=user.id)
    assert not cog.can_view_roster(interaction, owner_id=user.id + 1)
    interaction.channel_id = 81
    assert not await cog.roster_view.interaction_check(interaction)
    assert interaction.response.send_message.call_args.kwargs["ephemeral"]
    interaction.channel_id = 80
    view = RosterBrowseView(cog, user.id)
    entries = [RosterEntry(uid, "member", f"Ник {uid}", None, None, None) for uid in range(15)]
    monkeypatch.setattr(cog, "roster_entries", AsyncMock(return_value=entries))
    await view.show(interaction)
    assert len(interaction.edit_original_response.call_args.kwargs["embed"].fields) == 7
    assert view.previous.disabled and not view.next_page.disabled
    user.roles = []
    await view.show(interaction)
    assert interaction.edit_original_response.call_args.kwargs["embed"] is None


@pytest.mark.asyncio
async def test_role_loss_only_resets_current_server_nickname(cog):
    before, after = member(), member(family=False)
    await cog.on_member_join(before)
    await cog.on_member_update(before, after)
    assert await cog.database.fetchval("SELECT count(*) FROM family_roster_snapshots") == 0
    assert await cog.database.fetchval("SELECT count(*) FROM family_roster_actions WHERE action_kind='departure'") == 0
    guild = SimpleNamespace(owner_id=300, fetch_member=AsyncMock(return_value=after),
                            me=SimpleNamespace(top_role=10, guild_permissions=SimpleNamespace(manage_nicknames=True)))
    now = int(datetime.now(UTC).timestamp())
    await cog._run_actions(guild, now)
    await cog._run_actions(guild, now + 30)
    after.edit.assert_awaited_once_with(nick=None, reason="Основная роль семьи GOD снята")


@pytest.mark.asyncio
async def test_role_loss_never_resets_nickname_after_rejoin_or_regaining_role(cog):
    before, after = member(), member(family=False)
    await cog.on_member_update(before, after)
    new_member = member(family=False)
    new_member.joined_at = datetime(2026, 11, 2, tzinfo=UTC)
    guild = SimpleNamespace(owner_id=300, fetch_member=AsyncMock(return_value=new_member),
                            me=SimpleNamespace(top_role=10, guild_permissions=SimpleNamespace(manage_nicknames=True)))
    now = int(datetime.now(UTC).timestamp())
    await cog._run_actions(guild, now)
    new_member.edit.assert_not_awaited()
    await cog.on_member_update(before, after)
    guild.fetch_member.return_value = before
    await cog._run_actions(guild, now + 1)
    before.edit.assert_not_awaited()


@pytest.mark.asyncio
async def test_uncached_departure_uses_encrypted_snapshot_and_only_recruiter_ping(cog, monkeypatch):
    departed = member(nick="Семейный ник", rank=52)
    await cog.on_member_join(departed)
    raw = SimpleNamespace(guild_id=42, user=SimpleNamespace(id=departed.id, bot=False))
    await cog.on_raw_member_remove(raw)
    await cog.on_raw_member_remove(raw)
    row, = await cog.database.fetchall("SELECT * FROM family_roster_actions")
    assert "Семейный ник".encode() not in bytes(row["encrypted_details"])
    channel = Channel(81)
    recruiter = SimpleNamespace(id=51, mention="<@&51>")
    guild = SimpleNamespace(get_role=lambda role_id: recruiter)
    monkeypatch.setattr(cog, "_channel", lambda guild, *, roster: channel)
    details = cog.cipher.decrypt_mapping(row["encrypted_details"])
    await cog._publish_departure(guild, row, details)
    await cog._run_actions(guild, row["created_at"] + 1)
    assert len(channel.messages) == 1
    assert channel.calls[0][0] == (recruiter.mention,)
    allowed = channel.calls[0][1]["allowed_mentions"].to_dict()
    assert allowed == {"roles": [51], "parse": []}
    assert channel.messages[0].embeds[0].fields[0].value == departed.nick
    assert "Старший" in channel.messages[0].embeds[0].fields[2].value
    assert await cog.database.fetchval("SELECT count(*) FROM family_roster_actions WHERE encrypted_details IS NOT NULL") == 0


@pytest.mark.asyncio
async def test_cached_roles_at_exit_take_precedence_over_last_snapshot(cog):
    before = member(rank=52)
    await cog.on_member_join(before)
    cached = Mock(spec=discord.Member)
    current = member(nick="Последний ник")
    for key, value in vars(current).items():
        setattr(cached, key, value)
    await cog.on_raw_member_remove(SimpleNamespace(guild_id=42, user=cached))
    row, = await cog.database.fetchall("SELECT encrypted_details FROM family_roster_actions")
    details = cog.cipher.decrypt_mapping(row["encrypted_details"])
    assert details["nickname"] == "Последний ник"
    assert details["roles"] == [[50, "Семья"]]
