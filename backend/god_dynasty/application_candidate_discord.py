from __future__ import annotations

from hashlib import sha256
from urllib.parse import urljoin

import discord

from .discord_ui import add_application_rejection_reason, audit_delivery_fragment, public_site_link


_NOTICES = {
    "new": ("Анкета отправлена", "Рекрутеры получили твою заявку. Напишем, если понадобится уточнение или собеседование.", 0x8B79B3),
    "needs_info": ("Нужно уточнить анкету", "Рекрутер ждёт ответа в твоём закрытом тикете.", 0xD4A24B),
    "interview": ("Дальше — собеседование", "Рекрутер согласует время и пришлёт приглашение в голосовой канал.", 0x6487BF),
    "accepted": ("Ты в GOD Dynasty", "Заявка одобрена. Семейная роль выдана, каналы семьи открыты.", 0x4EA479),
    "rejected": ("Заявка отклонена", "Актуальный срок повторной подачи увидишь по кнопке «Подать заявку».", 0xCD5067),
    "check_refused": ("Заявка закрыта", "Рекрутеры зафиксировали отказ от проверки.", 0xB76C53),
    "withdrawn": ("Заявка отозвана", "Анкету сняли с рассмотрения. Если передумаешь, можешь подать новую.", 0x7B8090),
}


def candidate_notice_nonce(marker: str) -> str:
    return "god-app-" + sha256(marker.encode()).hexdigest()[:16]


def candidate_notice(
    status: str, *, dashboard_url: str, marker: str, guild_id: int, entry_channel_id: int | None,
    ticket_channel_id: int | None = None, roster_channel_id: int | None = None,
    include_historical_claim: bool = False, public_base_url: str = "", public_reason: str | None = None,
) -> tuple[discord.Embed, discord.ui.View | None] | None:
    copy = _NOTICES.get(status)
    if status == "in_review" and include_historical_claim:
        copy = ("Анкета у рекрутера", "Рекрутер начал разбирать твою заявку.", 0x7B8090)
    if copy is None:
        return None
    title, description, colour = copy
    site_url = public_site_link(public_base_url)
    entry_url = (
        f"https://discord.com/channels/{guild_id}/{entry_channel_id}" if entry_channel_id
        else (urljoin(site_url, "/join") if site_url else None)
    )
    receipt_url = (site_url if status != "accepted" else None) or dashboard_url or entry_url
    if not receipt_url:
        return None
    embed = discord.Embed(title=title, description=description, colour=colour,
                          url=f"{receipt_url}#{audit_delivery_fragment(marker)}")
    if status == "rejected":
        add_application_rejection_reason(embed, public_reason)
    if status == "needs_info" and public_reason and public_reason.strip():
        embed.add_field(name="Что нужно уточнить", value=public_reason.strip()[:1000], inline=False)
    logo_origin = site_url or dashboard_url
    embed.set_author(name="GOD Dynasty", icon_url=urljoin(logo_origin, "/god-plus-logo.jpg") if logo_origin else None)
    if status == "accepted":
        url = f"https://discord.com/channels/{guild_id}/{roster_channel_id}" if roster_channel_id else None
        label = "Состав семьи"
    elif status in {"new", "needs_info", "interview"} and ticket_channel_id:
        url = f"https://discord.com/channels/{guild_id}/{ticket_channel_id}"
        label = "Мой тикет"
    else:
        url = entry_url
        label = "К заявкам" if status in {"withdrawn", "check_refused"} else "Статус заявки"
    if url is None and site_url is None:
        return embed, None
    view = discord.ui.View(timeout=None)
    if url is not None:
        view.add_item(discord.ui.Button(label=label, url=url))
    if site_url is not None:
        view.add_item(discord.ui.Button(label="Сайт GOD", url=site_url))
    return embed, view
