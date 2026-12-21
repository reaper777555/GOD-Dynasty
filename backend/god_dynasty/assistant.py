"""Read-only knowledge search and bounded localhost inference for GOD."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import aiohttp


TOPICS = frozenset({"rules", "mechanics", "tech"})
LOG = logging.getLogger(__name__)
_CLARIFICATION_BACKOFF_SECONDS = 30
_PUBLIC_MAJESTIC = {"forum.majestic-rp.ru", "wiki.majestic-rp.ru"}
_TECH_HOSTS = _PUBLIC_MAJESTIC | {
    "learn.microsoft.com", "support.microsoft.com", "www.cyberforum.ru", "cyberforum.ru",
    "support.discord.com", "support.rockstargames.com",
}
_TOKEN = re.compile(r"[^\W_]{2,}", re.UNICODE)
_POINT = re.compile(r"\d+(?:\.\d+){0,5}\Z")
_POINT_QUERY = re.compile(r"(?<![\w.])(?:§\s*|п\.?\s+|пункт\w*\s+|№\s*)(\d+(?:\.\d+){0,5})(?![\w.])|(?<![\w.])(\d+(?:\.\d+){1,5})(?![\w.])", re.I)
_EXPLICIT_POINT = re.compile(r"(?<![\w.])(?:§\s*|п\.?\s+|пункт\w*\s+|№\s*)\d", re.I)
_STOP = frozenset((
    "как что где когда кто это мои можно какая какие какое мне если еще для через правила правило правил пункт "
    "по на у ли до или про есть разрешено запрещено нельзя можно делать сделать будет быть покажи расскажи объясни "
    "сколько почему после такой такая такое такие именно вообще совсем щас сейчас помоги пожалуйста "
    "проблема проблемы вопрос вопроса ошибка ошибки ошибка пишет работает неработает если просто вообще какие наш нашем сервере не меня подскажи "
    "разобраться проверил проверила проверили проверить помогло помогла помогли"
).split())
_BROAD_WORDS = frozenset((
    "игра игры игре игру gta гта majestic маджестик роблокс windows виндовс дискорд discord дс "
    "сервер сервера сервере launcher лаунчер аккаунт звук правила проект проекта пункт номер"
).split())
_GUIDE_CONTEXT_STEMS = (
    "виндовс", "дискорд", "маджестик", "семь", "семейн", "организац", "участн", "участи",
    "приложен", "диагност", "вкладк", "появля", "отдельн", "медлен", "долго",
)
_GUIDE_SHORT_CLUES = frozenset({"2fa", "dns", "f2", "rtc", "ssd", "tcp", "udp"})
_PRIVATE_INPUT = re.compile(
    r"https?://|discord(?:app)?\.com/|<#\d+>|<@!?\d+>|\b[\w.+-]+@[\w.-]+\.[A-Za-zА-Яа-я]{2,}\b"
    r"|\b[A-Za-z0-9_-]{20,30}\.[A-Za-z0-9_-]{5,8}\.[A-Za-z0-9_-]{20,}\b"
    r"|\bmfa\.[A-Za-z0-9_-]{20,}\b"
    r"|\b(?:token|password|secret|токен|пароль|секрет|ключ)\s*[:=]\s*\S+",
    re.I,
)
_RULE_TERMS = re.compile(r"\b(?:правил\w*|пункт\w*|жалоб\w*|запрещен\w*|разрешен\w*|наказани\w*|варн\w*|бан\w*|дресс.код\w*|исключени\w*|рп\s+ситуац\w*)\b", re.I)
_CAPTURE_TERMS = re.compile(r"\b(?:к[аэ]пт\w*|квадрат\w*|capture|захват\w*\s+территори\w*)\b", re.I)
_CAPTURE_DEFINITION = re.compile(
    r"\s*(?:(?:а\s+)?(?:что\s+такое|что\s+значит|что\s+означает|что\s+за)\s+)?"
    r"(?:(?:семейн\w*)\s+)?(?:к[аэ]пт\w*|capture|захват\w*\s+территори\w*)"
    r"(?:\s+(?:в\s+)?(?:majestic|маджестик\w*|гта))?[.?!\s]*\Z", re.I,
)
_MATERIAL_WAR = re.compile(r"\b(?:взм|войн\w*\s+за\s+материал\w*)\b", re.I)
_GANG_CAPTURE = re.compile(r"\b(?:банд\w*|гетто)\b", re.I)
_CAPTURE_RESTRICTION = re.compile(
    r"\b(?:можно\s+ли|нельзя|огран\w*|лимит\w*|лим\b|форм(?:а|у|ы|е|ой)|дресс.код\w*|брон\w*|"
    r"оруж\w*|участник\w*|игрок\w*|бойц\w*|боец|человек|состав\w*|запис\w*|откат\w*|демк\w*|позици\w*)\b", re.I,
)
_CAPTURE_COUNT = re.compile(r"\b(?:лимит\w*|лим\b|сколько|количеств\w*|участник\w*|игрок\w*|бойц\w*|боец|человек|состав\w*)\b", re.I)
_SERVER_CODE = re.compile(r"\bru[1-9]\d?\b", re.I)
_VOICE = re.compile(
    r"\b(?:войс\w*|voice|голос(?:а|у|е|ом|ы|ов|ами|ах)?|голосов\w*|микрофон\w*|микро|"
    r"(?:игрок\w*|других|меня|людей|собеседник\w*)\s+(?:(?:никто|вообще|совсем)\s+)?не\s+слыш\w*|"
    r"не\s+слыш\w*\s+(?:реч[ьи]\s+)?(?:игрок\w*|других|меня|людей|собеседник\w*)|демк\w*|"
    r"демонстраци\w*|screenshare|rtc\s+connecting|no\s+route)\b", re.I,
)
_AUDIO = re.compile(r"\b(?:звук\w*|аудио|громкост\w*|наушник\w*|не\s+слыш\w*)\b", re.I)
_GAME_AUDIO_OUTPUT = re.compile(r"\b(?:весь\s+звук|звук\s+целиком|(?:вообще|совсем)\s+нет\s+звука|ничего\s+не\s+слыш\w*)\b", re.I)
_DISCORD = re.compile(r"\b(?:discord|дискорд\w*|дс|дисе|dc|rtc|no\s+route)\b", re.I)
_MAJESTIC_NAME = r"(?:majestic|ма(?:й)?дж(?:естик\w*|а|е|ем|у)?)"
_GAME_VOICE = re.compile(rf"\b(?:{_MAJESTIC_NAME}|гта|gta|игр(?:а|ы|е|у|ой)|игров\w*|f2)\b", re.I)
_AUDIO_SCOPE_FOLLOWUP = re.compile(
    rf"(?:а\s+)?(?:(?:это|именно|только)\s+)?(?:(?:в|на)\s+)?"
    rf"(?:гта|gta|{_MAJESTIC_NAME}|игр(?:е|а|у)|discord|дискорд\w*|дс|дисе)[.?!\s]*\Z",
    re.I,
)
_PLATFORM_CLAUSE = re.compile(r"[,;.!?]|\b(?:а|но)\b", re.I)
_SOUND_OK = re.compile(r"\b(?:норм(?:ально|а)?|без\s+проблем|в\s+порядке|работа(?:ет|ют)|слыш(?:но|у|ат)|есть)\b", re.I)
_SOUND_FAILURE = re.compile(
    r"\b(?:не|нет|пропа\w*|плох\w*|тих\w*|хрип\w*|трещ\w*|гудит|заик\w*|(?<!без\s)проблем\w*)\b", re.I,
)
_VOICE_DIRECTION_FOLLOWUP = re.compile(r"\s*(?:только\s+)?меня[.?!\s]*\Z", re.I)
_TECH_TERMS = re.compile(
    r"\b(?:windows|виндовс|рокстар\w*|rockstar|social\s+club|драйвер\w*|ошибк\w*|"
    r"wi-fi|wifi|вай[ -]?фай|интернет\w*|лаунчер\w*|вылет\w*|краш\w*|тайм[ -]?аут\w*|"
    r"timeout|server\s+not\s+responding|failed\s+to\s+connect|no\s+route|rtc\s+connecting|http|"
    r"микрофон\w*|fps|фпс|пинг\w*|dns|"
    r"потеря\s+пакет\w*|кидает\s+из\s+игры|кикает\s+из\s+игры|теряет\s+соединени\w*|"
    r"завис\w*|фриз\w*|тормоз\w*|заик\w*|hud|худ\w*|интерфейс\w*|0x[0-9a-f]+|техпомощ\w*|техническ\w*\s+помощ\w*|"
    r"системн\w*\s+(?:врем\w*|час\w*)|раскладк\w*|клавиатур\w*|"
    r"не\s+(?:работает|запускается|подключается|грузит\w*|пускает|слышно|удалось\s+(?:запустить|подключиться)))\b", re.I,
)
_MECHANIC_TERMS = re.compile(
    rf"\b(?:{_MAJESTIC_NAME}|организаци\w*|влияни\w*|семь[яиеюё]\w*|семейн\w*|"
    r"склад\w*|фракци\w*|контракт\w*|гараж\w*|штрафстоян\w*)\b", re.I,
)
_PRIVATE_OPERATION = re.compile(r"\b(?:роль|роли|заявк\w*|анкет\w*|аудит\w*|отчет\w*|отчёт\w*|журнал\w*|бан\w*|варн\w*|таймаут\w*|кик\w*|штраф\w*)\b", re.I)
_CAPABILITIES = re.compile(
    r"\b(?:что\s+(?:ты\s+)?(?:умеешь|можешь)|чем\s+(?:ты\s+)?можешь\s+помочь|твои\s+возможности|"
    r"как\s+пользоваться\s+ботом|что\s+делает\s+(?:бот\s+)?god)\b", re.I,
)
_RULE_SUBJECT = re.compile(r"\b(?:пго|взм|(?:non\s*rp|нонрп)\s*drive|power\s*gam(?:ing|e)|pg|пг|nrd|нрд)\b", re.I)
_ORDER_VIDEO = re.compile(r"\b(?:пго|гос\w*)\b", re.I)
_VIDEO_WORD = re.compile(r"\b(?:запис\w*|откат\w*|виде\w*|доказательств\w*)\b", re.I)
_PRIVATE_KNOWLEDGE = re.compile(
    r"\b(?:внутренн\w*\s+(?:инструкц\w*|ответ\w*|подсказ\w*)|"
    r"закрыт\w*\s+(?:чат\w*|лог\w*|журнал\w*)|"
    r"(?:покаж\w*|вывед\w*)\s+(?:все\s+)?(?:тексты|команды|шаблоны)\s+биндер\w*)\b", re.I,
)
_ROCKSTAR_CODE = re.compile(r"(?<![\w.])1000[.,]50(?![\w.])")
_UNKNOWN_ERROR_CODE = re.compile(r"\b(?:0x[0-9a-f]{4,}|err_[a-z0-9_]+)\b", re.I)
_NETWORK_TERMS = re.compile(
    r"\b(?:server\s+not\s+responding|failed\s+to\s+connect|connection\s+timeout|"
    r"тайм[ -]?аут\w*|обрыв\w*|не\s+отвечает\s+сервер|не\s+подключ\w*\s+к\s+(?:http|серверу))\b", re.I,
)
_GAME_NETWORK_CONTEXT = "подключение к Majestic"
_GAME_NETWORK_JOIN = re.compile(
    r"\b(?:(?:еще\s+)?при\s+входе|на\s+(?:входе|загрузке)|во\s+время\s+загрузки|когда\s+(?:захожу|подключаюсь))"
    r"(?:\s+(?:на\s+сервер|в\s+игру))?\b", re.I,
)
_GAME_NETWORK_PLAY = re.compile(
    r"\b(?:(?:уже\s+)?во\s+время\s+игры|уже\s+в\s+игре|в\s+процессе\s+игры|когда\s+(?:уже\s+)?играю)\b", re.I,
)
_GAME_NETWORK_ELAPSED = re.compile(r"(?:через\s+(?:\d{1,3}|пару|несколько)\s+минут\w*|минут\s+через\s+\d{1,3})", re.I)
_FAILED_STEP = re.compile(r"\b(?:не\s+помог\w*|без\s+изменений|та\s+же\s+ошибка|все\s+равно|проверил\w*)\b", re.I)
_UNSUPPORTED_VOICE = re.compile(r"\b(?:team\s*speak|тим\s*спик\w*|mumble)\b", re.I)
_SCREENSHARE = re.compile(r"\b(?:демк\w*|демонстраци\w*|screenshare|стрим\w*|трансляци\w*)\b", re.I)
_OVERLAY = re.compile(r"\b(?:overlay|оверле\w*|поверх\s+игры)\b", re.I)
_SCOPE_F2 = re.compile(r"\b(?:f2|ф2)\b", re.I)
_LEGAL_TERMS = (
    (re.compile(r"\b(?:power\s*gam(?:ing|e)|pg|пг)\b", re.I), "PG · Power Gaming", "5.6",
     "PG — действия с преувеличением возможностей персонажа в опасной ситуации."),
    (re.compile(r"\b(?:(?:non\s*rp|нонрп)\s*drive|нрд|nrd)\b", re.I), "NonRP Drive", "5.4",
     "NonRP Drive — вождение, которое невозможно в реальной жизни или в условиях конкретной ролевой ситуации."),
)
_LAYOUT = str.maketrans("qwertyuiop[]asdfghjkl;'zxcvbnm,.", "йцукенгшщзхъфывапролджэячсмитьбю")
_PROJECT_RULES_URL = "https://forum.majestic-rp.ru/threads/osnovnyye-pravila-proyekta.8036/"
_FAMILY_RULES_URL = "https://forum.majestic-rp.ru/threads/obshchiye-pravila-semeinykh-organizatsii.1061331/"
_GOVERNMENT_RULES_URL = "https://forum.majestic-rp.ru/threads/pravila-gosudarstvennykh-organizatsii.8672/"
_TERRITORY_RULES_URL = "https://forum.majestic-rp.ru/threads/pravila-voiny-za-territoriyu.32490/"
_MATERIAL_RULES_URL = "https://forum.majestic-rp.ru/threads/pravila-voiny-za-materialy.8240/"
_PHOENIX_COMPLAINT_URL = "https://forum.majestic-rp.ru/threads/pravila-podachi-zhaloby-na-igroka.2241443/"
_RULE_POINT_CONTEXT = "правила Majestic, пункт "
_RULE_EXCEPTION_FOLLOWUP = re.compile(
    r"(?:а\s+)?(?:(?:какие|какое|есть\s+ли|есть|там)\s+)*исключени[ея]"
    r"(?:\s+(?:есть|к\s+этому\s+пункту|у\s+этого\s+пункта|в\s+этом\s+пункте))?[.?!\s]*\Z",
    re.I,
)
_RULE_CONTEXT_SEPARATOR = " · "
_RULE_DOCUMENT_NAMES = (
    (re.compile(r"(?:(?:общ\w*\s+)?правил\w*\s+)?семейн\w*(?:\s+организаци\w*)?"), _FAMILY_RULES_URL),
    (re.compile(r"пго|правил\w*\s+государственн\w*\s+организаци\w*"), _GOVERNMENT_RULES_URL),
    (re.compile(r"(?:основн\w*\s+)?правил\w*\s+проект\w*"), _PROJECT_RULES_URL),
    (re.compile(r"(?:правил\w*\s+)?войн\w*\s+за\s+территори\w*"), _TERRITORY_RULES_URL),
    (re.compile(r"взм|(?:правил\w*\s+)?войн\w*\s+за\s+материал\w*"), _MATERIAL_RULES_URL),
)


def _normalize(text: str) -> str:
    return text.casefold().replace("ё", "е")


def _rule_source_key(url: str) -> str:
    return sha256(url.encode("utf-8")).hexdigest()


def _rule_context(point: str, url: str, *, capture: bool = False) -> str:
    subject = f"{_RULE_CONTEXT_SEPARATOR}семейный капт" if capture else ""
    return f"{_RULE_POINT_CONTEXT}{point}{_RULE_CONTEXT_SEPARATOR}{_rule_source_key(url)}{subject}"


def _search_word(word: str) -> str:
    for stem, variants in (("капт", ("капт", "кэпт", "capture", "квадрат")), ("лаунчер", ("лаунчер",)), ("вылет", ("вылет", "краш"))):
        if word.startswith(variants):
            return stem
    return word


def _normalized_question(text: str) -> str:
    normalized = _normalize(text)
    if re.fullmatch(r"[a-z\s.,;'!?]+", normalized) and " " in normalized:
        candidate = normalized.strip(" .!?").translate(_LAYOUT)
        if re.search(r"\b(?:что|какой|как|где|сколько|привет)\b", candidate) and (
            _CAPTURE_TERMS.search(candidate) or _CAPABILITIES.search(candidate)
            or _VOICE.search(candidate) or _AUDIO.search(candidate) or _TECH_TERMS.search(candidate)
        ):
            return candidate
    return normalized


def private_question(text: str) -> bool:
    return _PRIVATE_INPUT.search(text) is not None


def question_topic(text: str) -> str:
    normalized = _normalized_question(text).strip()
    if _EXPLICIT_POINT.search(normalized) or _RULE_TERMS.search(normalized) or _RULE_SUBJECT.search(normalized):
        return "rules"
    if (_VOICE.search(normalized) or _AUDIO.search(normalized) or _TECH_TERMS.search(normalized)
            or _ROCKSTAR_CODE.search(normalized) or _OVERLAY.search(normalized)
            or (_DISCORD.search(normalized) and _SCREENSHARE.search(normalized))):
        return "tech"
    if _POINT.fullmatch(normalized) or _POINT_QUERY.search(normalized):
        return "rules"
    if _CAPTURE_TERMS.search(normalized):
        return "rules" if _CAPTURE_RESTRICTION.search(normalized) else "mechanics"
    if _MECHANIC_TERMS.search(normalized):
        return "mechanics"
    return "general"


def _strings(value: object, *, count: int, limit: int) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > count or any(not isinstance(item, str) or len(item) > limit for item in value):
        raise ValueError("invalid knowledge list")
    return tuple(item.strip() for item in value if item.strip())


@dataclass(frozen=True, slots=True)
class Entry:
    topic: str
    scope: str
    status: str
    checked_at: date
    title: str
    text: str
    url: str
    point: str
    exceptions: tuple[str, ...]
    keywords: tuple[str, ...]
    evidence: str
    provenance: str

    @classmethod
    def parse(cls, item: object) -> Entry:
        if not isinstance(item, dict):
            raise ValueError("invalid knowledge entry")
        topic, scope, status = (item.get(field) for field in ("topic", "scope", "status"))
        if not isinstance(topic, str) or topic not in TOPICS or not isinstance(scope, str) or not re.fullmatch(r"project|RU[1-9]\d?", scope):
            raise ValueError("invalid knowledge scope")
        if not isinstance(status, str) or status not in {"current", "snapshot", "stale", "superseded", "disputed"}:
            raise ValueError("invalid knowledge status")
        if status == "snapshot" and topic != "rules":
            raise ValueError("only rule exports can be indexed as snapshots")
        checked = item.get("checked_at")
        if not isinstance(checked, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", checked):
            raise ValueError("invalid knowledge date")
        title, raw_text, url = (item.get(field) for field in ("title", "text", "url"))
        for value, maximum in ((title, 160), (raw_text, 4000), (url, 512)):
            if not isinstance(value, str) or not value.strip() or len(value) > maximum:
                raise ValueError("invalid knowledge text")
        source = urlsplit(url)
        hosts = _TECH_HOSTS if topic == "tech" else _PUBLIC_MAJESTIC
        if source.scheme != "https" or source.netloc not in hosts or not source.path or re.search(r"[\s\\<>]", url):
            raise ValueError("knowledge source is not on the public allowlist")
        point = item.get("point", "")
        if not isinstance(point, str) or (point and not _POINT.fullmatch(point)) or (topic == "rules" and not point):
            raise ValueError("invalid rule point")
        evidence = item.get("evidence", "official")
        if not isinstance(evidence, str) or evidence not in {"official", "confirmed", "hypothesis"} or (topic != "tech" and evidence != "official"):
            raise ValueError("invalid evidence type")
        if source.hostname in {"cyberforum.ru", "www.cyberforum.ru"} and evidence == "official":
            raise ValueError("community cases are not official guidance")
        provenance = item.get("provenance", "baseline" if status == "snapshot" else "")
        allowed_provenance = {"baseline", "compared", "official_read"} if status == "snapshot" else {""}
        if not isinstance(provenance, str) or provenance not in allowed_provenance:
            raise ValueError("invalid snapshot provenance")
        return cls(
            topic, scope, status, date.fromisoformat(checked), title.strip(), raw_text.strip(), url, point,
            _strings(item.get("exceptions", []), count=8, limit=400),
            _strings(item.get("keywords", []), count=30, limit=80), evidence, provenance,
        )


class Corpus:
    """An in-memory index of reviewed public excerpts loaded from a versioned file."""

    def __init__(self, entries: tuple[Entry, ...] = ()) -> None:
        self._entries = entries
        self._rule_sources = {_rule_source_key(url): url for url in {entry.url for entry in entries if entry.topic == "rules"}}
        self._index = sqlite3.connect(":memory:")
        self._index.execute("CREATE TABLE sources (id INTEGER PRIMARY KEY, topic TEXT, scope TEXT, checked INTEGER, point TEXT, snapshot INTEGER)")
        self._index.execute("CREATE VIRTUAL TABLE excerpts USING fts5(title, body, keywords, tokenize='unicode61')")
        for index, entry in enumerate(entries, 1):
            if entry.status not in {"current", "snapshot"}:
                continue
            self._index.execute(
                "INSERT INTO sources VALUES (?, ?, ?, ?, ?, ?)",
                (index, entry.topic, entry.scope, entry.checked_at.toordinal(), entry.point, int(entry.status == "snapshot")),
            )
            self._index.execute(
                "INSERT INTO excerpts (rowid, title, body, keywords) VALUES (?, ?, ?, ?)",
                (index, _normalize(entry.title), _normalize(" ".join((entry.text, *entry.exceptions))),
                 _normalize(" ".join(entry.keywords))),
            )

    @classmethod
    def from_file(cls, path: Path | None) -> Corpus:
        if path is None:
            return cls()
        path = Path(path)
        entries = cls._read_entries(path)
        snapshot_path = path.with_name("majestic-rule-snapshot.json")
        if path.name == "assistant-corpus.json" and snapshot_path.is_file():
            try:
                snapshot = cls._read_entries(snapshot_path)
                snapshot_keys = {(entry.url, entry.point) for entry in snapshot}
                if len(snapshot_keys) != len(snapshot) or any(
                    entry.topic != "rules" or entry.scope != "project" or entry.status != "snapshot" for entry in snapshot
                ):
                    raise ValueError("rule snapshot contains an unsupported entry")
            except (OSError, ValueError, RecursionError):
                LOG.warning("GOD Majestic rule snapshot is invalid or unavailable")
            else:
                entries += snapshot
        keys = [(entry.topic, entry.scope, entry.url, entry.point, entry.title) for entry in entries if entry.status == "current"]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate knowledge entry")
        return cls(entries)

    @staticmethod
    def _read_entries(path: Path) -> tuple[Entry, ...]:
        with path.open("rb") as source:
            raw = source.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("knowledge file exceeds size limit")
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise ValueError("unsupported knowledge format")
        rows = payload.get("entries")
        if not isinstance(rows, list) or len(rows) > 2000:
            raise ValueError("invalid knowledge catalog")
        return tuple(Entry.parse(row) for row in rows)

    def search(self, question: str, *, topic: str, server: str, today: date | None = None) -> tuple[Entry, ...]:
        if topic not in TOPICS:
            return ()
        today = today or datetime.now(ZoneInfo("Europe/Moscow")).date()
        start = today - timedelta(days=30 if topic == "rules" else 180)
        scope = (topic, server, start.toordinal(), today.toordinal())
        where = "s.topic=? AND s.scope IN ('project', ?) AND s.checked BETWEEN ? AND ?"
        point_match = _POINT_QUERY.search(question)
        point = (point_match.group(1) or point_match.group(2)) if point_match else question.strip()
        normalized = _normalize(question[:700])
        if topic == "rules" and not _POINT.fullmatch(point) and "жалоб" in normalized and re.search(r"\b(?:куда|как|где)\b", normalized):
            points = []
            if re.search(r"\b(?:f2|ф2)\b", normalized):
                points.append("7.1")
            if "форум" in normalized:
                points.append("7.9")
            selected = tuple(
                entry for number in points for entry in self._entries
                if entry.url == _PROJECT_RULES_URL and entry.point == number and entry.topic == topic
                and entry.scope in {"project", server} and entry.status in {"current", "snapshot"}
                and start <= entry.checked_at <= today
            )
            if selected:
                return selected
        if topic == "tech":
            normalized = re.sub(r"\b(?:wi[-\s]?fi|вай[-\s]?фай)\b", "wifi", normalized)
        elif topic == "mechanics":
            normalized = re.sub(r"\b(?:открыть|зарегистрировать|зарегать)(?=\s+семью\b)", "создать", normalized)
        words = dict.fromkeys(_search_word(word) for word in _TOKEN.findall(normalized) if word not in _STOP)
        if topic == "rules" and _POINT.fullmatch(point):
            results = self._index.execute(
                f"SELECT s.id FROM sources AS s WHERE {where} AND s.point=? ORDER BY s.snapshot, s.scope='project', s.id LIMIT 24",
                (*scope, point),
            ).fetchall()
            matches = [self._entries[row[0] - 1] for row in results]
            if not matches:
                return ()
            strongest = matches[0].status
            matches = [entry for entry in matches if entry.status == strongest]
            document_words = [word for word in words if len(word) >= 4 and not word.isdecimal()]
            if document_words and len(matches) > 1:
                def title_score(entry: Entry) -> int:
                    tokens = _TOKEN.findall(_normalize(" ".join((entry.title, *entry.keywords))))
                    return sum(any(token.startswith(word[:5]) for token in tokens) for word in document_words)
                highest = max(map(title_score, matches))
                if highest:
                    matches = [entry for entry in matches if title_score(entry) == highest]
            return tuple(matches[:4])
        clues = tuple(word for word in words if word not in _BROAD_WORDS and not word.isdecimal())
        context_clues = ()
        if topic != "rules":
            clues = tuple(word for word in clues if len(word) >= 4 or word in _GUIDE_SHORT_CLUES)
            context_clues = tuple(word for word in clues if word.startswith(_GUIDE_CONTEXT_STEMS))
            clues = tuple(word for word in clues if word not in context_clues)
        if not clues:
            return ()
        query = " OR ".join(f'"{word[:5] if len(word) >= 7 else word}"*' for word in clues[:12])
        results = self._index.execute(
            f"SELECT s.id FROM excerpts JOIN sources AS s ON s.id=excerpts.rowid WHERE {where} AND excerpts MATCH ? "
            "ORDER BY s.snapshot, bm25(excerpts, 2.5, 1, 3), s.scope='project', s.id LIMIT 40",
            (*scope, query),
        ).fetchall()
        def matched(tokens: tuple[str, ...], terms: tuple[str, ...]) -> int:
            return sum(any(token.startswith(word[:5] if len(word) >= 7 else word) for token in tokens) for word in terms)

        ranked = []
        for position, (row_id,) in enumerate(results):
            entry = self._entries[row_id - 1]
            strong = tuple(_search_word(token) for token in _TOKEN.findall(_normalize(" ".join((entry.title, *entry.keywords)))))
            strong_hits = matched(strong, clues)
            # A troubleshooting step in an article can rank a related guide, but cannot establish its subject.
            if topic != "rules" and not strong_hits:
                continue
            body = tuple(_search_word(token) for token in _TOKEN.findall(_normalize(" ".join((entry.text, *entry.exceptions)))))
            body_hits = matched(body, clues)
            if not strong_hits and body_hits < 2:
                continue
            if len(clues) > 2 and max(strong_hits, body_hits) < 2 and not any(
                word in strong and len(word) >= 5 and word not in {"таймаут", "капт", "вылет", "работа"}
                for word in clues
            ):
                continue
            ranked.append((strong_hits * 2 + body_hits, entry.status == "current", matched(strong, context_clues), -position, entry))
        best = [row[4] for row in sorted(ranked, key=lambda row: row[:4], reverse=True)]
        if not best:
            return ()
        return tuple(entry for entry in best if entry.status == best[0].status)[:3]

    def topic_rules(self, source_url: str, points: tuple[str, ...], *, server: str) -> tuple[Entry, ...]:
        today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        earliest = today - timedelta(days=30)
        matches = {
            entry.point: entry for entry in sorted(
                self._entries, key=lambda entry: (entry.status == "current", entry.scope == server, entry.checked_at),
            ) if entry.topic == "rules" and entry.url == source_url and entry.point in points
            and entry.scope in {"project", server} and entry.status in {"current", "snapshot"}
            and earliest <= entry.checked_at <= today
        }
        return tuple(matches[point] for point in points if point in matches)

    def rule_source(self, key: str) -> str | None:
        return self._rule_sources.get(key)

    def technical_guide(self, title: str, *, server: str) -> tuple[Entry, ...]:
        return self.guide(title, topic="tech", server=server)

    def match_guide_phrase(self, question: str, *, server: str) -> Entry | None:
        def words(value: str) -> tuple[str, ...]:
            return tuple(sorted(word for word in _TOKEN.findall(_normalize(value)) if word == "не" or word not in _STOP))

        phrase = words(question)
        if len(phrase) < 2:
            return None
        today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        earliest = today - timedelta(days=180)
        matches = [entry for entry in self._entries
                   if entry.topic in {"tech", "mechanics"} and entry.status == "current"
                   and entry.scope in {"project", server} and entry.evidence != "hypothesis"
                   and earliest <= entry.checked_at <= today and any(words(alias) == phrase for alias in entry.keywords)]
        return matches[0] if len(matches) == 1 else None

    def guide(self, title: str, *, topic: str, server: str) -> tuple[Entry, ...]:
        today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        earliest = today - timedelta(days=180)
        return tuple(entry for entry in self._entries if entry.title == title and entry.topic == topic
                     and entry.status == "current" and entry.scope in {"project", server}
                     and earliest <= entry.checked_at <= today)[:1]


class LocalModel:
    def __init__(self, url: str, model: str | None = None, timeout: float = 15.0) -> None:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username or parsed.password or not parsed.port or parsed.query or parsed.fragment
            or parsed.path.rstrip("/") not in {"", "/v1", "/v1/chat/completions"}
        ):
            raise ValueError("assistant model endpoint must be an explicit loopback llama-server URL")
        host = "[::1]" if parsed.hostname == "::1" else "127.0.0.1"
        self.url = f"http://{host}:{parsed.port}/v1/chat/completions"
        self.model = model
        if not 0 < timeout <= 20:
            raise ValueError("invalid assistant model timeout")
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self._busy = asyncio.Lock()
        self._clarification_retry_at = 0.0

    async def generate(self, system: str, prompt: str, *, choices: tuple[str, ...] = ()) -> str | None:
        if self._busy.locked() or len(system) + len(prompt) > 6400:
            return None
        payload = {
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "stream": False,
            "max_tokens": 28,
            "temperature": 0.2,
        }
        if self.model:
            payload["model"] = self.model
        short_choices = False
        if choices:
            if len(choices) > 8 or any(not isinstance(value, str) for value in choices):
                return None
            short_choices = all(re.fullmatch(r"[1-9]", value) for value in choices)
            if short_choices and monotonic() < self._clarification_retry_at:
                return None
            if not short_choices and any(not re.fullmatch(r"[A-Z][0-9]", value) for value in choices):
                return None
            payload["grammar"] = "root ::= " + " | ".join(json.dumps(value) for value in choices)
            # Public clarification picks one digit. Staff report choices keep their existing budget.
            payload["max_tokens"] = 1 if short_choices else 6
            payload["temperature"] = 0
        async with self._busy:
            try:
                async with aiohttp.ClientSession(timeout=self.timeout, trust_env=False) as session:
                    async with session.post(self.url, json=payload, allow_redirects=False) as response:
                        if response.status != 200:
                            if short_choices:
                                self._clarification_retry_at = monotonic() + _CLARIFICATION_BACKOFF_SECONDS
                            return None
                        body = bytearray()
                        async for chunk in response.content.iter_chunked(4096):
                            body += chunk
                            if len(body) > 32768:
                                return None
                message = json.loads(body)["choices"][0]["message"]
                content = message["content"]
            except asyncio.CancelledError:
                if short_choices:
                    self._clarification_retry_at = monotonic() + _CLARIFICATION_BACKOFF_SECONDS
                raise
            except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, IndexError, TypeError, RecursionError):
                if short_choices:
                    self._clarification_retry_at = monotonic() + _CLARIFICATION_BACKOFF_SECONDS
                return None
        if not isinstance(content, str) or message.get("tool_calls"):
            return None
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.I | re.S).strip()
        if not content or re.search(r"</?think>", content, re.I):
            return None
        return content[:1200]


@dataclass(frozen=True, slots=True)
class Answer:
    title: str
    description: str
    entries: tuple[Entry, ...] = ()
    topic: str = "general"
    followup: bool = True
    context: str = ""
    links: tuple[tuple[str, str], ...] = ()


_OPEN_HELP = re.compile(
    r"\b(?:посоветуй|что\s+попробовать|с\s+чего\s+начать|как\s+лучше|"
    r"помоги\s+(?:разобраться|понять|выбрать|решить))\b", re.I,
)
_FOLLOWUP_QUESTIONS = {
    "tech": {
        "1": ("где/ошибка", "В каком приложении и на каком шаге это происходит? Есть точный текст ошибки?"),
        "2": ("что менялось", "Что изменилось перед проблемой? Она повторяется без последних изменений?"),
        "3": ("что проверено", "Что уже проверил? Где ещё удаётся воспроизвести проблему?"),
    },
    "mechanics": {
        "1": ("цель", "Какого результата хочешь добиться в игре?"),
        "2": ("этап", "На каком шаге остановился и что уже пробовал?"),
        "3": ("условия", "На каком сервере и о каком семейном событии речь?"),
    },
}


async def _model_followup(model: LocalModel, question: str, topic: str) -> str | None:
    options = _FOLLOWUP_QUESTIONS[topic]
    choices = "; ".join(f"{code}={label}" for code, (label, _) in options.items())
    try:
        async with asyncio.timeout(4):
            code = await model.generate(f"{choices}. Выбери уточнение.", question, choices=tuple(options))
    except TimeoutError:
        LOG.info("GOD assistant clarification exceeded 4 seconds")
        return None
    return options[code][1] if isinstance(code, str) and code in options else None


def _problem_platform(question: str, symptom: re.Pattern[str]) -> tuple[bool, bool]:
    discord, game = bool(_DISCORD.search(question)), bool(_GAME_VOICE.search(question))
    if discord and game:
        scoped = set()
        for part in _PLATFORM_CLAUSE.split(question):
            if symptom.search(part):
                platforms = bool(_DISCORD.search(part)), bool(_GAME_VOICE.search(part))
                if any(platforms):
                    scoped.add(platforms)
        if len(scoped) == 1:
            return scoped.pop()
    return discord, game


def _sound_problem_text(question: str) -> str:
    if not (_DISCORD.search(question) and _GAME_VOICE.search(question)):
        return question
    parts = _PLATFORM_CLAUSE.split(question)
    if any(_SOUND_FAILURE.search(part) and (_VOICE.search(part) or _AUDIO.search(part)) for part in parts):
        return ", ".join(part for part in parts if not _SOUND_OK.search(part) or _SOUND_FAILURE.search(part))
    return question


def _audio_answer(corpus: Corpus, question: str, previous: str, *, server: str) -> Answer | None:
    if _VOICE.search(question) or (_DISCORD.search(question) and _SCREENSHARE.search(question)):
        return None
    discord, game = _problem_platform(question, _AUDIO)
    prior_audio = _AUDIO.search(previous) and not _VOICE.search(previous)
    checked_audio = bool(prior_audio and _FAILED_STEP.search(question) and (
        len(_TOKEN.findall(question)) <= 5 or _AUDIO.search(question) or "микшер" in question
    ))
    if not _AUDIO.search(question) and not (prior_audio and _AUDIO_SCOPE_FOLLOWUP.fullmatch(question) or checked_audio):
        return None
    if not discord and not game and prior_audio:
        discord, game = _problem_platform(previous, _AUDIO)
    if bool(discord) == bool(game):
        return Answer("Проблема со звуком", "Где пропал звук: в игре, в Discord или во всей системе? Слышно ли звук в браузере?",
                      topic="tech", context="проблема со звуком")
    if discord:
        guide = corpus.technical_guide("Голос в Discord", server=server)
        return Answer("Звук в Discord", "В «Голос и видео» проверь устройство вывода и его громкость.",
                      guide, "tech", context="голосовой чат Discord")

    game_output = corpus.technical_guide("Если пропал весь звук игры", server=server)
    if checked_audio:
        return Answer(
            "Звук в Majestic",
            "Если микшер и устройство вывода уже проверены, сравни звук GTA V в одиночном режиме и в Majestic. "
            "Звук пропадает в обоих или только после входа на сервер?",
            game_output, "tech", context="звук в Majestic",
        )
    if _GAME_AUDIO_OUTPUT.search(question):
        return Answer("Звук игры", "Проверь громкость игры в микшере Windows и выбери устройство вывода. Есть ли звук в браузере?",
                      game_output, "tech", context="звук в Majestic")
    game_voice = corpus.technical_guide("Голосовой чат в Majestic", server=server)
    sources = game_output + game_voice
    description = "Пропал весь звук игры или только голоса игроков?"
    if len(sources) != 2:
        description += "\nЕсли пропал весь звук, проверь громкость игры и устройство вывода в микшере Windows."
        sources = ()
    return Answer("Проблема со звуком в игре", description, sources, "tech", context="звук в Majestic")


def _voice_answer(corpus: Corpus, question: str, previous: str, *, server: str) -> Answer | None:
    shares_screen = bool(_SCREENSHARE.search(question))
    input_issue = bool(_VOICE.search(previous) and _VOICE_DIRECTION_FOLLOWUP.fullmatch(question))
    if (not _VOICE.search(question) and not (shares_screen and _DISCORD.search(question))
            and not input_issue and not (_VOICE.search(previous) and _AUDIO_SCOPE_FOLLOWUP.fullmatch(question))):
        return None
    discord, game = _problem_platform(question, _VOICE)
    if not discord and not game and not re.search(r"\b(?:здесь|там|где)\b", question, re.I):
        discord, game = _problem_platform(previous, _VOICE)
    if bool(discord) == bool(game):
        detail = ("Где тебя не слышат, в Discord или в Majestic?" if input_issue else
                  "Где именно, в Discord или в Majestic? Тебя не слышат, ты не слышишь других или канал не подключается?")
        return Answer("Не работает голос", detail,
                      topic="tech", context="голосовой чат")
    if discord:
        title = "Голос в Discord"
        if re.search(r"\b(?:rtc|no\s+route|не\s+подключ\w*)\b", question, re.I):
            title = "Discord не подключается к голосовому каналу"
        elif shares_screen:
            title = "Демонстрация экрана в Discord"
    else:
        title = "Голосовой чат в Majestic"
    matching = corpus.technical_guide(title, server=server)
    if not matching:
        return Answer(title, "Уточни устройство и что именно происходит с голосом. Если есть ошибка, пришли её текст.",
                      topic="tech", context="голосовой чат Discord" if discord else "голосовой чат Majestic")
    return Answer(title, "", matching, "tech", context="голосовой чат Discord" if discord else "голосовой чат Majestic")


def _capture_answer(corpus: Corpus, question: str, previous: str, *, server: str) -> Answer | None:
    if _CAPTURE_TERMS.search(question) and _MATERIAL_WAR.search(question):
        return Answer(
            "Капт и ВЗМ",
            "Каптом называют захват территории. У семей есть семейные захваты, у банд — война за территорию. "
            "ВЗМ означает «война за материалы» и проходит по своему регламенту.",
            topic="rules",
            context="капт и война за материалы",
            links=(("Война за территорию", _TERRITORY_RULES_URL), ("Война за материалы", _MATERIAL_RULES_URL)),
        )
    if _CAPTURE_DEFINITION.fullmatch(question):
        entries = corpus.guide("Что такое семейный капт", topic="mechanics", server=server)
        description = "" if entries else (
            "Капт — захват территории. В семейном капте за неё соревнуются семьи. "
            "Для ограничений важно, о каком виде захвата речь."
        )
        return Answer("Что такое семейный капт", description, entries, "mechanics", context="семейный капт")
    if _CAPTURE_TERMS.search(question) and re.search(r"\b(?:сбор\w*|собрать|оповещ\w*|напомин\w*)\b", question):
        return Answer(
            "Сбор на семейный капт",
            "Я бы делал один пост на сбор. Укажи время по МСК, добавь ссылку на голосовой канал и кнопки «Буду» и «Не смогу». "
            "Показывай число подтверждений в посте. За 10 минут напомни тем, кто нажал «Буду».",
            topic="mechanics", context="сбор на семейный капт",
        )
    if _CAPTURE_TERMS.search(question) and re.search(r"\bгде\s+(?:посмотреть|смотреть|открыть)\b", question) and "влияни" not in question:
        return Answer(
            "Капты и зоны",
            "Тебе нужны активные зоны на карте или история прошедших боёв семьи?",
            topic="mechanics", context="просмотр семейных каптов и зон",
        )
    if not _CAPTURE_RESTRICTION.search(question) or _POINT_QUERY.search(question):
        return None
    if not _CAPTURE_TERMS.search(question) and (not _CAPTURE_TERMS.search(previous) or _DISCORD.search(question)):
        return None
    if _GANG_CAPTURE.search(f"{question} {previous}") or _MATERIAL_WAR.search(f"{question} {previous}"):
        return None
    context = "семейный капт"
    if re.search(r"\bоруж\w*\b", question, re.I):
        return Answer("Оружие на семейном капте", "Укажи оружие и формат капта. В доступной выгрузке есть отдельное ограничение на броню, а общий список разрешённого оружия для нашего сервера не подтверждён.",
                      topic="rules", context=context)
    if re.search(r"\b(?:форм(?:а|у|ы|е|ой)|дресс.код\w*)\b", question, re.I):
        points = ("2.7",)
    elif re.search(r"\bброн\w*\b", question, re.I):
        points = ("2.8",)
    elif re.search(r"\b(?:запис\w*|откат\w*|демк\w*)\b", question, re.I):
        points = ("2.3",)
    elif re.search(r"\bпозици\w*\b", question, re.I):
        points = ("2.15",)
    elif _CAPTURE_COUNT.search(question):
        foreign = sorted({code.upper() for code in _SERVER_CODE.findall(question)} - {server})
        scope = ", ".join(foreign) if foreign else "нашего сервера"
        return Answer("Лимит игроков на семейном капте", "Какой квадрат имеешь в виду — обычный, за бизнес, точку контроля или особняк? "
                      f"Текущий лимит {scope} по имеющейся выгрузке не подтверждён.",
                      topic="rules", context=context)
    else:
        points = ("2.7", "2.8")
    rules = corpus.topic_rules(_FAMILY_RULES_URL, points, server=server)
    guide = (
        "По выгрузке семейных правил проверь форму и ограничение по броне."
        " Какое условие интересует — лимит игроков, оружие или обязательная запись?" if len(points) > 1 else ""
    )
    if not rules:
        guide = "Какое ограничение нужно — число игроков, форма, броня, оружие или запись? Актуального пункта для этого запроса я пока не нашёл."
    if len(rules) == 1:
        context = _rule_context(rules[0].point, rules[0].url, capture=True)
    return Answer("Ограничения на семейном капте", guide, rules, "rules", context=context)


def _rule_answer(corpus: Corpus, question: str, previous: str, *, server: str) -> Answer | None:
    if _EXPLICIT_POINT.search(question):
        return None
    prefix = _RULE_POINT_CONTEXT.casefold()
    tail = previous.removeprefix(prefix)
    point, _, source_context = tail.partition(_RULE_CONTEXT_SEPARATOR)
    known_point = tail != previous and _POINT.fullmatch(point) is not None
    if _RULE_EXCEPTION_FOLLOWUP.fullmatch(question):
        if known_point and source_context:
            source_key, _, subject = source_context.partition(_RULE_CONTEXT_SEPARATOR)
            source = corpus.rule_source(source_key)
            entries = corpus.topic_rules(source, (point,), server=server) if source else ()
            if entries:
                description = "" if entries[0].exceptions else "В этой редакции отдельные исключения к пункту не указаны."
                return Answer("Исключения к правилу", description, entries, "rules",
                              context=_rule_context(point, entries[0].url, capture=subject == "семейный капт"))
            return Answer("Исключения не подтверждены", f"Для пункта {point} этого документа нет проверенной редакции в базе.",
                          topic="rules", context=previous, links=(("Открыть документ", source),) if source else ())
        if known_point:
            return Answer("Уточни документ", f"Пункт {point} встречается в разных документах. Из какого нужны исключения?",
                          topic="rules", context=f"{_RULE_POINT_CONTEXT}{point}")
        if _CAPTURE_TERMS.search(previous):
            return Answer("Уточни ограничение", "К какому условию капта нужны исключения — к форме, броне или записи?",
                          topic="rules", context="семейный капт")
        return Answer("Уточни пункт", "Укажи документ и номер пункта, чтобы я проверил исключения.", topic="rules")
    if known_point:
        name = re.sub(r"^(?:а\s+)?(?:(?:из|в|по)\s+)?", "", question.strip(" .!?"))
        source = next((url for alias, url in _RULE_DOCUMENT_NAMES if alias.fullmatch(name)), None)
        if source is None:
            choices = corpus.search(f"пункт {point}", topic="rules", server=server)
            matching = {entry.url for entry in choices if _normalize(entry.title) == name}
            if len(matching) == 1:
                source = matching.pop()
        if source is not None:
            entries = corpus.topic_rules(source, (point,), server=server)
            context = _rule_context(point, source, capture=source == _FAMILY_RULES_URL and bool(_CAPTURE_TERMS.search(previous)))
            if entries:
                return Answer("Правила Majestic", "", entries, "rules", context=context)
            return Answer(
                "Не нашёл пункт в этом документе",
                f"В проверенной выгрузке выбранного документа не нашёл пункт {point}. Можно уточнить название документа или проверить источник.",
                topic="rules", context=context, links=(("Открыть документ", source),),
            )
    if _ORDER_VIDEO.search(question) and _VIDEO_WORD.search(question) and re.search(r"\bордер\w*\b", question):
        entries = corpus.topic_rules(_GOVERNMENT_RULES_URL, ("11.4", "8.3"), server=server)
        description = (
            "Начни с п. 11.4 ПГО об ордере. Он отсылает к разделу 8, пункту 3 о видеозаписи. "
            "Сверка указана у каждого пункта. Для конкретного эпизода уточни на форуме, с какой даты действовала редакция."
            if len(entries) == 2 else "Укажи дату эпизода. Сейчас у меня нет достаточной сверки, чтобы назвать действующий порядок."
        )
        return Answer("Запись по ордеру в ПГО", description, entries, "rules", context="запись по ордеру в ПГО")
    for pattern, label, point, summary in _LEGAL_TERMS:
        if pattern.search(question):
            entries = corpus.topic_rules(_PROJECT_RULES_URL, (point,), server=server)
            return Answer(
                label, summary, entries, "rules", context=_rule_context(point, _PROJECT_RULES_URL),
                links=() if entries else (("Основные правила проекта", _PROJECT_RULES_URL),),
            )
    f2 = bool(_SCOPE_F2.search(question))
    forum = "форум" in question
    explicit_phoenix = bool(re.search(r"\b(?:phoenix|феникс|ru15)\b", question))
    storage = bool(_VIDEO_WORD.search(question) and re.search(r"\b(?:хран\w*|держ\w*|удал\w*)\b", question))
    deadline = bool(re.search(r"\b(?:срок\w*|успе\w*|когда\s+под\w*)\b", question))
    complaint = "жалоб" in question or ((f2 or forum or "подача жалобы" in previous) and (storage or deadline))
    if complaint and not f2 and not forum and (storage or deadline) and "подача жалобы" in previous:
        f2 = bool(_SCOPE_F2.search(previous))
        forum = "форум" in previous
        explicit_phoenix = "phoenix" in previous
    if complaint and (f2 or forum):
        points = []
        if f2:
            points.append("7.4" if storage else ("7.8" if deadline else "7.1"))
        if forum:
            points.append("7.9")
        entries = corpus.topic_rules(_PROJECT_RULES_URL, tuple(points), server=server)
        help_lines = []
        if f2:
            help_lines.append(
                "Срок хранения доказательств для F2 указан в п. 7.4." if storage else
                "Срок подачи через F2 указан в п. 7.8." if deadline else
                "В игре открой F2 → «Обращения». Для требований к доказательствам смотри раздел 7."
            )
        if forum:
            help_lines.append(
                "На форуме открой раздел своего сервера и проверь его шаблон и сроки."
                if not explicit_phoenix else
                "Для форумной жалобы на Phoenix действует отдельная тема. Перед подачей сверь срок, хранение записи и требования к тайм-кодам по ней."
            )
        if f2 and forum:
            help_lines.append("Сроки из форумной темы относятся к форуму. Для обращения в F2 проверь его правила отдельно.")
        return Answer(
            "Как подать жалобу", "\n".join(help_lines), entries, "rules",
            context=" ".join(part for part in ("подача жалобы", "F2" if f2 else "", "форум" if forum else "", "Phoenix" if explicit_phoenix else "") if part),
            links=(("Форум Phoenix · подача жалобы", _PHOENIX_COMPLAINT_URL),) if forum and explicit_phoenix else (),
        )
    return None


def _technical_answer(corpus: Corpus, question: str, previous: str, *, server: str) -> Answer | None:
    if _OVERLAY.search(question):
        return Answer(
            "Оверлей в игре",
            "Какой оверлей нужен — Discord, Steam или Rockstar? Скажи, открывается ли игра и в каком режиме экрана.",
            topic="tech", context="оверлей в игре",
        )
    if _ROCKSTAR_CODE.search(question):
        entries = corpus.technical_guide("Код 1000.50 при запуске GTA V из Steam", server=server)
        return Answer(
            "Rockstar · 1000.50",
            "Запускаешь GTA V через Steam? У Rockstar есть инструкция именно для ошибки связи Steam с лаунчером.",
            entries, "tech", context="ошибка Rockstar 1000.50",
        )
    if _UNKNOWN_ERROR_CODE.search(question):
        return Answer(
            "Код ошибки",
            "Точного исправления для этого кода в базе пока нет. Какое приложение показывает ошибку и на каком этапе? "
            "Пришли полное сообщение, чтобы отличить сбой запуска, игры и подключения.",
            topic="tech", context="код ошибки приложения",
        )
    if _UNSUPPORTED_VOICE.search(question):
        return Answer(
            "Ошибка голосовой связи",
            "Уточни, какой клиент и канал дают ошибку, и пришли её текст. Пока не нашёл проверенной инструкции для этого клиента.",
            topic="tech", context="ошибка голосового клиента",
        )
    stage_reply = question.strip(" .!?")
    continuing_game_network = previous == _normalize(_GAME_NETWORK_CONTEXT)
    elapsed_reply = continuing_game_network and _GAME_NETWORK_ELAPSED.fullmatch(stage_reply)
    game_network = continuing_game_network and bool(
        _GAME_NETWORK_JOIN.fullmatch(stage_reply) or _GAME_NETWORK_PLAY.fullmatch(stage_reply) or elapsed_reply
    )
    if _NETWORK_TERMS.search(question):
        discord_network, game_network = _problem_platform(question, _NETWORK_TERMS)
        if not discord_network and not game_network:
            discord_network, game_network = _problem_platform(previous, _NETWORK_TERMS)
        if discord_network and game_network:
            return Answer(
                "Проблема с подключением",
                "Где появляется таймаут — при входе в Majestic, в Discord или в обоих? Пришли точный текст ошибки.",
                topic="tech", context="проблема с подключением",
            )
        if discord_network:
            known_voice = _VOICE.search(question) or (_VOICE.search(previous) and _DISCORD.search(previous))
            guide = corpus.technical_guide("Discord не подключается к голосовому каналу", server=server) if known_voice else ()
            return Answer(
                "Таймаут в Discord",
                "Таймаут появляется при входе в голосовой канал или при запуске Discord? Пришли точный текст ошибки.",
                guide, "tech", context="подключение к Discord",
            )
    if game_network:
        if _GAME_NETWORK_PLAY.search(question):
            return Answer(
                "Разрыв связи во время игры",
                "Запиши точное время обрыва по МСК и текст ошибки. "
                "Прерывается ли одновременно голос в Discord?",
                topic="tech", context=_GAME_NETWORK_CONTEXT,
            )
        if _GAME_NETWORK_JOIN.search(question):
            guide = corpus.technical_guide("Majestic выдаёт Server not responding или не подключается к HTTP-серверу", server=server)
            return Answer(
                "Вход на сервер Majestic",
                "Пришли точный текст ошибки и скажи, успевают ли загрузиться файлы сервера.",
                guide, "tech", context=_GAME_NETWORK_CONTEXT,
            )
        if elapsed_reply:
            return Answer(
                "Подключение к Majestic",
                "За это время успеваешь зайти и начать играть или ошибка появляется ещё на экране загрузки?",
                topic="tech", context=_GAME_NETWORK_CONTEXT,
            )
        return Answer(
            "Подключение к Majestic",
            "Таймаут появляется при входе на сервер или уже во время игры? Пришли текст ошибки, если он есть.",
            topic="tech", context=_GAME_NETWORK_CONTEXT,
        )
    return None


async def answer_question(
    corpus: Corpus, model: LocalModel | None, question: str, *, server: str,
    topic: str = "auto", prior_question: str = "",
) -> Answer:
    question = question.strip()[:700]
    if not question:
        return Answer("Вопрос GOD", "Напишите вопрос после упоминания или откройте форму под панелью.", followup=False)
    if private_question(question):
        return Answer("Вопрос GOD", "Уберите ссылки, учётные данные и упоминания людей или закрытых каналов. Затем отправьте вопрос ещё раз.", followup=False)
    question = _normalized_question(question)
    greeting = re.sub(r"[\s.!?,]+", " ", question).strip()
    if greeting in {"привет", "здравствуй", "здравствуйте", "привет как дела", "как дела"}:
        return Answer("Привет!", "Чем помочь? Задай вопрос после @GOD или нажми «Уточнить».")
    if _PRIVATE_KNOWLEDGE.search(question):
        return Answer(
            "Что доступно в помощи GOD",
            "Здесь доступны публичные правила и техсправки. По модерации, закрытым журналам и чужим заявкам обратись к ответственному сотруднику GOD.",
            followup=False,
        )
    if _CAPABILITIES.search(question) or greeting in {"кто ты", "помощь", "help"}:
        return Answer(
            "Что умеет GOD",
            "Объясняю механики Majestic, ищу пункты правил и помогаю разобраться с жалобами. "
            "Подсказываю по запуску игры, голосу и Discord. "
            "Статус своей заявки можно открыть кнопкой «Моя заявка» в канале техвопросов.",
            followup=False,
        )
    if re.fullmatch(r"скриншот\s+без\s+текста(?:\s+вопроса)?[.!?\s]*", question):
        return Answer("Нужен текст вопроса", "Опиши, что случилось, или перепиши точный текст ошибки со скриншота.")
    detected = question_topic(question)
    selected = topic if detected == "general" and topic in TOPICS else detected
    previous = _normalize(prior_question[:350]) if prior_question and not private_question(prior_question) else ""
    inherited = question_topic(previous) if detected == "general" and previous else "general"
    if detected == "general" and selected == inherited == "rules":
        selected = "general"
    if detected != "rules":
        technical = _technical_answer(corpus, question, previous, server=server)
        if technical is not None:
            return technical
    rules = _rule_answer(corpus, question, previous, server=server)
    if rules is not None:
        return rules
    sound_question = _sound_problem_text(question) if detected != "rules" else question
    if detected != "rules":
        audio = _audio_answer(corpus, sound_question, previous, server=server)
        if audio is not None:
            return audio
    if not _TECH_TERMS.search(question):
        capture = _capture_answer(corpus, question, previous, server=server)
        if capture is not None:
            return capture
    if detected != "rules":
        voice = _voice_answer(corpus, sound_question, previous, server=server)
        if voice is not None:
            return voice
    if detected == "general" and re.fullmatch(r"\s*(?:(?:какой|какое|какие)\s+)?огран\w*[.?!\s]*", question, re.I):
        return Answer("Какое ограничение?", "Уточни событие и что нужно узнать — число игроков, форму, броню или оружие.")
    if selected == "general" and _PRIVATE_OPERATION.search(question):
        return Answer("Вопрос GOD", "Сведения о заявках, отчётах и действиях модерации доступны через соответствующие панели GOD.", followup=False)
    if detected == "general" and (guide := corpus.match_guide_phrase(question, server=server)) is not None:
        detail = ("В каком приложении это происходит? Ниже справка для одного возможного случая." if guide.topic == "tech" else
                  "Уточни, где это происходит в игре. Ниже справка для одного возможного случая.")
        context = "техническая помощь Majestic" if guide.topic == "tech" else "механики Majestic"
        return Answer(guide.title, detail, (guide,), guide.topic, context=context)
    if selected == "general" and inherited in {"tech", "mechanics"}:
        selected = inherited
    if selected in TOPICS:
        entries = corpus.search(question, topic=selected, server=server)
        if entries:
            names = {"rules": "Правила Majestic", "mechanics": "Механики Majestic", "tech": "Техпомощь"}
            description = "" if len(entries) == 1 or selected != "rules" else "Подходящие пункты из проверенных источников."
            if entries[0].status == "snapshot":
                description = "Пункты из выгрузки правил. Дата сверки указана у каждого пункта. Для решения о нарушении сверь действующую редакцию."
            context = "семейный капт" if selected == "mechanics" and _CAPTURE_TERMS.search(question) else {
                "rules": "правила Majestic", "tech": "техническая помощь Majestic", "mechanics": "механики Majestic",
            }[selected]
            if selected == "rules" and len(entries) == 1:
                context = _rule_context(entries[0].point, entries[0].url)
            if selected == "rules" and len(entries) > 1 and len({entry.point for entry in entries}) == 1:
                description = f"У этого номера несколько совпадений. Уточни документ.\n\n{description}"
                context = f"{_RULE_POINT_CONTEXT}{entries[0].point}"
            return Answer(names[selected], description, entries if selected == "rules" else entries[:1], selected, context=context)
        detail = {
            "rules": "Укажи номер пункта или опиши ситуацию. Проверю, есть ли актуальный источник для нашего сервера.",
            "tech": "Уточни, где возникает проблема, какое у тебя устройство и что пишет на экране. Текст ошибки можно прислать без паролей и личных ссылок.",
            "mechanics": "Расскажи, что именно хочешь сделать в игре или на каком этапе возник вопрос.",
        }
        followup = None
        if selected == "tech" and _FAILED_STEP.search(question):
            followup = "Этот сбой повторяется в другом приложении или только здесь? Пришли точный текст ошибки, если она появляется."
        elif model is not None and selected in _FOLLOWUP_QUESTIONS and _OPEN_HELP.search(question):
            followup = await _model_followup(model, question, selected)
        return Answer("Уточним вопрос" if followup else "Не нашёл подтверждения", followup or detail[selected], topic=selected, context={
            "rules": "правила Majestic", "tech": "техническая помощь Majestic", "mechanics": "механики Majestic",
        }[selected])
    return Answer("Чем помочь?", "Спроси про Majestic или техническую проблему. Доступен поиск по проверенным материалам.")
