"""Self-service access to the two designated GOD capture voice channels."""

from __future__ import annotations

import asyncio
import logging

import discord

from .config import Settings


LOG = logging.getLogger(__name__)
CAPTURE_ROLE_NAME = "Каптёр"
_UNAVAILABLE = "Вход на капт сейчас недоступен. Попробуй позже или напиши руководству."


def _capture_channels(
    guild: discord.Guild, settings: Settings, role: discord.Role,
) -> list[discord.VoiceChannel]:
    family = guild.get_role(settings.family_role_id)
    if family is None:
        raise ValueError("configured family role is missing")
    channels = []
    for channel_id in settings.capt_voice_channel_ids:
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.VoiceChannel):
            raise ValueError("configured capture voice channel is missing")
        guest = channel.overwrites_for(guild.default_role)
        if guest.view_channel is not False or guest.connect is not False:
            raise ValueError("capture voice channel is accessible to guests")
        for allowed in (family, role):
            permissions = channel.overwrites_for(allowed)
            if not (permissions.view_channel and permissions.connect and permissions.speak):
                raise ValueError("configured capture voice permissions are missing")
        channels.append(channel)
    return channels


async def grant_capture_access(
    interaction: discord.Interaction, settings: Settings, *, entry_channel_id: int,
) -> None:
    if settings.shadow_mode:
        return
    guild = interaction.guild
    actor = interaction.user
    if (
        guild is None or guild.id != settings.guild_id or interaction.channel_id != entry_channel_id
        or not isinstance(actor, discord.Member) or actor.bot
    ):
        await interaction.response.send_message(
            "Кнопка работает в канале вступления на сервере GOD Dynasty.", ephemeral=True,
        )
        return
    role_id = settings.capt_role_id
    ids = settings.capt_voice_channel_ids
    if role_id is None or len(ids) != 2 or ids[0] == ids[1]:
        await interaction.response.send_message(_UNAVAILABLE, ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        async with asyncio.timeout(8):
            role, member = await asyncio.gather(guild.fetch_role(role_id), guild.fetch_member(actor.id))
            if role.name != CAPTURE_ROLE_NAME or role.permissions.value != 0 or role.managed:
                raise ValueError("configured capture role has unexpected permissions")
            channels = _capture_channels(guild, settings, role)
            if member.pending:
                await interaction.followup.send(
                    "Сначала прими правила сервера Discord, затем нажми «Зайти на капт» ещё раз.",
                    ephemeral=True,
                )
                return
            if not any(current.id == role.id for current in member.roles):
                operator = guild.me
                if operator is None or not operator.guild_permissions.manage_roles or not role.is_assignable():
                    raise ValueError("capture role is outside the bot's role authority")
                await member.add_roles(role, reason="GOD · участник нажал «Зайти на капт»", atomic=True)
    except (discord.HTTPException, OSError, TimeoutError, ValueError) as error:
        LOG.warning("GOD capture access could not be granted (%s)", type(error).__name__)
        await interaction.followup.send(_UNAVAILABLE, ephemeral=True)
        return

    view = discord.ui.View(timeout=300)
    for index, channel in enumerate(channels, start=1):
        view.add_item(discord.ui.Button(
            label=f"Капт {index}", url=f"https://discord.com/channels/{guild.id}/{channel.id}",
        ))
    await interaction.followup.send(
        "У тебя есть роль **Каптёр**. Выбери голосовой канал.",
        view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
    )
