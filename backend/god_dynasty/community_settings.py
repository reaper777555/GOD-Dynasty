"""Local-only defaults and operator-supplied origins. No credentials in this module."""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit


def origin(key: str, fallback: str = "") -> str:
    value = os.getenv(key, "").strip().rstrip("/") or fallback
    if not value:
        return ""
    parsed = urlsplit(value)
    if (
        not parsed.hostname or parsed.username is not None or parsed.password is not None
        or parsed.path or parsed.query or parsed.fragment or "\\" in value
        or parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        )
    ):
        raise ValueError(f"{key} must be an HTTPS origin or a loopback HTTP origin")
    return value


PUBLIC_ORIGIN = origin("GOD_PUBLIC_BASE_URL", "http://127.0.0.1:8787")
MARKET_ORIGIN = origin("GOD_MARKET_ORIGIN")
MARKET_HOST = urlsplit(MARKET_ORIGIN).hostname or "market.invalid"
TRADE_ORIGIN = origin("GOD_TRADEHELPER_ORIGIN")
BRAND_IMAGE = PUBLIC_ORIGIN + "/god-plus-logo.jpg"

STATE_ROOT = Path(os.getenv("GOD_STATE_ROOT", "").strip() or Path(__file__).resolve().parents[2] / "data").resolve()
