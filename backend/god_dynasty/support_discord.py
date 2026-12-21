"""Deliver help desk notifications without copying conversation data to Discord."""

from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
import logging
from uuid import UUID

import discord

from .discord_ui import audit_delivery_fragment


_LOG = logging.getLogger(__name__)
_STAFF = {
    "staff_new": "Новое обращение в поддержку",
    "staff_reply": "Участник дополнил обращение",
}
_MEMBER = {
    "member_feedback_decision": "По вашей обратной связи GOD принято решение",
    "member_reply": "Агент поддержки ответил на ваше обращение",
    # Retries can deliver events out of order. The linked ticket shows the current state.
    "member_closed": "Статус обращения изменился",
    "member_reopened": "Статус обращения изменился",
    "member_static_decision": "По заявке на смену Static ID принято решение",
}


class FeedbackRoleUnavailable(RuntimeError):
    """The configured recognition role cannot currently be delivered."""


async def deliver_feedback_role(bot: discord.Client, guild: discord.Guild, payload: Mapping, *, ticket_id: str) -> int:
    if (set(payload) != {"guild_id", "author_id", "role_id"} or payload["guild_id"] != str(guild.id)
            or guild.id != bot.settings.guild_id or str(UUID(ticket_id)) != ticket_id):
        raise ValueError("invalid feedback reward binding")
    database = bot.services.database
    result = await database.fetchone(
        """SELECT f.role_status, f.reward_role_id, t.author_user_id FROM support_feedback f
           JOIN support_tickets t ON t.ticket_id=f.ticket_id
           WHERE f.ticket_id=? AND t.guild_id=? AND t.status='closed' AND f.decision='approved'""",
        (ticket_id, guild.id),
    )
    if (result is None or payload["author_id"] != str(result["author_user_id"])
            or payload["role_id"] != str(result["reward_role_id"])):
        raise ValueError("feedback reward binding is invalid")
    author_id = int(result["author_user_id"])
    role_id = int(result["reward_role_id"])
    if result["role_status"] != "pending":
        return role_id if result["role_status"] == "granted" else 0

    settings = bot.settings
    if settings.feedback_reward_role_id != role_id or role_id == settings.member_role_id:
        raise FeedbackRoleUnavailable("configured feedback role changed")
    roles = await guild.fetch_roles()
    role = next((role for role in roles if role.id == role_id), None)
    if (role is None or guild.me is None or role.is_default() or role.managed
            or role.permissions.value != 0 or not guild.me.guild_permissions.manage_roles or not role.is_assignable()):
        raise FeedbackRoleUnavailable("configured feedback role is missing or privileged")
    # Inspect the raw permission fields even on channel types unknown to discord.py.
    channels = await bot.http.get_all_guild_channels(guild.id)
    if not isinstance(channels, list):
        raise FeedbackRoleUnavailable("Discord channel permissions could not be verified")
    target_role = str(role_id)
    for channel in channels:
        overwrites = channel.get("permission_overwrites") if isinstance(channel, Mapping) else None
        if not isinstance(overwrites, list):
            raise FeedbackRoleUnavailable("Discord channel permissions could not be verified")
        for overwrite in overwrites:
            if not isinstance(overwrite, Mapping):
                raise FeedbackRoleUnavailable("Discord channel permissions could not be verified")
            kind, target = overwrite.get("type"), overwrite.get("id")
            if (type(kind) is not int or kind not in (0, 1) or not isinstance(target, str)
                    or not target.isascii() or not target.isdecimal() or target.startswith("0")):
                raise FeedbackRoleUnavailable("Discord channel permissions could not be verified")
            if kind == 0 and target == target_role:
                allowed = overwrite.get("allow")
                if not isinstance(allowed, str) or not allowed.isascii() or not allowed.isdecimal():
                    raise FeedbackRoleUnavailable("Discord channel permissions could not be verified")
                if allowed.lstrip("0"):
                    raise FeedbackRoleUnavailable("configured feedback role has channel access")

    try:
        member = await guild.fetch_member(author_id)
    except discord.NotFound as error:
        if error.code != 10007:  # Unknown Member is an authoritative departure.
            raise
        member = None
    if member is not None and member.id != author_id:
        raise FeedbackRoleUnavailable("Discord returned an unexpected feedback member")
    status = "ineligible"
    if member is not None and not member.bot and settings.member_role_id in {role.id for role in member.roles}:
        if role_id not in {role.id for role in member.roles}:
            await member.add_roles(role, reason=f"GOD feedback reward {ticket_id}")
            try:
                member = await guild.fetch_member(author_id)
            except discord.NotFound as error:
                if error.code != 10007:
                    raise
                member = None
        if member is not None:
            if member.id != author_id or role_id not in {role.id for role in member.roles}:
                raise FeedbackRoleUnavailable("Discord has not confirmed the feedback role")
            status = "granted"
    await database.execute(
        "UPDATE support_feedback SET role_status=? WHERE ticket_id=? AND role_status='pending' AND reward_role_id=?",
        (status, ticket_id, role_id),
    )
    return role_id if status == "granted" else 0


def _channel_is_private(channel: discord.TextChannel, guild: discord.Guild, allowed: set[int], owners: frozenset[int]) -> bool:
    if guild.me is None or channel.guild.id != guild.id or channel.permissions_for(guild.default_role).view_channel:
        return False
    bot_permissions = channel.permissions_for(guild.me)
    if not (bot_permissions.view_channel and bot_permissions.send_messages and bot_permissions.embed_links
            and bot_permissions.read_message_history):
        return False
    for role in guild.roles:
        if channel.permissions_for(role).view_channel and role.id not in allowed and not role.permissions.administrator:
            if role not in guild.me.roles or not role.managed:
                return False
    for member, overwrite in channel.overwrites.items():
        if isinstance(member, discord.Role) or overwrite.view_channel is not True:
            continue
        if not isinstance(member, discord.Member):
            return False
        if member.id in owners or member.id == guild.owner_id or member.guild_permissions.administrator:
            continue
        if not ({role.id for role in member.roles} & allowed) and member != guild.me:
            return False
    return True


async def deliver_support_notice(
    bot: discord.Client, guild: discord.Guild, payload: Mapping, *, ticket_id: str,
    message_id: str, attempts: int,
) -> int:
    if (set(payload) != {"kind", "author_id", "guild_id"} or payload["guild_id"] != str(guild.id)
            or str(UUID(ticket_id)) != ticket_id or str(UUID(message_id)) != message_id):
        raise ValueError("invalid support notice")
    actor = payload["author_id"]
    kind = payload["kind"]
    if not isinstance(actor, str) or not actor.isascii() or not actor.isdecimal() or not isinstance(kind, str):
        raise ValueError("invalid support recipient or notice type")
    if kind not in _STAFF and kind not in _MEMBER:
        raise ValueError("unknown support notice")

    database = bot.services.database
    ticket = await database.fetchone(
        "SELECT author_user_id,assignee_user_id,status FROM support_tickets WHERE ticket_id=? AND guild_id=?",
        (ticket_id, guild.id),
    )
    if ticket is None or str(ticket["author_user_id"]) != actor:
        raise ValueError("support notice binding is invalid")

    async def send(channel: discord.abc.Messageable, recipient_id: int, staff: bool) -> int:
        path = "/staff/support" if staff else "/dashboard/support"
        label = _STAFF[kind] if staff else _MEMBER[kind]
        marker = f"GOD_SUPPORT_NOTICE={message_id}:{recipient_id}"
        if attempts > 1:
            existing = await bot._find_marker_message(channel, marker, bot_authored=True, history_limit=None)
            if existing is not None:
                return int(existing.id)
        link = f"{bot._site_url(f'{path}/{ticket_id}')}#{audit_delivery_fragment(marker)}"
        embed = discord.Embed(title=label, url=link, color=discord.Color.from_rgb(155, 34, 54))
        embed.description = f"Обращение № {ticket_id[:8].upper()}"
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label="Открыть обращение", url=link))
        sent = await channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none(),
                                  nonce=sha256(marker.encode()).hexdigest()[:24])
        return int(sent.id)

    async def direct(account: discord.User | discord.Member, staff: bool) -> int:
        channel = None
        try:
            channel = await account.create_dm()
            return await send(channel, account.id, staff)
        except discord.Forbidden as error:
            if error.code in {50007, 50278}:  # Recipient cannot be messaged.
                return 0
            raise ConnectionError("Discord could not verify access to the support DM") from error
        except discord.NotFound as error:
            if error.code == 10013:  # Unknown User
                return 0
            if error.code == 10003:  # Unknown Channel
                # discord.py reuses the cached private channel in create_dm().
                # Drop only the exact recipient's dead route so a retry can resolve it again.
                if (isinstance(channel, discord.DMChannel) and channel.recipient is not None
                        and channel.recipient.id == account.id and account.dm_channel is channel):
                    channel._state._remove_private_channel(channel)
                if staff:
                    return 0
            raise ConnectionError("Discord could not verify the support DM destination") from error

    if kind in _MEMBER:
        user = bot.get_user(int(actor))
        if user is None:
            try:
                user = await bot.fetch_user(int(actor))
            except (discord.Forbidden, discord.NotFound) as error:
                if isinstance(error, discord.NotFound) and error.code == 10013:  # Unknown User
                    return 0
                raise ConnectionError("Discord could not verify the support recipient") from error
        return await direct(user, False)

    if ticket["status"] == "closed":
        return 0
    settings = bot.settings
    owners = settings.superadmin_user_ids
    role_ids = frozenset(settings.tech_support_agent_role_ids | settings.leadership_role_ids)
    if settings.support_notice_channel_id is not None:
        channel = guild.get_channel(settings.support_notice_channel_id)
        if isinstance(channel, discord.TextChannel) and _channel_is_private(channel, guild, set(role_ids), owners):
            try:
                return await send(channel, channel.id, True)
            except (discord.Forbidden, discord.NotFound):
                pass
        _LOG.warning("GOD support notice channel is unavailable or not private, sending to agents directly")

    async def send_to_staff(user_id: int) -> int:
        try:
            member = await guild.fetch_member(user_id)
        except (discord.Forbidden, discord.NotFound) as error:
            if isinstance(error, discord.NotFound) and error.code == 10007:  # Unknown Member
                return 0
            raise ConnectionError("Discord could not verify the support recipient") from error
        if member.bot or not (user_id in owners or {role.id for role in member.roles} & role_ids):
            return 0
        return await direct(member, True)

    excluded = {int(actor)}
    assignee = ticket["assignee_user_id"]
    if kind == "staff_reply" and assignee is not None and assignee not in excluded:
        sent = await send_to_staff(assignee)
        if sent:
            return sent
        excluded.add(assignee)

    recipients = set(owners)
    for role_id in role_ids:
        role = guild.get_role(role_id)
        if role is not None:
            recipients.update(member.id for member in role.members if not member.bot)
    sent = 0
    for user_id in sorted(recipients - excluded):
        sent = (await send_to_staff(user_id)) or sent
    return sent
