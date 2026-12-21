"""Serve public marketplace links and metadata in the original HTML response."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode
from xml.etree import ElementTree

from aiohttp import web

from .marketplace import (
    MarketplaceBadQuery,
    MarketplaceNotFound,
    MarketplaceUnavailable,
    REFERENCE_SECTIONS,
    RUSSIA_ONLINE_KINDS,
    is_reference_item_id,
)


LOG = logging.getLogger(__name__)
_DEFAULT_SERVER = "RU15"
_MARKET_PATH = "/marketplace"
_CATEGORIES = {
    "vehicles": "Транспорт",
    "items": "Предметы",
    "houses": "Дома",
    "apartments": "Квартиры",
    "warehouses": "Склады",
    "offices": "Офисы",
    "clothes": "Одежда",
}
_REFERENCE_LABELS = {
    "transport": "Транспорт",
    "tuning": "Тюнинг",
    "items": "Предметы",
    "clothes": "Одежда",
    "cases": "Кейсы",
    "realty_homes_apartments": "Дома и квартиры",
    "realty_offices_warehouses": "Офисы и склады",
    "realty_businesses": "Бизнесы",
    "realty_atms": "Банкоматы",
    "realty_yacht": "Яхты",
}
_SERVER = re.compile(r"(?:RU(?:[1-9]|1[0-9])|RO[1-3])", re.ASCII)
_ITEM_ID = re.compile(r"market-([a-z_]+)-[0-9a-f]{20}", re.ASCII)
_PUBLIC_PAGES = ("/", "/news", "/leaderboard", "/join", "/tradehelper", _MARKET_PATH)
_DEFAULT_METADATA = re.compile(
    r"<title\b[^>]*>[^<]*</title>\s*|"
    r"<meta\b[^>]*(?:name|property)\s*=\s*['\"]"
    r"(?:description|robots|og:title|og:description|og:url|og:type|og:locale|og:image(?:[:][a-z]+)?)['\"][^>]*>\s*|"
    r"<link\b[^>]*rel\s*=\s*['\"]canonical['\"][^>]*>\s*",
    re.IGNORECASE,
)
_ROOT = '<div id="root"></div>'
_PAGE_SIZE = 24
_SEO_SOFT_WAIT_SECONDS = 0.100
_SEO_REFRESH_SECONDS = 60
_SEO_STALE_SECONDS = 900
_SEO_MISSING_SECONDS = 30
_SEO_RETRY_SECONDS = 10
_SEO_REFRESH_TIMEOUT_SECONDS = 12
_SEO_MAX_REFRESHES = 4
_SEO_MAX_SNAPSHOTS = 256


class Catalog(Protocol):
    async def catalog(self, query: Mapping[str, str]) -> dict: ...

    async def item(self, item_id: str, query: Mapping[str, str]) -> dict: ...


@dataclass(frozen=True, slots=True)
class _SeoSnapshot:
    observed_at: float
    title: str = ""
    entries: tuple[tuple[str, str], ...] = ()
    missing: bool = False


class _SeoSnapshots:
    """Publish bounded, verified projections without putting the origin in the document's critical path."""

    def __init__(self, marketplace: Catalog):
        self._marketplace = marketplace
        self._snapshots: OrderedDict[tuple[str, str], _SeoSnapshot] = OrderedDict()
        self._retry_at: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._pending: dict[tuple[str, str], asyncio.Task[_SeoSnapshot | None]] = {}

    async def get(self, kind: str, item_id: str, *, refresh_allowed: bool = True) -> _SeoSnapshot | None:
        key = (kind, item_id)
        now = time.monotonic()
        saved = self._snapshots.get(key)
        if saved is not None:
            self._snapshots.move_to_end(key)
            age = now - saved.observed_at
            if age < (_SEO_MISSING_SECONDS if saved.missing else _SEO_REFRESH_SECONDS):
                return saved
            if saved.missing or age >= _SEO_STALE_SECONDS:
                saved = None
        if not refresh_allowed:
            return saved
        refresh = self._pending.get(key)
        if (refresh is None and len(self._pending) < _SEO_MAX_REFRESHES
                and now >= self._retry_at.get(key, 0)):
            refresh = asyncio.create_task(self._refresh(key))
            self._pending[key] = refresh
        if saved is not None or refresh is None:
            return saved
        await asyncio.wait({refresh}, timeout=_SEO_SOFT_WAIT_SECONDS)
        return refresh.result() if refresh.done() else None

    async def _refresh(self, key: tuple[str, str]) -> _SeoSnapshot | None:
        kind, item_id = key
        query = {"server_id": _DEFAULT_SERVER, "kind": kind}
        try:
            async with asyncio.timeout(_SEO_REFRESH_TIMEOUT_SECONDS):
                if item_id:
                    payload = await self._marketplace.item(item_id, query)
                    title = _checked_title(payload, item_id)
                    snapshot = _SeoSnapshot(time.monotonic(), title=title)
                else:
                    payload = await self._marketplace.catalog({**query, "page": "1", "per_page": str(_PAGE_SIZE)})
                    entries = _checked_entries(payload, kind)
                    snapshot = _SeoSnapshot(time.monotonic(), entries=entries)
        except (MarketplaceBadQuery, MarketplaceNotFound):
            snapshot = _SeoSnapshot(time.monotonic(), missing=True)
        except (TimeoutError, MarketplaceUnavailable):
            self._defer(key)
            return None
        except Exception as exc:
            LOG.warning("Marketplace metadata refresh failed (%s)", type(exc).__name__)
            self._defer(key)
            return None
        finally:
            self._pending.pop(key, None)
        self._remember(key, snapshot)
        return snapshot

    def _remember(self, key: tuple[str, str], snapshot: _SeoSnapshot) -> None:
        self._retry_at.pop(key, None)
        self._snapshots[key] = snapshot
        self._snapshots.move_to_end(key)
        if len(self._snapshots) > _SEO_MAX_SNAPSHOTS:
            self._snapshots.popitem(last=False)

    def _defer(self, key: tuple[str, str]) -> None:
        self._retry_at[key] = time.monotonic() + _SEO_RETRY_SECONDS
        self._retry_at.move_to_end(key)
        if len(self._retry_at) > _SEO_MAX_SNAPSHOTS:
            self._retry_at.popitem(last=False)

    async def cleanup(self, _: web.Application) -> None:
        pending = tuple(self._pending.values())
        for refresh in pending:
            refresh.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


def _category_path(kind: str) -> str:
    return f"{_MARKET_PATH}/{kind}"


def _server_path(path: str, server_id: str, *, reference: bool = False, item_ref: str = "") -> str:
    parameters = {}
    if reference:
        parameters["view"] = "catalog"
    if item_ref:
        parameters["item"] = item_ref
    if server_id != _DEFAULT_SERVER:
        parameters["server_id"] = server_id
    return f"{path}?{urlencode(parameters)}" if parameters else path


def _matches_item(item_id: object, kind: str) -> bool:
    match = _ITEM_ID.fullmatch(item_id) if isinstance(item_id, str) else None
    return match is not None and match.group(1) == kind


def _text(value: object, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _checked_title(payload: dict, item_id: str) -> str:
    item = payload.get("item")
    summary = item.get("summary") if isinstance(item, dict) else None
    title = _text(summary.get("title"), 140) if isinstance(summary, dict) else ""
    if (payload.get("ok") is not True or payload.get("server_id") != _DEFAULT_SERVER
            or not title or summary.get("id") != item_id):
        raise MarketplaceUnavailable("Invalid detail projection")
    return title


def _checked_entries(payload: dict, kind: str) -> tuple[tuple[str, str], ...]:
    items = payload.get("items")
    if (payload.get("ok") is not True or payload.get("server_id") != _DEFAULT_SERVER
            or payload.get("kind") != kind or not isinstance(items, list)):
        raise MarketplaceUnavailable("Invalid catalog projection")
    entries: dict[str, str] = {}
    for item in items[:_PAGE_SIZE]:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        title = _text(item.get("title"), 140)
        if item.get("detail_available") is not False and title and _matches_item(item_id, kind):
            entries.setdefault(f"{_category_path(kind)}/{item_id}", title)
    return tuple(entries.items())


def _article(
    heading: str, description: str, server_id: str, *, entries: tuple[tuple[str, str], ...],
    notice: str = "", reference: bool = False,
) -> str:
    categories = _REFERENCE_LABELS if reference else {
        kind: label for kind, label in _CATEGORIES.items()
        if not server_id.startswith("RO") or kind in RUSSIA_ONLINE_KINDS
    }
    navigation = [(_server_path(_MARKET_PATH, server_id, reference=reference), "Все категории")]
    navigation += [
        (_server_path(_category_path(kind), server_id, reference=reference), name) for kind, name in categories.items()
    ]
    navigation_links = "".join(f'<li><a href="{escape(path)}">{escape(label)}</a></li>' for path, label in navigation)
    item_links = "".join(f'<li><a href="{escape(path)}">{escape(label)}</a></li>' for path, label in entries)
    return (
        f'<main class="marketplace-crawl" lang="ru"><h1>{escape(heading)}</h1><p>{escape(description)}</p>'
        f'<nav aria-label="Разделы маркетплейса"><ul>{navigation_links}</ul></nav>'
        + (f'<p>{escape(notice)}</p>' if notice else "")
        + (f'<section aria-label="Карточки каталога"><ul>{item_links}</ul></section>' if item_links else "")
        + "</main>"
    )


def _render_shell(
    shell: str, heading: str, description: str, canonical: str, share_image: str,
    article: str, structured_data: dict | None,
) -> str:
    head, closing, body = shell.partition("</head>")
    if not closing or _ROOT not in body:
        raise ValueError("Unexpected frontend shell")
    head = _DEFAULT_METADATA.sub("", head)
    title = escape(f"{heading} | GOD Dynasty")
    summary = escape(description)
    url = escape(canonical)
    image = escape(share_image)
    metadata = (
        f'<title>{title}</title>\n<meta name="description" content="{summary}">\n'
        f'<link rel="canonical" href="{url}">\n<meta property="og:url" content="{url}">\n'
        f'<meta property="og:title" content="{title}">\n<meta property="og:description" content="{summary}">\n'
        '<meta property="og:type" content="website">\n<meta property="og:locale" content="ru_RU">\n'
        '<meta name="twitter:card" content="summary">\n'
        f'<meta property="og:image" content="{image}">\n<meta property="og:image:alt" content="GOD Dynasty">\n'
    )
    if structured_data is not None:
        document = json.dumps(structured_data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
        metadata += f'<script type="application/ld+json">{document}</script>\n'
    return head + metadata + closing + body.replace(_ROOT, f'<div id="root">{article}</div>', 1)


def install_marketplace_seo(
    app: web.Application, *, marketplace: Catalog, frontend_dist: Path,
    public_base_url: str, index_enabled: bool = True,
) -> None:
    """Register before the site's SPA catch-all. The normal bundle boots the same public route."""
    origin = public_base_url.rstrip("/")
    snapshots = _SeoSnapshots(marketplace)
    app.on_cleanup.append(snapshots.cleanup)

    async def robots(_: web.Request) -> web.Response:
        if index_enabled:
            content = (
                "User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /internal/\n"
                f"Disallow: /auth/\nDisallow: /oauth/\nSitemap: {origin}/sitemap.xml\n"
            )
        else:
            content = "User-agent: *\nDisallow: /\n"
        return web.Response(text=content, content_type="text/plain", headers={"Cache-Control": "public, max-age=3600"})

    async def sitemap(_: web.Request) -> web.Response:
        urlset = ElementTree.Element("urlset", {"xmlns": "http://www.sitemaps.org/schemas/sitemap/0.9"})
        if index_enabled:
            for path in (*_PUBLIC_PAGES, *(_category_path(kind) for kind in _CATEGORIES)):
                url = ElementTree.SubElement(urlset, "url")
                ElementTree.SubElement(url, "loc").text = origin + path
        body = ElementTree.tostring(urlset, encoding="utf-8", xml_declaration=True)
        return web.Response(body=body, content_type="application/xml", headers={"Cache-Control": "public, max-age=3600"})

    async def page(request: web.Request) -> web.Response:
        kind = request.match_info.get("kind", "")
        item_id = request.match_info.get("item_id", "")
        server_id = request.query.get("server_id", _DEFAULT_SERVER)
        view = request.query.get("view", "market")
        item_ref = request.query.get("item")
        reference = view == "catalog"
        if _SERVER.fullmatch(server_id) is None or view not in {"market", "catalog"}:
            raise web.HTTPNotFound(headers={"X-Robots-Tag": "noindex"})
        if reference:
            valid = (not item_id and (not kind or kind in REFERENCE_SECTIONS)
                     and (item_ref is None or is_reference_item_id(item_ref)
                          and not (server_id.startswith("RO") and item_ref.startswith("clothing-"))))
        else:
            valid = (item_ref is None and (not kind or kind in _CATEGORIES
                                           and (not server_id.startswith("RO") or kind in RUSSIA_ONLINE_KINDS))
                     and (not item_id or _matches_item(item_id, kind)))
        if not valid:
            raise web.HTTPNotFound(headers={"X-Robots-Tag": "noindex"})

        path = _category_path(kind) if kind else _MARKET_PATH
        if item_id:
            path += f"/{item_id}"
        canonical = origin + _server_path(path, server_id, reference=reference, item_ref=item_ref or "")
        project = "Россия Онлайн" if server_id.startswith("RO") else "Majestic RP"
        server_label = "Phoenix" if server_id == _DEFAULT_SERVER else server_id
        category = (_REFERENCE_LABELS if reference else _CATEGORIES).get(kind, "")
        heading = f"{category or ('Справочник' if reference else 'Маркетплейс')} {project} · {server_label}"
        description = (
            f"{category or ('Справочник игры' if reference else 'Каталог рынка')} на сервере {server_label} в {project}. "
            "Выберите раздел или откройте карточку объекта."
        )
        entries: tuple[tuple[str, str], ...] = ()
        structured_data = None
        notice = ""
        status = 200
        tab = request.query.get("tab") if not kind and not reference else None
        canonical_market = index_enabled and not request.query
        snapshot = (
            await snapshots.get(kind or "vehicles", item_id, refresh_allowed=request.method == "GET")
            if canonical_market else None
        )
        if tab in {"auction", "auctions"}:
            heading = f"Аукционы Majestic RP · {server_label}"
            description = "Просмотр аукционов Majestic RP в GOD Dynasty. Для доступа войдите в кабинет."
        elif tab == "editor":
            heading = "Редактор изображений"
            description = "Загрузите изображение, отредактируйте его и скачайте результат прямо в браузере."
        elif snapshot is not None and item_id:
            if snapshot.missing:
                status, notice = 404, "Карточка в этом разделе не найдена."
            else:
                title = snapshot.title
                heading = f"{title} · {project}, {server_label}"
                description = f"{title}. {category} в каталоге GOD Dynasty для сервера {server_label}, {project}."
                structured_data = {
                    "@context": "https://schema.org",
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {"@type": "ListItem", "position": position, "name": label, "item": origin + url}
                        for position, (label, url) in enumerate([
                            ("Маркетплейс", _MARKET_PATH),
                            (category, _category_path(kind)),
                            (title, path),
                        ], start=1)
                    ],
                }
        elif snapshot is not None and snapshot.entries:
            entries = snapshot.entries
            structured_data = {
                "@context": "https://schema.org",
                "@type": "ItemList",
                "itemListElement": [
                    {"@type": "ListItem", "position": index, "name": label, "url": origin + link}
                    for index, (link, label) in enumerate(entries, start=1)
                ],
            }

        indexable = canonical_market and status == 200 and (not item_id or snapshot is not None)
        cacheable = indexable and snapshot is not None and not snapshot.missing
        headers = {"Cache-Control": "public, max-age=30"} if cacheable else {"Cache-Control": "no-store"}
        if not indexable:
            headers["X-Robots-Tag"] = "noindex, follow" if index_enabled else "noindex, nofollow"
        try:
            shell = (frontend_dist / "marketplace.html").read_text(encoding="utf-8")
            article = _article(heading, description, server_id, entries=entries, notice=notice, reference=reference)
            html = _render_shell(shell, heading, description, canonical, origin + "/god-brand-icon.png", article, structured_data)
        except (OSError, ValueError):
            raise web.HTTPServiceUnavailable(headers={"Retry-After": "60", "X-Robots-Tag": "noindex"}) from None
        return web.Response(text=html, content_type="text/html", headers=headers, status=status)

    async def canonical_redirect(request: web.Request) -> web.Response:
        path = _MARKET_PATH if request.path == "/marketplace.html" else request.path.rstrip("/")
        location = request.rel_url.with_path(path, keep_query=True)
        raise web.HTTPPermanentRedirect(location=location)

    app.router.add_get("/robots.txt", robots)
    app.router.add_get("/sitemap.xml", sitemap)
    app.router.add_get("/marketplace.html", canonical_redirect)
    for route in (_MARKET_PATH, f"{_MARKET_PATH}/{{kind}}", f"{_MARKET_PATH}/{{kind}}/{{item_id}}"):
        app.router.add_get(route, page)
        app.router.add_get(route + "/", canonical_redirect)
