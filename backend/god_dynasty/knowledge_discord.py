from __future__ import annotations

from .community_settings import BRAND_IMAGE

import hashlib
import io
import logging
from pathlib import PurePosixPath
from urllib.parse import urlsplit

import discord
from aiohttp import ClientError, ClientSession, ClientTimeout
from PIL import Image

from .discord_ui import BRAND_COLOUR
from .knowledge import (
    KNOWLEDGE_CATEGORY_ID, KNOWLEDGE_CHANNELS, KNOWLEDGE_GUILD_ID,
    MEDIA_ROOT, TOPIC_NAMES, KnowledgeCard, KnowledgeService, knowledge_channels, knowledge_image_url, stable_embed_image,
)


LOGGER = logging.getLogger(__name__)
MAX_IMAGE_BYTES = 8 * 1024 * 1024
_IMAGE_TYPES = {"PNG", "JPEG", "GIF", "WEBP"}


def verify_knowledge_channel(guild: discord.Guild, channel: object, family_role_id: int) -> discord.TextChannel:
    if (
        guild.id != KNOWLEDGE_GUILD_ID or not isinstance(channel, discord.TextChannel)
        or channel.guild.id != guild.id or channel.id not in KNOWLEDGE_CHANNELS
        or channel.category_id != KNOWLEDGE_CATEGORY_ID
    ):
        raise PermissionError("knowledge channel is outside the configured category")
    family_role = guild.get_role(family_role_id)
    bot_member = guild.me
    if (
        family_role is None or bot_member is None
        or channel.overwrites_for(guild.default_role).view_channel is not False
        or not channel.permissions_for(family_role).view_channel
    ):
        raise PermissionError("knowledge channel is no longer restricted to the server family")
    permissions = channel.permissions_for(bot_member)
    if not all(getattr(permissions, flag) for flag in ("view_channel", "send_messages", "embed_links", "read_message_history")):
        raise PermissionError("bot cannot securely update the knowledge channel")
    return channel


def _is_managed(message: discord.Message, bot_user_id: int, marker: str) -> bool:
    return message.author.id == bot_user_id and any(embed.author.url == marker for embed in message.embeds)


async def _image_file(url: str, filename: str) -> discord.File | None:
    try:
        async with ClientSession(timeout=ClientTimeout(total=12, connect=4)) as http:
            async with http.get(url, allow_redirects=False) as response:
                if response.status != 200 or (response.content_length or 0) > MAX_IMAGE_BYTES:
                    return None
                if response.content_type not in {"image/jpeg", "image/png", "image/gif", "image/webp"}:
                    return None
                payload = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    payload.extend(chunk)
                    if len(payload) > MAX_IMAGE_BYTES:
                        return None
        with Image.open(io.BytesIO(payload)) as image:
            if image.format not in _IMAGE_TYPES or image.width * image.height > 16_000_000:
                return None
            image.verify()
    except (ClientError, TimeoutError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return None
    return discord.File(io.BytesIO(payload), filename=filename)


async def _set_image(
    channel: discord.TextChannel, card: KnowledgeCard, embed: discord.Embed,
    existing: discord.Message | None,
) -> discord.File | discord.Attachment | None:
    url = knowledge_image_url(card.image_url)
    if url is None:
        return None
    canonical = stable_embed_image(url)
    if canonical == BRAND_IMAGE:
        embed.set_image(url=canonical)
        return None
    suffix = PurePosixPath(urlsplit(canonical).path).suffix.lower()
    filename = f"knowledge-{hashlib.sha256(canonical.encode()).hexdigest()[:16]}{suffix}"
    if existing is not None:
        old = discord.utils.get(existing.attachments, filename=filename)
        if old is not None:
            embed.set_image(url=f"attachment://{filename}")
            return old
    if card.source_message_id is not None:
        try:
            source = await channel.fetch_message(card.source_message_id)
        except discord.NotFound:
            source = None
        if source is not None:
            for attachment in source.attachments:
                if stable_embed_image(attachment.url) == canonical:
                    url = knowledge_image_url(attachment.url) or url
                    break
    file = await _image_file(url, filename)
    if file is not None:
        embed.set_image(url=f"attachment://{filename}")
        return file
    LOGGER.warning("could not cache a knowledge image on Discord; using its stable attachment reference")
    embed.set_image(url=canonical)
    return None


def verify_forum(guild: discord.Guild, channel: object, family_role_id: int, forum_id: int) -> None:
    if (guild.id != KNOWLEDGE_GUILD_ID or not isinstance(channel, discord.ForumChannel)
            or channel.guild.id != guild.id or channel.id != forum_id
            or channel.category_id != KNOWLEDGE_CATEGORY_ID):
        raise PermissionError("unexpected knowledge forum")
    family = guild.get_role(family_role_id)
    if family is None:
        raise PermissionError("family role missing")
    public = channel.overwrites_for(guild.default_role)
    members = channel.overwrites_for(family)
    # Check the raw count as the public mapping omits uncached member overrides.
    if (len(channel._overwrites) != 2 or public.view_channel is not False
            or members.view_channel is not True or members.read_message_history is not True
            or any(getattr(rule, flag) is not False for rule in (public, members)
                   for flag in ("send_messages", "send_messages_in_threads",
                                "create_public_threads", "create_private_threads"))):
        raise PermissionError("knowledge forum must be read-only for family members")


async def forum_article(service: KnowledgeService, card: KnowledgeCard, home_url: str):
    target = f"{home_url.rstrip('/')}/dashboard/knowledge?card={card.id}"
    embed = discord.Embed(title=card.title, description=card.description or None, colour=BRAND_COLOUR)
    embed.set_author(name="GOD Dynasty", url=target, icon_url=BRAND_IMAGE)
    embed.set_footer(text="База знаний  ·  " + TOPIC_NAMES[card.channel_id])
    actions = discord.ui.View(timeout=None)
    actions.add_item(discord.ui.Button(label="Читать на сайте", url=target))
    image = None
    if card.image_url == MEDIA_ROOT + card.id:
        data = await service.media(card.id)
        if data is None:
            raise RuntimeError("knowledge image missing or changed")
        name = f"god-{card.id}.png"
        image = discord.File(io.BytesIO(data), filename=name)
        embed.set_image(url="attachment://" + name)
    elif card.image_url == BRAND_IMAGE:
        embed.set_image(url=card.image_url)
    return embed, actions, image


async def publish_forum_article(
    service: KnowledgeService, guild: discord.Guild, card: KnowledgeCard, mapping: dict,
    family_role_id: int, bot_user_id: int, home_url: str,
) -> int:
    forum_id = int(mapping["forum_id"])
    forum = await guild.fetch_channel(forum_id)
    verify_forum(guild, forum, family_role_id, forum_id)
    thread = await guild.fetch_channel(int(mapping["threads"][str(card.channel_id)]))
    if (not isinstance(thread, discord.Thread) or thread.parent_id != forum_id
            or thread.guild.id != guild.id or thread.owner_id != bot_user_id):
        raise PermissionError("knowledge thread mismatch")
    marker = f"{home_url.rstrip('/')}/dashboard/knowledge?card={card.id}"
    existing = await anext((m async for m in thread.history(limit=None)
                            if _is_managed(m, bot_user_id, marker)), None)
    if thread.archived:
        await thread.edit(archived=False, reason="Обновление базы знаний GOD")
    embed, view, image = await forum_article(service, card, home_url)
    try:
        if existing:
            result = await existing.edit(embed=embed, view=view, attachments=[image] if image else [],
                                         allowed_mentions=discord.AllowedMentions.none())
        else:
            result = await thread.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none(),
                                       file=image if image else discord.utils.MISSING, silent=True)
        return result.id
    finally:
        if image:
            image.close()


async def publish_knowledge_card(
    service: KnowledgeService, guild: discord.Guild, channel_id: int, card_id: str, version: int,
    *, family_role_id: int, bot_user_id: int, home_url: str,
) -> int:
    card = await service.card(channel_id, card_id)
    if card is None or card.version != version:
        return 0
    mapping = await service.forum()
    if channel_id not in knowledge_channels(mapping):
        return 0  # A forum-only topic may have been withdrawn after the edit was queued.
    if mapping is not None:
        return await publish_forum_article(service, guild, card, mapping, family_role_id, bot_user_id, home_url)
    channel = verify_knowledge_channel(guild, guild.get_channel(channel_id), family_role_id)
    marker = f"{home_url}#knowledge-{card.id}"
    existing = await anext((message async for message in channel.history(limit=None)
                           if _is_managed(message, bot_user_id, marker)), None)
    embed = discord.Embed(title=card.title, description=card.description or None, colour=BRAND_COLOUR)
    embed.set_author(name="GOD Dynasty", url=marker)
    embed.set_footer(text="База знаний GOD")
    source_link = discord.ui.View(timeout=None)
    if card.source_message_id is not None:
        source_link.add_item(discord.ui.Button(
            label="Оригинал и вложения",
            url=f"https://discord.com/channels/{guild.id}/{channel_id}/{card.source_message_id}",
        ))
    view = source_link if source_link.children else None
    image = await _set_image(channel, card, embed, existing)
    mentions = discord.AllowedMentions.none()
    try:
        if existing is not None:
            updated = await existing.edit(embed=embed, view=view, attachments=[image] if image else [], allowed_mentions=mentions)
        else:
            updated = await channel.send(embed=embed, view=view, file=image if isinstance(image, discord.File) else discord.utils.MISSING,
                                         allowed_mentions=mentions)
        return int(updated.id)
    finally:
        if isinstance(image, discord.File):
            image.close()
