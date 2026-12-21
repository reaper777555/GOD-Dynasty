from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


SENSITIVE_AUDIT_KEY_PARTS: frozenset[str] = frozenset(
    {
        "token",
        "secret",
        "password",
        "code",
        "cookie",
        "authorization",
        "url",
        "content",
        "body",
        "answers",
        "image",
        "attachment",
    }
)


def _sensitive_key(value: object) -> bool:
    normalized = str(value or "").strip().casefold().replace("-", "_")
    return any(part in normalized for part in SENSITIVE_AUDIT_KEY_PARTS)


def sanitize_audit_detail(value: object, *, depth: int = 0) -> Any:
    """Return bounded audit-safe data and drop secret/PII-bearing keys.

    Audit delivery must never become a second storage path for message bodies,
    application answers, attachments, credentials, or subscription links.
    """

    if depth > 4:
        return "[truncated]"
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for raw_key, raw_value in list(value.items())[:40]:
            key = str(raw_key)[:80]
            if _sensitive_key(key):
                continue
            clean[key] = sanitize_audit_detail(raw_value, depth=depth + 1)
        return clean
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [sanitize_audit_detail(item, depth=depth + 1) for item in list(value)[:20]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:500]


__all__ = ["SENSITIVE_AUDIT_KEY_PARTS", "sanitize_audit_detail"]
