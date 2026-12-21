"""Discord-native GOD family application draft.

This module is the GOD-branded port of the production MIKI Components V2
application draft.  It deliberately contains no guild/category/role fallback:
the integrating bot supplies the recruiter validator and the submit callback,
so its existing fail-closed permission policy remains authoritative.
"""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
from dataclasses import asdict, dataclass, replace
from datetime import date
import io
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time
from typing import Awaitable, Callable, Mapping, TypeVar
from urllib.parse import urlparse
from weakref import WeakValueDictionary
import warnings

import aiohttp
import discord

from .application_drafts import ApplicationDraftStore, StoredApplicationDraft
from .discord_ui import NO_APPLICATION_RECRUITER, application_site_button
from .member_identity import normalize_character_name_parts, normalize_static_id

try:
    from PIL import Image, ImageOps, UnidentifiedImageError
except ImportError:  # Fail closed in production when image decoding is absent.
    Image = None  # type: ignore[assignment]
    UnidentifiedImageError = OSError  # type: ignore[assignment,misc]


__all__ = [
    "GODApplicationDraftData",
    "GODApplicationDraftSession",
    "GODApplicationDraftLayout",
    "ApplicationDraftInteractions",
    "DraftAlreadyActiveError",
    "create_application_draft_session",
    "open_application_draft",
    "parse_age",
    "parse_birthday",
    "parse_static_id",
    "prepare_application_screenshot",
    "safe_image_name",
    "validate_image",
    "validate_image_payload",
]


MAX_SCREENSHOT_BYTES = 500 * 1024 * 1024
MAX_ACTIVE_SCREENSHOT_BYTES = 1024 * 1024 * 1024
SCREENSHOT_FREE_SPACE_RESERVE_BYTES = 512 * 1024 * 1024
SCREENSHOT_DOWNLOAD_CHUNK_BYTES = 1024 * 1024
SCREENSHOT_TEMP_DIR = Path(
    os.environ.get("GOD_APPLICATION_SCREENSHOT_TMP")
    or (Path(tempfile.gettempdir()) / "god-family-applications")
)
MAX_SCREENSHOT_PIXELS = 25_000_000
MAX_SCREENSHOT_DIMENSION = 8192
MAX_PREPARED_SCREENSHOT_BYTES = 8 * 1024 * 1024
LOG = logging.getLogger(__name__)

_STATIC_RE = re.compile(r"^[0-9]{1,9}$")
_BIRTHDAY_RE = re.compile(r"^\s*(\d{1,2})[.\-/](\d{1,2})\s*$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_IMAGE_MIME_BY_EXTENSION = {
    ".png": {"image/png"},
    ".jpg": {"image/jpeg", "image/jpg"},
    ".jpeg": {"image/jpeg", "image/jpg"},
    ".webp": {"image/webp"},
    ".gif": {"image/gif"},
}
_IMAGE_FORMAT_BY_EXTENSION = {
    ".png": "PNG",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".webp": "WEBP",
    ".gif": "GIF",
}
_CANONICAL_EXTENSION_BY_FORMAT = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "WEBP": ".webp",
    "GIF": ".gif",
}
_DISCORD_ATTACHMENT_HOSTS = {"cdn.discordapp.com", "media.discordapp.net"}
_ACTIVE_DRAFTS: dict[tuple[int, int], "GODApplicationDraftSession"] = {}
_DRAFT_ACTIONS = "main|profile|questions|recruiter|screenshot|submit|cancel"
_RECOVERABLE_TEXT_SECTIONS = frozenset({"main", "profile", "questions"})
_DISCORD_UNKNOWN_INTERACTION = 10062
_DRAFT_BUTTON_ID = re.compile(
    rf"god:application:(?:draft|d):(?P<action>{_DRAFT_ACTIONS}):(?P<owner>[0-9]{{1,20}}):"
    r"(?P<draft>[0-9a-f]{32})?(?P<view>[0-9a-f]{16})"
)
_DRAFT_MODAL_ID = re.compile(
    rf"god:application:m:(?P<action>{_DRAFT_ACTIONS}):(?P<owner>[0-9]{{1,20}}):"
    r"(?P<draft>[0-9a-f]{32})?[0-9a-f]{16}"
)
_LIVE_DRAFT_MODALS: WeakValueDictionary[str, discord.ui.Modal] = WeakValueDictionary()
_ACTIVE_SCREENSHOT_BYTES = 0
_IMAGE_VALIDATION_SEMAPHORE = asyncio.Semaphore(1)


def clean_text(value: object, limit: int, *, multiline: bool = False) -> str:
    """Normalize user input, remove controls and enforce a hard character cap."""
    text = _CONTROL_RE.sub("", str(value or "")).strip()
    if multiline:
        text = "\n".join(line.rstrip() for line in text.splitlines()).strip()
    else:
        text = re.sub(r"\s+", " ", text)
    return text[: max(0, int(limit))]


def compact_text(value: object, limit: int = 1000) -> str:
    text = clean_text(value, max(0, limit), multiline=False)
    original = re.sub(r"\s+", " ", _CONTROL_RE.sub("", str(value or ""))).strip()
    if len(original) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def parse_static_id(value: object) -> str | None:
    text = compact_text(value, 32)
    return text if _STATIC_RE.fullmatch(text) else None


def parse_age(value: object) -> int | None:
    text = compact_text(value, 8)
    if not text.isdecimal():
        return None
    age = int(text)
    return age if 13 <= age <= 99 else None


def parse_birthday(value: object) -> tuple[int, int] | None:
    match = _BIRTHDAY_RE.fullmatch(str(value or ""))
    if not match:
        return None
    day, month = int(match.group(1)), int(match.group(2))
    try:
        date(2000, month, day)
    except ValueError:
        return None
    return day, month


def birthday_text(day: int | None, month: int | None) -> str:
    if not day or not month:
        return "—"
    return f"{int(day):02d}.{int(month):02d}"


def safe_image_name(value: object) -> str:
    name = str(value or "screenshot.png").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9А-Яа-яЁё._-]+", "-", name).strip(".-")
    return (name or "screenshot.png")[:100]


def canonical_image_name(filename: object, content_type: object) -> str:
    safe = safe_image_name(filename)
    stem = safe.rsplit(".", 1)[0] if "." in safe else safe
    image_format = {
        "image/png": "PNG",
        "image/jpeg": "JPEG",
        "image/jpg": "JPEG",
        "image/webp": "WEBP",
        "image/gif": "GIF",
    }.get(str(content_type or "").lower().strip(), "PNG")
    suffix = _CANONICAL_EXTENSION_BY_FORMAT[image_format]
    return (stem[: max(1, 100 - len(suffix))] or "screenshot") + suffix


def validate_image(filename: object, content_type: object, size: int) -> str | None:
    name = safe_image_name(filename)
    suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    mime = str(content_type or "").lower().strip()
    if suffix not in _IMAGE_MIME_BY_EXTENSION or mime not in _IMAGE_MIME_BY_EXTENSION[suffix]:
        return "Загрузи изображение PNG, JPG, WebP или GIF."
    if int(size or 0) <= 0:
        return "Файл пустой. Загрузи другой скриншот."
    if int(size) > MAX_SCREENSHOT_BYTES:
        return "Скриншот слишком большой. Максимум — 500 МБ."
    return None


def _validate_decoded_image(filename: object, content_type: object, source: object, size: int) -> str | None:
    error = validate_image(filename, content_type, size)
    if error:
        return error
    if Image is None:
        return "Проверка изображений временно недоступна. Сообщи владельцу бота."
    name = safe_image_name(filename)
    suffix = "." + name.rsplit(".", 1)[-1].lower()
    expected_format = _IMAGE_FORMAT_BY_EXTENSION[suffix]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with Image.open(source) as image:
                width, height = int(image.width), int(image.height)
                if str(image.format or "").upper() != expected_format:
                    return "Расширение, тип и содержимое изображения не совпадают."
                if (
                    width <= 0
                    or height <= 0
                    or width > MAX_SCREENSHOT_DIMENSION
                    or height > MAX_SCREENSHOT_DIMENSION
                    or width * height > MAX_SCREENSHOT_PIXELS
                ):
                    return "Разрешение изображения слишком большое. Максимум — 25 мегапикселей и 8192 px по стороне."
                image.verify()
            if hasattr(source, "seek"):
                source.seek(0)
            with Image.open(source) as image:
                image.load()
    except (KeyError, UnidentifiedImageError, OSError, ValueError, SyntaxError, Warning):
        return "Файл не является исправным изображением PNG, JPG, WebP или GIF."
    return None


def validate_image_payload(filename: object, content_type: object, payload: bytes) -> str | None:
    raw = bytes(payload)
    return _validate_decoded_image(filename, content_type, io.BytesIO(raw), len(raw))


def validate_image_file(filename: object, content_type: object, path: object, size: int) -> str | None:
    candidate = Path(str(path or ""))
    try:
        if not candidate.is_file() or int(candidate.stat().st_size) != int(size):
            return "Скриншот загрузился не полностью."
        with candidate.open("rb") as source:
            return _validate_decoded_image(filename, content_type, source, int(size))
    except OSError:
        return "Скриншот загрузился не полностью."


_ImageWorkerResult = TypeVar("_ImageWorkerResult")


async def _run_image_worker(operation: Callable[[], _ImageWorkerResult]) -> _ImageWorkerResult:
    async with _IMAGE_VALIDATION_SEMAPHORE:
        worker = asyncio.create_task(asyncio.to_thread(operation))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await asyncio.shield(worker)
            raise


async def validate_image_file_async(filename: object, content_type: object, path: object, size: int) -> str | None:
    return await _run_image_worker(lambda: validate_image_file(filename, content_type, path, size))


def _prepare_application_screenshot(path: Path, maximum_bytes: int) -> tuple[bytes, str]:
    if not 0 < maximum_bytes <= MAX_PREPARED_SCREENSHOT_BYTES:
        raise ValueError("invalid screenshot delivery size limit")
    if Image is None:
        raise ValueError("screenshot image processing is unavailable")

    with path.open("rb") as source:
        file_status = os.fstat(source.fileno())
        if not stat.S_ISREG(file_status.st_mode) or not 0 < file_status.st_size <= MAX_SCREENSHOT_BYTES:
            raise ValueError("invalid screenshot source file")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                with Image.open(source, formats=tuple(_CANONICAL_EXTENSION_BY_FORMAT)) as image:
                    width, height = image.size
                    if (
                        not 0 < width <= MAX_SCREENSHOT_DIMENSION
                        or not 0 < height <= MAX_SCREENSHOT_DIMENSION
                        or width * height > MAX_SCREENSHOT_PIXELS
                    ):
                        raise ValueError("invalid screenshot dimensions")
                    image.seek(0)
                    ImageOps.exif_transpose(image, in_place=True)
                    frame = image.convert("RGBA" if image.has_transparency_data else "RGB")
        except (Image.DecompressionBombError, EOFError, KeyError, SyntaxError, Warning) as exc:
            raise ValueError("could not decode screenshot") from exc

    with frame:
        frame.info.clear()
        for max_edge, quality in ((None, 94), (None, 87), (4096, 87), (2560, 85), (1600, 82)):
            if max_edge is not None:
                if max(frame.size) <= max_edge:
                    continue
                frame.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            with io.BytesIO() as encoded:
                frame.save(encoded, format="WEBP", quality=quality, method=3)
                if 0 < encoded.tell() <= maximum_bytes:
                    return encoded.getvalue(), "image/webp"
    raise ValueError("could not fit screenshot within the delivery size limit")


async def prepare_application_screenshot(path: str | Path, *, maximum_bytes: int) -> tuple[bytes, str]:
    """Encode a validated screenshot without source metadata, using only the first frame of GIFs."""
    return await _run_image_worker(lambda: _prepare_application_screenshot(Path(path), maximum_bytes))


def _screenshot_temp_root() -> Path:
    SCREENSHOT_TEMP_DIR.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        SCREENSHOT_TEMP_DIR.chmod(0o700)
    return SCREENSHOT_TEMP_DIR.resolve()


def remove_screenshot_temp_file(path: object) -> None:
    text = str(path or "").strip()
    if not text:
        return
    try:
        root = _screenshot_temp_root()
        candidate = Path(text)
        candidate.parent.resolve().relative_to(root)
        with contextlib.suppress(FileNotFoundError):
            candidate.unlink()
    except (OSError, RuntimeError, ValueError):
        return


def cleanup_orphaned_screenshot_files() -> None:
    for candidate in _screenshot_temp_root().glob("god-family-*.upload"):
        remove_screenshot_temp_file(candidate)


def _discord_attachment_url_allowed(value: object) -> bool:
    try:
        parsed = urlparse(str(value or ""))
    except ValueError:
        return False
    host = str(parsed.hostname or "").lower().rstrip(".")
    return parsed.scheme.lower() == "https" and host in _DISCORD_ATTACHMENT_HOSTS


async def download_attachment_to_temp(attachment: discord.Attachment, *, owner_id: int) -> tuple[str, int]:
    expected_size = int(getattr(attachment, "size", 0) or 0)
    url = str(getattr(attachment, "url", "") or "")
    if not _discord_attachment_url_allowed(url):
        raise ValueError("Discord вернул недопустимый адрес вложения.")
    root = _screenshot_temp_root()
    fd, raw_path = tempfile.mkstemp(
        prefix=f"god-family-{os.getpid()}-{int(owner_id)}-", suffix=".upload", dir=str(root)
    )
    os.close(fd)
    path = Path(raw_path)
    total = 0
    timeout = aiohttp.ClientTimeout(total=600, connect=30, sock_connect=30, sock_read=120)
    try:
        async with aiohttp.ClientSession(timeout=timeout, auto_decompress=False) as client:
            async with client.get(url, allow_redirects=False) as response:
                if not _discord_attachment_url_allowed(str(response.url)) or 300 <= int(response.status) < 400:
                    raise ValueError("Discord вернул недопустимый адрес вложения.")
                response.raise_for_status()
                content_length = int(response.content_length or 0)
                if content_length and (
                    content_length > MAX_SCREENSHOT_BYTES
                    or (expected_size and content_length != expected_size)
                ):
                    raise ValueError("Размер загружаемого файла не совпал с данными Discord.")
                with path.open("wb", buffering=0) as stream:
                    async for chunk in response.content.iter_chunked(SCREENSHOT_DOWNLOAD_CHUNK_BYTES):
                        total += len(chunk)
                        if total > MAX_SCREENSHOT_BYTES or (expected_size and total > expected_size):
                            raise ValueError("Скриншот превышает 500 МБ.")
                        stream.write(chunk)
        if total <= 0 or (expected_size and total != expected_size):
            raise ValueError("Скриншот загрузился не полностью.")
        return str(path), total
    except BaseException:
        remove_screenshot_temp_file(path)
        raise


@dataclass
class GODApplicationDraftData:
    character_name: str = ""
    static_id: str = ""
    age: int | None = None
    source: str = ""
    irl_name: str = ""
    birthday_day: int | None = None
    birthday_month: int | None = None
    city: str = ""
    about: str = ""
    family_games: str = ""
    join_reason: str = ""
    recruiter_id: int | None = None
    recruiter_label: str = ""
    screenshot_name: str = ""
    screenshot_content_type: str = ""
    screenshot_path: str = ""
    screenshot_size: int = 0
    screenshot_stored: bool = False
    character_first_name: str = ""
    character_surname: str = ""

    @property
    def main_complete(self) -> bool:
        return bool(self.character_name and self.static_id and self.age and self.source)

    @property
    def profile_complete(self) -> bool:
        return bool(
            self.birthday_day and self.birthday_month
            and self.irl_name.strip() and self.city.strip() and self.about.strip()
        )

    @property
    def questions_complete(self) -> bool:
        return bool(self.family_games.strip() and self.join_reason.strip())

    @property
    def recruiter_complete(self) -> bool:
        return bool(self.recruiter_id or self.recruiter_label == NO_APPLICATION_RECRUITER)

    @property
    def screenshot_complete(self) -> bool:
        return bool(
            self.screenshot_name
            and self.screenshot_size > 0
            and (self.screenshot_stored or (self.screenshot_path and Path(self.screenshot_path).is_file()))
        )

    def missing_sections(self) -> list[str]:
        result: list[str] = []
        if not self.main_complete:
            result.append("Анкета")
        if not self.profile_complete:
            result.append("О себе")
        if not self.questions_complete:
            result.append("Вопросы семьи")
        if not self.recruiter_complete:
            result.append("Кто вас пригласил")
        if not self.screenshot_complete:
            result.append("Скриншот персонажа")
        return result

    def screenshot_file(self) -> discord.File:
        if not self.screenshot_complete:
            raise FileNotFoundError("screenshot temp file is unavailable")
        return discord.File(self.screenshot_path, filename=safe_image_name(self.screenshot_name))

    def submission_payload(self) -> dict[str, object]:
        """Return a detached, normalized field mapping for the service layer."""
        return asdict(self)


SubmitCallback = Callable[[discord.Interaction, "GODApplicationDraftSession"], Awaitable[None]]
RecruiterValidator = Callable[[discord.Interaction, discord.abc.User], Awaitable[str | None]]
CancelCallback = Callable[[discord.Interaction, "GODApplicationDraftSession"], Awaitable[None]]


class DraftAlreadyActiveError(RuntimeError):
    pass


class GODApplicationDraftSession:
    def __init__(
        self,
        *,
        owner_id: int,
        submit_callback: SubmitCallback,
        recruiter_validator: RecruiterValidator,
        timeout: float = 900.0,
        project_label: str = "GOD Dynasty",
        cancel_callback: CancelCallback | None = None,
        public_base_url: str = "",
        store: ApplicationDraftStore | None = None,
        saved: StoredApplicationDraft | None = None,
        guild_id: int = 0,
    ) -> None:
        self.owner_id = int(owner_id)
        self.guild_id = int(guild_id)
        self._registry_key = (self.guild_id, self.owner_id)
        self.project_label = clean_text(project_label, 80) or "GOD Dynasty"
        self.timeout = float(timeout)
        self.submit_callback = submit_callback
        self.recruiter_validator = recruiter_validator
        self.cancel_callback = cancel_callback
        self.public_base_url = public_base_url
        self.store = store
        self.saved = replace(saved, state={}) if saved is not None else None
        self.return_case_id = saved.state.get("return_case_id") if saved is not None else None
        self.return_joined_at = saved.state.get("return_joined_at") if saved is not None else None
        fields = dict(saved.state.get("fields", {})) if saved is not None else {}
        fields.pop("screenshot_path", None)
        fields["screenshot_stored"] = bool(saved is not None and saved.has_attachment)
        parts = saved.state.get("character_name_parts") if saved is not None else None
        if isinstance(parts, list) and len(parts) == 2:
            normalized = normalize_character_name_parts(*parts)
            if normalized is not None and " ".join(normalized) == fields.get("character_name"):
                fields["character_first_name"], fields["character_surname"] = normalized
            elif self.return_case_id and not fields.get("character_name") and not parts[1] and isinstance(parts[0], str):
                fields["character_first_name"] = parts[0]
        self.data = GODApplicationDraftData(**fields)
        self.retry_fields: dict[str, dict[str, str]] = dict(saved.state.get("retry", {})) if saved is not None else {}
        self.error = ""
        self.submitting = False
        self._registered = False
        remaining = min(self.timeout, saved.expires_at - store.clock()) if saved is not None and store is not None else self.timeout
        self._expires_at = time.monotonic() + max(0.01, remaining)
        self._expiry_task: asyncio.Task[None] | None = None
        self._pending_screenshot_bytes = 0
        self._pending_upload_task: asyncio.Task[object] | None = None
        self._edit_lock = asyncio.Lock()
        self._checking_recruiter = False
        self._latest_form_interactions: dict[str, int] = {}
        self._issued_views: deque[str] = deque(maxlen=64)

    @property
    def draft_id(self) -> str | None:
        return self.saved.draft_id if self.saved is not None else None

    async def read_screenshot(self) -> bytes | None:
        if self.store is None or self.saved is None:
            return None
        attachment = await self.store.read_attachment(self.saved)
        if len(attachment) != self.data.screenshot_size:
            raise ValueError("saved screenshot size changed")
        return attachment

    async def _persist(
        self, data: GODApplicationDraftData, retry: dict[str, dict[str, str]], *, attachment: bytes | None = None,
    ) -> None:
        if self.store is not None and self.saved is not None:
            fields = asdict(data)
            fields.pop("screenshot_path", None)
            fields.pop("screenshot_stored", None)
            parts = [fields.pop("character_first_name"), fields.pop("character_surname")]
            await self.store.save(
                self.saved, {"fields": fields, "retry": retry, "character_name_parts": parts,
                             "return_case_id": self.return_case_id,
                             "return_joined_at": self.return_joined_at}, attachment=attachment,
            )

    async def discard(self) -> None:
        if self.store is not None and self.saved is not None:
            await self.store.delete(self.saved)
        self.release()

    def register(self, *, replace_existing: bool = False) -> bool:
        existing = _ACTIVE_DRAFTS.get(self._registry_key)
        if existing is self:
            return True
        if existing is not None and existing.submitting:
            return False
        if existing is not None and existing._expires_at <= time.monotonic():
            existing.release()
            existing = None
        if existing is not None and replace_existing:
            existing.release()
            existing = None
        if existing is not None:
            return False
        _ACTIVE_DRAFTS[self._registry_key] = self
        self._registered = True
        self._expiry_task = asyncio.create_task(self._release_after_timeout())
        return True

    async def _release_after_timeout(self) -> None:
        try:
            await asyncio.sleep(max(0.01, self._expires_at - time.monotonic()))
            if not self.submitting:
                await self.discard()
        except asyncio.CancelledError:
            return
        except sqlite3.Error:
            LOG.warning("could not erase expired application draft")
            self.release()

    @property
    def is_active(self) -> bool:
        return self._registered and _ACTIVE_DRAFTS.get(self._registry_key) is self

    def reserve_screenshot_capacity(self, size: int) -> str | None:
        global _ACTIVE_SCREENSHOT_BYTES
        if not self.is_active:
            return "Черновик уже закрыт. Начни новую заявку с панели."
        requested = int(size or 0)
        if requested <= 0 or requested > MAX_SCREENSHOT_BYTES:
            return "Скриншот повреждён или превышает 500 МБ."
        if self._pending_screenshot_bytes:
            return "Предыдущий скриншот ещё обрабатывается. Дождись завершения."
        if _ACTIVE_SCREENSHOT_BYTES + requested > MAX_ACTIVE_SCREENSHOT_BYTES:
            return "Сейчас загружено слишком много скриншотов. Попробуй через несколько минут."
        try:
            free_bytes = int(shutil.disk_usage(_screenshot_temp_root()).free)
        except OSError:
            return "Временное хранилище скриншотов недоступно."
        if free_bytes < requested + SCREENSHOT_FREE_SPACE_RESERVE_BYTES:
            return "На сервере временно недостаточно места для скриншота."
        _ACTIVE_SCREENSHOT_BYTES += requested
        self._pending_screenshot_bytes = requested
        return None

    def cancel_screenshot_reservation(self) -> None:
        global _ACTIVE_SCREENSHOT_BYTES
        if self._pending_screenshot_bytes:
            _ACTIVE_SCREENSHOT_BYTES = max(0, _ACTIVE_SCREENSHOT_BYTES - self._pending_screenshot_bytes)
            self._pending_screenshot_bytes = 0

    def track_screenshot_upload(self, task: asyncio.Task[object] | None) -> bool:
        if task is None or not self.is_active:
            return False
        existing = self._pending_upload_task
        if existing is not None and existing is not task and not existing.done():
            return False
        self._pending_upload_task = task
        task.add_done_callback(self._finish_screenshot_upload)
        return True

    def _finish_screenshot_upload(self, task: asyncio.Task[object]) -> None:
        if self._pending_upload_task is task:
            self._pending_upload_task = None
            self.cancel_screenshot_reservation()

    def clear_screenshot_upload(self, task: asyncio.Task[object] | None) -> None:
        if task is not None and self._pending_upload_task is task:
            self._pending_upload_task = None

    def set_screenshot_path(self, filename: object, content_type: object, path: object, size: int) -> str | None:
        global _ACTIVE_SCREENSHOT_BYTES
        candidate = str(path or "")
        if not self.is_active:
            self.cancel_screenshot_reservation()
            remove_screenshot_temp_file(candidate)
            return "Черновик уже закрыт. Начни новую заявку с панели."
        actual_size = int(size or 0)
        if not self._pending_screenshot_bytes:
            error = self.reserve_screenshot_capacity(actual_size)
            if error:
                remove_screenshot_temp_file(candidate)
                return error
        try:
            file_size = int(Path(candidate).stat().st_size)
        except OSError:
            file_size = -1
        if actual_size != self._pending_screenshot_bytes or file_size != actual_size:
            self.cancel_screenshot_reservation()
            remove_screenshot_temp_file(candidate)
            return "Скриншот повреждён или изменился во время загрузки."
        previous_size = int(self.data.screenshot_size or 0)
        previous_path = self.data.screenshot_path
        _ACTIVE_SCREENSHOT_BYTES = max(0, _ACTIVE_SCREENSHOT_BYTES - previous_size)
        self._pending_screenshot_bytes = 0
        self.data.screenshot_name = canonical_image_name(filename, content_type)
        self.data.screenshot_content_type = str(content_type or "application/octet-stream").lower().strip()
        self.data.screenshot_path = candidate
        self.data.screenshot_size = actual_size
        self.retry_fields.pop("screenshot", None)
        self.error = ""
        if previous_path and previous_path != candidate:
            remove_screenshot_temp_file(previous_path)
        return None

    def release(self) -> None:
        global _ACTIVE_SCREENSHOT_BYTES
        if _ACTIVE_DRAFTS.get(self._registry_key) is self:
            _ACTIVE_DRAFTS.pop(self._registry_key, None)
        upload_task = self._pending_upload_task
        upload_running = (
            upload_task is not None and not upload_task.done() and upload_task is not asyncio.current_task()
        )
        if upload_running:
            upload_task.cancel()
        else:
            self.cancel_screenshot_reservation()
        if self.data.screenshot_path:
            _ACTIVE_SCREENSHOT_BYTES = max(0, _ACTIVE_SCREENSHOT_BYTES - int(self.data.screenshot_size or 0))
        remove_screenshot_temp_file(self.data.screenshot_path)
        self.data = GODApplicationDraftData()
        self.retry_fields.clear()
        self.error = ""
        self._registered = False
        task = self._expiry_task
        self._expiry_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    @staticmethod
    def active_resource_usage() -> tuple[int, int]:
        return len(_ACTIVE_DRAFTS), int(_ACTIVE_SCREENSHOT_BYTES)

    def _guard(self, interaction: discord.Interaction) -> bool:
        return (
            self.is_active
            and (not self.guild_id or self.guild_id == getattr(interaction, "guild_id", None))
            and time.monotonic() < self._expires_at
            and int(interaction.user.id) == self.owner_id
            and not self.submitting
        )

    async def reject_foreign(self, interaction: discord.Interaction) -> None:
        if int(interaction.user.id) != self.owner_id:
            message = "Этот черновик принадлежит другому пользователю."
        elif self.submitting:
            message = "Заявка отправляется. Дождись ответа бота."
        else:
            message = "Черновик закрыт. Нажми «Подать заявку» на панели."
        await interaction.response.send_message(message, ephemeral=True)

    def layout(self) -> "GODApplicationDraftLayout":
        return GODApplicationDraftLayout(self)

    def issue_view_id(self) -> str:
        nonce = secrets.token_hex(8)
        self._issued_views.append(nonce)
        return (self.draft_id or "") + nonce

    async def refresh(self, interaction: discord.Interaction, *, deferred: bool = False) -> None:
        if deferred:
            await interaction.edit_original_response(view=self.layout())
        elif getattr(interaction, "message", None) is None:
            await interaction.response.send_message(view=self.layout(), ephemeral=True)
        else:
            await interaction.response.edit_message(view=self.layout())

    def form_value(self, section: str, name: str, default: str = "") -> str:
        return self.retry_fields.get(section, {}).get(name, default)

    async def save_form(
        self,
        interaction: discord.Interaction,
        section: str,
        *,
        values: dict[str, object] | None = None,
        error: str = "",
        retry_values: dict[str, str] | None = None,
        deferred: bool = False,
    ) -> None:
        interaction_id = getattr(interaction, "id", None)
        recoverable = (
            self.saved is not None and section in _RECOVERABLE_TEXT_SECTIONS
            and isinstance(interaction_id, int) and interaction_id > 0 and self._guard(interaction)
        )
        if recoverable:
            self._latest_form_interactions[section] = max(
                interaction_id, self._latest_form_interactions.get(section, 0),
            )
        response_expired = False
        if self.store is not None and not deferred:
            try:
                await interaction.response.defer(thinking=getattr(interaction, "message", None) is None, ephemeral=True)
            except discord.NotFound as exc:
                if exc.code != _DISCORD_UNKNOWN_INTERACTION or not recoverable:
                    raise
                response_expired = True
            else:
                deferred = True
        async with self._edit_lock:
            if not self._guard(interaction):
                if response_expired:
                    return
                if deferred:
                    await interaction.followup.send("Черновик закрыт или заявка уже отправляется.", ephemeral=True)
                else:
                    await self.reject_foreign(interaction)
                return
            # Discord can acknowledge older forms after a newer one has finished.
            if not recoverable or self._latest_form_interactions[section] == interaction_id:
                data = replace(self.data, **values) if values else self.data
                retry = dict(self.retry_fields)
                if error:
                    # Keep invalid selections and uploads out of the stored answers.
                    retry[section] = retry_values or {"invalid": "1"}
                else:
                    retry.pop(section, None)
                try:
                    await self._persist(data, retry)
                except (sqlite3.Error, ValueError):
                    LOG.warning("could not save application draft section %s", section)
                    self.retry_fields[section] = retry_values or {"invalid": "1"}
                    self.error = "Раздел не сохранился. Открой его и попробуй ещё раз."
                else:
                    self.data = data
                    self.retry_fields = retry
                    self.error = error
                    if response_expired:
                        LOG.info("recovered GOD application draft section %s after expired interaction", section)
        if not response_expired:
            await self.refresh(interaction, deferred=deferred)

    async def save_screenshot(self, path: str, filename: str, mime: str, size: int) -> str | None:
        if self.store is None:
            return self.set_screenshot_path(filename, mime, path, size)
        if size > MAX_PREPARED_SCREENSHOT_BYTES or mime == "image/gif":
            attachment, mime = await prepare_application_screenshot(path, maximum_bytes=MAX_PREPARED_SCREENSHOT_BYTES)
            filename = "screenshot.webp"
        else:
            attachment = await _run_image_worker(Path(path).read_bytes)
            if len(attachment) != size:
                raise ValueError("screenshot size changed during preparation")
        async with self._edit_lock:
            if not self.is_active or time.monotonic() >= self._expires_at or self.submitting:
                raise ValueError("draft expired during upload")
            data = replace(
                self.data, screenshot_path="", screenshot_name=canonical_image_name(filename, mime),
                screenshot_content_type=mime, screenshot_size=len(attachment), screenshot_stored=True,
            )
            retry = dict(self.retry_fields)
            retry.pop("screenshot", None)
            await self._persist(data, retry, attachment=attachment)
            self.data = data
            self.retry_fields = retry
            self.error = ""
        self.cancel_screenshot_reservation()
        remove_screenshot_temp_file(path)
        return None

    async def open_section(self, interaction: discord.Interaction, action: str) -> None:
        if not self._guard(interaction):
            await self.reject_foreign(interaction)
            return
        self.error = ""
        modal_types: dict[str, type[_DraftModal]] = {
            "main": GODApplicationMainModal,
            "profile": GODApplicationProfileModal,
            "questions": GODApplicationQuestionsModal,
            "recruiter": GODApplicationRecruiterModal,
            "screenshot": GODApplicationScreenshotModal,
        }
        modal_type = modal_types.get(action)
        if modal_type is None:
            await interaction.response.send_message("Неизвестный раздел черновика.", ephemeral=True)
            return
        await interaction.response.send_modal(modal_type(self))

    async def submit(self, interaction: discord.Interaction) -> None:
        if not self._guard(interaction):
            await self.reject_foreign(interaction)
            return
        if self._pending_screenshot_bytes:
            self.error = "Скриншот ещё загружается. Дождись завершения."
            await self.refresh(interaction)
            return
        if self._edit_lock.locked() or self._checking_recruiter:
            await interaction.response.send_message("Раздел ещё сохраняется. Попробуй через несколько секунд.", ephemeral=True)
            return
        if self.data.missing_sections() or self.retry_fields:
            self.error = "Заявка не отправлена. Нужно заполнить все пять разделов."
            await self.refresh(interaction)
            return
        self.error = ""
        self.submitting = True
        try:
            await self.submit_callback(interaction, self)
        finally:
            self.submitting = False
            if self.is_active and time.monotonic() >= self._expires_at:
                try:
                    await self.discard()
                except sqlite3.Error:
                    LOG.warning("could not erase expired application draft")
                    self.release()

    async def cancel(self, interaction: discord.Interaction) -> None:
        if not self._guard(interaction):
            await self.reject_foreign(interaction)
            return
        self.submitting = True
        callback = self.cancel_callback
        try:
            if self.store is not None:
                await interaction.response.defer(thinking=getattr(interaction, "message", None) is None, ephemeral=True)
            await self.discard()
        except sqlite3.Error:
            self.submitting = False
            self.error = "Не удалось удалить черновик. Попробуй ещё раз."
            await self.refresh(interaction, deferred=self.store is not None)
            return
        except BaseException:
            self.submitting = False
            raise
        view = GODApplicationCancelledLayout(self.project_label)
        if self.store is None:
            await interaction.response.edit_message(view=view)
        else:
            await interaction.edit_original_response(view=view)
        if callback is not None:
            await callback(interaction, self)


def _draft_button(
    session: GODApplicationDraftSession, action: str, label: str, view_id: str,
    *, style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    emoji: str | None = None, disabled: bool = False,
) -> discord.ui.Button:
    # A single interaction listener dispatches these buttons even when Discord's
    # in-memory view table has been lost. The default Button callback is inert.
    namespace = "d" if session.draft_id else "draft"
    return discord.ui.Button(
        label=label, style=style, emoji=emoji, disabled=disabled,
        custom_id=f"god:application:{namespace}:{action}:{session.owner_id}:{view_id}",
    )


class GODApplicationDraftLayout(discord.ui.LayoutView):
    def __init__(self, session: GODApplicationDraftSession) -> None:
        super().__init__(timeout=max(0.01, session._expires_at - time.monotonic()))
        self.session = session
        # Views remain distinct for discord.py's dispatch cache, while the
        # persisted ID allows a restarted bot to identify the exact draft.
        view_id = session.issue_view_id()
        data = session.data

        character = compact_text(data.character_name or data.character_first_name, 36)
        main = " · ".join(filter(None, (
            discord.utils.escape_markdown(character),
            f"Static ID {data.static_id}" if data.static_id else "",
        )))
        profile = "Имя, день рождения, город и пара слов о себе"
        if data.profile_complete:
            profile = " · ".join((
                compact_text(data.irl_name, 22), birthday_text(data.birthday_day, data.birthday_month),
                compact_text(data.city, 24),
            ))
            profile = discord.utils.escape_markdown(profile)
        recruiter = f"<@{data.recruiter_id}>" if data.recruiter_id else data.recruiter_label
        screenshot = compact_text(data.screenshot_name, 40) if data.screenshot_complete else (
            "[Список персонажей](https://id.majestic-rp.ru/) — нужны имя персонажа и Static ID"
        )
        sections = (
            ("main", "Анкета", data.main_complete, "Заполнить", main or "Персонаж, Static ID и возраст"),
            ("profile", "О себе", data.profile_complete, "Заполнить", profile),
            ("questions", "Вопросы семьи", data.questions_complete, "Ответить",
             "Оба ответа сохранены" if data.questions_complete else "Во что играешь и почему выбираешь GOD"),
            ("recruiter", "Кто тебя пригласил", data.recruiter_complete, "Выбрать",
             recruiter or "Участник GOD или «Никто не приглашал»"),
            ("screenshot", "Скриншот", data.screenshot_complete, "Загрузить", screenshot),
        )
        pending = [
            (action, name) for action, name, complete, _, _ in sections
            if not complete or action in session.retry_fields
        ]
        done = len(sections) - len(pending)
        current = "submit"
        hint = "Чтобы подать заявку, нажми «Отправить»."
        if pending:
            current, name = next((step for step in pending if step[0] in session.retry_fields), pending[0])
            if current in session.retry_fields:
                hint = f"Исправь раздел «{name}»."
            elif not done and not session.return_case_id:
                hint = f"Начни с раздела «{name}»."
            else:
                hint = f"Дальше — «{name}»."

        container = discord.ui.Container(accent_colour=discord.Colour.from_rgb(180, 24, 45))
        title = "Заявка на возвращение" if session.return_case_id else "Черновик заявки"
        expires_at = int(time.time() + session._expires_at - time.monotonic())
        header = (
            f"## {title} · {session.project_label}\n"
            f"**Готово {done}/{len(sections)}** · {hint}\n"
            "-# Черновик видишь только ты. Ответы сохраняются по разделам.\n"
            f"-# До <t:{expires_at}:t> можно вернуться через «Подать заявку»."
        )
        if session.return_case_id:
            header += "\nПроверь имя персонажа и Static ID."
            if not data.screenshot_complete:
                header += " Нужен свежий скриншот."
        if session.error:
            header += f"\n> ⚠️ {compact_text(session.error, 500)}"
        container.add_item(discord.ui.TextDisplay(header))
        container.add_item(discord.ui.Separator())

        for number, (action, name, complete, label, summary) in enumerate(sections, 1):
            if action in session.retry_fields:
                label = "Исправить"
                summary = "Загрузи снимок с именем и Static ID" if action == "screenshot" else "Проверь ответы и сохрани раздел ещё раз"
            elif complete:
                name = f"{name} ✓"
                label = "Заменить" if action == "screenshot" else "Изменить"
            elif action == "main" and not done and not session.return_case_id:
                label = "Начать"
            container.add_item(discord.ui.Section(
                discord.ui.TextDisplay(f"**{number}. {name}**\n-# {summary}"),
                accessory=_draft_button(
                    session, action, label, view_id,
                    style=discord.ButtonStyle.primary if current == action else discord.ButtonStyle.secondary,
                ),
            ))
        container.add_item(discord.ui.Separator())
        row = discord.ui.ActionRow()
        row.add_item(_draft_button(
            session, "submit", "Отправить", view_id, disabled=session.submitting,
            style=discord.ButtonStyle.secondary if pending else discord.ButtonStyle.success,
        ))
        row.add_item(_draft_button(session, "cancel", "Удалить черновик", view_id, disabled=session.submitting))
        if site := application_site_button(session.public_base_url):
            row.add_item(site)
        container.add_item(row)
        self.add_item(container)

class GODApplicationCancelledLayout(discord.ui.LayoutView):
    def __init__(self, project_label: str) -> None:
        super().__init__(timeout=None)
        container = discord.ui.Container(accent_colour=discord.Colour.from_rgb(180, 24, 45))
        container.add_item(discord.ui.TextDisplay(f"## Черновик удалён\nЗаявка в **{compact_text(project_label, 80)}** не отправлена. Начать заново можно через «Подать заявку»."))
        self.add_item(container)


class _DraftModal(discord.ui.Modal):
    def __init__(self, session: GODApplicationDraftSession, *, title: str, action: str) -> None:
        token = (session.draft_id or "") + secrets.token_hex(8)
        super().__init__(
            title=title, timeout=max(0.01, session._expires_at - time.monotonic()),
            custom_id=f"god:application:m:{action}:{session.owner_id}:{token}",
        )
        self.session = session
        _LIVE_DRAFT_MODALS[self.custom_id] = self

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if self.session._guard(interaction):
            return True
        await self.session.reject_foreign(interaction)
        return False


class GODApplicationMainModal(_DraftModal):
    SOURCES = ("Маркетплейс", "Фракция", "Вербовка", "Другое")

    def __init__(self, session: GODApplicationDraftSession) -> None:
        super().__init__(session, title="Анкета", action="main")
        data = session.data
        saved_name = session.form_value("main", "character_name", data.character_name)
        self.legacy_name = bool(saved_name and not data.character_first_name and not data.character_surname)
        if self.legacy_name:
            self.character_name = discord.ui.TextInput(
                placeholder="Иван Петров", default=saved_name, required=True, max_length=80,
            )
            self.add_item(discord.ui.Label(text="Имя и фамилия персонажа", component=self.character_name))
        else:
            self.character_first_name = discord.ui.TextInput(
                placeholder="Иван", default=session.form_value("main", "character_first_name", data.character_first_name) or None,
                required=True, max_length=78,
            )
            self.character_surname = discord.ui.TextInput(
                placeholder="Петров", default=session.form_value("main", "character_surname", data.character_surname) or None,
                required=True, max_length=78,
            )
            self.add_item(discord.ui.Label(
                text="Имя персонажа", description="После приёма бот добавит это имя в ник Discord.",
                component=self.character_first_name,
            ))
            self.add_item(discord.ui.Label(text="Фамилия персонажа", component=self.character_surname))
        self.static_id_max_length = 10 if session.return_case_id else 9
        self.static_id = discord.ui.TextInput(placeholder="1234", default=session.form_value("main", "static_id", data.static_id) or None,
                                              required=True, max_length=self.static_id_max_length)
        self.age = discord.ui.TextInput(placeholder="16", default=session.form_value("main", "age", str(data.age or "")) or None, required=True, max_length=2)
        selected_source = session.form_value("main", "source", data.source)
        self.source = discord.ui.Select(
            custom_id="god:application:draft:source",
            placeholder="Выбери вариант",
            min_values=1,
            max_values=1,
            required=True,
            options=[discord.SelectOption(label=value, value=value, default=selected_source == value) for value in self.SOURCES],
        )
        self.add_item(discord.ui.Label(text="Static ID (только цифры)", description="Номер персонажа в списке Majestic, без знака #.", component=self.static_id))
        self.add_item(discord.ui.Label(text="Возраст", description="Сколько тебе полных лет?", component=self.age))
        self.add_item(discord.ui.Label(text="Откуда ты знаешь о GOD?", component=self.source))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        if self.legacy_name:
            name = compact_text(self.character_name.value, 80)
            characters: dict[str, str] = {"character_name": name}
            retry_names = characters
            valid_name = len(name.split()) > 1 if self.session.return_case_id else len(name) >= 3
        else:
            first = clean_text(self.character_first_name.value, 78)
            last = clean_text(self.character_surname.value, 78)
            parts = normalize_character_name_parts(first, last)
            retry_names = {"character_first_name": first, "character_surname": last}
            characters = {} if parts is None else {
                "character_first_name": parts[0], "character_surname": parts[1], "character_name": " ".join(parts),
            }
            valid_name = parts is not None
        static_raw = compact_text(self.static_id.value, self.static_id_max_length)
        age_raw = compact_text(self.age.value, 2)
        static_id = (normalize_static_id(self.static_id.value) if self.session.return_case_id
                     else parse_static_id(self.static_id.value))
        age = parse_age(self.age.value)
        source = str(self.source.values[0]) if self.source.values else ""
        complete: dict[str, object] | None = None
        if not valid_name:
            error = "Укажи имя и фамилию персонажа. Вместе — до 80 символов."
        elif static_id is None:
            error = f"Static ID должен содержать только 1–{self.static_id_max_length} цифр."
        elif age is None:
            error = "Возраст должен быть числом от 13 до 99."
        elif source not in self.SOURCES:
            error = "Выбери, откуда ты знаешь о GOD."
        else:
            error = ""
            complete = {**characters, "static_id": static_id, "age": age, "source": source}
        await self.session.save_form(
            interaction, "main", values=complete, error=error,
            retry_values={**retry_names, "static_id": static_raw, "age": age_raw, "source": source},
        )


class GODApplicationProfileModal(_DraftModal):
    MONTHS = (
        "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
        "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
    )

    def __init__(self, session: GODApplicationDraftSession) -> None:
        super().__init__(session, title="День рождения и о себе", action="profile")
        data = session.data
        day = session.form_value("profile", "birthday_day", str(data.birthday_day or ""))
        month = session.form_value("profile", "birthday_month", str(data.birthday_month or ""))
        self.birthday_day = discord.ui.TextInput(placeholder="15", default=day or None, required=True, max_length=2)
        self.birthday_month = discord.ui.Select(
            custom_id="god:application:draft:birth-month", placeholder="Выбери месяц",
            min_values=1, max_values=1, required=True,
            options=[
                discord.SelectOption(label=label, value=str(number), default=month == str(number))
                for number, label in enumerate(self.MONTHS, start=1)
            ],
        )
        self.irl_name = discord.ui.TextInput(placeholder="Даниил", default=session.form_value("profile", "irl_name", data.irl_name) or None, required=True, max_length=60)
        self.city = discord.ui.TextInput(placeholder="Москва", default=session.form_value("profile", "city", data.city) or None, required=True, max_length=60)
        self.about = discord.ui.TextInput(default=session.form_value("profile", "about", data.about) or None, style=discord.TextStyle.paragraph, required=True, max_length=800)
        self.add_item(discord.ui.Label(text="День рождения", description="Число от 1 до 31. Год указывать не нужно.", component=self.birthday_day))
        self.add_item(discord.ui.Label(text="Месяц рождения", component=self.birthday_month))
        self.add_item(discord.ui.Label(text="Твоё имя", description="Достаточно имени, фамилия не нужна.", component=self.irl_name))
        self.add_item(discord.ui.Label(text="Город", description="Укажи только название города, без адреса.", component=self.city))
        self.add_item(discord.ui.Label(text="О себе", description="Расскажи о своём опыте в RP или о том, как любишь играть.", component=self.about))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        day_text = compact_text(self.birthday_day.value, 2)
        month_text = str(self.birthday_month.values[0]) if self.birthday_month.values else ""
        parsed = parse_birthday(f"{day_text}.{month_text}")
        profile = {
            "irl_name": compact_text(self.irl_name.value, 60),
            "city": compact_text(self.city.value, 60),
            "about": clean_text(self.about.value, 800, multiline=True),
        }
        missing = [label for key, label in (("irl_name", "имя"), ("city", "город"), ("about", "рассказ о себе")) if not profile[key]]
        complete: dict[str, object] | None = None
        if not re.fullmatch(r"[0-9]{1,2}", day_text) or not 1 <= int(day_text) <= 31:
            error = "День рождения — число от 1 до 31."
        elif month_text not in {str(number) for number in range(1, 13)}:
            error = "Выбери месяц рождения."
        elif parsed is None:
            error = "Такого дня в выбранном месяце нет. Проверь день и месяц рождения."
        elif missing:
            error = "Заполни поля: " + ", ".join(missing) + "."
        else:
            day, month = parsed
            error = ""
            complete = {**profile, "birthday_day": day, "birthday_month": month}
        await self.session.save_form(
            interaction, "profile", values=complete, error=error,
            retry_values={**profile, "birthday_day": day_text, "birthday_month": month_text},
        )


class GODApplicationQuestionsModal(_DraftModal):
    def __init__(self, session: GODApplicationDraftSession) -> None:
        super().__init__(session, title="Вопросы семьи", action="questions")
        self.games = discord.ui.TextInput(placeholder="Назови игры или напиши «Не играю»", default=session.form_value("questions", "family_games", session.data.family_games) or None, style=discord.TextStyle.paragraph, required=True, max_length=800)
        self.join_reason = discord.ui.TextInput(placeholder="Пары предложений хватит", default=session.form_value("questions", "join_reason", session.data.join_reason) or None, style=discord.TextStyle.paragraph, required=True, max_length=800)
        self.add_item(discord.ui.Label(text="Во что ещё играешь, кроме GTA RP?", component=self.games))
        self.add_item(discord.ui.Label(text="Почему хочешь вступить в GOD?", component=self.join_reason))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        games = clean_text(self.games.value, 800, multiline=True)
        reason = clean_text(self.join_reason.value, 800, multiline=True)
        values = {"family_games": games, "join_reason": reason}
        error = "Ответь на оба вопроса семьи." if len(games) < 2 or len(reason) < 2 else ""
        await self.session.save_form(
            interaction, "questions", values=None if error else values, error=error, retry_values=values,
        )


class GODApplicationRecruiterModal(_DraftModal):
    def __init__(self, session: GODApplicationDraftSession) -> None:
        super().__init__(session, title="Кто тебя пригласил", action="recruiter")
        data = session.data
        retrying = "recruiter" in session.retry_fields
        self.invitation = discord.ui.Select(
            custom_id="god:application:draft:invitation", placeholder="Выбери ответ",
            min_values=1, max_values=1, required=True, options=[
                discord.SelectOption(label="Меня пригласили", value="invited", default=retrying or bool(data.recruiter_id)),
                discord.SelectOption(label=NO_APPLICATION_RECRUITER, value="none", default=not retrying and data.recruiter_label == NO_APPLICATION_RECRUITER),
            ],
        )
        defaults = None
        if data.recruiter_id and not retrying:
            defaults = [discord.SelectDefaultValue(id=data.recruiter_id, type=discord.SelectDefaultValueType.user)]
        self.recruiter = discord.ui.UserSelect(
            custom_id="god:application:draft:recruiter", placeholder="Выбери участника GOD",
            min_values=0, max_values=1, required=False, default_values=defaults,
        )
        self.add_item(discord.ui.Label(text="Тебя пригласили в семью?", component=self.invitation))
        self.add_item(discord.ui.Label(text="Пригласивший участник", description="Выбери участника для ответа «Меня пригласили».", component=self.recruiter))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        if self.session._checking_recruiter:
            await interaction.response.send_message("Бот ещё проверяет приглашение. Попробуй чуть позже.", ephemeral=True)
            return
        self.session._checking_recruiter = True
        try:
            await self._save_answer(interaction)
        finally:
            self.session._checking_recruiter = False

    async def _save_answer(self, interaction: discord.Interaction) -> None:
        if self.invitation.values == ["none"]:
            await self.session.save_form(interaction, "recruiter", values={"recruiter_id": None, "recruiter_label": NO_APPLICATION_RECRUITER})
        elif self.invitation.values != ["invited"] or len(self.recruiter.values) != 1:
            await self.session.save_form(
                interaction, "recruiter", error="Выбери «Никто не приглашал» или укажи, кто тебя пригласил.",
            )
        else:
            selected = self.recruiter.values[0]
            await interaction.response.defer(thinking=interaction.message is None, ephemeral=True)
            error = await self.session.recruiter_validator(interaction, selected)
            if not self.session._guard(interaction):
                return
            if error:
                await self.session.save_form(
                    interaction, "recruiter", error=clean_text(error, 500, multiline=False), deferred=True,
                )
                return
            label = compact_text(getattr(selected, "display_name", None) or getattr(selected, "name", None), 80)
            await self.session.save_form(
                interaction, "recruiter", deferred=True,
                values={"recruiter_id": int(selected.id), "recruiter_label": f"<@{int(selected.id)}> · {label}"},
            )


class GODApplicationScreenshotModal(_DraftModal):
    def __init__(self, session: GODApplicationDraftSession) -> None:
        super().__init__(session, title="Скриншот персонажей", action="screenshot")
        self.upload = discord.ui.FileUpload(custom_id="god:application:draft:screenshot", required=True, min_values=1, max_values=1)
        self.add_item(discord.ui.Label(text="Скриншот списка персонажей", description="Со входа в игру или с id.majestic-rp.ru. Проверь, что видны имя персонажа и Static ID.", component=self.upload))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        if not self.upload.values:
            await self.session.save_form(interaction, "screenshot", error="Загрузи один скриншот.")
            return
        attachment = self.upload.values[0]
        error = validate_image(attachment.filename, attachment.content_type, attachment.size)
        if not error:
            error = self.session.reserve_screenshot_capacity(int(attachment.size or 0))
        if error:
            await self.session.save_form(interaction, "screenshot", error=error)
            return
        upload_task = asyncio.current_task()
        if not self.session.track_screenshot_upload(upload_task):
            self.session.cancel_screenshot_reservation()
            self.session.error = "Черновик уже закрыт. Начни новую заявку с панели."
            await self.session.refresh(interaction)
            return
        temp_path = ""
        deferred = False
        validation_error = None
        try:
            await interaction.response.defer(thinking=interaction.message is None, ephemeral=True)
            deferred = True
            temp_path, downloaded_size = await download_attachment_to_temp(attachment, owner_id=self.session.owner_id)
            if downloaded_size != int(attachment.size or downloaded_size):
                raise ValueError("Скриншот загрузился не полностью.")
            validation_error = await validate_image_file_async(attachment.filename, attachment.content_type, temp_path, downloaded_size)
            if validation_error:
                raise ValueError(validation_error)
            error = await self.session.save_screenshot(
                temp_path, attachment.filename, str(attachment.content_type or "").strip().lower(), downloaded_size,
            )
            if error:
                temp_path = ""
                validation_error = error
                raise ValueError(error)
            temp_path = ""  # session owns the file now
        except asyncio.CancelledError:
            remove_screenshot_temp_file(temp_path)
            self.session.cancel_screenshot_reservation()
            return
        except Exception:
            remove_screenshot_temp_file(temp_path)
            self.session.cancel_screenshot_reservation()
            await self.session.save_form(
                interaction, "screenshot", deferred=deferred,
                error=validation_error or "Не удалось сохранить скриншот. Попробуй загрузить его ещё раз.",
            )
            return
        finally:
            self.session.clear_screenshot_upload(upload_task)
        await self.session.refresh(interaction, deferred=True)


def create_application_draft_session(
    *,
    owner_id: int,
    submit_callback: SubmitCallback,
    recruiter_validator: RecruiterValidator,
    timeout: float = 900.0,
    project_label: str = "GOD Dynasty",
    cancel_callback: CancelCallback | None = None,
    replace_existing: bool = False,
    public_base_url: str = "",
    store: ApplicationDraftStore | None = None,
    saved: StoredApplicationDraft | None = None,
    guild_id: int = 0,
) -> GODApplicationDraftSession:
    """Create and register one owner-bound draft, or raise on a duplicate."""
    session = GODApplicationDraftSession(
        owner_id=owner_id,
        submit_callback=submit_callback,
        recruiter_validator=recruiter_validator,
        timeout=timeout,
        project_label=project_label,
        cancel_callback=cancel_callback,
        public_base_url=public_base_url,
        store=store,
        saved=saved,
        guild_id=guild_id,
    )
    if not session.register(replace_existing=replace_existing):
        raise DraftAlreadyActiveError("У тебя уже открыт черновик заявки.")
    return session


class ApplicationDraftInteractions:
    """Route private draft controls independently of discord.py's view cache."""

    def __init__(
        self, *, guild_id: int, store: ApplicationDraftStore | None,
        submit_callback: SubmitCallback, recruiter_validator: RecruiterValidator,
        public_base_url: str = "",
        recover_receipt: Callable[[discord.Interaction, int, str], Awaitable[bool]] | None = None,
    ) -> None:
        self.guild_id = guild_id
        self.store = store
        self.submit_callback = submit_callback
        self.recruiter_validator = recruiter_validator
        self.public_base_url = public_base_url
        self.recover_receipt = recover_receipt

    async def handle(self, interaction: discord.Interaction) -> None:
        kind = interaction.type
        if kind not in (discord.InteractionType.component, discord.InteractionType.modal_submit):
            return
        custom_id = str((interaction.data or {}).get("custom_id") or "")
        modal_submit = kind is discord.InteractionType.modal_submit
        pattern = _DRAFT_MODAL_ID if modal_submit else _DRAFT_BUTTON_ID
        match = pattern.fullmatch(custom_id)
        if match is None or interaction.guild_id != self.guild_id or interaction.response.is_done():
            return

        message = interaction.message
        if message is not None:
            bot_user = interaction.client.user
            if bot_user is None or message.author.id != bot_user.id or not message.flags.ephemeral:
                return
        elif not modal_submit:
            return
        owner_id = int(match["owner"])
        if interaction.user.id != owner_id:
            await interaction.response.send_message("Этот черновик принадлежит другому пользователю.", ephemeral=True)
            return
        if modal_submit:
            modal = _LIVE_DRAFT_MODALS.get(custom_id)
            if modal is not None and not modal.is_finished():
                # discord.py already dispatched this modal to its native callback.
                return

        draft_id = match["draft"]
        session = _ACTIVE_DRAFTS.get((self.guild_id, owner_id))
        if (not modal_submit and draft_id is not None and session is not None
                and session.draft_id == draft_id and match["view"] in session._issued_views
                and time.monotonic() < session._expires_at):
            action = match["action"]
            if action == "submit":
                await session.submit(interaction)
            elif action == "cancel":
                await session.cancel(interaction)
            else:
                await session.open_section(interaction, action)
            return

        await interaction.response.defer(thinking=message is None, ephemeral=True)
        try:
            session = await self._resume(owner_id, draft_id)
        except (sqlite3.Error, ValueError):
            LOG.exception("GOD application draft recovery failed")
            await interaction.followup.send("Черновик пока недоступен. Попробуй ещё раз.", ephemeral=True)
            return
        if session is None:
            if (not modal_submit and match["action"] == "submit" and draft_id is not None
                    and self.recover_receipt is not None
                    and await self.recover_receipt(interaction, owner_id, draft_id)):
                return
            await interaction.followup.send(
                "Черновик закрыт или истёк. Нажми «Подать заявку» на панели, чтобы начать заново или проверить статус.",
                ephemeral=True,
            )
            return
        if session.submitting:
            await interaction.followup.send("Заявка отправляется. Дождись ответа бота.", ephemeral=True)
            return

        # The click was made on a previous message or the first response is
        # already deferred. Refresh the private card and ask for a new action.
        session.error = (
            "Черновик восстановлен. Введи последние изменения ещё раз."
            if modal_submit else "Черновик восстановлен. Снова нажми нужную кнопку."
        )
        await session.refresh(interaction, deferred=True)

    async def _resume(self, owner_id: int, draft_id: str | None) -> GODApplicationDraftSession | None:
        if self.store is None:
            return None
        saved = await self.store.resume(self.guild_id, owner_id, draft_id=draft_id)
        if saved is None:
            return None
        current = _ACTIVE_DRAFTS.get((self.guild_id, owner_id))
        if current is not None:
            if current.draft_id != saved.draft_id:
                return None
            return current
        return create_application_draft_session(
            owner_id=owner_id, guild_id=self.guild_id, store=self.store, saved=saved,
            submit_callback=self.submit_callback, recruiter_validator=self.recruiter_validator,
            public_base_url=self.public_base_url,
        )


async def open_application_draft(
    interaction: discord.Interaction,
    *,
    submit_callback: SubmitCallback,
    recruiter_validator: RecruiterValidator,
    timeout: float = 900.0,
    project_label: str = "GOD Dynasty",
    cancel_callback: CancelCallback | None = None,
    replace_existing: bool = False,
    public_base_url: str = "",
    store: ApplicationDraftStore | None = None,
    deferred: bool = False,
    return_case_id: int | None = None,
    return_joined_at: str | None = None,
    initial_fields: Mapping[str, str] | None = None,
) -> GODApplicationDraftSession:
    """Open a private view of the owner's current draft, including after dismissal."""
    send = interaction.followup.send if deferred else interaction.response.send_message
    owner_id = int(interaction.user.id)
    guild_id = int(getattr(interaction, "guild_id", None) or 0)
    key = (guild_id, owner_id)
    session = _ACTIVE_DRAFTS.get(key)
    if session is not None and session.submitting:
        raise DraftAlreadyActiveError("Заявка отправляется. Дождись ответа бота.")
    if return_case_id is not None and (store is None or return_joined_at is None):
        raise ValueError("a return draft requires durable storage")
    if session is not None and (session.return_case_id, session.return_joined_at) != (return_case_id, return_joined_at):
        replace_existing = True
    if session is None or replace_existing or session._expires_at <= time.monotonic():
        saved = None
        if store is not None:
            options = {"return_case_id": return_case_id, "return_joined_at": return_joined_at,
                       "initial_fields": initial_fields} if return_case_id is not None else {}
            saved = await store.open(guild_id, owner_id, ttl=max(1, int(timeout)), **options)
            concurrent = _ACTIVE_DRAFTS.get(key)
            if concurrent is not None and concurrent.draft_id == saved.draft_id and (
                not replace_existing or concurrent is not session
            ):
                if concurrent.submitting:
                    raise DraftAlreadyActiveError("Заявка отправляется. Дождись ответа бота.")
                await send(view=concurrent.layout(), ephemeral=True)
                return concurrent
        session = create_application_draft_session(
            owner_id=owner_id,
            submit_callback=submit_callback,
            recruiter_validator=recruiter_validator,
            timeout=timeout,
            project_label=project_label,
            cancel_callback=cancel_callback,
            replace_existing=replace_existing,
            public_base_url=public_base_url,
            store=store,
            saved=saved,
            guild_id=guild_id,
        )
    await send(view=session.layout(), ephemeral=True)
    return session
