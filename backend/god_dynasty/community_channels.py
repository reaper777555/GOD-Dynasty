"""Explicit Discord destinations. Read environment variables before loading cogs."""

from __future__ import annotations

import os
import re


def optional_id(name: str) -> int | None:
    """An empty field disables a destination. Never fall back to another guild."""
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
        raise ValueError(f"{name} must be a positive Discord ID below 2**63")
    return int(value)


def channel_pair(channel_key: str, other_key: str, *, optional_message: bool = False) -> tuple[int | None, int | None]:
    """Pair a channel with its required category or an optional existing pin."""
    channel_id, other_id = optional_id(channel_key), optional_id(other_key)
    if other_id is not None and channel_id is None:
        raise ValueError(f"{other_key} requires {channel_key}")
    if channel_id is not None:
        if other_id is None and not optional_message:
            raise ValueError(f"{channel_key} requires {other_key}")
        if channel_id == other_id:
            raise ValueError(f"{channel_key} and {other_key} must be distinct")
    return channel_id, other_id


def configured_name(name: str, fallback: str) -> str:
    """Use a single exact name when checking an explicitly configured ID."""
    value = os.environ.get(name, "").strip()
    if not value:
        return fallback
    if len(value) > 100 or not value.isprintable():
        raise ValueError(f"{name} must be a single printable Discord name of up to 100 characters")
    return value
