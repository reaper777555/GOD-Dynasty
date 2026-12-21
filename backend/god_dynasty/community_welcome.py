"""Welcome new members in GOD's configured reception channel."""

from __future__ import annotations

import logging
from pathlib import Path

import discord

from .community_channels import optional_id
from .discord_ui import BRAND_COLOUR, public_site_link

LOG = logging.getLogger(__name__)
ART = Path(__file__).with_name("assets") / "welcome.gif"
PUBLIC_CHAT_CHANNEL_ID = optional_id("GOD_PUBLIC_CHAT_CHANNEL_ID")


def _visible_channel(
    guild: discord.Guild, channel_id: int | None, member: discord.Member
) -> discord.TextChannel | None:
    if not channel_id or member.guild.id != guild.id:
        return None
    channel = guild.get_channel(channel_id)
    if (isinstance(channel, discord.TextChannel) and channel.guild.id == guild.id and channel.id == channel_id
            and channel.permissions_for(member).view_channel):
        return channel
    return None


def _welcome_card(
    mention: str, *, application: discord.TextChannel | None,
    chat: discord.TextChannel | None, site: str | None, animated: bool,
) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    panel = discord.ui.Container(accent_colour=BRAND_COLOUR)
    if animated:
        panel.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(
            f"attachment://{ART.name}",
            description="Добро пожаловать в GOD Dynasty",
        )))

    actions = discord.ui.ActionRow()
    if application:
        actions.add_item(discord.ui.Button(label="Перейти к заявкам", url=application.jump_url))
    if chat:
        actions.add_item(discord.ui.Button(label="Чат для всех", emoji="🌐", url=chat.jump_url))
    if site:
        actions.add_item(discord.ui.Button(label="Сайт GOD", url=site))

    panel.add_item(discord.ui.TextDisplay(f"**{mention}, добро пожаловать в GOD Dynasty!**"))
    if actions.children:
        panel.add_item(actions)
    view.add_item(panel)
    return view


def _attachment(limit: int) -> discord.File | None:
    try:
        if ART.is_file() and not ART.is_symlink() and 0 < ART.stat().st_size <= limit:
            with ART.open("rb") as stream:
                if stream.read(6) in {b"GIF87a", b"GIF89a"}:
                    return discord.File(ART, filename=ART.name)
    except OSError:
        LOG.warning("GOD welcome GIF unavailable")
    return None


async def send_member_welcome(
    member: discord.Member,
    *,
    channel_id: int | None,
    application_channel_id: int | None,
    public_base_url: str = "",
) -> bool:
    """Post one welcome to this guild and only link channels the member can see."""
    if member.bot or not channel_id:
        return False
    guild = member.guild
    reception = _visible_channel(guild, channel_id, member)
    if reception is None or guild.me is None:
        return False
    bot_permissions = reception.permissions_for(guild.me)
    if not (bot_permissions.view_channel and bot_permissions.send_messages and bot_permissions.embed_links):
        return False

    application = _visible_channel(guild, application_channel_id, member)
    if application:
        for target in (guild.default_role, member):
            access = application.permissions_for(target)
            if not (access.view_channel and access.read_message_history):
                application = None
                break
    # The entire reception sees this link, even on greetings for staff.
    chat = _visible_channel(guild, PUBLIC_CHAT_CHANNEL_ID, member)
    if chat:
        for target in (guild.default_role, member):
            access = chat.permissions_for(target)
            if not (access.view_channel and access.send_messages and access.read_message_history):
                chat = None
                break
    site = public_site_link(public_base_url)
    mentions = discord.AllowedMentions(users=[member], roles=False, everyone=False, replied_user=False)

    def card(animated: bool) -> discord.ui.LayoutView:
        return _welcome_card(member.mention, application=application, chat=chat, site=site, animated=animated)

    art = _attachment(guild.filesize_limit) if bot_permissions.attach_files else None
    if art is not None:
        try:
            await reception.send(view=card(True), file=art, allowed_mentions=mentions)
            return True
        except discord.HTTPException as exc:
            # Only retry an explicit upload rejection. Never double-ping after an uncertain send.
            if exc.status != 413 and exc.code != 40005:
                raise
            LOG.warning("Discord rejected GOD welcome GIF size")
        finally:
            art.close()
    await reception.send(view=card(False), allowed_mentions=mentions)
    return True
