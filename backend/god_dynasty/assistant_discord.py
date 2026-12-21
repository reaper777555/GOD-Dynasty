"""Discord entry points for GOD's help panel and approved mention channels."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections import OrderedDict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

import discord

from .assistant import TOPICS, Answer, Corpus, LocalModel, answer_question, private_question


LOG = logging.getLogger(__name__)
_NO_MENTIONS = discord.AllowedMentions.none()
_LABELS = {"rules": "Правила", "mechanics": "Механики", "tech": "Техпомощь", "auto": "Задать вопрос"}
_EVIDENCE = {"official": "Официальный источник", "confirmed": "Исправление подтверждено автором", "hypothesis": "Гипотеза"}
_SNAPSHOT_NOTES = {"baseline": "Выгрузка · базовая сверка", "compared": "Выгрузка · повторная сверка",
                   "official_read": "Выгрузка · прочитано на форуме"}
_DIALOGUE_TTL = 900
_DIALOGUE_LIMIT = 1024
_RESET_DIALOGUE = frozenset({"новый вопрос", "забудь диалог", "сбросить диалог"})
_CONTEXTS = {"rules": "правила Majestic", "mechanics": "механики Majestic", "tech": "техническая помощь Majestic"}
_WIKI_URL = re.compile(
    r"(?<![\w./-])(?:(?:https?:)?//)?wiki\.majestic-rp\.ru(?![\w-]|\.\w)(?::\d+)?(?:[/?#][^\s<>)]*)?", re.I,
)


@dataclass(frozen=True, slots=True)
class DialogueTurn:
    question: str
    topic: str
    received_at: float


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _plain(text: str, limit: int) -> str:
    text = _WIKI_URL.sub("Wiki Majestic", text)
    return _clip(discord.utils.escape_markdown(discord.utils.escape_mentions(text)), limit)


def answer_embed(answer: Answer) -> discord.Embed:
    links = "\n".join(
        f"[{_plain(label, 90)}](<{url}>)" for label, url in answer.links if not _WIKI_URL.match(url)
    )
    description = _plain(answer.description, 1200)
    result = discord.Embed(title=_plain(answer.title, 200), description=description, colour=0x353D48)
    for entry in answer.entries:
        label = f"Пункт {entry.point} · {entry.title}" if entry.point else entry.title
        evidence = _EVIDENCE[entry.evidence]
        scope = "Весь проект" if entry.scope == "project" else entry.scope
        exception_note = ("\n**Исключения** · " + _plain(" · ".join(entry.exceptions), 320)) if entry.exceptions else ""
        status = _SNAPSHOT_NOTES.get(entry.provenance, f"{evidence} · проверено")
        provenance = f"\n{scope} · {status} {entry.checked_at:%d.%m.%Y}"
        if not _WIKI_URL.match(entry.url):
            provenance += f"\n[Источник](<{entry.url}>)"
        excerpt = entry.text.removeprefix(f"{entry.point} ") if entry.point else entry.text
        if len(answer.entries) == 1:
            result.title = _plain(label, 200)
            caution = "\n\nПеред решением о нарушении сверь действующую редакцию." if entry.status == "snapshot" else ""
            result.description = "\n\n".join(part for part in (
                description, f"{_plain(excerpt, 1300)}{exception_note}{caution}{provenance}",
            ) if part)
            break
        body = _plain(excerpt, 1024 - len(provenance) - len(exception_note))
        result.add_field(name=_plain(label, 200), value=body + exception_note + provenance, inline=False)
    if links:
        if result.fields:
            result.add_field(name="Ссылки по вопросу", value=links, inline=False)
        else:
            result.description = "\n\n".join(part for part in (result.description, links) if part)
    return result


class AssistantDiscord:
    def __init__(
        self, bot: discord.Client, *, channel_id: int, rules_path: Path | None = None,
        model_url: str | None = None, model_name: str | None = None, model: LocalModel | None = None,
        topic: str = "auto", server: str = "RU15", mention_channel_ids: Iterable[int] = (),
    ) -> None:
        self.bot = bot
        self.channel_id = int(channel_id)
        self.mention_channel_ids = frozenset(mention_channel_ids) | {self.channel_id}
        self.guild_id = int(bot.settings.guild_id)
        self.server = server
        self.topic = topic
        try:
            self.corpus = Corpus.from_file(rules_path)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            LOG.warning("GOD assistant knowledge file is invalid or unavailable", exc_info=False)
            self.corpus = Corpus()
        self.model = model
        if self.model is None and model_url:
            try:
                self.model = LocalModel(model_url, model_name)
            except ValueError:
                LOG.warning("GOD assistant model configuration is invalid")
        self.panel_view = AssistantPanelView(self)
        self._recent_messages: OrderedDict[int, float] = OrderedDict()
        self._recent_actors: OrderedDict[int, deque[float]] = OrderedDict()
        self._dialogues: OrderedDict[tuple[int, int, int, bool], DialogueTurn] = OrderedDict()
        self._replies: OrderedDict[tuple[int, int, int, int], DialogueTurn] = OrderedDict()

    def panel_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title="Помощь GOD",
            description="Выбери тему или начни сообщение с @GOD. Чтобы продолжить, ответь боту или нажми «Уточнить».",
            colour=0x353D48,
        )
        embed.set_footer(text="Права доступа к заявкам и журналам проверяются в их панелях")
        return embed

    def _admitted(self, guild_id: int | None, channel_id: int | None, actor, *, mention: bool = False) -> bool:
        channels = self.mention_channel_ids if mention else {self.channel_id}
        if (
            not self.channel_id or self.bot.diagnostic_only or guild_id != self.guild_id
            or channel_id not in channels or getattr(actor, "bot", False)
        ):
            return False
        return self.bot.access.is_member(actor) or self.bot.access.is_reviewer(actor)

    def _rate_limited(self, actor_id: int) -> bool:
        now = monotonic()
        timestamps = self._recent_actors.setdefault(actor_id, deque())
        while timestamps and now - timestamps[0] >= 12:
            timestamps.popleft()
        if len(timestamps) >= 4:
            return True
        timestamps.append(now)
        self._recent_actors.move_to_end(actor_id)
        while len(self._recent_actors) > 1024:
            self._recent_actors.popitem(last=False)
        return False

    def _question_view(self, owner_id: int, question: str, answer: Answer) -> discord.ui.View | None:
        if not answer.followup or not question or private_question(question):
            return None
        return AssistantFollowupView(self, owner_id, answer.topic, answer.context or _CONTEXTS.get(answer.topic, "помощь GOD"))

    def _dialogue(self, key: tuple[int, int, int, bool], now: float) -> DialogueTurn | None:
        turn = self._dialogues.get(key)
        if turn is not None and now - turn.received_at >= _DIALOGUE_TTL:
            del self._dialogues[key]
            return None
        return turn

    def _remember(self, key: tuple[int, int, int, bool], question: str, answer: Answer, now: float,
                  reply_id: int | None = None) -> None:
        if not answer.followup or not question or private_question(question):
            return
        turn = DialogueTurn(answer.context or _CONTEXTS.get(answer.topic, ""), answer.topic, now)
        if reply_id is not None and not key[3]:
            self._replies[(*key[:3], reply_id)] = turn
            while len(self._replies) > _DIALOGUE_LIMIT:
                self._replies.popitem(last=False)
        previous = self._dialogue(key, now)
        if previous is None or previous.received_at <= now:
            self._dialogues[key] = turn
            self._dialogues.move_to_end(key)
            while len(self._dialogues) > _DIALOGUE_LIMIT:
                self._dialogues.popitem(last=False)

    async def _answer(self, key: tuple[int, int, int, bool], question: str, *, topic: str,
                      prior_question: str = "") -> Answer:
        if question.casefold().strip(" .!?") in _RESET_DIALOGUE:
            for private in (False, True):
                self._dialogues.pop((*key[:3], private), None)
            for reply in tuple(self._replies):
                if reply[:3] == key[:3]:
                    del self._replies[reply]
            return Answer("Начинаем заново", "Задай новый вопрос.", followup=False)
        return await answer_question(self.corpus, self.model, question, server=self.server, topic=topic,
                                     prior_question=prior_question)

    async def on_message(self, message: discord.Message) -> bool:
        guild_id = getattr(message.guild, "id", None)
        if message.webhook_id is not None or not self._admitted(guild_id, message.channel.id, message.author, mention=True):
            return False
        me = self.bot.user
        now = monotonic()
        key = (guild_id, message.channel.id, message.author.id, False)
        reference_id = getattr(getattr(message, "reference", None), "message_id", None)
        reply_key = (*key[:3], reference_id)
        referenced = self._replies.get(reply_key) if reference_id is not None else None
        if referenced is not None and now - referenced.received_at >= _DIALOGUE_TTL:
            del self._replies[reply_key]
            referenced = None
        mentioned = bool(me and any(member.id == me.id for member in message.mentions))
        if not mentioned and referenced is None:
            return False
        content = message.content or ""
        mention = re.search(rf"<@!?{me.id}>", content) if mentioned else None
        if mention is None and referenced is None:
            return False
        while self._recent_messages and (now - next(iter(self._recent_messages.values())) > 120 or len(self._recent_messages) >= 1024):
            self._recent_messages.popitem(last=False)
        if message.id in self._recent_messages or self._rate_limited(message.author.id):
            return True
        self._recent_messages[message.id] = now
        question = re.sub(rf"<@!?{me.id}>", " ", content).strip(" \t\r\n,;:—-") if mention else content.strip()
        turn = referenced or self._dialogue(key, now)
        if not question and getattr(message, "attachments", ()):
            answer = Answer(
                "Нужен текст вопроса",
                "Опиши проблему словами или перепиши точный текст ошибки со скриншота.",
                followup=False,
            )
        else:
            answer = await self._answer(
                key, question, topic=turn.topic if turn and turn.topic in TOPICS else self.topic,
                prior_question=turn.question if turn else "",
            )
        try:
            sent = await message.reply(
                embed=answer_embed(answer), view=self._question_view(message.author.id, question, answer),
                mention_author=False, allowed_mentions=_NO_MENTIONS,
            )
        except discord.HTTPException:
            LOG.warning("Discord rejected GOD assistant reply")
        else:
            reply_id = getattr(sent, "id", None)
            self._remember(key, question, answer, now, reply_id if type(reply_id) is int else None)
        return True

    async def open_question(
        self, interaction: discord.Interaction, *, topic: str, prior_question: str = "", owner_id: int | None = None,
    ) -> None:
        if not self._admitted(interaction.guild_id, interaction.channel_id, interaction.user, mention=owner_id is not None) or (
            owner_id is not None and owner_id != interaction.user.id
        ):
            await interaction.response.send_message("Эта форма недоступна.", ephemeral=True)
            return
        await interaction.response.send_modal(AssistantQuestionModal(self, interaction.user.id, topic, prior_question))

    async def submit_question(
        self, interaction: discord.Interaction, *, owner_id: int, topic: str, question: str, prior_question: str,
    ) -> None:
        if interaction.user.id != owner_id or not self._admitted(
            interaction.guild_id, interaction.channel_id, interaction.user, mention=bool(prior_question),
        ):
            await interaction.response.send_message("Эта форма недоступна.", ephemeral=True)
            return
        if self._rate_limited(owner_id):
            await interaction.response.send_message("Подождите несколько секунд перед следующим вопросом.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = monotonic()
        key = (interaction.guild_id, interaction.channel_id, owner_id, True)
        turn = self._dialogue(key, now)
        answer = await self._answer(
            key, question, topic=turn.topic if topic == "auto" and turn else topic,
            prior_question=prior_question or (turn.question if turn else ""),
        )
        await interaction.edit_original_response(
            embed=answer_embed(answer), view=self._question_view(owner_id, question, answer), allowed_mentions=_NO_MENTIONS,
        )
        self._remember(key, question, answer, now)


class AssistantQuestionModal(discord.ui.Modal):
    def __init__(self, controller: AssistantDiscord, owner: int, topic: str, prior_question: str) -> None:
        super().__init__(title=_LABELS.get(topic, "Уточнить вопрос"), timeout=600)
        self.controller = controller
        self.owner = owner
        self.topic = topic
        self.prior_question = prior_question
        self.question = discord.ui.TextInput(
            label="Ваш вопрос", style=discord.TextStyle.paragraph,
            placeholder="Не указывайте пароли, токены и личные данные", max_length=700,
        )
        self.add_item(self.question)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.controller.submit_question(
            interaction, owner_id=self.owner, topic=self.topic, question=self.question.value, prior_question=self.prior_question,
        )


class AssistantQuestionButton(discord.ui.Button):
    def __init__(self, controller: AssistantDiscord, topic: str) -> None:
        super().__init__(
            label=_LABELS[topic], custom_id=f"god:assistant:ask:{topic}:v1",
            style=discord.ButtonStyle.primary if topic == "auto" else discord.ButtonStyle.secondary,
        )
        self.controller = controller
        self.topic = topic

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.controller.open_question(interaction, topic=self.topic)


class AssistantPanelView(discord.ui.View):
    def __init__(self, controller: AssistantDiscord) -> None:
        super().__init__(timeout=None)
        for topic in ("auto", "rules", "mechanics", "tech"):
            self.add_item(AssistantQuestionButton(controller, topic))
        self.controller = controller

    @discord.ui.button(label="Моя заявка", style=discord.ButtonStyle.secondary, custom_id="god:assistant:application:v1", row=1)
    async def application(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if not self.controller._admitted(interaction.guild_id, interaction.channel_id, interaction.user):
            await interaction.response.send_message("Эта панель недоступна.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.controller.bot.show_application_status(interaction)


class AssistantFollowupView(discord.ui.View):
    def __init__(self, controller: AssistantDiscord, owner_id: int, topic: str, prior_question: str) -> None:
        super().__init__(timeout=600)
        self.controller = controller
        self.owner_id = owner_id
        self.topic = topic
        self.prior_question = prior_question

    @discord.ui.button(label="Уточнить", style=discord.ButtonStyle.secondary)
    async def clarify(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.controller.open_question(
            interaction, topic=self.topic, prior_question=self.prior_question, owner_id=self.owner_id,
        )
