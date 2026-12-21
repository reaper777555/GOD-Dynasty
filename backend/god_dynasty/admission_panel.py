"""Verify the explicitly configured admission pin without changing Discord."""

from __future__ import annotations

from typing import Any

import discord

from .community_channels import channel_pair
from .discord_ui import (
    APPLICATION_ENTRY_MARKER, BRAND_COLOUR, LEGACY_APPLICATION_ENTRY_MARKERS,
    audit_delivery_fragment, public_site_link,
)

PANEL_CHANNEL_ID, PANEL_ID = channel_pair(
    "GOD_PUBLIC_APPLICATIONS_CHANNEL_ID", "GOD_APPLICATION_ENTRY_MESSAGE_ID", optional_message=True,
)
START = "god:application:entry:start:v2"
CAPTURE = "god:application:entry:capture:v1"
ART_NAME = "god-application.gif"


def card(*, public_base_url: str, capture_access: bool, animated: bool) -> discord.ui.LayoutView:
    """Outbound components only. A live bot has the persistent guarded handlers."""
    view = discord.ui.LayoutView(timeout=None)
    panel = discord.ui.Container(accent_colour=BRAND_COLOUR)
    if animated:
        panel.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(
            f"attachment://{ART_NAME}", description="Заявка в семью GOD Dynasty",
        )))
    panel.add_item(discord.ui.TextDisplay(
        "## Как вступить в GOD\n"
        "1. Подготовь **скриншот** выбора персонажа в игре или Majestic ID. На нём нужны ник и Static ID.\n"
        "2. Нажми **«Подать заявку»**. Заполни пять разделов. Скриншот добавь только в личный черновик.\n"
        "3. Нажми **«Отправить»**. Бот откроет закрытый канал с рекрутером."
    ))
    panel.add_item(discord.ui.TextDisplay(
        "**Возвращаешься?** Тебе тоже сюда.\n"
        "-# Та же кнопка откроет черновик в течение 15 минут, а после отправки покажет статус."
    ))
    actions = discord.ui.ActionRow()
    actions.add_item(discord.ui.Button(label="Подать заявку", style=discord.ButtonStyle.primary, custom_id=START))
    if site := public_site_link(public_base_url):
        actions.add_item(discord.ui.Button(label="Статус на сайте", url=site + "join"))
    panel.add_item(actions)
    if capture_access:
        panel.add_item(discord.ui.Separator())
        panel.add_item(discord.ui.Section(
            discord.ui.TextDisplay("**Только на капт?**\n-# Роль «Каптёр» и два голосовых канала."),
            accessory=discord.ui.Button(label="Зайти на капт", style=discord.ButtonStyle.secondary, custom_id=CAPTURE),
        ))
    view.add_item(panel)
    return view


def button_ids(components: list[dict[str, Any]]) -> list[str]:
    result = []
    for item in components:
        if item.get("type") == 2 and item.get("custom_id") and not item.get("disabled"):
            result.append(item["custom_id"])
        result.extend(button_ids(item.get("components", [])))
        if item.get("accessory"):
            result.extend(button_ids([item["accessory"]]))
    return result


def check_pin(message: discord.Message, bot_id: int, *, capture_access: bool) -> bool:
    """Accept only the verified pin. Never send a replacement or delete a message."""
    if PANEL_ID is None or PANEL_CHANNEL_ID is None:
        raise RuntimeError("GOD admission pin is not configured")
    if (message.id != PANEL_ID or message.channel.id != PANEL_CHANNEL_ID or not message.pinned
            or message.author.id != bot_id or message.content):
        raise RuntimeError("GOD admission pin identity mismatch")
    parts = [item.to_dict() for item in message.components]
    if button_ids(parts) != ([START, CAPTURE] if capture_access else [START]):
        raise RuntimeError("GOD admission controls do not match configured roles")
    if message.flags.components_v2:
        if message.embeds or len(parts) != 1 or parts[0]["type"] != 17:
            raise RuntimeError("Unexpected GOD admission container")
        return True
    if message.attachments or len(message.embeds) != 1:
        raise RuntimeError("Unexpected legacy admission media")
    footer = message.embeds[0].footer
    if not any(
        marker in (footer.text or "") or (footer.icon_url or "").endswith("#" + audit_delivery_fragment(marker))
        for marker in (APPLICATION_ENTRY_MARKER, *LEGACY_APPLICATION_ENTRY_MARKERS)
    ):
        raise RuntimeError("Missing GOD admission marker")
    return False
