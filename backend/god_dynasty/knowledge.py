from __future__ import annotations

from .community_settings import PUBLIC_ORIGIN, BRAND_IMAGE
from .config import DEFAULT_GUILD_ID

import os

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from .db import Database
from .outbox import KNOWLEDGE_TOPIC, OutboxService
from .web_repository import WebRepository


KNOWLEDGE_GUILD_ID = DEFAULT_GUILD_ID
KNOWLEDGE_CATEGORY_ID = int(os.getenv("GOD_KNOWLEDGE_CATEGORY_ID", "").strip() or "0")
KNOWLEDGE_CHANNELS = {
    1: "📚┃правила-проекта",
    2: "💰┃ограбления-и-рп",
    3: "🎮┃основы-игры",
    4: "🎯┃тактика-и-связь",
    5: "⚔️┃капты-и-события",
    6: "⌨️┃macro",
    7: "🎙️┃micro",
    8: "🎒┃inventory",
    9: "⚙️┃evolution",
}
TOPIC_NAMES = dict(zip(KNOWLEDGE_CHANNELS, (
    "Правила проекта", "Ограбления и RP", "Основы игры", "Связь в команде", "Капты и события",
    "Макроигра", "Личная игра", "Сборки инвентаря", "Видеоуроки",
), strict=True))
# This category ID identifies a forum topic, never a legacy text channel or CDN source.
TECH_HELP_CATEGORY_ID = 10
TOPIC_NAMES[TECH_HELP_CATEGORY_ID] = "Техническая помощь"
FORUM_KEY = "knowledge.forum.v1"
MEDIA_ROOT = PUBLIC_ORIGIN + "/api/me/knowledge/media/"
KNOWLEDGE_TITLE_LIMIT = 160
KNOWLEDGE_DESCRIPTION_LIMIT = 3800
KNOWLEDGE_IMAGE_LIMIT = 1500
_CARD_PREFIX = "knowledge.card:"
_CDN_HOSTS = {"cdn.discordapp.com", "media.discordapp.net"}
_ATTACHMENT_PATH = re.compile(r"/attachments/(\d{17,20})/\d{17,20}/[^/]+\.(?:png|jpe?g|gif|webp)\Z", re.I)


def knowledge_channels(forum: dict | None) -> dict[int, str]:
    if not forum or not isinstance(forum.get("threads"), dict):
        return KNOWLEDGE_CHANNELS
    thread_id = forum["threads"].get(str(TECH_HELP_CATEGORY_ID))
    if not all(re.fullmatch(r"[1-9][0-9]{0,19}", str(value)) for value in (forum.get("forum_id"), thread_id)):
        return KNOWLEDGE_CHANNELS
    return {**KNOWLEDGE_CHANNELS, TECH_HELP_CATEGORY_ID: TOPIC_NAMES[TECH_HELP_CATEGORY_ID]}


class KnowledgeInputError(ValueError):
    pass


class KnowledgeConflict(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class KnowledgeCard:
    channel_id: int
    id: str
    title: str
    description: str
    image_url: str | None
    version: int
    source_message_id: int | None = None

    def public(self) -> dict[str, object]:
        return {"id": self.id, "title": self.title, "description": self.description,
                "image_url": self.image_url, "version": self.version}

    def storage(self) -> dict[str, object]:
        return {**self.public(), "channel_id": self.channel_id, "source_message_id": self.source_message_id}


def knowledge_card_id(value: str) -> str:
    try:
        parsed = UUID(value)
    except (ValueError, TypeError):
        raise KnowledgeInputError("Некорректный ID карточки.") from None
    if str(parsed) != value or parsed.version not in {4, 5}:
        raise KnowledgeInputError("Некорректный ID карточки.")
    return value


def knowledge_image_url(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > KNOWLEDGE_IMAGE_LIMIT or any(
        char.isspace() or ord(char) < 32 or char == "\\" for char in value
    ):
        raise KnowledgeInputError("Некорректный адрес изображения.")
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise KnowledgeInputError("Некорректный адрес изображения.") from None
    if value.startswith(MEDIA_ROOT):
        knowledge_card_id(value[len(MEDIA_ROOT):])
        return value
    if parsed.scheme != "https" or parsed.fragment:
        raise KnowledgeInputError("Изображение должно иметь разрешённый HTTPS-адрес.")
    if value == BRAND_IMAGE:
        return value
    attachment = _ATTACHMENT_PATH.fullmatch(parsed.path)
    if (parsed.netloc in _CDN_HOSTS and attachment and int(attachment[1]) in KNOWLEDGE_CHANNELS
            and not any(part in parsed.path.lower() for part in ("%2f", "%5c"))):
        return value
    raise KnowledgeInputError("Вставьте ссылку на изображение из каналов базы знаний.")


def stable_embed_image(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.netloc not in _CDN_HOSTS:
        return value
    # Discord refreshes signed attachment references in embed image fields.
    return urlunsplit((parsed.scheme, "cdn.discordapp.com", parsed.path, "", ""))


def knowledge_fields(payload: Mapping[str, Any]) -> tuple[str, str, str | None, int]:
    title, description, version = (payload.get(key) for key in ("title", "description", "expected_version"))
    if not isinstance(title, str) or not 0 < _text_units(title.strip()) <= KNOWLEDGE_TITLE_LIMIT:
        raise KnowledgeInputError(f"Заголовок должен содержать от 1 до {KNOWLEDGE_TITLE_LIMIT} символов.")
    if not isinstance(description, str) or _text_units(description.strip()) > KNOWLEDGE_DESCRIPTION_LIMIT:
        raise KnowledgeInputError(f"Описание должно содержать не более {KNOWLEDGE_DESCRIPTION_LIMIT} символов.")
    if type(version) is not int or not 0 <= version < 2**31:
        raise KnowledgeInputError("Некорректная версия карточки.")
    return title.strip(), description.strip(), knowledge_image_url(payload.get("image_url")), version


def _text_units(value: str) -> int:
    try:
        return len(value.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        raise KnowledgeInputError("Текст содержит недопустимые символы.") from None


class KnowledgeService:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.outbox = OutboxService(database)

    @staticmethod
    def _card_key(channel_id: int, card_id: str) -> str:
        if channel_id not in TOPIC_NAMES:
            raise KnowledgeInputError("Канал не входит в базу знаний.")
        return f"{_CARD_PREFIX}{channel_id}:{knowledge_card_id(card_id)}"

    async def forum(self, *, connection=None) -> dict | None:
        sql = "SELECT value_json FROM service_settings WHERE setting_key=?"
        if connection is None:
            row = await self.database.fetchone(sql, (FORUM_KEY,))
        else:
            row = await (await connection.execute(sql, (FORUM_KEY,))).fetchone()
        return json.loads(row["value_json"]) if row else None

    async def library(self) -> list[dict]:
        forum = await self.forum()
        if not forum:
            return []
        result = []
        order = {item: index for index, item in enumerate(forum["order"])}
        for channel in await self._channels(forum):
            key = channel["channel_id"]
            cards = []
            for card in sorted(channel["cards"], key=lambda item: order.get(item["id"], len(order))):
                identifier = card["id"]
                picture = (card["image_url"] == MEDIA_ROOT + identifier and identifier in forum["media"])
                cards.append({"id": identifier, "title": card["title"], "description": card["description"],
                              "image_url": "/api/me/knowledge/media/" + identifier if picture else None})
            if cards:
                result.append({"channel_id": key, "name": TOPIC_NAMES[int(key)], "cards": cards})
        return result

    async def media(self, identifier: str) -> bytes | None:
        import asyncio
        import hashlib

        identifier = knowledge_card_id(identifier)
        forum = await self.forum()
        if not forum or identifier not in forum["media"]:
            return None
        path = self.database.path.parent / "knowledge-media" / (identifier + ".png")
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024:
            return None
        data = await asyncio.to_thread(path.read_bytes)
        if hashlib.sha256(data).hexdigest() != forum["media"][identifier]:
            return None
        return data

    async def channels(self) -> list[dict[str, object]]:
        return await self._channels(await self.forum())

    async def _channels(self, forum: dict | None) -> list[dict[str, object]]:
        names = knowledge_channels(forum)
        rows = await self.database.fetchall(
            "SELECT value_json FROM service_settings WHERE setting_key GLOB ? ORDER BY setting_key",
            (_CARD_PREFIX + "*",),
        )
        grouped: dict[int, list[dict[str, object]]] = {key: [] for key in names}
        for row in rows:
            card = KnowledgeCard(**json.loads(row["value_json"]))
            if card.channel_id in grouped:
                grouped[card.channel_id].append(card.public())
        return [{"channel_id": str(channel_id), "name": name, "cards": grouped[channel_id]}
                for channel_id, name in names.items()]

    async def card(self, channel_id: int, card_id: str) -> KnowledgeCard | None:
        row = await self.database.fetchone(
            "SELECT value_json FROM service_settings WHERE setting_key=?", (self._card_key(channel_id, card_id),),
        )
        return KnowledgeCard(**json.loads(row["value_json"])) if row else None

    async def save(
        self, channel_id: int, card_id: str, payload: Mapping[str, Any], *, actor_id: int,
        idempotency_key: str, repository: WebRepository, source_message_id: int | None = None,
    ) -> KnowledgeCard:
        key = self._card_key(channel_id, card_id)
        title, description, image_url, expected_version = knowledge_fields(payload)
        request_key = f"knowledge:save:{actor_id}:{idempotency_key}"
        async with self.database.transaction() as conn:
            forum = await self.forum(connection=conn)
            if channel_id not in knowledge_channels(forum):
                raise KnowledgeInputError("Раздел не привязан к теме форума базы знаний.")
            if image_url and image_url.startswith(MEDIA_ROOT):
                if image_url != MEDIA_ROOT + card_id or not forum or card_id not in forum["media"]:
                    raise KnowledgeInputError("Изображение не относится к этой статье.")
            elif forum and image_url and image_url != BRAND_IMAGE:
                raise KnowledgeInputError("Старые ссылки Discord отключены. Сохраните исходное изображение или очистите поле.")
            old_row = await (await conn.execute(
                "SELECT value_json FROM service_settings WHERE setting_key=?", (key,),
            )).fetchone()
            old_card = KnowledgeCard(**json.loads(old_row["value_json"])) if old_row else None
            if old_card and source_message_id is not None and old_card.source_message_id == source_message_id:
                return old_card
            receipt = await (await conn.execute(
                "SELECT payload_json FROM outbox WHERE dedupe_key=? AND topic=?", (request_key, KNOWLEDGE_TOPIC),
            )).fetchone()
            if receipt is not None:
                saved = KnowledgeCard(**json.loads(receipt["payload_json"]))
                requested = (channel_id, card_id, title, description, image_url, expected_version + 1)
                if requested != (saved.channel_id, saved.id, saved.title, saved.description, saved.image_url, saved.version):
                    raise KnowledgeConflict("Этот ключ запроса уже использован для другого изменения.")
                return saved
            if expected_version != (old_card.version if old_card else 0):
                raise KnowledgeConflict("Карточка изменилась. Загрузите текущую версию.")
            origin = old_card.source_message_id if old_card else source_message_id
            card = KnowledgeCard(channel_id, card_id, title, description, image_url, expected_version + 1, origin)
            storage = card.storage()
            await conn.execute(
                """INSERT INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES(?,?,?,?)
                ON CONFLICT(setting_key) DO UPDATE SET value_json=excluded.value_json,
                updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
                (key, json.dumps(storage, ensure_ascii=False), actor_id, datetime.now(UTC).isoformat()),
            )
            await self.outbox.enqueue(KNOWLEDGE_TOPIC, "knowledge_card", card_id, storage,
                                      dedupe_key=request_key, connection=conn)
            if source_message_id is None:
                await repository.audit(
                    actor_user_id=str(actor_id), action="knowledge_card_updated", target_type="knowledge_card",
                    target_id=card_id, detail={"channel_id": str(channel_id), "version": card.version, "result": "success"},
                    connection=conn,
                )
            return card


def imported_card_id(channel_id: int, message_id: int) -> str:
    return str(uuid5(NAMESPACE_URL, f"discord://{KNOWLEDGE_GUILD_ID}/{channel_id}/{message_id}"))
