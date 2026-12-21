from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True, slots=True)
class OverlayTag:
    request_id: str
    group_code: str
    tag_label: str
    channel_id: str
    gathering_id: str | None = None


def _single_line(value: object, label: str, maximum: int) -> str:
    if not isinstance(value, str) or any(
        unicodedata.category(character) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for character in value
    ):
        raise ValueError(f"{label}: используйте текст без переносов строк и управляющих символов.")
    clean = value.strip()
    if not clean or len(clean) > maximum:
        raise ValueError(f"{label}: требуется от 1 до {maximum} символов.")
    return clean


def normalize_overlay_tag(payload: Mapping[str, object]) -> OverlayTag:
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", request_id):
        raise ValueError("Некорректный идентификатор запроса.")
    group_code = _single_line(payload.get("group_code"), "Код группы", 64)
    tag_label = _single_line(payload.get("tag_label"), "Тег", 48)
    channel_id = payload.get("channel_id")
    if not isinstance(channel_id, str) or not re.fullmatch(r"[0-9]{1,20}", channel_id) or int(channel_id) <= 0:
        raise ValueError("ID канала должен содержать от 1 до 20 цифр и быть больше нуля.")
    gathering_id = payload.get("gathering_id")
    if gathering_id is not None and (
        not isinstance(gathering_id, str) or not re.fullmatch(r"[0-9a-f]{32}", gathering_id)
    ):
        raise ValueError("Выберите существующий сбор.")
    return OverlayTag(request_id, group_code, tag_label, str(int(channel_id)), gathering_id)
