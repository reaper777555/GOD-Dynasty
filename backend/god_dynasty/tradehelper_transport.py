from __future__ import annotations

import asyncio
import hmac
import json
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout

from .tradehelper_issuer import _read_bearer


RESPONSE_LIMIT = 128 * 1024


class TradeHelperTransportError(Exception):
    def __init__(self, status: int = 503) -> None:
        self.status = status


def _unique_json_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


async def call_tradehelper_site(
    client: ClientSession,
    token_path: Path | None,
    other_token_paths: tuple[Path | None, ...],
    url: str,
    *,
    payload: dict | None = None,
    params: dict | None = None,
    response_limit: int = RESPONSE_LIMIT,
    strict_json: bool = False,
) -> object:
    if token_path is None:
        raise TradeHelperTransportError()
    try:
        token = _read_bearer(token_path)
        for other_path in other_token_paths:
            if other_path is None:
                continue
            try:
                other = _read_bearer(other_path)
            except (OSError, ValueError):
                continue
            if hmac.compare_digest(token, other):
                raise TradeHelperTransportError()
        async with client.request(
            "GET" if payload is None else "POST",
            url,
            params=params,
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=ClientTimeout(total=12, connect=4),
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise TradeHelperTransportError(response.status)
            if response.content_type != "application/json":
                raise TradeHelperTransportError()
            body = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                body.extend(chunk)
                if len(body) > response_limit:
                    raise TradeHelperTransportError()
            return json.loads(body.decode("utf-8") if strict_json else body,
                              object_pairs_hook=_unique_json_fields if strict_json else None)
    except (asyncio.TimeoutError, ClientError, OSError, ValueError, RecursionError):
        raise TradeHelperTransportError() from None
